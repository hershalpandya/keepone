"""Work out which bytes of a partly fetched file hold its metadata.

A cloud file is never fetched whole: at most ``HEAD_BYTES`` from its start and, when that can
help, ``TAIL_BYTES`` from its end. These are pure functions over those bytes. The bytes are
untrusted, so every walk is bounded and nothing here raises on them.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from enum import Enum

HEAD_BYTES = TAIL_BYTES = 256 * 1024
# An ID3v1 tag is 128 bytes; mutagen looks 3 further back to recognise an APE footer.
ID3V1_BYTES = 131

# First box of an MP4 or MOV file. Old MOV files have no ftyp.
_FIRST_BOXES = frozenset(
    {b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot", b"uuid"}
)
# A real moov has a handful of children. This stops false ones from costing quadratic time.
_MAX_CHILDREN_WALKED = 100_000

# The ID3 frames that read_audio takes a value from.
_READ_FRAMES = frozenset({b"TPE1", b"TPE2", b"TALB", b"TDRC", b"TRCK"})
_FRAME_ID = re.compile(rb"[A-Z0-9]+")
_FLAC_COMMENT = 4
_ASF_HEADER = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")
# mutagen takes a buffer for an MP3 only when MPEG frames follow the tag.
SILENCE = (b"\xff\xfb\x90\x00" + bytes(413)) * 4


class Moov(Enum):
    """What to do about the ``moov`` box, which holds an MP4 or MOV file's metadata."""

    HEAD_IS_ENOUGH = "head is enough"  # not such a file, moov complete, or nothing left
    READ_TAIL = "read tail"
    DOES_NOT_FIT = "does not fit"  # no complete moov can be had from head and tail


def _box(data: bytes, pos: int, file_end: int) -> tuple[bytes, int, int] | None:
    """The type, header length and size of the box at ``pos``. None when the header is cut.

    A size smaller than the header length is invalid; the caller has to check.
    """
    if pos + 8 > len(data):
        return None
    size, kind, header = int.from_bytes(data[pos : pos + 4], "big"), data[pos + 4 : pos + 8], 8
    if size == 1:
        if pos + 16 > len(data):
            return None
        size, header = int.from_bytes(data[pos + 8 : pos + 16], "big"), 16
    elif size == 0:
        size = file_end - pos
    return kind, header, size


def moov_missing(head: bytes, size: int) -> Moov:
    """Say whether the tail of a file of ``size`` bytes is needed to get its ``moov``."""
    if len(head) >= size or head[4:8] not in _FIRST_BOXES:
        return Moov.HEAD_IS_ENOUGH
    whole = size <= HEAD_BYTES + TAIL_BYTES  # head and tail together are the file
    pos = 0
    while pos < size:
        box = _box(head, pos, size)
        if box is None:
            return Moov.READ_TAIL
        kind, header, length = box
        if length < header:
            break
        if kind == b"moov":
            if pos + length <= len(head):
                return Moov.HEAD_IS_ENOUGH
            return Moov.READ_TAIL if whole else Moov.DOES_NOT_FIT
        pos += length
    return Moov.DOES_NOT_FIT


def _moov_at(data: bytes, pos: int, budget: int) -> tuple[int, int]:
    """Check for a whole moov box at ``pos``.

    Returns its end, or 0 when there is none, and what is left of ``budget``.
    """
    box = _box(data, pos, len(data))
    if box is None:
        return 0, budget
    _, header, length = box
    end = pos + length
    if length <= header or end > len(data):
        return 0, budget
    child = pos + header
    while child < end and budget > 0:
        budget -= 1
        found = _box(data, child, end)
        # A child may not use size 0, "to the end".
        if found is None or found[2] < found[1] or data[child : child + 4] == bytes(4):
            return 0, budget
        child += found[2]
    return (end if child == end else 0), budget


def _last_moov(tail: bytes) -> bytes | None:
    """The last whole moov box in ``tail``. ``b"moov"`` can also occur by chance in media."""
    budget = _MAX_CHILDREN_WALKED
    name = tail.rfind(b"moov")
    while name >= 4 and budget > 0:
        end, budget = _moov_at(tail, name - 4, budget)
        if end:
            return tail[name - 4 : end]
        name = tail.rfind(b"moov", 0, name + 3)
    return None


def join_moov(head: bytes, tail: bytes, size: int) -> bytes | None:
    """A buffer with the file's ``moov``, from a head and a tail that do not overlap.

    That is the whole file when both cover it, else the ``ftyp`` box and the ``moov`` box
    alone. None when the tail holds no whole ``moov``.
    """
    if len(head) + len(tail) == size:
        return head + tail
    moov = _last_moov(tail)
    if moov is None:
        return None
    first = _box(head, 0, size)
    if first and first[0] == b"ftyp" and first[1] <= first[2] <= len(head):
        return head[: first[2]] + moov
    return moov


def _synchsafe(data: bytes) -> int | None:
    """An ID3 number of 7 bits per byte. None when a high bit is set."""
    if any(byte & 0x80 for byte in data):
        return None
    number = 0
    for byte in data:
        number = number << 7 | byte
    return number


def _flac_blocks(head: bytes) -> Iterator[tuple[int, int]]:
    """Yield where each metadata block with a readable header starts and ends."""
    pos = 4
    while pos + 4 <= len(head):
        end = pos + 4 + int.from_bytes(head[pos + 1 : pos + 4], "big")
        yield pos, end
        if head[pos] & 0x80:  # the last block
            return
        pos = end


def _ogg_comment_is_cut(head: bytes) -> bool:
    """Whether the pages up to the end of the second packet, the comments, run past ``head``."""
    pos = packets = 0
    while packets < 2:
        if pos + 27 > len(head):
            return True
        body = pos + 27 + head[pos + 26]
        lengths = head[pos + 27 : body]
        end = body + sum(lengths)
        if end > len(head):
            return True
        packets += sum(length < 255 for length in lengths)  # 255 means: goes on
        pos = end
    return False


def tag_is_cut(head: bytes) -> bool:
    """Whether ``head`` starts with tags that run past its end: ID3v2, FLAC, Ogg or WMA."""
    if head.startswith(b"ID3"):
        if len(head) < 10:
            return True
        declared = _synchsafe(head[6:10])
        return declared is not None and 10 + declared > len(head)
    if head.startswith(b"fLaC"):
        for pos, end in _flac_blocks(head):
            if end > len(head):
                return True
            if head[pos] & 0x80:
                return False
        return True
    if head.startswith(b"OggS"):
        return _ogg_comment_is_cut(head)
    if head.startswith(_ASF_HEADER):
        return int.from_bytes(head[16:24], "little") > len(head)
    return False


def _cut_id3(head: bytes) -> bytes | None:
    """The whole frames of a cut ID3v2 tag, as a tag that ends after them."""
    # Any header flag (unsynchronisation, extended header, footer) changes the layout.
    if len(head) < 10 or head[3] not in (2, 3, 4) or head[5]:
        return None
    version = head[3]
    name_length, header = (3, 6) if version == 2 else (4, 10)
    pos = 10
    while pos < len(head):
        if not head[pos]:
            # Padding is zeros to the end. Anything else means the walk lost its way.
            if head.count(0, pos) != len(head) - pos:
                return None
            break
        if not _FRAME_ID.fullmatch(head[pos : pos + name_length]):
            return None
        if pos + header > len(head):
            break
        raw = head[pos + name_length : pos + (6 if version == 2 else 8)]
        length = _synchsafe(raw) if version == 4 else int.from_bytes(raw, "big")
        if length is None:
            return None
        # Some writers put plain integers in a v2.4 tag. From 128 up the two readings differ,
        # and the smaller one would shorten the value, so stop before such a frame.
        name = head[pos : pos + name_length]
        if version == 4 and name in _READ_FRAMES and length != int.from_bytes(raw, "big"):
            break
        if pos + header + length > len(head):
            break
        pos += header + length
    if pos == 10:
        return None
    declared = bytes((pos - 10) >> shift & 0x7F for shift in (21, 14, 7, 0))
    return head[:6] + declared + head[10:pos] + SILENCE


def _cut_flac(head: bytes) -> bytes | None:
    """The whole blocks of a cut FLAC metadata chain, the last one marked as last."""
    last, stop, has_comment = 0, 0, False
    for pos, end in _flac_blocks(head):
        if end > len(head):
            break
        last, stop = pos, end
        has_comment = has_comment or head[pos] & 0x7F == _FLAC_COMMENT
    if not has_comment:
        return None
    repaired = bytearray(head[:stop])
    repaired[last] |= 0x80
    return bytes(repaired)


def drop_cut_tag(head: bytes) -> bytes | None:
    """A buffer mutagen can read, holding only what is whole of a tag that runs past ``head``.

    A field is then complete or absent, never shortened. None when the tag is not cut, when
    nothing useful is whole, or when the layout is not safe to repair. Only ID3v2 and FLAC
    are repaired.
    """
    if not tag_is_cut(head):
        return None
    if head.startswith(b"ID3"):
        return _cut_id3(head)
    return _cut_flac(head) if head.startswith(b"fLaC") else None
