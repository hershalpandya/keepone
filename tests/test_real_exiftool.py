"""Protocol facts checked against the real ExifTool, so that fake_exiftool.py stays honest.

Run in CI by the ``real-exiftool`` job. Locally they skip when ``exiftool`` is not installed.
Only the test setup writes tags; the product code never does.
"""

from __future__ import annotations

import shutil
import struct
import subprocess
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import write
from fake_exiftool import AWKWARD_NAMES

from keepone.metadata_exiftool import (
    ExifFields,
    ExifTool,
    NoAnswerError,
    find_exiftool,
    parse_exif,
    read_buffer,
)

pytestmark = [
    pytest.mark.real_exiftool,
    pytest.mark.skipif(
        shutil.which("exiftool") is None, reason="exiftool is not installed on PATH"
    ),
]

# A 1x1 grey baseline JPEG with no metadata.
TINY_JPEG = (
    b"\xff\xd8"
    b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00\x43\x00" + b"\x01" * 64 + b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    b"\xff\xc4\x00\x14\x00\x01" + b"\x00" * 15 + b"\x00"
    b"\xff\xc4\x00\x14\x10\x01" + b"\x00" * 15 + b"\x00"
    b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x3f"
    b"\xff\xd9"
)

PHOTO_TAGS = (
    "-DateTimeOriginal=2019:07:04 12:34:56",
    "-Make=Acmecorp Imaging",
    "-Model=Snapshooter 5000",
    "-GPSLatitude=33.4567",
    "-GPSLatitudeRef=S",
    "-GPSLongitude=70.6612",
    "-GPSLongitudeRef=W",
)
CREATED = datetime(2020, 5, 6, 7, 8, 9)


def tagged_jpeg(path: Path, *tags: str) -> Path:
    plain = path.parent / "to-tag.jpg"
    plain.write_bytes(TINY_JPEG)
    subprocess.run(
        ["exiftool", "-config", "", "-q", "-overwrite_original", *tags, str(plain)],
        check=True,
        timeout=60,
    )
    return plain.rename(path)


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


FTYP = box(b"ftyp", b"isom\x00\x00\x02\x00isommp42")


def moov(created: datetime) -> bytes:
    seconds = int((created - datetime(1904, 1, 1)).total_seconds())
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    mvhd = (
        struct.pack(">IIIII", 0, seconds, seconds, 1000, 0)
        + struct.pack(">IH10x", 0x10000, 0x100)
        + matrix
        + struct.pack(">24xI", 1)
    )
    return box(b"moov", box(b"mvhd", mvhd))


@pytest.fixture
def exe() -> str:
    path = find_exiftool().path
    assert path is not None
    return path


def tags_of(answer: dict[str, object]) -> dict[str, object]:
    return {name: value for name, value in answer.items() if name != "SourceFile"}


@pytest.fixture
def tool() -> Iterator[ExifTool]:
    status = find_exiftool()
    assert status.usable, status.problem
    assert status.path is not None
    with ExifTool(status.path) as running:
        yield running


def test_photo_date_camera_and_signed_gps(tool: ExifTool, tmp_path: Path) -> None:
    path = tagged_jpeg(
        tmp_path / "a.jpg",
        "-DateTimeOriginal=2019:07:04 12:34:56",
        "-Make=Acme",
        "-Model=Snap 5",
        "-GPSLatitude=33.45",
        "-GPSLatitudeRef=S",
        "-GPSLongitude=70.66",
        "-GPSLongitudeRef=W",
    )
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    fields = parse_exif(tool.read(path), max_year=2030)
    assert (fields.taken_at, fields.camera) == ("2019-07-04T12:34:56", "Acme Snap 5")
    assert fields.gps_lat == pytest.approx(-33.45)
    assert fields.gps_lon == pytest.approx(-70.66)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_mp4_create_date(tool: ExifTool, tmp_path: Path) -> None:
    path = write(tmp_path, "a.mp4", FTYP + moov(datetime(2020, 5, 6, 7, 8, 9)))
    assert parse_exif(tool.read(path), max_year=2030).taken_at == "2020-05-06T07:08:09"


def test_date_after_more_than_4_gb_of_video(tool: ExifTool, tmp_path: Path) -> None:
    path = tmp_path / "long.mp4"
    size = 5 * 1024**3
    with path.open("wb") as handle:  # sparse: takes almost no disk space
        handle.write(FTYP + struct.pack(">I4sQ", 1, b"mdat", size))
        handle.seek(len(FTYP) + size)
        handle.write(moov(datetime(2020, 5, 6, 7, 8, 9)))
    assert parse_exif(tool.read(path), max_year=2030).taken_at == "2020-05-06T07:08:09"


def test_awkward_file_names_return_their_own_data(tool: ExifTool, tmp_path: Path) -> None:
    paths = [
        tagged_jpeg(tmp_path / name, f"-Model=model {i}") for i, name in enumerate(AWKWARD_NAMES)
    ]
    for i, path in enumerate(paths):
        assert tool.read(path)["Model"] == f"model {i}"


def test_a_file_that_is_not_media_answers_with_an_error(tool: ExifTool, tmp_path: Path) -> None:
    answer = tool.read(write(tmp_path, "noise.jpg", bytes(range(8)) * 64))
    assert "Error" in answer
    assert parse_exif(answer, max_year=2030) == ExifFields()


def test_one_process_and_no_answer_for_a_missing_or_unreadable_file(
    tool: ExifTool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tagged_jpeg(tmp_path / "a.jpg", "-Model=A")
    second = tagged_jpeg(tmp_path / "b.jpg", "-Model=B")
    locked = tagged_jpeg(tmp_path / "locked.jpg", "-Model=C")
    locked.chmod(0)
    started: list[Any] = []
    popen = subprocess.Popen

    def spy(*args: Any, **kwargs: Any) -> Any:
        started.append(args)
        return popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy)
    assert tool.read(first)["Model"] == "A"
    with pytest.raises(NoAnswerError):
        tool.read(tmp_path / "gone.jpg")
    with pytest.raises(NoAnswerError):
        tool.read(locked)
    assert tool.read(second)["Model"] == "B"
    assert len(started) == 1


def test_a_buffer_gives_the_same_tags_as_the_file(tool: ExifTool, exe: str, tmp_path: Path) -> None:
    jpeg = tagged_jpeg(tmp_path / "a.jpg", *PHOTO_TAGS)
    mp4 = write(tmp_path, "a.mp4", FTYP + moov(CREATED))
    for path in (jpeg, mp4):
        from_file = tags_of(tool.read(path))
        assert parse_exif(from_file, max_year=2030).taken_at is not None
        assert tags_of(read_buffer(exe, path.read_bytes())) == from_file


def test_a_head_cut_in_the_picture_data_gives_every_tag(exe: str, tmp_path: Path) -> None:
    data = tagged_jpeg(tmp_path / "a.jpg", *PHOTO_TAGS).read_bytes()
    full = parse_exif(read_buffer(exe, data), max_year=2030)
    head = data[:-2] + bytes(512 * 1024)  # picture data with no end marker
    assert parse_exif(read_buffer(exe, head[: 512 * 1024]), max_year=2030) == full
    assert None not in vars(full).values()


def test_a_movie_buffer_needs_its_whole_moov(exe: str) -> None:
    mdat = box(b"mdat", bytes(600_000))
    index = moov(CREATED)
    head = (FTYP + mdat + index)[: 256 * 1024]
    assert tags_of(read_buffer(exe, head)) == {}
    created = {"CreateDate": "2020:05:06 07:08:09"}
    assert tags_of(read_buffer(exe, FTYP + index)) == created
    assert tags_of(read_buffer(exe, (FTYP + index + mdat)[: 256 * 1024])) == created
    # The date in mvhd is all there, but the moov around it is not.
    longer = box(b"moov", index[8:] + box(b"free", bytes(500)))
    assert tags_of(read_buffer(exe, (FTYP + longer)[:-100])) == {}


# Noise larger than a pipe holds: ExifTool gives up early and the pipe breaks.
@pytest.mark.parametrize("data", [b"", bytes(range(8)) * 65536], ids=["empty", "noise"])
def test_the_fake_and_exiftool_agree_on_an_error_entry(
    data: bytes, exe: str, fake_exiftool: Path
) -> None:
    real, fake = read_buffer(exe, data), read_buffer(str(fake_exiftool), data)
    assert real.keys() == fake.keys() == {"SourceFile", "Error"}
    assert real["SourceFile"] == fake["SourceFile"] == "-"


def test_a_cut_jpeg_header_never_gives_a_shortened_value(tool: ExifTool, tmp_path: Path) -> None:
    # Cut files on disk and one running process: stdin needs a new process for every cut.
    path = tagged_jpeg(tmp_path / "a.jpg", *PHOTO_TAGS)
    data = path.read_bytes()
    full = vars(parse_exif(tool.read(path), max_year=2030))
    header = data.index(b"\xff\xda")  # where the picture data starts
    seen: set[str] = set()
    for length in range(1, header, header // 60):
        cut = write(tmp_path, f"cut{length}.jpg", data[:length])
        for name, value in vars(parse_exif(tool.read(cut), max_year=2030)).items():
            assert value in (full[name], None), (length, name)
            seen.update([name] if value is not None else [])
    assert seen == set(full)  # some cuts were late enough to give each field
