"""Slice 3 joined up: Media Metadata through Tags, organize and export, by command only.

The single steps are proven elsewhere. These tests follow one Catalog from command to command.
"""

from pathlib import Path

import pytest
from conftest import record_rclone_calls, write
from fake_exiftool import fake_media
from test_metadata_audio import _mp3
from test_metadata_cli import Env, add_geocoder, env, install_extra, key, no_geocoder
from test_metadata_organize_cli import plan

__all__ = ["add_geocoder", "env", "install_extra", "no_geocoder"]  # fixtures, the last two autouse

MTIME = 1_500_000_000  # July 2017: the date a file gets when nothing better is known


def taken(date: str, model: str, **more: object) -> bytes:
    """A photo or video with a capture date and a camera."""
    return fake_media({"DateTimeOriginal": f"{date} 10:30:00", "Model": model, **more})


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def tag_lines(env: Env, target: str) -> set[str]:
    """``facet:value (origin)`` of one file, from ``tags show``."""
    lines = env.run("tags", "show", target).splitlines()
    return {line.strip() for line in lines if line.endswith(("(auto)", "(manual)", "(rule)"))}


def folders(rows: dict[str, dict[str, str]]) -> dict[str, str]:
    return {src: row["dst_path"].rpartition("/")[0] for src, row in rows.items()}


def cats(calls: list[list[str]]) -> list[list[str]]:
    """The downloads among the rclone calls."""
    return [call for call in calls if call[0] == "cat"]


def assert_nothing_to_read(output: str) -> None:
    for line in (
        "local reads: 0",
        "local music reads: 0",
        "video names to classify: 0",
        "cloud header reads: 0\n",
    ):
        assert line in output


def add_master(env: Env, root: Path) -> None:
    env.run("add-store", "gdrive", str(root), "--provider", "gdrive", "--priority", "100")
    env.run("scan", "gdrive")


def test_cloud_master_from_first_read_to_a_second_catalog(
    env, fake_rclone, monkeypatch, install_extra, add_geocoder, tmp_path, capsys
):
    install_extra("mutagen")
    install_extra("guessit")
    add_geocoder()
    _mp3(tmp_path / "build.mp3")

    # The capture dates contradict the file names and the mtime.
    mounted = taken("2015:07:14", "EOS 80D", GPSLatitude=48.85, GPSLongitude=2.35)
    paired = taken("2012:11:03", "Pocket 1")
    sidecar = b"<x:xmpmeta>edit notes</x:xmpmeta>"
    clip = taken("2016:08:20", "Pocket 2")

    photo_src, paired_src = "Inbox/harbour.jpg", "Inbox/IMG_20190305_101010.jpg"
    clip_src, movie_src = "Inbox/clip.mp4", "Inbox/Example Film (1942).mkv"
    episode_src, song_src = "Inbox/Example.Show.S01E02.mkv", "Inbox/song.mp3"
    files = {
        photo_src: mounted,
        paired_src: paired,
        f"{paired_src}.xmp": sidecar,
        clip_src: clip,
        movie_src: fake_media({"Unread": 1}),
        episode_src: fake_media({"Unread": 2}),
        song_src: (tmp_path / "build.mp3").read_bytes(),
    }
    master = env.root / "gdrive"
    for rel, data in files.items():
        write(master, rel, data, MTIME)
    add_master(env, master)
    ssd_copy = "DCIM/IMG_20180102_090000.jpg"  # the same photo, under a name from 2018
    env.drive("ssd", {ssd_copy: mounted})
    calls = record_rclone_calls(monkeypatch)

    env.run("metadata", "--dry-run")
    assert env.reads() == [] and env.rows() == {} and cats(calls) == []
    env.run("metadata", "--local-only")
    assert set(env.rows()) == {key(mounted)} and cats(calls) == []
    env.run("metadata")
    assert cats(calls)
    env.run("tags", "auto")

    photo, song = f"ssd:{ssd_copy}", f"gdrive:{song_src}"
    assert {
        "camera:EOS 80D (auto)",
        "location:Paris, FR (auto)",
        "year:2015 (auto)",
        "month:07 (auto)",
    } <= tag_lines(env, photo)
    assert "album_artist:Band (auto)" in tag_lines(env, song)
    for term, found in (
        ("camera:EOS 80D", mounted),
        ("location:Paris, FR", mounted),
        ("video_type:tv", files[episode_src]),
    ):
        out = env.run("find", term)
        assert [key(data) for data in files.values() if key(data) in out] == [key(found)], term

    # A correction by hand, one by rule and a removal must outlive a second read.
    env.run("tags", "add", f"gdrive:{movie_src}", "title:Better Title")
    rules = env.root / "rules.toml"  # next to the Catalog, so every command finds it
    rules.write_text('[tags.album]\n"Family Mix" = ["song"]\n', encoding="utf-8")
    env.run("tags", "remove", photo, "location:Paris, FR")
    reads = len(env.reads())
    env.run("metadata", "--refresh")
    assert len(env.reads()) > reads
    env.run("tags", "auto")
    for target, facet, lines in (
        (f"gdrive:{movie_src}", "title:", ["title:Better Title (manual)"]),
        (song, "album:", ["album:Family Mix (rule)"]),
        (photo, "location:", []),
    ):
        assert [line for line in tag_lines(env, target) if line.startswith(facet)] == lines

    moves = plan(env)
    assert folders(moves) == {
        photo_src: "Photos/2015/2015-07",
        paired_src: "Photos/2012/2012-11",
        f"{paired_src}.xmp": "Photos/2012/2012-11",
        clip_src: "Videos/Home/2016/2016-08",
        movie_src: "Videos/Movies/Better Title (1942)",
        episode_src: "Videos/TV/Example Show/Season 01",
        song_src: "Music/Band/Family Mix (2004)",
    }
    assert moves[f"{paired_src}.xmp"]["dst_path"] == f"{moves[paired_src]['dst_path']}.xmp"

    before = tree(master)
    applied = env.run("organize", "apply", str(env.root / "plan.csv"))
    assert tree(master) == {moves[src]["dst_path"]: data for src, data in before.items()}
    calls.clear()
    assert_nothing_to_read(env.run("metadata"))  # moved content is not read again
    assert cats(calls) == []

    run_id = applied.split("Run id: ")[1].split()[0]
    env.run("organize", "undo", run_id)
    assert tree(master) == before

    # A second Catalog gets the Tags only: it never reads the content.
    exported = env.root / "tags.jsonl"
    env.run("tags", "export", str(exported))
    second = Env(tmp_path, capsys)
    second.db = tmp_path / "second.db"
    add_master(second, master)
    second.run("tags", "import", str(exported))
    reads = len(env.reads())
    calls.clear()
    assert folders(plan(second)) == folders(moves)
    assert second.rows() == {} and len(env.reads()) == reads and cats(calls) == []


@pytest.mark.parametrize(("hashes", "provider"), [("md5", "gdrive"), ("quickxor", "onedrive")])
def test_a_local_hash_promotes_cloud_metadata_without_reading_again(
    env, fake_rclone, monkeypatch, hashes, provider
):
    photo = taken("2015:07:14", "EOS 80D")
    write(env.root / "cloud", ".fake-rclone-hashes", hashes.encode())
    write(env.root / "cloud", "shot.jpg", photo, MTIME)
    env.run("add-store", "cloud", str(env.root / "cloud"), "--provider", provider)
    env.run("scan", "cloud")

    env.run("metadata")
    env.run("tags", "auto")
    (weak,) = env.rows()
    assert weak.startswith(f"{hashes}:")
    cached = env.rows()[weak]
    tags = tag_lines(env, "cloud:shot.jpg")
    assert {"camera:EOS 80D (auto)", "year:2015 (auto)"} <= tags

    env.drive("ssd", {"IMG_20180102_090000.jpg": photo})
    reads = len(env.reads())
    calls = record_rclone_calls(monkeypatch)

    assert_nothing_to_read(env.run("metadata"))

    assert len(env.reads()) == reads and cats(calls) == []
    assert list(env.rows()) == [key(photo)]  # moved, not copied
    row = env.rows()[key(photo)]
    assert (row.camera, row.taken_at) == (cached.camera, cached.taken_at)
    env.run("tags", "auto")
    assert tag_lines(env, "cloud:shot.jpg") == tags | {"found-on:ssd (auto)"}


def test_with_no_extractor_installed_files_are_still_organised(env, monkeypatch):
    # mutagen, guessit and the geocoder are hidden by the autouse fixtures.
    monkeypatch.setenv("PATH", str(env.root / "empty-bin"))  # no ExifTool either
    photo, film = "in/IMG_20180102_090000.jpg", "in/Example Film (1942).mkv"
    episode, clip = "in/Example.Show.S01E02.mkv", "in/clip.mp4"
    song = "in/song.mp3"
    files = {
        photo: taken("2015:07:14", "EOS 80D"),  # nothing can read this date now
        film: fake_media({"Unread": 1}),
        episode: fake_media({"Unread": 2}),
        clip: taken("2016:08:20", "Pocket 2"),
        song: b"not read without mutagen",
    }
    env.drive("ssd", files, priority=100)

    env.run("metadata", "--dry-run")  # Env.run asserts exit status 0
    env.run("metadata")
    moves = plan(env)

    assert folders(moves) == {
        photo: "Photos/2018/2018-01",  # the date in the name
        film: "Videos/Home/2017/2017-07",
        episode: "Videos/Home/2017/2017-07",
        clip: "Videos/Home/2017/2017-07",
        song: "_Review/in",
    }
    env.run("organize", "apply", str(env.root / "plan.csv"))
    assert tree(env.root / "ssd") == {moves[src]["dst_path"]: data for src, data in files.items()}
    assert env.reads() == []
