"""``keepone metadata`` on content that is only in the cloud: fake rclone and fake ExifTool."""

import json
import os
import shutil
import struct
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import record_rclone_calls, write
from fake_exiftool import MAGIC, fake_media, fake_movie
from test_metadata_audio import (
    MPEG,
    _aiff,
    _id3v1,
    _m4a,
    _mp3,
    _mutagen_module,
    _ogg,
    _wav,
    _wma,
)
from test_metadata_cli import PARIS, Env, env, install_extra, key, no_geocoder, photo
from test_metadata_organize_cli import facets
from test_metadata_partial import ALBUM, ARTIST, _frame, _id3, _mp3_with_cover, _text_frame
from test_real_exiftool import CREATED, FTYP, TINY_JPEG, box, moov, tagged_jpeg

from keepone import metadata_cloud
from keepone.metadata import MediaMetadata
from keepone.metadata_audio import AudioLibraryError
from keepone.metadata_partial import HEAD_BYTES, ID3V1_BYTES, TAIL_BYTES
from keepone.report import human
from keepone.stores import UnsupportedOperation
from keepone.stores.cloud import RcloneCloudStore

__all__ = ["env", "install_extra", "no_geocoder"]  # fixtures, the last two autouse here

BIG = HEAD_BYTES + 100_000
# Larger than head and tail together.
MDAT = HEAD_BYTES + TAIL_BYTES + 100_000
TAGS = {"DateTimeOriginal": "2019:07:14 10:30:00", "Model": "Pocket 1"}


@pytest.fixture
def cloud(env, fake_rclone, monkeypatch):
    monkeypatch.setenv("FAKE_RCLONE_SERVED_LOG", str(env.root / "served.log"))
    return env


def served(env) -> list[tuple[str, int]]:
    """Each ``cat`` so far: the file's path under the test folder and the bytes it got."""
    log = env.root / "served.log"
    if not log.exists():
        return []
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    return [(Path(r["path"]).relative_to(env.root).as_posix(), r["bytes"]) for r in lines]


def only_row(env) -> MediaMetadata:
    (row,) = env.rows().values()
    return row


def m4a(tmp_path, *, moov_first=False, pad=0) -> bytes:
    """A tagged M4A with ``MDAT`` bytes of audio and ``pad`` more bytes in its moov."""
    path = tmp_path / "build.m4a"
    _m4a(path)
    data = path.read_bytes()
    cut = int.from_bytes(data[:4], "big")
    ftyp, header = data[:cut], data[cut:]
    assert header[4:8] == b"moov"
    if pad:
        header = box(b"moov", box(b"free", bytes(pad)) + header[8:])  # tags come last
    parts = [box(b"mdat", bytes(MDAT)), header]
    return ftyp + b"".join(reversed(parts) if moov_first else parts)


def built(tmp_path, make) -> bytes:
    path = tmp_path / "build.mp3"
    make(path)
    return path.read_bytes()


@pytest.mark.parametrize(
    ("name", "moov_first"),
    [("a.jpg", None), ("clip.mp4", True), ("clip.mp4", False),
     ("song.mp3", None), ("song.m4a", True), ("song.m4a", False)],
    ids=["photo", "video-moov-first", "video-moov-last",
         "mp3", "m4a-moov-first", "m4a-moov-last"],
)
def test_values_come_from_a_head_and_at_most_one_tail(
    cloud, install_extra, tmp_path, name, moov_first
):
    if name.endswith(("mp3", "m4a")):
        install_extra("mutagen")
    if name == "a.jpg":
        data = fake_media(TAGS, size=BIG)
    elif name == "clip.mp4":
        data = fake_movie(TAGS, mdat=MDAT, moov_first=moov_first)
    elif name == "song.mp3":
        data = built(tmp_path, _mp3) + bytes(BIG)
    else:
        data = m4a(tmp_path, moov_first=moov_first)
    cloud.cloud("gdrive", {name: data})

    out = cloud.run("metadata")

    row = only_row(cloud)
    if name.startswith("song"):
        assert (row.artist, row.album, row.track, row.audio_checked) == ("Art", "Disc", 3, 1)
    else:
        assert (row.camera, row.taken_year, row.exif_checked) == ("Pocket 1", 2019, 1)
    sizes = [n for _, n in served(cloud)]
    assert len(sizes) == (2 if moov_first is False else 1)
    assert sizes[0] == HEAD_BYTES and sum(sizes) <= HEAD_BYTES + TAIL_BYTES
    assert f"cloud header reads: 1 (at most {human(min(len(data), HEAD_BYTES + TAIL_BYTES))})" in out
    assert f"Read 1 cloud file(s), {sum(sizes) / 1024:.1f} KB downloaded" in out
    assert "outside the part" not in out


@pytest.mark.parametrize(
    ("name", "moov_first", "cats"),
    [("clip.mp4", True, 1), ("clip.mp4", False, 2), ("song.m4a", True, 1), ("song.m4a", False, 2)],
)
def test_a_moov_that_does_not_fit_is_said_once_and_not_read_again(
    cloud, install_extra, tmp_path, name, moov_first, cats
):
    install_extra("mutagen")
    pad = HEAD_BYTES + TAIL_BYTES
    if name == "clip.mp4":
        data = fake_movie(TAGS, mdat=MDAT, moov_first=moov_first, pad=pad)
    else:
        data = m4a(tmp_path, moov_first=moov_first, pad=pad)
    cloud.cloud("gdrive", {name: data})

    out = cloud.run("metadata")

    assert "1 cloud file(s) may hold metadata outside the part that is read" in out
    assert "--refresh" in out
    row = only_row(cloud)
    assert (row.exif_checked, row.audio_checked) == ((1, 0) if name == "clip.mp4" else (0, 1))
    assert (row.camera, row.artist) == (None, None)
    assert len(served(cloud)) == cats
    # ExifTool is still given the head: some files carry a camera outside moov.
    assert cloud.reads() == (["-"] if name == "clip.mp4" else [])
    if name == "clip.mp4":
        assert json.loads(cloud.log.read_text())["bytes"] == HEAD_BYTES
    assert "cloud header reads: 0" in cloud.run("metadata")
    assert len(served(cloud)) == cats


@pytest.mark.parametrize(
    ("case", "fields", "cats", "unfit"),
    [
        ("id3v1-only", ("Art", "Disc"), [HEAD_BYTES, ID3V1_BYTES], False),
        ("cover-after-text", (ARTIST, ALBUM), [HEAD_BYTES], False),
        ("cover-before-text", (None, None), [HEAD_BYTES], True),
        ("album-behind-cover", (None, None), [HEAD_BYTES], True),
        ("tag-ends-with-the-head", (ARTIST, ALBUM), [HEAD_BYTES], False),
        ("broken-small-file", (None, None), [1000], False),
    ],
)
def test_mp3_tags_beyond_the_head(cloud, install_extra, tmp_path, case, fields, cats, unfit):
    install_extra("mutagen")
    v1 = built(tmp_path, _id3v1)[len(MPEG) :]
    if case == "id3v1-only":
        data = MPEG * 70 + v1
    elif case == "tag-ends-with-the-head":
        small = len(_mp3_with_cover(3, False, 0)) - len(MPEG)
        data = _mp3_with_cover(3, False, HEAD_BYTES - small - 200) + MPEG * 70
    elif case == "broken-small-file":
        data = _mp3_with_cover(3, False, BIG)[:1000].replace(b"TPE1", b"ta!b")
    elif case == "album-behind-cover":
        picture = _frame(3, "APIC", b"\0image/jpeg\0\x03\0" + bytes(BIG))
        frames = _text_frame(3, "TPE1", ARTIST) + picture + _text_frame(3, "TALB", ALBUM)
        data = _id3(3, frames) + MPEG + v1
    else:
        # The ID3v1 tag's shorter names must not stand in for the ones behind the cover.
        data = _mp3_with_cover(3, case == "cover-before-text", BIG) + v1
    cloud.cloud("gdrive", {"song.mp3": data})

    out = cloud.run("metadata")

    row = only_row(cloud)
    assert ((row.artist, row.album), row.audio_checked) == (fields, 1)
    assert [n for _, n in served(cloud)] == cats
    assert ("outside the part" in out) == unfit


def test_a_heic_photo_is_not_searched_for_a_moov(cloud):
    heic = box(b"ftyp", b"heic\0\0\0\0mif1heic") + box(b"meta", bytes(3000))
    heic += box(b"free", bytes(HEAD_BYTES)) + box(b"mdat", bytes(MDAT))
    cloud.cloud("gdrive", {"a.heic": heic})

    out = cloud.run("metadata")

    assert only_row(cloud).exif_checked == 1
    assert [n for _, n in served(cloud)] == [HEAD_BYTES]
    assert "outside the part" not in out


@pytest.mark.parametrize("pad", [0, HEAD_BYTES + TAIL_BYTES], ids=["untagged", "does-not-fit"])
def test_an_m4a_named_mp3_gets_only_one_tail(cloud, install_extra, pad):
    install_extra("mutagen")
    cloud.cloud("gdrive", {"song.mp3": fake_movie(mdat=MDAT, pad=pad)})

    cloud.run("metadata")

    assert only_row(cloud).audio_checked == 1
    assert [n for _, n in served(cloud)] == [HEAD_BYTES, TAIL_BYTES]


@pytest.mark.parametrize("make", [_ogg, _wma, _wav, _aiff], ids=["ogg", "wma", "wav", "aiff"])
@pytest.mark.parametrize("big", [True, False], ids=["big", "small"])
def test_music_whose_tags_are_out_of_reach_is_counted(cloud, install_extra, tmp_path, make, big):
    install_extra("mutagen")
    path = tmp_path / f"song.{make.__name__[1:]}"
    make(path)
    if big:
        audio = _mutagen_module("_file").File(path)
        if make in (_wav, _aiff):
            comment = _mutagen_module("id3").COMM(encoding=0, text=["x" * BIG])
            audio.tags.add(comment)
        else:
            audio["comment"] = ["x" * BIG]
        audio.save()
    cloud.cloud("gdrive", {path.name: path.read_bytes()})

    out = cloud.run("metadata")

    row = only_row(cloud)
    assert (row.artist, row.audio_checked) == (None if big else "Art", 1)
    assert ("may hold metadata outside the part" in out) == big


@pytest.mark.parametrize("name", ["song.flac", "song.mp3"])
def test_a_flac_comment_cut_behind_an_id3_tag_is_never_shortened(cloud, install_extra, name):
    install_extra("mutagen")
    fields = [b"ARTIST=Art", b"TRACKNUMBER=12", b"ALBUM=A Very Long Album Title Indeed"]
    comment = struct.pack("<II", 0, len(fields))
    comment += b"".join(struct.pack("<I", len(field)) + field for field in fields)
    front = b"ID3\x04\0\0\0\0\0\x0a" + bytes(10) + b"fLaC"
    front += b"\0" + (34).to_bytes(3, "big") + bytes.fromhex("10001000") + bytes(6)
    front += bytes.fromhex("0ac442f0") + bytes(20)
    pad = HEAD_BYTES - len(front) - 8 - len(comment) + 10
    front += b"\x01" + pad.to_bytes(3, "big") + bytes(pad)
    flac = front + b"\x84" + len(comment).to_bytes(3, "big") + comment
    cloud.cloud("gdrive", {name: flac + bytes(1000)})

    out = cloud.run("metadata")

    row = only_row(cloud)
    assert (row.artist, row.album, row.track, row.audio_checked) == (None, None, None, 1)
    assert ("may hold metadata outside the part" in out) == (name == "song.flac")


def test_a_small_untagged_wav_is_not_counted(cloud, install_extra):
    install_extra("mutagen")
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 8000, 16000, 2, 16)
    body = b"WAVE" + fmt + struct.pack("<4sI", b"data", 200) + bytes(200)
    cloud.cloud("gdrive", {"song.wav": struct.pack("<4sI", b"RIFF", len(body)) + body})

    out = cloud.run("metadata")

    assert only_row(cloud).audio_checked == 1
    assert "outside the part" not in out


def test_each_store_is_listed_once_and_each_file_is_read_once(cloud, install_extra, tmp_path):
    install_extra("mutagen")
    song = built(tmp_path, _mp3)
    cloud.cloud("gdrive", {"a.jpg": photo(1), "b.jpg": photo(2), "song.mp3": song})
    cloud.cloud("box", {"c.jpg": photo(3), "other.mp3": song + b"x"})
    with pytest.MonkeyPatch.context() as patch:
        calls = record_rclone_calls(patch)
        cloud.run("metadata")

    assert len(cloud.rows()) == 5
    assert sorted(c[0] for c in calls) == ["cat"] * 5 + ["lsjson"] * 2
    assert all("-R" in c for c in calls if c[0] == "lsjson")


@pytest.mark.parametrize(
    "case", ["dry-run", "local-only", "mounted", "no-exiftool", "no-mutagen", "broken-mutagen"]
)
def test_nothing_that_cannot_be_read_causes_traffic(
    cloud, install_extra, monkeypatch, tmp_path, case
):
    with_music = case in ("no-mutagen", "broken-mutagen")
    name = "song.mp3" if with_music else "a.jpg"
    data = b"song" if with_music else PARIS
    cloud.cloud("gdrive", {name: data})
    if case == "mounted":
        cloud.drive("ssd", {name: data})
    args = [f"--{case}"] if case in ("dry-run", "local-only") else []

    with monkeypatch.context() as patch:
        if case == "no-exiftool":
            patch.setenv("FAKE_EXIFTOOL_VERSION", "12.37")
        if case == "broken-mutagen":
            install_extra("mutagen")

            def broken(handle, *, max_year):
                raise AudioLibraryError("mutagen could not be loaded: broken")

            patch.setattr(metadata_cloud, "read_audio", broken)
        calls = record_rclone_calls(patch)
        out = cloud.run("metadata", *args)

    assert calls == []
    if case == "no-exiftool":
        assert "Photos and videos not inspected" in out
    if case == "no-mutagen":
        assert "Music tags skipped for 1 item(s)" in out
    if case == "broken-mutagen":
        assert "mutagen could not be loaded" in out
    if case in ("no-exiftool", "no-mutagen", "broken-mutagen"):
        if with_music:
            install_extra("mutagen")
        cloud.run("metadata")
        assert only_row(cloud).exif_checked + only_row(cloud).audio_checked == 1


def test_cloud_bytes_are_never_written_to_disk(cloud, monkeypatch, tmp_path):
    cloud.cloud("gdrive", {"a.jpg": fake_media(TAGS, size=BIG),
                           "clip.mp4": fake_movie(TAGS, mdat=MDAT)})
    temp, cwd = tmp_path / "temp", tmp_path / "cwd"
    temp.mkdir()
    cwd.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.chdir(cwd)
    changed = cwd.stat().st_mtime_ns
    created: list[str] = []
    real_open = os.open

    def spy(path, flags, *args, **kwargs):
        if flags & os.O_CREAT and str(path).startswith(str(temp)):
            created.append(str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)

    cloud.run("metadata")

    assert len(served(cloud)) == 3
    # The listing's anonymous file for rclone's errors. Linux makes it without a name.
    assert len(created) <= 1
    assert list(temp.iterdir()) == [] and list(cwd.iterdir()) == []
    assert cwd.stat().st_mtime_ns == changed
    holding_media = {
        p.relative_to(tmp_path).parts[0]
        for p in tmp_path.rglob("*")
        if p.is_file() and MAGIC in p.read_bytes()
    }
    assert holding_media == {"gdrive"}


def _cat_switch(name):
    return lambda patch: patch.setenv(f"FAKE_RCLONE_CAT_{name}", "bad")


def _tail_raises(error):
    def install(patch):
        read = RcloneCloudStore.read_bytes

        def read_bytes(store, rel, **kwargs):
            if kwargs.get("from_end"):
                raise error("tail refused")
            return read(store, rel, **kwargs)

        patch.setattr(RcloneCloudStore, "read_bytes", read_bytes)

    return install


def _listing_fails(patch):
    listing = RcloneCloudStore._iter_remote

    def fail_for_gdrive(store, **kwargs):
        if store.name == "gdrive":
            raise RuntimeError("rclone failed (1): no network")
        return listing(store, **kwargs)

    patch.setattr(RcloneCloudStore, "_iter_remote", fail_for_gdrive)


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        (_cat_switch("FAIL"), "cat failed (simulated)"),
        (_cat_switch("SHORT"), "got 131,072 bytes instead of 262,144"),
        (_tail_raises(RuntimeError), "tail refused"),
        (_tail_raises(UnsupportedOperation), "tail refused"),
        (_listing_fails, "gdrive: could not be listed: rclone failed (1): no network"),
        (lambda p: p.setenv("FAKE_EXIFTOOL_CRASH", "Pocket 1"), "exiftool stopped unexpectedly"),
    ],
    ids=["cat-fails", "cat-short", "tail-fails", "tail-unsupported", "listing", "exiftool"],
)
def test_a_failed_read_records_nothing_and_succeeds_next_time(cloud, monkeypatch, fault, message):
    bad = fake_movie(TAGS, mdat=MDAT)
    cloud.cloud("gdrive", {"bad.mp4": bad})
    cloud.cloud("box", {"good.jpg": PARIS})

    with monkeypatch.context() as patch:
        fault(patch)
        out = cloud.run("metadata")

    assert message in out and "Read 1 cloud file(s)" in out
    assert list(cloud.rows()) == [key(PARIS)]
    if "listed" not in message:
        assert f"{cloud.root}/gdrive/bad.mp4" in out

    cloud.run("metadata")
    assert cloud.rows()[key(bad)].camera == "Pocket 1"


def test_a_file_that_grew_after_the_listing_is_not_used(cloud, monkeypatch):
    cloud.cloud("gdrive", {"a.jpg": PARIS})
    read = RcloneCloudStore.read_bytes
    monkeypatch.setattr(
        RcloneCloudStore, "read_bytes", lambda store, rel, **kw: read(store, rel, **kw) + b"more"
    )
    assert f"got {len(PARIS) + 4} bytes instead of {len(PARIS)}" in cloud.run("metadata")
    assert cloud.rows() == {}


def test_without_rclone_local_files_are_still_read(cloud, monkeypatch):
    cloud.drive("ssd", {"local.jpg": photo(1)})
    cloud.cloud("gdrive", {"a.jpg": PARIS})
    with monkeypatch.context() as patch:
        patch.setattr("keepone.stores.cloud.rclone_available", lambda: False)
        out = cloud.run("metadata")
    assert "gdrive: could not be listed: rclone is not installed" in out
    assert list(cloud.rows()) == [key(photo(1))]
    cloud.run("metadata")
    assert key(PARIS) in cloud.rows()


def test_an_exiftool_crash_is_retried_without_downloading_again(cloud, monkeypatch):
    cloud.cloud("gdrive", {"a.jpg": PARIS})
    monkeypatch.setenv("FAKE_EXIFTOOL_CRASH_ONCE", str(cloud.root / "crashed"))
    cloud.run("metadata")
    assert (cloud.root / "crashed").exists()
    assert only_row(cloud).camera == "Canon EOS 80D"
    assert len(served(cloud)) == 1


@pytest.mark.parametrize("still_works", [True, False], ids=["bad-files", "bad-exiftool"])
def test_failures_in_a_row_stop_the_run_only_if_exiftool_is_gone(cloud, monkeypatch, still_works):
    # The check asks ExifTool about its own program file, whose path contains "exiftool".
    wanted = "boom" if still_works else "exiftool"
    cloud.cloud("gdrive", {f"{n}.jpg": fake_media({"Model": f"{wanted} {n}"}) for n in range(4)})
    monkeypatch.setenv("FAKE_EXIFTOOL_CRASH", wanted)

    out = cloud.run("metadata", code=0 if still_works else 1)

    assert ("3 files in a row" in out) != still_works
    assert len(served(cloud)) == (4 if still_works else 3)
    assert cloud.rows() == {}


def test_ctrl_c_keeps_finished_cloud_reads(cloud, monkeypatch):
    cloud.cloud("gdrive", {"a.jpg": photo(1), "b.jpg": photo(2)})
    read = metadata_cloud.read_buffer
    asked = []

    def read_one_then_stop(executable, data):
        asked.append(data)
        if len(asked) > 1:
            raise KeyboardInterrupt
        return read(executable, data)

    monkeypatch.setattr(metadata_cloud, "read_buffer", read_one_then_stop)
    with pytest.raises(KeyboardInterrupt):
        cloud.run("metadata")
    assert len(cloud.rows()) == 1


@pytest.mark.parametrize("fault", ["head-fails", "head-short", "tail-short"])
def test_one_content_never_costs_more_than_head_and_tail(cloud, monkeypatch, fault):
    data = fake_movie(TAGS, mdat=MDAT)
    for name in ("first", "second"):
        cloud.cloud(name, {"a.mp4": data, "copy.mp4": data})
    if fault == "tail-short":
        read = RcloneCloudStore.read_bytes

        def read_bytes(store, rel, **kwargs):
            answer = read(store, rel, **kwargs)
            return answer[:-1] if kwargs.get("from_end") else answer

        monkeypatch.setattr(RcloneCloudStore, "read_bytes", read_bytes)
    else:
        switch = "FAIL" if fault == "head-fails" else "SHORT"
        monkeypatch.setenv(f"FAKE_RCLONE_CAT_{switch}", "mp4")

    cloud.run("metadata")

    assert cloud.rows() == {}
    assert {path for path, _ in served(cloud)} == {"first/a.mp4"}
    assert sum(n for _, n in served(cloud)) <= HEAD_BYTES + TAIL_BYTES


def _longer(path):
    path.write_bytes(path.read_bytes() + b" ")
    os.utime(path, (1_500_000_000, 1_500_000_000))


def _same_size(path):
    path.write_bytes(bytes(path.stat().st_size))
    os.utime(path, (1_500_000_000, 1_500_000_000))


def _marker(name, content):
    return lambda path: write(path.parent, f".fake-rclone-{name}", content)


def _no_such_hash(path):
    """The provider now reports only a hash of another kind than the Content Key's."""
    _marker("hashes", b"quickxor")(path)


def _no_such_hash_longer(path):
    _no_such_hash(path)
    _longer(path)


def _no_such_hash_newer(path):
    _no_such_hash(path)
    os.utime(path, (1_600_000_000, 1_600_000_000))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_longer, "changed since scan, rescan this store"),
        (_same_size, "changed since scan, rescan this store"),
        (_no_such_hash_newer, "changed since scan, rescan this store"),
        (_no_such_hash_longer, "changed since scan, rescan this store"),
        (_no_such_hash, None),
        (_marker("duplicates", b"a.jpg"), "duplicate cloud filename 'a.jpg'"),
        (Path.unlink, "not found, rescan this store"),
    ],
    ids=["size", "hash", "no-hash-newer", "no-hash-longer", "no-hash-same-time", "duplicate", "deleted"],
)
def test_only_the_scanned_file_is_read_and_else_the_next_copy(cloud, change, message):
    cloud.cloud("first", {"a.jpg": PARIS})
    cloud.cloud("second", {"a.jpg": PARIS})
    change(cloud.root / "first" / "a.jpg")

    out = cloud.run("metadata")

    used = "first" if message is None else "second"
    assert [path for path, _ in served(cloud)] == [f"{used}/a.jpg"]
    assert only_row(cloud).camera == "Canon EOS 80D"
    assert message is None or f"{cloud.root}/first/a.jpg: {message}" in out


def test_a_cloud_read_that_finds_less_keeps_what_a_local_read_found(
    cloud, install_extra, tmp_path
):
    install_extra("mutagen")
    movie = fake_movie(
        {**TAGS, "GPSLatitude": 1.0, "GPSLongitude": 2.0}, mdat=MDAT, pad=HEAD_BYTES + TAIL_BYTES
    )
    song = _mp3_with_cover(3, True, BIG)
    files = {"clip.mp4": movie, "song.mp3": song}
    cloud.drive("ssd", files)
    cloud.cloud("gdrive", files)
    cloud.run("metadata")
    cloud.save(replace(cloud.rows()[key(movie)], location="Home", geo_checked=1, exif_checked=7))
    before = cloud.rows()
    assert (before[key(song)].artist, before[key(movie)].camera) == (ARTIST, "Pocket 1")
    (cloud.root / "ssd").rename(cloud.root / "unplugged")

    out = cloud.run("metadata", "--refresh")

    assert "Read 2 cloud file(s)" in out
    after = cloud.rows()
    for content in (movie, song):
        assert replace(after[key(content)], updated_at=0) == replace(
            before[key(content)], updated_at=0
        )


def test_a_cloud_read_replaces_what_it_finds_and_only_that(cloud):
    data = fake_media({"Model": "New", "GPSLatitude": 3.0, "GPSLongitude": 4.0})
    cloud.cloud("gdrive", {"a.jpg": data})
    old = MediaMetadata(
        key(data), taken_year=1999, taken_month=1, taken_at="1999-01-02T03:04:05", camera="Old",
        gps_lat=1.0, gps_lon=2.0, location="Home", geo_checked=1, exif_checked=1,
    )
    cloud.save(old)

    cloud.run("metadata", "--refresh")

    row = only_row(cloud)
    assert replace(row, updated_at=0) == replace(
        old, camera="New", gps_lat=3.0, gps_lon=4.0, location=None, geo_checked=0
    )


@pytest.mark.parametrize("answers", [False, True], ids=["gone", "still-answers"])
def test_a_store_that_stops_answering_is_dropped(cloud, monkeypatch, answers):
    cloud.cloud("gdrive", {f"bad{n}.jpg": photo(n) for n in range(5)})
    cloud.cloud("box", {"a.jpg": photo(7), "b.jpg": photo(8)})
    monkeypatch.setenv("FAKE_RCLONE_CAT_FAIL", "bad")
    monkeypatch.setattr(RcloneCloudStore, "is_available", lambda store: answers)

    out = cloud.run("metadata")

    tried = [path for path, _ in served(cloud) if path.startswith("gdrive/")]
    assert len(tried) == (5 if answers else 3)
    assert out.count("gdrive: stopped answering") == (0 if answers else 1)
    assert set(cloud.rows()) == {key(photo(7)), key(photo(8))}


def test_only_failures_in_a_row_count_against_a_store(cloud, monkeypatch):
    names = ["bad1.jpg", "bad2.jpg", "good1.jpg", "bad3.jpg", "bad4.jpg", "good2.jpg"]
    cloud.cloud("gdrive", {name: photo(n) for n, name in enumerate(names)})
    monkeypatch.setenv("FAKE_RCLONE_CAT_FAIL", "bad")
    monkeypatch.setattr(RcloneCloudStore, "is_available", lambda store: False)
    read_cloud = metadata_cloud.read_cloud

    def in_name_order(catalog, items, *args, **kwargs):
        ordered = sorted(items, key=lambda item: names.index(item.copies[0].rel_path))
        read_cloud(catalog, ordered, *args, **kwargs)

    monkeypatch.setattr("keepone.cli.read_cloud", in_name_order)

    out = cloud.run("metadata")

    assert "stopped answering" not in out
    assert set(cloud.rows()) == {key(photo(2)), key(photo(5))}


@pytest.mark.parametrize("readable", [True, False], ids=["read", "failed"])
def test_a_camera_in_a_cloud_video_makes_it_a_home_video(
    cloud, install_extra, monkeypatch, readable
):
    install_extra("guessit")
    data = fake_media(TAGS)
    cloud.cloud("gdrive", {"Example.Movie.1942.1080p.mkv": data})
    if not readable:
        monkeypatch.setenv("FAKE_RCLONE_CAT_FAIL", "mkv")

    cloud.run("metadata")
    cloud.run("tags", "auto")

    assert facets(cloud, data)["video_type"] == ("home" if readable else "movie")
    assert only_row(cloud).exif_checked == int(readable)


@pytest.fixture
def real_remote(tmp_path, monkeypatch) -> Path:
    """A folder behind a real rclone remote, with a throwaway config."""
    config = tmp_path / "rclone.conf"
    config.write_text("[localtest]\ntype = local\n", encoding="utf-8")
    monkeypatch.setenv("RCLONE_CONFIG", str(config))
    monkeypatch.delenv("RCLONE_CONFIG_PASS", raising=False)
    remote = tmp_path / "remote"
    remote.mkdir()
    return remote


def _scan_real_remote(env, remote: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        write(remote, rel, data, 1_500_000_000)
    env.run("add-store", "cloud", f"localtest:{remote}", "--provider", "rclone")
    env.run("scan", "cloud")


@pytest.mark.real_rclone
@pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone is not installed on PATH")
def test_real_rclone_reads_a_photo_and_a_movie(env, real_remote):
    picture, movie = fake_media(TAGS, size=BIG), fake_movie({"Model": "Pocket 2"}, mdat=MDAT)
    _scan_real_remote(env, real_remote, {"a.jpg": picture, "sub/clip.mp4": movie})

    out = env.run("metadata")

    assert "Read 2 cloud file(s), 768.0 KB downloaded" in out
    rows = {k: r.camera for k, r in env.rows().items()}
    assert rows == {key(picture): "Pocket 1", key(movie): "Pocket 2"}


# This needs both programs. CI's real-tool jobs have only one each and fail on a skip, so the
# test carries neither marker: it runs where both happen to be installed.
@pytest.mark.skipif(
    shutil.which("rclone") is None or shutil.which("exiftool") is None,
    reason="needs both rclone and exiftool",
)
def test_real_rclone_and_exiftool_read_a_photo_and_a_movie(
    tmp_path, capsys, monkeypatch, real_remote
):
    env = Env(tmp_path, capsys)
    picture = tagged_jpeg(tmp_path / "made.jpg", "-Model=Snapshooter 5000").read_bytes()
    assert picture.startswith(TINY_JPEG[:2])
    movie = FTYP + box(b"mdat", bytes(MDAT)) + moov(CREATED)
    _scan_real_remote(env, real_remote, {"a.jpg": picture, "clip.mp4": movie})

    env.run("metadata")

    rows = env.rows()
    assert rows[key(picture)].camera == "Snapshooter 5000"
    assert rows[key(movie)].taken_year == CREATED.year
