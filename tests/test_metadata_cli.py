"""``keepone metadata`` driven through the command line, with the fake ExifTool."""

import hashlib
import importlib
import json
import os
import sys
from dataclasses import replace

import pytest
from conftest import record_rclone_calls, write
from fake_exiftool import fake_media

from keepone import metadata_extract
from keepone.catalog import Catalog
from keepone.cli import main
from keepone.metadata import MediaMetadata, all_metadata, get_metadata, save_metadata
from keepone.metadata_exiftool import ExifTool, ExifToolError
from keepone.stores import LocalDiskStore

GEO_PACKAGE = "reverse_geocoder"
STUB_GEOCODER = """\
import os

class RGeocoder:
    def __init__(self, mode=2, verbose=True):
        assert mode == 1 and not verbose

    def query(self, coords):
        if os.environ.get("STUB_GEO_FAIL"):
            raise OSError("boom")
        return [{"name": " Pa\\x1bris\\n", "cc": "FR"} for _ in coords]
"""

PARIS = fake_media(
    {
        "DateTimeOriginal": "2019:07:14 10:30:00",
        "Make": "Canon",
        "Model": "Canon EOS 80D",
        "GPSLatitude": 48.85,
        "GPSLongitude": 2.35,
    }
)


def _load(name):
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


# Imported once, here: a package first imported inside a test would be dropped from
# sys.modules afterwards without its submodules, and later tests would get a broken one.
_EXTRAS = {name: _load(name) for name in ("mutagen", "guessit")}


def photo(n: int) -> bytes:
    return fake_media({"Model": f"cam{n}"})


def key(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


@pytest.fixture(autouse=True)
def no_geocoder(monkeypatch):
    """Tests see no geocoding package unless they ask for the stub."""
    monkeypatch.setitem(sys.modules, GEO_PACKAGE, None)


@pytest.fixture(autouse=True)
def install_extra(monkeypatch):
    """Tests see no mutagen or guessit, installed or not, unless they ask for one."""
    for name in _EXTRAS:
        monkeypatch.setitem(sys.modules, name, None)

    def install(name: str) -> None:
        if _EXTRAS[name] is None:
            pytest.skip(f"{name} is not installed")
        monkeypatch.setitem(sys.modules, name, _EXTRAS[name])

    return install


@pytest.fixture
def add_geocoder(tmp_path, monkeypatch):
    def add(*, data_file: bool = True):
        package = tmp_path / "stub" / GEO_PACKAGE
        write(package, "__init__.py", STUB_GEOCODER.encode())
        if data_file:
            write(package, "rg_cities1000.csv", b"")
        monkeypatch.delitem(sys.modules, GEO_PACKAGE, raising=False)
        monkeypatch.syspath_prepend(str(package.parent))

    yield add
    sys.modules.pop(GEO_PACKAGE, None)


class Env:
    def __init__(self, tmp_path, capsys):
        self.root = tmp_path
        self.db = tmp_path / "cat.db"
        self.log = tmp_path / "exiftool.log"
        self.capsys = capsys

    def run(self, *args: str, code: int = 0) -> str:
        self.capsys.readouterr()
        assert main(["--catalog", str(self.db), *args]) == code
        out = self.capsys.readouterr()
        return out.out + out.err

    def drive(self, name: str, files: dict[str, bytes], priority: int = 10) -> None:
        for rel, data in files.items():
            write(self.root / name, rel, data, 1_500_000_000)
        self.run("add-store", name, str(self.root / name), "--provider", "hdd",
                 "--priority", str(priority))
        self.run("scan", name)
        self.run("hash", name, "--all")

    def cloud(self, name: str, files: dict[str, bytes]) -> None:
        for rel, data in files.items():
            write(self.root / name, rel, data, 1_500_000_000)
        self.run("add-store", name, str(self.root / name), "--provider", "gdrive")
        self.run("scan", name)

    def rows(self) -> dict[str, MediaMetadata]:
        with Catalog(self.db) as c:
            return {r.content_key: r for r in all_metadata(c)}

    def save(self, row: MediaMetadata) -> None:
        with Catalog(self.db) as c:
            save_metadata(c, row)
            c.commit()

    def reads(self) -> list[str]:
        """Files ExifTool has been asked for so far."""
        if not self.log.exists():
            return []
        return [json.loads(line)["file"] for line in self.log.read_text().splitlines()]


@pytest.fixture
def env(tmp_path, capsys, monkeypatch, fake_exiftool):
    e = Env(tmp_path, capsys)
    monkeypatch.setenv("FAKE_EXIFTOOL_LOG", str(e.log))
    return e


def test_reads_once_caches_and_refreshes_without_touching_files(env):
    plain = fake_media()
    env.drive("ssd", {"a.jpg": PARIS, "plain.jpg": plain, "notes.txt": b"text"})
    files = sorted((env.root / "ssd").iterdir())
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]

    out = env.run("metadata")
    assert "local reads: 2" in out and "Read 2 file(s)" in out
    row = env.rows()[key(PARIS)]
    assert (row.taken_year, row.taken_month, row.taken_at) == (2019, 7, "2019-07-14T10:30:00")
    assert (row.camera, row.gps_lat, row.gps_lon) == ("Canon EOS 80D", 48.85, 2.35)
    assert env.rows()[key(plain)].exif_checked == 1
    assert len(env.reads()) == 2

    out = env.run("metadata")
    assert "local reads: 0" in out and "already inspected: 2" in out
    assert len(env.reads()) == 2

    env.save(replace(row, camera="Old", taken_year=1999))
    env.run("metadata", "--refresh")
    assert len(env.reads()) == 4
    assert env.rows()[key(PARIS)].camera == "Canon EOS 80D"
    assert env.rows()[key(PARIS)].taken_year == 2019
    assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in files] == before


def test_dry_run_reads_and_writes_nothing(env, fake_rclone, monkeypatch):
    env.drive("ssd", {"a.jpg": PARIS, "song.mp3": b"song", "clip.mp4": photo(2)})
    env.cloud("gdrive", {"b.jpg": photo(1), "cloud.mp3": b"cloud song"})
    # A row under a weaker key, as a cloud-only scan would have left it.
    weak = f"md5:{hashlib.md5(PARIS).hexdigest()}"
    env.save(MediaMetadata(weak, gps_lat=1.0, gps_lon=2.0))
    calls = record_rclone_calls(monkeypatch)

    out = env.run("metadata", "--dry-run")
    assert "exiftool          ready (13.68)" in out
    for name in _EXTRAS:
        assert f"{name:<17} unavailable: not installed" in out
    assert "reverse_geocoder" in out
    assert "local reads: 2" in out
    assert "local music reads: 1" in out
    assert "video names to classify: 1" in out
    assert "cloud header reads: 2\n" in out
    assert "geocoding lookups: 1" in out
    assert list(env.rows()) == [weak]
    assert env.reads() == [] and calls == []


def test_cloud_stores_are_never_asked(env, fake_rclone, monkeypatch):
    env.drive("ssd", {"a.jpg": PARIS, "not-on-gdrive.jpg": photo(2)})
    env.cloud("gdrive", {"a.jpg": PARIS, "only.jpg": photo(1)})
    calls = record_rclone_calls(monkeypatch)

    out = env.run("metadata", "--local-only")
    assert "left out by --local-only: 1" in out and "cloud header reads: 0" in out

    # Naming the cloud store still reads the shared content from the mounted drive.
    before = len(env.reads())
    out = env.run("metadata", "gdrive", "--refresh")
    assert "cloud header reads: 1 (not read yet: cloud reading is not built)" in out
    assert env.reads()[before:] == [str(env.root / "ssd" / "a.jpg")]
    assert set(env.rows()) == {key(PARIS), key(photo(2))}
    assert calls == []


def _grow(path):
    mtime = path.stat().st_mtime
    path.write_bytes(path.read_bytes() + b" ")
    os.utime(path, (mtime, mtime))


def _touch(path):
    os.utime(path, (1_600_000_000, 1_600_000_000))


def _replace(path):
    """Another file with the same size and mtime."""
    st = path.stat()
    other = path.with_name("other.tmp")
    other.write_bytes(bytes(st.st_size))
    os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
    other.replace(path)


def _lock(path):
    path.chmod(0)


def _swap_for_link(path):
    elsewhere = path.parent.parent / "elsewhere.jpg"
    path.rename(elsewhere)
    path.symlink_to(elsewhere)


@pytest.mark.parametrize(
    ("change", "while_reading", "message"),
    [
        (_grow, False, "changed since scan"),
        (_touch, False, "changed since scan"),
        (_swap_for_link, False, "symbolic link"),
        (_lock, False, "Permission denied"),
        (_touch, True, "changed since scan"),
        (_replace, True, "changed while being read"),
    ],
    ids=["size", "mtime", "symlink", "unreadable", "touched-during-read", "replaced-during-read"],
)
def test_a_copy_that_is_not_the_scanned_file_is_not_used(
    env, monkeypatch, change, while_reading, message
):
    env.drive("ssd", {"a.jpg": PARIS}, priority=20)
    changed = env.root / "ssd" / "a.jpg"
    if while_reading:
        read = ExifTool.read

        def read_then_change(tool, path):
            answer = read(tool, path)
            if path == changed:
                change(path)
            return answer

        monkeypatch.setattr(ExifTool, "read", read_then_change)
    else:
        change(changed)

    out = env.run("metadata")
    assert message in out and "Read 0 file(s)" in out
    assert env.rows() == {}
    assert len(env.reads()) == (1 if while_reading else 0)

    env.drive("hdd", {"b.jpg": PARIS})
    env.run("metadata")
    assert env.reads()[-1] == str(env.root / "hdd" / "b.jpg")
    assert env.rows()[key(PARIS)].camera == "Canon EOS 80D"


def test_skips_are_counted(env):
    twin_a, twin_b = photo(1), photo(2)
    env.drive("ssd", {"a.jpg": twin_a, "b.jpg": twin_b, "empty.jpg": b""})
    env.drive("usb", {"c.jpg": photo(3)})
    write(env.root / "ssd", "new.jpg", photo(4))
    env.run("scan", "ssd")
    with Catalog(env.db) as c:  # two different files that claim one MD5
        for row in list(c.files()):
            if row["rel_path"] in ("a.jpg", "b.jpg"):
                c.set_hashes(row["id"], md5="0" * 32)
        c.commit()
    (env.root / "usb").rename(env.root / "unplugged")

    out = env.run("metadata")
    assert "local reads: 0" in out
    assert "on unplugged drives only: 1" in out
    assert "empty (0-byte) files: 1" in out
    assert "hash-conflict groups: 1" in out
    assert "unhashed files: 1 (run 'keepone hash ssd --all')" in out
    assert env.rows() == {}
    assert "unknown store 'nowhere'" in env.run("metadata", "nowhere", code=1)


def test_an_unreadable_file_or_folder_keeps_cached_values_and_the_run_goes_on(env, monkeypatch):
    env.drive("ssd", {"a.jpg": PARIS, "bad/b.jpg": photo(1), "c.jpg": photo(2)})
    env.run("metadata")
    before = env.rows()
    (env.root / "ssd" / "a.jpg").chmod(0)
    contained = LocalDiskStore.contained_path

    def contained_or_denied(store, rel):  # Python 3.11 to 3.13 raise here for a locked folder
        if rel.startswith("bad/"):
            raise PermissionError(13, "Permission denied")
        return contained(store, rel)

    monkeypatch.setattr(LocalDiskStore, "contained_path", contained_or_denied)
    out = env.run("metadata", "--refresh")
    assert "Read 1 file(s)" in out and out.count("Permission denied") == 2
    after = env.rows()
    for data in (PARIS, photo(1)):
        assert after[key(data)] == before[key(data)]


def test_a_copy_exiftool_cannot_read_gives_way_to_another(env, monkeypatch):
    env.drive("ssd", {"bad.jpg": PARIS}, priority=20)
    env.drive("hdd", {"good.jpg": PARIS})
    monkeypatch.setenv("FAKE_EXIFTOOL_CRASH", "bad.jpg")
    env.run("metadata")
    assert env.rows()[key(PARIS)].camera == "Canon EOS 80D"


def test_other_names_of_the_same_content_count(env):
    """A hard link may be the name that is left; a Known Path may be the one that says photo."""
    env.drive("ssd", {"a.jpg": PARIS, "renamed.jpg": photo(1)})
    root = env.root / "ssd"
    os.link(root / "a.jpg", root / "z.jpg")
    (root / "renamed.jpg").rename(root / "renamed")
    env.run("scan", "ssd")
    env.run("hash", "ssd", "--all")
    (root / "a.jpg").unlink()
    env.run("metadata")
    assert set(env.rows()) == {key(PARIS), key(photo(1))}


def test_results_are_saved_during_the_run(env, monkeypatch):
    env.drive("ssd", {"a.jpg": photo(1), "b.jpg": photo(2)})
    monkeypatch.setattr(metadata_extract, "_SAVE_EVERY_SECONDS", 0.0)
    read = ExifTool.read
    saved = []

    def note_saved(tool, path):
        saved.append(len(env.rows()))
        return read(tool, path)

    monkeypatch.setattr(ExifTool, "read", note_saved)
    env.run("metadata")
    assert saved == [0, 1]


def test_a_crash_is_retried_and_a_bad_file_does_not_stop_the_rest(env, monkeypatch):
    env.drive("ssd", {"a.jpg": photo(1), "bad.jpg": photo(2), "c.jpg": photo(3)})

    monkeypatch.setenv("FAKE_EXIFTOOL_CRASH_ONCE", str(env.root / "crashed"))
    monkeypatch.setenv("FAKE_EXIFTOOL_CRASH", "bad.jpg")
    out = env.run("metadata")
    assert (env.root / "crashed").exists()
    assert "Read 2 file(s)" in out
    assert "bad.jpg: exiftool stopped unexpectedly" in out
    assert set(env.rows()) == {key(photo(1)), key(photo(3))}


def test_bad_files_side_by_side_do_not_block_the_files_after_them(env, monkeypatch):
    env.drive("ssd", {f"bad{n}.jpg": photo(n) for n in range(3)} | {"good.jpg": photo(9)})
    monkeypatch.setenv("FAKE_EXIFTOOL_CRASH", "/bad")
    out = env.run("metadata")
    assert "Read 1 file(s)" in out and out.count("stopped unexpectedly") == 3
    assert list(env.rows()) == [key(photo(9))]


@pytest.mark.parametrize("stop", ["exiftool-keeps-failing", "ctrl-c"])
def test_a_run_that_stops_part_way_resumes(env, monkeypatch, stop):
    env.drive("ssd", {f"{n}.jpg": photo(n) for n in range(5)})
    read = ExifTool.read
    asked = []

    def read_one_then_stop(tool, path):
        asked.append(path)
        if len(asked) == 1:
            return read(tool, path)
        if stop == "ctrl-c":
            raise KeyboardInterrupt
        raise ExifToolError("exiftool stopped unexpectedly")

    with monkeypatch.context() as patch:
        patch.setattr(ExifTool, "read", read_one_then_stop)
        if stop == "ctrl-c":
            with pytest.raises(KeyboardInterrupt):
                env.run("metadata")
        else:
            out = env.run("metadata", code=1)
            assert "3 files in a row" in out
            # Each of the three was tried twice, then ExifTool was asked about itself.
            assert len(asked) == 8
    assert len(env.rows()) == 1

    assert "local reads: 4" in env.run("metadata")
    assert len(env.reads()) == 5  # nothing was read twice
    assert len(env.rows()) == 5


def test_without_exiftool_it_says_so_and_still_geocodes(env, monkeypatch, add_geocoder):
    env.drive("ssd", {"a.jpg": PARIS, "b.jpg": photo(1)})
    env.save(MediaMetadata(key(PARIS), gps_lat=1.0, gps_lon=2.0, exif_checked=1))
    add_geocoder()
    monkeypatch.setenv("PATH", str(env.root / "empty-bin"))

    out = env.run("metadata")
    assert "Photos and videos not inspected: exiftool was not found on PATH" in out
    assert env.rows()[key(PARIS)].location == "Paris, FR"
    assert key(photo(1)) not in env.rows()


def test_an_unsafe_exiftool_is_reported_and_never_given_a_file(env, monkeypatch):
    env.drive("ssd", {"a.jpg": PARIS})
    monkeypatch.setenv("FAKE_EXIFTOOL_VERSION", "12.37")
    out = env.run("metadata")
    assert "Photos and videos not inspected: exiftool 12.37 is not supported: before 12.38" in out
    assert "can make it run commands" in out
    assert env.reads() == []
    assert env.rows() == {}


def test_geocoding_later_needs_no_drive(env, add_geocoder):
    env.drive("ssd", {"a.jpg": PARIS})
    add_geocoder(data_file=False)  # importing it would download the city data
    out = env.run("metadata")
    assert "its city data file is missing" in out
    assert GEO_PACKAGE not in sys.modules
    row = env.rows()[key(PARIS)]
    assert (row.gps_lat, row.location, row.geo_checked) == (48.85, None, 0)

    (env.root / "ssd").rename(env.root / "unplugged")
    add_geocoder()
    assert "Geocoding lookups: 1" in env.run("metadata")
    row = env.rows()[key(PARIS)]
    assert (row.location, row.geo_checked) == ("Paris, FR", 1)
    assert len(env.reads()) == 1


@pytest.mark.parametrize("moved", [False, True], ids=["same-place", "new-place"])
def test_refresh_keeps_a_place_name_only_for_the_same_coordinates(env, moved):
    env.drive("ssd", {"a.jpg": PARIS})
    env.run("metadata")
    latitude = 10.0 if moved else 48.85
    env.save(replace(env.rows()[key(PARIS)], gps_lat=latitude, location="Home", geo_checked=1))

    env.run("metadata", "--refresh")
    with Catalog(env.db) as c:
        row = get_metadata(c, key(PARIS))
    assert row is not None
    assert (row.location, row.geo_checked) == ((None, 0) if moved else ("Home", 1))


def test_a_failing_geocoder_is_reported_and_tried_again(env, monkeypatch, add_geocoder):
    env.drive("ssd", {"a.jpg": PARIS})
    add_geocoder()
    monkeypatch.setenv("STUB_GEO_FAIL", "1")
    assert "reverse_geocoder failed: OSError: boom" in env.run("metadata")
    assert env.rows()[key(PARIS)].geo_checked == 0
    monkeypatch.delenv("STUB_GEO_FAIL")
    env.run("metadata")
    assert env.rows()[key(PARIS)].location == "Paris, FR"


def test_help_says_another_store_may_be_read(env):
    with pytest.raises(SystemExit):
        env.run("metadata", "--help")
    assert "another mounted store" in " ".join(env.capsys.readouterr().out.split())


_SKIPPED = {
    "mutagen": "Music tags skipped for 1 item(s): mutagen not installed;"
    " install 'keepone[organize]' and run again.",
    "guessit": "Video names skipped for 1 item(s): guessit not installed;"
    " install 'keepone[organize]' and run again.",
}


@pytest.mark.parametrize(
    ("files", "exiftool", "skipped"),
    [
        (("song.mp3",), True, ("mutagen",)),
        (("clip.mp4",), True, ("guessit",)),
        (("song.mp3", "clip.mp4"), True, ("mutagen", "guessit")),
        (("song.mp3", "clip.mp4"), False, ("mutagen", "guessit")),
    ],
    ids=["mutagen", "guessit", "both", "and-exiftool"],
)
def test_a_missing_extractor_skips_only_its_part(env, monkeypatch, files, exiftool, skipped):
    contents = {"a.jpg": PARIS, "song.mp3": b"song", "clip.mp4": photo(1)}
    env.drive("ssd", {name: contents[name] for name in ("a.jpg", *files)})
    if not exiftool:
        monkeypatch.setenv("PATH", str(env.root / "empty-bin"))

    out = env.run("metadata")
    for package, message in _SKIPPED.items():
        assert (message in out) == (package in skipped)
    assert ("Photos and videos not inspected: exiftool was not found" in out) != exiftool
    read = [name for name in ("a.jpg", "clip.mp4") if exiftool and name in ("a.jpg", *files)]
    assert set(env.rows()) == {key(contents[name]) for name in read}
    assert all((r.audio_checked, r.video_checked) == (0, 0) for r in env.rows().values())


def test_an_extractor_installed_later_runs_alone(env, install_extra):
    env.drive("ssd", {"a.jpg": PARIS, "song.mp3": b"song", "clip.mp4": photo(1)})
    env.run("metadata")
    assert len(env.reads()) == 2

    install_extra("mutagen")
    out = env.run("metadata")
    assert "local reads: 0" in out and "local music reads: 1" in out
    assert "Read tags of 1 music file(s)" in out
    assert env.rows()[key(b"song")].audio_checked == 1
    assert env.rows()[key(photo(1))].video_checked == 0

    install_extra("guessit")
    out = env.run("metadata")
    assert "local music reads: 0" in out and "Classified 1 video name(s)" in out
    row = env.rows()[key(photo(1))]
    assert (row.video_type, row.video_checked, row.exif_checked) == ("home", 1, 1)
    assert "already inspected: 3" in env.run("metadata")
    assert len(env.reads()) == 2
