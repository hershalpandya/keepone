import json
import os
from pathlib import Path
from typing import Any

import pytest
from conftest import write
from fake_exiftool import AWKWARD_NAMES, fake_media

from keepone.metadata_exiftool import (
    ExifFields,
    ExifTool,
    ExifToolError,
    NoAnswerError,
    find_exiftool,
    parse_exif,
)


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_exiftool: Path) -> Path:
    path = tmp_path / "exiftool.log"
    monkeypatch.setenv("FAKE_EXIFTOOL_LOG", str(path))
    return path


def asked(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def assert_gone(pid: int) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def photo(root: Path, name: str, model: str = "X1") -> Path:
    return write(root, name, fake_media({"Model": model}))


def test_one_process_reads_many_files_and_close_ends_it(
    tmp_path: Path, fake_exiftool: Path, log: Path
) -> None:
    status = find_exiftool()
    assert (status.usable, status.path, status.version) == (True, str(fake_exiftool), "13.68")
    with ExifTool(str(fake_exiftool)) as tool:
        assert tool.read(photo(tmp_path, "a.jpg", "A"))["Model"] == "A"
        assert tool.read(photo(tmp_path, "b.jpg", "B"))["Model"] == "B"
    pids = {call["pid"] for call in asked(log)}
    assert len(pids) == 1
    assert_gone(pids.pop())


def test_awkward_file_names_return_their_own_data(tmp_path: Path, fake_exiftool: Path) -> None:
    paths = [photo(tmp_path, name, f"model {i}") for i, name in enumerate(AWKWARD_NAMES)]
    with ExifTool(str(fake_exiftool)) as tool:
        for i, path in enumerate(paths):
            answer = tool.read(path)
            assert (answer["SourceFile"], answer["Model"]) == (str(path), f"model {i}")


def test_paths_that_could_become_other_arguments_are_refused(
    tmp_path: Path, fake_exiftool: Path, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    photo(tmp_path, "a.jpg")
    with ExifTool(str(fake_exiftool)) as tool:
        for bad in (Path("a.jpg"), tmp_path / "a\n-Make=x", tmp_path / "a\r.jpg"):
            with pytest.raises(ValueError):
                tool.read(bad)
    assert asked(log) == []


def test_reading_sends_no_write_option_and_leaves_the_file_alone(
    tmp_path: Path, fake_exiftool: Path, log: Path
) -> None:
    path = write(tmp_path, "a.jpg", fake_media({"Model": "X1"}), mtime=1_500_000_000)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    with ExifTool(str(fake_exiftool)) as tool:
        tool.read(path)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert asked(log)[0]["args"] == [
        "-j",
        "-n",
        "-api",
        "LargeFileSupport=1",
        "-DateTimeOriginal",
        "-CreateDate",
        "-MediaCreateDate",
        "-Make",
        "-Model",
        "-Composite:GPSLatitude",
        "-Composite:GPSLongitude",
        "-Error",
    ]


@pytest.mark.parametrize("switch", ["CRASH", "HANG", "GARBAGE"])
def test_a_failed_read_ends_the_process_and_the_next_read_works(
    switch: str,
    tmp_path: Path,
    fake_exiftool: Path,
    log: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(f"FAKE_EXIFTOOL_{switch}", "bad")
    bad, good = photo(tmp_path, "bad.jpg"), photo(tmp_path, "good.jpg")
    with ExifTool(str(fake_exiftool), timeout=2) as tool:
        with pytest.raises(ExifToolError):
            tool.read(bad)
        assert_gone(asked(log)[0]["pid"])
        assert tool.read(good)["Model"] == "X1"


def test_a_missing_or_unreadable_file_gets_no_answer_and_the_process_lives_on(
    tmp_path: Path, fake_exiftool: Path, log: Path
) -> None:
    with ExifTool(str(fake_exiftool)) as tool:
        with pytest.raises(NoAnswerError):
            tool.read(tmp_path / "gone.jpg")
        locked = photo(tmp_path, "locked.jpg")
        locked.chmod(0)
        with pytest.raises(NoAnswerError, match="Error opening file"):
            tool.read(locked)
        assert tool.read(photo(tmp_path, "a.jpg"))["Model"] == "X1"
    assert len({call["pid"] for call in asked(log)}) == 1


@pytest.mark.parametrize(
    ("version", "problem"),
    [
        (
            "12.37",
            "exiftool 12.37 is not supported: before 12.38, a crafted file or file name"
            " can make it run commands",
        ),
        ("12.38", None),
        ("perl: broken", "exiftool could not run"),
    ],
)
def test_find_exiftool_checks_the_version(
    version: str, problem: str | None, fake_exiftool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_EXIFTOOL_VERSION", version)
    status = find_exiftool()
    assert (status.problem, status.usable) == (problem, problem is None)


def test_find_exiftool_reports_a_missing_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    status = find_exiftool()
    assert (status.path, status.usable) == (None, False)
    assert status.problem == "exiftool was not found on PATH"


@pytest.mark.parametrize(
    ("raw", "taken_at"),
    [
        (
            {
                "DateTimeOriginal": "2019:07:04 12:34:56.789+05:30",
                "CreateDate": "2001:01:01 00:00:00",
            },
            "2019-07-04T12:34:56",
        ),
        (
            {"DateTimeOriginal": "0000:00:00 00:00:00", "CreateDate": "2020:02:29 01:02:03Z"},
            "2020-02-29T01:02:03",
        ),
        (
            {
                "DateTimeOriginal": "2019:02:29 10:00:00",
                "CreateDate": "1904:01:01 00:00:00",
                "MediaCreateDate": "2021:03:04 05:06:07",
            },
            "2021-03-04T05:06:07",
        ),
        ({"DateTimeOriginal": "2031:01:01 00:00:00", "CreateDate": "not a date"}, None),
        ({"DateTimeOriginal": 2019}, None),
    ],
)
def test_parse_exif_date(raw: dict[str, object], taken_at: str | None) -> None:
    fields = parse_exif(raw, max_year=2030)
    assert fields.taken_at == taken_at
    expected = (int(taken_at[:4]), int(taken_at[5:7])) if taken_at else (None, None)
    assert (fields.taken_year, fields.taken_month) == expected


@pytest.mark.parametrize(
    ("make", "model", "camera"),
    [
        ("NIKON CORPORATION", "NIKON D750", "NIKON D750"),
        ("Example", "Examplex 2", "Example Examplex 2"),
        ("  Acme\x00  ", "Snap\u202e  5\t\n", "Acme Snap 5"),
        (None, 3000, "3000"),
        ("Acme", "   ", "Acme"),
        ("x" * 300, None, "x" * 200),
        (None, None, None),
    ],
)
def test_parse_exif_camera(make: object, model: object, camera: str | None) -> None:
    assert parse_exif({"Make": make, "Model": model}, max_year=2030).camera == camera


@pytest.mark.parametrize(
    ("lat", "lon", "gps"),
    [
        (-33.45, "-70.66", (-33.45, -70.66)),
        (0, 12.5, (0.0, 12.5)),
        (0, 0, None),
        (91, 0, None),
        (10, 181, None),
        (10, None, None),
        (float("nan"), 10, None),
        (True, 10, None),
        ("north", 10, None),
    ],
)
def test_parse_exif_gps(lat: object, lon: object, gps: tuple[float, float] | None) -> None:
    fields = parse_exif({"GPSLatitude": lat, "GPSLongitude": lon}, max_year=2030)
    assert fields == ExifFields(gps_lat=gps[0] if gps else None, gps_lon=gps[1] if gps else None)
