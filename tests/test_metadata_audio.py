from __future__ import annotations

import errno
import importlib
import io
import struct
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from keepone.metadata_audio import (
    AudioFields,
    AudioLibraryError,
    audio_problem,
    read_audio,
)

MAX_YEAR = 2026
FULL = AudioFields("Art", "Band", "Disc", 2004, 3)
MPEG = (b"\xff\xfb\x90\x00" + b"\0" * 413) * 10


@pytest.fixture
def mutagen() -> None:
    pytest.importorskip("mutagen")


needs_mutagen = pytest.mark.usefixtures("mutagen")


def _read(path: Path) -> AudioFields:
    with path.open("rb") as handle:
        return read_audio(handle, max_year=MAX_YEAR)


def _mutagen_module(name: str) -> Any:
    # Imported by name: mutagen is optional, and mypy also runs without it.
    return importlib.import_module(f"mutagen.{name}")


def _id3_frames(tags: Any) -> None:
    id3 = _mutagen_module("id3")

    for frame, text in (
        (id3.TPE1, "Art"),
        (id3.TPE2, "Band"),
        (id3.TALB, "Disc"),
        (id3.TDRC, "2004-05-06"),
        (id3.TRCK, "3/12"),
    ):
        tags.add(frame(encoding=3, text=[text]))


def _mp3(path: Path) -> None:
    path.write_bytes(MPEG)
    tags = _mutagen_module("id3").ID3()
    _id3_frames(tags)
    tags.save(path)


def _id3v1(path: Path) -> None:
    text = b"".join(value.ljust(30, b"\0") for value in (b"Art", b"Disc"))
    title = b"Song".ljust(30, b"\0")
    # ID3v1.1: 28 bytes of comment, a zero, the track number, the genre.
    path.write_bytes(MPEG + b"TAG" + title + text + b"2004" + b"\0" * 29 + bytes([3, 12]))


def _flac(path: Path, **tags: str | list[str]) -> None:
    info = struct.pack(">HH", 4096, 4096) + b"\0" * 6
    info += ((44100 << 44) | (1 << 41) | (15 << 36)).to_bytes(8, "big") + b"\0" * 16
    path.write_bytes(b"fLaC\x80" + len(info).to_bytes(3, "big") + info)
    audio = _mutagen_module("flac").FLAC(path)
    audio.add_tags()
    for key, value in tags.items():
        audio[key] = value
    audio.save()


def _vorbis_names(path: Path) -> None:
    _flac(path, artist="Art", albumartist="Band", album="Disc", date="2004", tracknumber="3")


def _ogg(path: Path) -> None:
    ident = b"\x01vorbis" + struct.pack("<IBIiiiBB", 0, 1, 44100, 0, 128000, 0, 0xB8, 1)
    comment = b"\x03vorbis" + _mutagen_module("_vorbis").VComment().write()
    data = b""
    for number, packets in enumerate(([ident], [comment, b"\x05vorbis" + b"\0" * 10], [b"\0"])):
        page = _mutagen_module("ogg").OggPage()
        page.serial, page.sequence, page.packets = 1, number, packets
        page.first, page.last = number == 0, number == 2
        data += page.write()
    path.write_bytes(data)
    audio = _mutagen_module("oggvorbis").OggVorbis(path)
    audio.update(
        {"artist": "Art", "album_artist": "Band", "album": "Disc", "year": "2004",
         "tracknumber": "3"}
    )
    audio.save()


def _m4a(path: Path) -> None:
    def box(name: bytes, body: bytes) -> bytes:
        return struct.pack(">I", 8 + len(body)) + name + body

    path.write_bytes(box(b"ftyp", b"M4A \0\0\0\0mp42isom") + box(b"moov", b""))
    audio = _mutagen_module("mp4").MP4(path)
    audio.add_tags()
    audio.update(
        {"\xa9ART": ["Art"], "aART": ["Band"], "\xa9alb": ["Disc"], "\xa9day": ["2004-05-06"],
         "trkn": [(3, 12)]}
    )
    audio.save()


def _aiff(path: Path) -> None:
    rate = b"\x40\x0b\xfa" + b"\0" * 7
    chunks = b"COMM" + struct.pack(">IhLh", 18, 1, 0, 16) + rate
    chunks += b"SSND" + struct.pack(">I", 8) + b"\0" * 8
    path.write_bytes(b"FORM" + struct.pack(">I", 4 + len(chunks)) + b"AIFF" + chunks)
    audio = _mutagen_module("aiff").AIFF(path)
    audio.add_tags()
    _id3_frames(audio.tags)
    audio.save()


def _wav(path: Path) -> None:
    chunks = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
    chunks += b"data" + struct.pack("<I", 4) + b"\0" * 4
    path.write_bytes(b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks)
    audio = _mutagen_module("wave").WAVE(path)
    audio.add_tags()
    _id3_frames(audio.tags)
    audio.save()


def _wma(path: Path) -> None:
    guid = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")
    path.write_bytes(guid + struct.pack("<QL", 30, 0) + b"\x01\x02")
    audio = _mutagen_module("asf").ASF(path)
    audio["Author"] = "Art"
    audio["WM/AlbumArtist"] = "Band"
    audio["WM/AlbumTitle"] = "Disc"
    audio["WM/Year"] = "2004"
    audio["WM/TrackNumber"] = "3"
    audio.save()


@needs_mutagen
@pytest.mark.parametrize(
    ("name", "build", "expected"),
    [
        ("song.mp3", _mp3, FULL),
        ("old.mp3", _id3v1, AudioFields("Art", None, "Disc", 2004, 3)),
        ("song.flac", _vorbis_names, FULL),
        ("song.ogg", _ogg, FULL),
        ("song.m4a", _m4a, FULL),
        ("song.aiff", _aiff, FULL),
        ("song.wav", _wav, FULL),
        ("song.wma", _wma, FULL),
    ],
)
def test_reads_each_format_from_a_file_and_from_memory_without_changing_it(
    tmp_path: Path, name: str, build: Callable[[Path], None], expected: AudioFields
) -> None:
    path = tmp_path / name
    build(path)
    content, mtime = path.read_bytes(), path.stat().st_mtime_ns

    assert _read(path) == expected
    assert read_audio(io.BytesIO(content), max_year=MAX_YEAR) == expected
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (content, mtime)


@needs_mutagen
@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ({"artist": ["  ", "\x1b\u202e", " Ar\u202et\n One ", "Two"]}, {"artist": "Art One"}),
        ({"album": "x" * 500}, {"album": "x" * 200}),
        ({"albumartist": " ", "album artist": "Band"}, {"album_artist": "Band"}),
        ({"date": "1900"}, {"music_year": 1900}),
        ({"date": "06/05/2004"}, {"music_year": 2004}),
        ({"date": "1899"}, {}),
        ({"date": str(MAX_YEAR + 1)}, {}),
        ({"date": "0000"}, {}),
        ({"date": "20040506"}, {}),
        ({"date": "\u0662\u0660\u0660\u0664"}, {}),  # Arabic-Indic digits
        ({"date": "soon", "year": "1959"}, {"music_year": 1959}),
        ({"tracknumber": "07"}, {"track": 7}),
        ({"tracknumber": "0"}, {}),
        ({"tracknumber": "-3"}, {}),
        ({"tracknumber": "A3"}, {}),
        ({"tracknumber": "12345"}, {}),
        ({"tracknumber": "9" * 5000}, {}),
    ],
)
def test_keeps_only_usable_values(
    tmp_path: Path, tags: dict[str, str | list[str]], expected: dict[str, object]
) -> None:
    path = tmp_path / "song.flac"
    _flac(path, **tags)

    assert _read(path) == AudioFields(**expected)  # type: ignore[arg-type]


@needs_mutagen
@pytest.mark.parametrize("name", ["junk.mp3", "junk.flac", "junk.m4a", "junk.wma", "junk.bin"])
@pytest.mark.parametrize(
    "content",
    [b"", b"x", b"not audio " * 50, b"ID3\x04\0\0\x7f\x7f\x7f\x7f", b"fLaC\x80\0\0\x22", MPEG],
    ids=["empty", "one-byte", "text", "cut-id3", "cut-flac", "untagged-mp3"],
)
def test_content_without_usable_tags_gives_nothing(
    tmp_path: Path, name: str, content: bytes
) -> None:
    # Real files refuse a seek before the start, which mutagen does on short ones.
    path = tmp_path / name
    path.write_bytes(content)

    assert _read(path) == AudioFields()


class _Failing(io.BytesIO):
    """A drive that fails at one call."""

    def __init__(
        self, content: bytes, method: str, at: int, error: BaseException | None = None
    ) -> None:
        super().__init__(content)
        self._method, self._left = method, at
        self._error = error or OSError(errno.EIO, "drive failed")

    def _count(self, method: str) -> None:
        if method == self._method:
            self._left -= 1
            if self._left == 0:
                raise self._error

    def read(self, size: int | None = -1) -> bytes:
        self._count("read")
        return super().read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        self._count("seek")
        return super().seek(offset, whence)

    def tell(self) -> int:
        self._count("tell")
        return super().tell()


@needs_mutagen
@pytest.mark.parametrize("build", [_mp3, _vorbis_names, _m4a])
@pytest.mark.parametrize(
    ("method", "at"),
    # read 1 is mutagen's check of the file object, read 2 the header it swallows.
    [("read", 1), ("read", 2), ("read", 4), ("seek", 1), ("tell", 1)],
)
def test_a_read_failure_is_raised_not_reported_as_no_tags(
    tmp_path: Path, build: Callable[[Path], None], method: str, at: int
) -> None:
    path = tmp_path / "song"
    build(path)
    handle = _Failing(path.read_bytes(), method, at)

    with pytest.raises(OSError, match="drive failed"):
        read_audio(handle, max_year=MAX_YEAR)


@needs_mutagen
def test_ctrl_c_is_not_swallowed() -> None:
    with pytest.raises(KeyboardInterrupt):
        read_audio(_Failing(MPEG, "read", 2, KeyboardInterrupt()), max_year=MAX_YEAR)


@needs_mutagen
def test_installed_mutagen_is_no_problem() -> None:
    assert audio_problem() is None


def test_missing_mutagen_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "mutagen", None)

    assert audio_problem() == "not installed"
    with pytest.raises(AudioLibraryError):
        read_audio(io.BytesIO(MPEG), max_year=MAX_YEAR)
