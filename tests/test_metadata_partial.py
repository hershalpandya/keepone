from __future__ import annotations

import io
import random
import struct
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from test_metadata_audio import (
    MPEG,
    _aiff,
    _id3v1,
    _m4a,
    _mp3,
    _mutagen_module,
    _ogg,
    _vorbis_names,
    _wav,
    _wma,
)

from keepone.metadata_audio import AudioFields, read_audio
from keepone.metadata_partial import (
    HEAD_BYTES,
    ID3V1_BYTES,
    TAIL_BYTES,
    Moov,
    drop_cut_tag,
    join_moov,
    moov_missing,
    tag_is_cut,
)

ARTIST = "Marigold Vantablack and the Seventeen Paper Lamps"
ALBUM_ARTIST = "The Quillfeather Municipal Brass Ensemble Of Norr"
ALBUM = "Songs for a Lighthouse Keeper on the Eve of Winter"
FULL = AudioFields(ARTIST, ALBUM_ARTIST, ALBUM, 2004, 1234)
BIG = 2 * (HEAD_BYTES + TAIL_BYTES)


@pytest.fixture
def mutagen() -> None:
    pytest.importorskip("mutagen")


needs_mutagen = pytest.mark.usefixtures("mutagen")


def _box(kind: bytes, body: bytes = b"", *, size: int | None = None, wide: bool = False) -> bytes:
    if wide:
        return struct.pack(">I4sQ", 1, kind, 16 + len(body) if size is None else size) + body
    return struct.pack(">I4s", 8 + len(body) if size is None else size, kind) + body


FTYP = _box(b"ftyp", b"isom\0\0\0\0")
MOOV = _box(b"moov", _box(b"mvhd", bytes(20)) + _box(b"udta", bytes(6)))
WIDE_MOOV = _box(b"moov", _box(b"mvhd", bytes(20), wide=True), wide=True)


def _cut_box(kind: bytes, size: int) -> bytes:
    """The start of a box of ``size`` bytes, running past the end of the head."""
    return _box(kind, bytes(100), size=size)


@pytest.mark.parametrize(
    ("head", "size", "expected"),
    [
        (b"\x89PNG\r\n\x1a\n" + bytes(100), BIG, Moov.HEAD_IS_ENOUGH),
        (b"", BIG, Moov.HEAD_IS_ENOUGH),
        (FTYP + MOOV + _cut_box(b"mdat", BIG), BIG, Moov.HEAD_IS_ENOUGH),
        (MOOV + _cut_box(b"mdat", BIG), BIG, Moov.HEAD_IS_ENOUGH),
        (FTYP + _box(b"mdat"), len(FTYP) + 8, Moov.HEAD_IS_ENOUGH),
        (FTYP + _cut_box(b"mdat", BIG - 100), BIG, Moov.READ_TAIL),
        (_box(b"wide") + _cut_box(b"mdat", BIG - 100), BIG, Moov.READ_TAIL),
        (FTYP + _box(b"mdat", bytes(100), wide=True, size=BIG - 100), BIG, Moov.READ_TAIL),
        (FTYP + _box(b"free", bytes(9)) + b"\0\0\0", BIG, Moov.READ_TAIL),
        (FTYP + struct.pack(">I4s", 1, b"mdat") + bytes(4), BIG, Moov.READ_TAIL),
        (FTYP + _cut_box(b"moov", 5000), HEAD_BYTES + TAIL_BYTES, Moov.READ_TAIL),
        (FTYP + _cut_box(b"moov", 5000), HEAD_BYTES + TAIL_BYTES + 1, Moov.DOES_NOT_FIT),
        (FTYP + _cut_box(b"mdat", 0), BIG, Moov.DOES_NOT_FIT),
        (FTYP + _cut_box(b"mdat", BIG), BIG, Moov.DOES_NOT_FIT),
        (FTYP + _box(b"mdat", size=4), BIG, Moov.DOES_NOT_FIT),
        (FTYP + _box(b"mdat", wide=True, size=0), BIG, Moov.DOES_NOT_FIT),
    ],
)
def test_says_whether_the_tail_is_needed(head: bytes, size: int, expected: Moov) -> None:
    assert moov_missing(head, size) is expected


@pytest.mark.parametrize(
    ("head", "tail", "expected"),
    [
        (FTYP + bytes(50), bytes(50) + MOOV, FTYP + MOOV),
        (bytes(50), bytes(50) + MOOV, MOOV),
        (FTYP + bytes(50), WIDE_MOOV + _box(b"free", b"x"), FTYP + WIDE_MOOV),
        (FTYP, _box(b"moov", MOOV[8:], size=0), FTYP + _box(b"moov", MOOV[8:], size=0)),
        (FTYP, MOOV + b"..moov..", FTYP + MOOV),
        (FTYP, MOOV + _box(b"moov", _box(b"mvhd", size=40)), FTYP + MOOV),  # child too long
        (FTYP, MOOV + _box(b"moov", _box(b"mvhd") + bytes(4)), FTYP + MOOV),  # bytes left over
        (FTYP, MOOV + _box(b"moov", _box(b"mvhd", size=0)), FTYP + MOOV),
        (FTYP, MOOV + _box(b"moov", _box(b"mvhd"), size=99), FTYP + MOOV),
        (FTYP, MOOV + _box(b"moov"), FTYP + MOOV),
        (FTYP, WIDE_MOOV + MOOV, FTYP + MOOV),
        (FTYP, MOOV[1:], None),  # it starts one byte before the tail
        (FTYP, bytes(64), None),
        (FTYP, b"moov", None),
    ],
)
def test_joins_the_ftyp_and_the_last_whole_moov(
    head: bytes, tail: bytes, expected: bytes | None
) -> None:
    assert join_moov(head, tail, BIG) == expected


def test_head_and_tail_that_cover_the_file_are_the_file() -> None:
    data = FTYP + _box(b"mdat", bytes(100)) + MOOV

    assert join_moov(data[:70], data[70:], len(data)) == data


def _text_frame(version: int, name: str, value: str, *, plain: bool = False) -> bytes:
    return _frame(version, name, b"\0" + value.encode("latin1"), plain=plain)


def _synchsafe(number: int) -> bytes:
    return bytes(number >> shift & 0x7F for shift in (21, 14, 7, 0))


def _frame(version: int, name: str, body: bytes, *, plain: bool = False) -> bytes:
    if version == 2:
        return name.encode() + len(body).to_bytes(3, "big") + body
    size = _synchsafe(len(body)) if version == 4 and not plain else struct.pack(">I", len(body))
    return name.encode() + size + b"\0\0" + body


def _id3(version: int, frames: bytes, *, flags: int = 0, declared: int | None = None) -> bytes:
    size = _synchsafe(len(frames) if declared is None else declared)
    return b"ID3" + bytes([version, 0, flags]) + size + frames


def _mp3_with_cover(version: int, cover_first: bool, cover: int) -> bytes:
    v22 = version == 2
    names = ("TP1", "TP2", "TAL", "TRK") if v22 else ("TPE1", "TPE2", "TALB", "TRCK")
    year = "TYE" if v22 else "TDRC" if version == 4 else "TYER"
    values = (ARTIST, ALBUM_ARTIST, ALBUM, "1234/2000", "2004")
    text = b"".join(
        _text_frame(version, name, value) for name, value in zip((*names, year), values, strict=True)
    )
    kind = b"\0JPG\x03\0" if v22 else b"\0image/jpeg\0\x03\0"
    picture = _frame(version, "PIC" if v22 else "APIC", kind + b"\xab" * cover)
    frames = picture + text if cover_first else text + picture
    return _id3(version, frames) + MPEG


def _flac_with_cover(cover_first: bool, cover: int) -> bytes:
    def block(code: int, body: bytes) -> bytes:
        return bytes([code]) + len(body).to_bytes(3, "big") + body

    def sized(value: str) -> bytes:
        return struct.pack("<I", len(value)) + value.encode()

    info = struct.pack(">HH", 4096, 4096) + bytes(6)
    info += ((44100 << 44) | (1 << 41) | (15 << 36)).to_bytes(8, "big") + bytes(16)
    entries = [
        f"artist={ARTIST}",
        f"albumartist={ALBUM_ARTIST}",
        f"album={ALBUM}",
        "tracknumber=1234",
        "date=2004",
    ]
    comment = sized("test") + struct.pack("<I", len(entries)) + b"".join(map(sized, entries))
    picture = struct.pack(">II", 3, 10) + b"image/jpeg" + bytes(20) + struct.pack(">I", cover)
    blocks = [block(4, comment), block(6, picture + b"\xab" * cover)]
    if cover_first:
        blocks.reverse()
    last = blocks[-1]
    blocks[-1] = bytes([last[0] | 0x80]) + last[1:]
    return b"fLaC" + block(0, info) + b"".join(blocks)


def _read_as_the_caller_does(head: bytes) -> AudioFields:
    buffer = drop_cut_tag(head) if tag_is_cut(head) else head
    if buffer is None:
        return AudioFields()
    return read_audio(io.BytesIO(buffer), max_year=2026)


@needs_mutagen
@pytest.mark.parametrize("cover_first", [False, True], ids=["after-text", "before-text"])
@pytest.mark.parametrize("kind", [2, 3, 4, "flac"])
def test_cover_art_larger_than_the_head(kind: int | str, cover_first: bool) -> None:
    cover = HEAD_BYTES + 1000
    if isinstance(kind, int):
        data = _mp3_with_cover(kind, cover_first, cover)
    else:
        data = _flac_with_cover(cover_first, cover)
    head = data[:HEAD_BYTES]

    assert read_audio(io.BytesIO(data), max_year=2026) == FULL
    assert read_audio(io.BytesIO(head), max_year=2026) == AudioFields()
    assert _read_as_the_caller_does(head) == (AudioFields() if cover_first else FULL)


@needs_mutagen
@pytest.mark.parametrize(
    ("data", "cut_in_album"),
    [
        (_mp3_with_cover(3, False, 500), (ARTIST, None)),
        # A FLAC comment block is kept whole or not at all.
        (_flac_with_cover(False, 500), (None, None)),
    ],
    ids=["mp3", "flac"],
)
def test_the_field_under_the_cut_is_absent(
    data: bytes, cut_in_album: tuple[str | None, str | None]
) -> None:
    def at(cut: int) -> tuple[str | None, str | None]:
        found = _read_as_the_caller_does(data[:cut])
        return found.artist, found.album

    assert at(data.index(ARTIST.encode()) + 4) == (None, None)
    assert at(data.index(ALBUM.encode()) + 4) == cut_in_album
    assert at(data.index(b"\xab" * 100) + 100) == (ARTIST, ALBUM)


@needs_mutagen
def test_plain_integer_sizes_in_v24_never_shorten_a_value() -> None:
    # Read as synchsafe, 0x150 is 208, and the walk would go on inside the upper-case text.
    frames = _text_frame(4, "TALB", ALBUM) + _text_frame(4, "TPE1", "A" * 335, plain=True)
    head = _id3(4, frames, declared=5000)

    found = _read_as_the_caller_does(head)

    assert (found.artist, found.album) == (None, ALBUM)


_ONE = _text_frame(3, "TPE1", "Name")


@pytest.mark.parametrize(
    "head",
    [
        _id3(3, _ONE, flags=0x80, declared=999),
        _id3(3, _ONE, declared=999).replace(b"ID3\x03", b"ID3\x05"),
        _id3(4, _ONE + b"TALB\0\0\0\x80\0\0x", declared=999),
        _id3(3, _ONE + b"ta!b" + bytes(20), declared=999),
        _id3(3, _ONE + bytes(20) + b"x", declared=999),
        _id3(3, _ONE[:-1], declared=999),
        b"ID3\x03",
        _flac_with_cover(True, 5000)[:4000],
        b"fLaC",
    ],
    ids=["flags", "version", "synchsafe", "frame-id", "after-padding", "no-frame",
         "short", "no-comment", "no-block"],
)
def test_does_not_repair_what_is_unsafe_or_useless(head: bytes) -> None:
    assert tag_is_cut(head)
    assert drop_cut_tag(head) is None


@pytest.mark.parametrize(
    "head", [_id3(3, _ONE) + MPEG, _flac_with_cover(False, 10), MPEG, b"", b"ID3\x03\0\0\xff\0\0\0"]
)
def test_a_tag_that_is_not_cut_is_left_alone(head: bytes) -> None:
    assert not tag_is_cut(head)
    assert drop_cut_tag(head) is None


def _mp3_v23(path: Path) -> None:
    _mp3(path)
    tags = _mutagen_module("id3").ID3(path)
    tags.save(path, v2_version=3)


def _retag(path: Path) -> None:
    """Replace the helper's short values with long ones, and add a cover."""
    audio = _mutagen_module("_file").File(path)
    kind = type(audio).__name__
    cover = bytes(range(256)) * 2
    text = {"TPE1": ARTIST, "TPE2": ALBUM_ARTIST, "TALB": ALBUM, "TDRC": "2004-05-06",
            "TRCK": "1234/2000"}  # fmt: skip
    if kind in ("MP3", "AIFF", "WAVE"):
        id3 = _mutagen_module("id3")
        for name, value in text.items():
            audio.tags.setall(name, [getattr(id3, name)(encoding=1, text=[value])])
        audio.tags.add(id3.APIC(encoding=0, mime="image/jpeg", type=3, desc="", data=cover))
    elif kind == "MP4":
        audio.update({"\xa9ART": [ARTIST], "aART": [ALBUM_ARTIST], "\xa9alb": [ALBUM],
                      "trkn": [(1234, 2000)], "covr": [cover]})  # fmt: skip
    elif kind == "ASF":
        audio.update({"Author": ARTIST, "WM/AlbumArtist": ALBUM_ARTIST, "WM/AlbumTitle": ALBUM,
                      "WM/TrackNumber": "1234"})  # fmt: skip
        audio["WM/Picture"] = _mutagen_module("asf").ASFByteArrayAttribute(cover)
    else:
        audio.update({"artist": ARTIST, "albumartist": ALBUM_ARTIST, "album": ALBUM,
                      "tracknumber": "1234", "comment": "x" * 500})  # fmt: skip
        if "album_artist" in audio.tags:  # the Ogg helper uses this name
            del audio.tags["album_artist"]
    if kind == "FLAC":
        picture = _mutagen_module("flac").Picture()
        picture.data = cover
        audio.add_picture(picture)
    audio.save()


@needs_mutagen
@pytest.mark.parametrize(
    ("name", "build"),
    [
        ("v23.mp3", _mp3_v23),
        ("v24.mp3", _mp3),
        ("song.flac", _vorbis_names),
        ("song.ogg", _ogg),
        ("song.m4a", _m4a),
        ("song.aiff", _aiff),
        ("song.wav", _wav),
        ("song.wma", _wma),
    ],
)
def test_no_cut_anywhere_shortens_a_value(
    tmp_path: Path, name: str, build: Callable[[Path], None]
) -> None:
    path = tmp_path / name
    build(path)
    _retag(path)
    data = path.read_bytes()
    # MP3 audio follows the tag; the other helpers write next to no audio.
    end = len(data)
    if name.endswith(".mp3"):
        end = data.index(b"\xff\xfb\x90\x00" + bytes(413))
    full = vars(FULL)

    wrong = []
    for cut in range(end + 1):
        for field, value in vars(_read_as_the_caller_does(data[:cut])).items():
            if value not in (None, full[field]):
                wrong.append((cut, field, value))

    assert wrong == []
    assert read_audio(io.BytesIO(data), max_year=2026) == FULL


@needs_mutagen
def test_a_joined_moov_is_readable(tmp_path: Path) -> None:
    path = tmp_path / "song.m4a"
    _m4a(path)
    _retag(path)
    data = path.read_bytes()
    ftyp_end = struct.unpack(">I", data[:4])[0]
    head = data[:ftyp_end] + _cut_box(b"mdat", BIG)
    tail = bytes(100) + data[ftyp_end:]

    joined = join_moov(head, tail, BIG)

    assert joined is not None
    assert read_audio(io.BytesIO(joined), max_year=2026) == FULL


@needs_mutagen
def test_the_last_bytes_of_an_mp3_are_enough_for_id3v1(tmp_path: Path) -> None:
    path = tmp_path / "old.mp3"
    _id3v1(path)
    data = MPEG * 10 + path.read_bytes()

    found = read_audio(io.BytesIO(data[:2000] + data[-ID3V1_BYTES:]), max_year=2026)

    assert found == AudioFields("Art", None, "Disc", 2004, 3)


def _false_moovs() -> bytes:
    """Many moov headers, each claiming the rest of the buffer and failing only at its end."""
    units = 16_000
    total = units * 16 + 4
    return b"".join(
        struct.pack(">I4sI4s", 16, b"free", total - (i * 16 + 8), b"moov") for i in range(units)
    ) + bytes(4)


@pytest.mark.parametrize(
    "data",
    [
        random.Random(6).randbytes(HEAD_BYTES),
        b"\0\0\0\x10moov" * (HEAD_BYTES // 8),
        _false_moovs(),
        b"\0\0\0\x08free" * (HEAD_BYTES // 8),
        FTYP + _box(b"free", size=2) + bytes(HEAD_BYTES),
        FTYP + _box(b"free", wide=True, size=2**64 - 1),
        FTYP + _box(b"free", wide=True, size=0),
        b"ID3\x03\0\0\x7f\x7f\x7f\x7f" + b"TXXX\0\0\0\0\0\0" * (HEAD_BYTES // 10),
        b"fLaC" + bytes(HEAD_BYTES),
    ],
    ids=["random", "moov-repeated", "false-moovs", "tiny-boxes", "backwards", "beyond",
         "zero-wide", "empty-frames", "empty-blocks"],
)
def test_hostile_bytes_end_quickly(data: bytes) -> None:
    started = time.monotonic()

    for head in (data, FTYP + data, b"ID3" + data, b"fLaC" + data):
        moov_missing(head, BIG)
        join_moov(head, data, BIG)
        drop_cut_tag(head)

    assert time.monotonic() - started < 5
