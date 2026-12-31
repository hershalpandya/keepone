"""Music and video names, from real files to the organize plan, with real mutagen and guessit."""

import builtins
import csv
import io
import os
from pathlib import Path

import pytest
from conftest import record_rclone_calls
from fake_exiftool import fake_media
from test_metadata_audio import _Failing, _flac, _mp3
from test_metadata_cli import Env, _grow, _touch, env, key

from keepone import metadata_extract
from keepone.catalog import Catalog
from keepone.metadata_audio import AudioLibraryError
from keepone.metadata_video import VideoLibraryError

__all__ = ["env"]  # the fixture


# Not at module level: CI's real-tool jobs allow no skip, not even of a deselected module.
@pytest.fixture(autouse=True)
def _packages() -> None:
    pytest.importorskip("mutagen")
    pytest.importorskip("guessit")


@pytest.fixture
def flac(tmp_path):
    def build(**tags: str) -> bytes:
        path = tmp_path / "build.flac"
        _flac(path, **tags)
        return path.read_bytes()

    return build


def video(n: int) -> bytes:
    """A video in which ExifTool finds no camera."""
    return fake_media({"Unread": n})


def plan(env: Env) -> dict[str, dict[str, str]]:
    env.run("tags", "auto")
    out = env.root / "plan.csv"
    env.run("organize", "plan", "--out", str(out))
    with out.open(newline="", encoding="utf-8") as handle:
        return {row["src_path"]: row for row in csv.DictReader(handle)}


def facets(env: Env, data: bytes) -> dict[str, str]:
    with Catalog(env.db) as c:
        rows = c.db.execute(
            "SELECT facet, value FROM tags WHERE content_key = ? AND status = 'active'",
            (key(data),),
        )
        return {r["facet"]: r["value"] for r in rows}


def media_files(root: Path) -> list[tuple[Path, bytes, int]]:
    return [
        (p, p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(root.rglob("*")) if p.is_file()
    ]


def record_opens(monkeypatch, root: Path) -> list[tuple[str, str]]:
    """Note how this process opens any file under ``root``."""
    opened: list[tuple[str, str]] = []
    real = io.open

    def spy(file, mode="r", *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and Path(file).is_relative_to(root):
            opened.append((Path(file).name, mode))
        return real(file, mode, *args, **kwargs)

    monkeypatch.setattr(io, "open", spy)
    monkeypatch.setattr(builtins, "open", spy)
    return opened


def test_music_and_videos_are_filed_by_what_they_are(env, flac, tmp_path):
    _mp3(tmp_path / "build.mp3")
    album = flac(artist="Soloist", albumartist="Band", album="Disc", date="1959-05-06")
    solo = flac(artist="Soloist", album="Alone", date="1959")
    movie, episode, phone = video(1), video(2), video(3)
    camera = fake_media({"Make": "Canon", "Model": "Canon EOS 80D"})
    env.drive(
        "ssd",
        {
            "in/a.flac": album,
            "in/b.flac": solo,
            "in/c.mp3": (tmp_path / "build.mp3").read_bytes(),
            "in/Example.Movie.1942.1080p.mkv": movie,
            "in/Example.Show.S01E02.mkv": episode,
            "in/Holiday Film (1950).mkv": camera,
            "in/IMG_1234.MOV": phone,
            "in/Birthday 2015.mp4": video(4),
        },
        priority=100,
    )
    out = env.run("metadata")
    assert "Read tags of 3 music file(s)" in out and "Classified 5 video name(s)" in out
    assert env.rows()[key(camera)].video_type == "home"

    moves = plan(env)
    assert {src: row["dst_path"].rpartition("/")[0] for src, row in moves.items()} == {
        "in/a.flac": "Music/Band/Disc (1959)",
        "in/b.flac": "Music/Soloist/Alone (1959)",
        "in/c.mp3": "Music/Band/Disc (2004)",
        "in/Example.Movie.1942.1080p.mkv": "Videos/Movies/Example Movie (1942)",
        "in/Example.Show.S01E02.mkv": "Videos/TV/Example Show/Season 01",
        "in/Holiday Film (1950).mkv": "Videos/Home/2017/2017-07",
        "in/IMG_1234.MOV": "Videos/Home/2017/2017-07",
        "in/Birthday 2015.mp4": "Videos/Home/2017/2017-07",
    }
    for data in (album, movie):
        assert "month" not in facets(env, data)

    found = env.run("find", "kind:video")
    for data in (movie, episode, camera, phone):
        assert key(data) in found
    found = env.run("find", "video_type:movie")
    assert key(movie) in found
    assert not any(key(data) in found for data in (episode, camera, phone))


def test_a_movie_named_by_hand_waits_for_its_title_and_year(env):
    film = video(1)
    src = "in/Example.Movie.1942.mkv"
    env.drive("ssd", {src: film}, priority=100)
    env.run("metadata")
    assert plan(env)[src]["dst_path"].startswith("Videos/Home/")

    env.run("tags", "add", f"ssd:{src}", "video_type:movie")
    row = plan(env)[src]
    assert row["dst_path"] == f"_Review/{src}"
    assert row["reason"] == "missing required tag(s): title, year"

    env.run("tags", "add", f"ssd:{src}", "title:Example Movie", "year:1942")
    assert plan(env)[src]["dst_path"].startswith("Videos/Movies/Example Movie (1942)/")


_CJK = "\u5199" * 300
_HOSTILE_VALUES = {
    "climbing": "../../x",
    "separators": "a/b\\c",
    "dots": "...",
    "controls": "\x01\x1b\x7f\n\r\t",
    "cjk": _CJK,
    "combining-rtl": "e\u0301\u0301\u202e\u05d0\u05d1 gnp.exe",
}


def test_hostile_tags_and_names_cannot_leave_their_folders(env, flac):
    files = {
        f"in/{label}.flac": flac(artist=value, album=value, title=label)
        for label, value in _HOSTILE_VALUES.items()
    }
    names = [
        "a\\b.S01E01.mkv",
        "a\x01\x1bb.S01E01.mkv",
        "..S01E02.mkv",
        "Show.S99999999999999999999E01.mkv",
        "Show.S01-S9999999.mkv",
        "\u5199" * 80 + " (1942).mkv",
        "\u202egnp e\u0301 (1942).mkv",
    ]
    files |= {f"in/{name}": video(n) for n, name in enumerate(names)}
    files["in/x\x01\u202e\\..flac"] = flac(artist="Band", album="Disc")
    env.drive("ssd", files, priority=100)
    env.run("metadata")

    moves = plan(env)
    assert set(moves) == set(files)
    for src, row in moves.items():
        parts = row["dst_path"].split("/")
        assert not {"", ".", ".."} & set(parts), src
        assert all(len(part.encode()) <= 255 for part in parts), src
        if parts[0] == "Music":
            assert len(parts) == 4, src
    filed = {src for src, row in moves.items() if row["dst_path"].startswith("Music/")}
    reviewed = {src for src, row in moves.items() if row["dst_path"].startswith("_Review/")}
    assert {"in/climbing.flac", "in/separators.flac", "in/cjk.flac"} <= filed
    assert {"in/dots.flac", "in/controls.flac"} <= reviewed


def test_inspecting_opens_media_read_only_and_changes_nothing(env, flac, monkeypatch):
    env.drive("ssd", {"a.flac": flac(album="Disc"), "Example.Movie.1942.1080p.mkv": video(1)})
    before = media_files(env.root / "ssd")
    opened = record_opens(monkeypatch, env.root / "ssd")

    out = env.run("metadata", "--dry-run")
    assert "mutagen           ready" in out and "guessit           ready" in out
    assert opened == [] and env.reads() == [] and env.rows() == {}

    env.run("metadata")
    env.run("metadata", "--refresh")
    assert {mode for name, mode in opened if name == "a.flac"} == {"rb"}
    assert "Example.Movie.1942.1080p.mkv" in {name for name, _ in opened}  # opened for ExifTool
    assert {mode for _, mode in opened} == {"rb"}
    monkeypatch.undo()
    assert media_files(env.root / "ssd") == before


@pytest.mark.parametrize(
    ("change", "while_reading"),
    [(_grow, False), (_touch, False), (_touch, True)],
    ids=["size", "mtime", "touched-during-read"],
)
def test_a_changed_music_file_is_not_used(env, flac, monkeypatch, change, while_reading):
    song = flac(album="Disc")
    env.drive("ssd", {"a.flac": song}, priority=20)
    changed = env.root / "ssd" / "a.flac"
    if while_reading:
        read = metadata_extract.read_audio

        def read_then_change(handle, **kwargs):
            found = read(handle, **kwargs)
            if handle.name == str(changed):
                change(changed)
            return found

        monkeypatch.setattr(metadata_extract, "read_audio", read_then_change)
    else:
        change(changed)

    out = env.run("metadata")
    assert "changed since scan" in out and "Read tags of 0 music file(s)" in out
    assert env.rows() == {}

    env.drive("hdd", {"b.flac": song})
    env.run("metadata")
    assert env.rows()[key(song)].album == "Disc"


def test_a_drive_that_fails_mid_read_is_no_attempt_and_keeps_cached_values(
    env, flac, monkeypatch
):
    song = flac(album="Disc")
    env.drive("ssd", {"a.flac": song})
    read = metadata_extract.read_audio

    def read_failing(handle, **kwargs):
        return read(_Failing(handle.read(), "read", 2), **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(metadata_extract, "read_audio", read_failing)
        assert "a.flac: drive failed" in env.run("metadata")
        assert env.rows() == {}
    env.run("metadata")
    before = env.rows()
    assert before[key(song)].album == "Disc"
    monkeypatch.setattr(metadata_extract, "read_audio", read_failing)
    assert "drive failed" in env.run("metadata", "--refresh")
    assert env.rows() == before


@pytest.mark.parametrize("local_only", [False, True], ids=["no-exiftool", "local-only"])
def test_names_need_no_drive_and_no_cloud_call(env, fake_rclone, monkeypatch, local_only):
    env.drive("ssd", {"Example.Movie.1942.1080p.mkv": video(1)})
    env.cloud("gdrive", {"Example.Show.S01E02.mkv": video(2)})
    (env.root / "ssd").rename(env.root / "unplugged")
    calls = record_rclone_calls(monkeypatch)
    if not local_only:
        monkeypatch.setenv("FAKE_EXIFTOOL_VERSION", "12.37")  # too old to be used

    env.run("metadata", *(["--local-only"] if local_only else []))
    kinds = sorted(r.video_type for r in env.rows().values() if r.video_type)
    assert kinds == (["movie"] if local_only else ["movie", "tv"])
    assert env.reads() == [] and calls == []


def test_refresh_follows_the_present_name_and_nothing_else_is_inspected_twice(env, flac):
    movie = video(1)
    env.drive("ssd", {"Example.Movie.1942.1080p.mkv": movie, "a.flac": flac(album="Disc")})
    env.run("metadata")
    assert env.rows()[key(movie)].title == "Example Movie"

    root = env.root / "ssd"
    (root / "Example.Movie.1942.1080p.mkv").rename(root / "Other Film (1950).mkv")
    env.run("scan", "ssd")
    env.run("hash", "ssd", "--all")
    out = env.run("metadata")
    assert "already inspected: 2" in out and "video names to classify: 0" in out
    assert env.rows()[key(movie)].title == "Example Movie"

    env.run("metadata", "--refresh")
    row = env.rows()[key(movie)]
    assert (row.title, row.release_year, row.camera) == ("Other Film", 1950, None)
    assert row.exif_checked == 1  # the names row kept what ExifTool had saved


@pytest.mark.parametrize(
    ("target", "error", "kept", "message"),
    [
        ("read_audio", AudioLibraryError("broken mutagen"), 1, "broken mutagen"),
        ("classify_video", VideoLibraryError("broken guessit"), 1, "broken guessit"),
        ("read_audio", KeyboardInterrupt(), 1, None),
    ],
    ids=["mutagen-breaks", "guessit-breaks", "ctrl-c"],
)
def test_a_part_that_stops_keeps_what_it_finished(
    env, flac, monkeypatch, target, error, kept, message
):
    env.drive(
        "ssd",
        {
            "a.flac": flac(album="One"),
            "b.flac": flac(album="Two"),
            "Example.Movie.1942.1080p.mkv": video(1),
            "Other Film (1950).mkv": video(2),
        },
    )
    real = getattr(metadata_extract, target)
    calls = []

    def stop_at_the_second(*args, **kwargs):
        calls.append(args)
        if len(calls) > 1:
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(metadata_extract, target, stop_at_the_second)
    if message is None:
        with pytest.raises(KeyboardInterrupt):
            env.run("metadata")
    else:
        out = env.run("metadata")
        assert out.count(message) == 1
    rows = env.rows().values()
    music = [r for r in rows if r.audio_checked]
    names = [r for r in rows if r.video_checked]
    if target == "read_audio":
        assert len(music) == kept
        assert len(names) == (0 if message is None else 2)
    else:
        assert len(names) == kept and len(music) == 2
    assert len(env.reads()) == 2
