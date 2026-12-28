import json
import os
from pathlib import Path

import pytest

from keepone.catalog import Catalog


@pytest.fixture
def catalog(tmp_path):
    c = Catalog(tmp_path / "catalog.db")
    yield c
    c.close()


def write(root: Path, rel: str, data: bytes, mtime: float | None = None) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


@pytest.fixture
def drives(tmp_path):
    """Two fake external drives with overlapping content."""
    ssd, hdd = tmp_path / "SSD", tmp_path / "HDD"
    photo = os.urandom(50_000)
    song = os.urandom(30_000)
    doc = b"tax return 2009\n" * 100
    write(ssd, "Photos/2009/IMG_0001.jpg", photo, 1_250_000_000)
    write(ssd, "Music/song.mp3", song)
    write(ssd, "Docs/taxes.txt", doc)
    write(ssd, "Docs/unique_ssd.txt", b"only on ssd")
    write(hdd, "Backup 2012/Photos/IMG_0001.jpg", photo, 1_400_000_000)  # same bytes, new date
    write(hdd, "Backup 2012/Photos/Copy of IMG_0001.jpg", photo)
    write(hdd, "old/song (1).mp3", song)
    write(hdd, "old/same_size_different.bin", os.urandom(30_000))  # size collision, different bytes
    write(hdd, ".DS_Store", b"junk")
    write(hdd, "._IMG_0001.jpg", b"appledouble")
    write(hdd, "empty1.txt", b"")
    write(hdd, "empty2.txt", b"")
    return {"ssd": ssd, "hdd": hdd, "photo": photo, "song": song, "doc": doc}


def lsjson(entries: list[dict]) -> str:
    """Format like real rclone lsjson: one object per line."""
    return "[\n" + ",\n".join(json.dumps(e) for e in entries) + "\n]\n"


@pytest.fixture
def fake_rclone(tmp_path, monkeypatch):
    """Put a fake `rclone` (tests/fake_rclone.py) first on PATH."""
    import sys

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    script = Path(__file__).with_name("fake_rclone.py")
    exe = bindir / "rclone"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S -E "{script}" "$@"\n')
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    for var in (
        "FAKE_RCLONE_CORRUPT",
        "FAKE_RCLONE_FAIL_AFTER",
        "FAKE_RCLONE_FREE",
        "FAKE_RCLONE_RMDIR_FAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch
