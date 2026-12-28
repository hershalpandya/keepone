import base64
import hashlib
import io
import os
import subprocess

import pytest
from conftest import FailingPopen, lsjson, write

from keepone.cloud import import_entries, iter_lsjson, parse_lsjson_stat, parse_modtime
from keepone.matching import find_groups, unresolved_candidates
from keepone.quickxor import QuickXorHash
from keepone.report import build_report
from keepone.scanner import hash_store, scan_store
from keepone.stores.cloud import RcloneCloudStore


def test_iter_lsjson_line_and_pretty_formats():
    entries = [{"Path": "a", "Size": 1}, {"Path": "b, c", "Size": 2}]
    assert list(iter_lsjson(io.StringIO(lsjson(entries)))) == entries
    pretty = '[\n  {\n    "Path": "a",\n    "Size": 1\n  },\n  {\n    "Path": "b",\n    "Size": 2\n  }\n]'
    assert [e["Path"] for e in iter_lsjson(io.StringIO(pretty))] == ["a", "b"]
    assert list(iter_lsjson(io.StringIO("[]"))) == []
    assert list(iter_lsjson(io.StringIO("[\n]\n"))) == []


def test_iter_lsjson_rejects_single_object():
    with pytest.raises(ValueError, match="expected a JSON array"):
        list(iter_lsjson(io.StringIO('{"Path":"a","Size":1,"IsDir":false}')))


def test_parse_lsjson_stat():
    file_obj = {"Path": "a.txt", "Name": "a.txt", "Size": 12, "IsDir": False}
    dir_obj = {"Path": "folder", "Name": "folder", "Size": -1, "IsDir": True}
    assert (
        parse_lsjson_stat('{"Path":"a.txt","Name":"a.txt","Size":12,"IsDir":false}\n')
        == file_obj
    )
    assert (
        parse_lsjson_stat('  {"Path":"folder","Name":"folder","Size":-1,"IsDir":true}  ')
        == dir_obj
    )
    assert parse_lsjson_stat("") is None
    assert parse_lsjson_stat("   \n\t ") is None
    assert parse_lsjson_stat("null") is None
    assert parse_lsjson_stat("  null\n") is None

    for bad in ("[]", '[{"Path":"a"}]', '"hello"', "42", "true", "{not valid json"):
        with pytest.raises(ValueError):
            parse_lsjson_stat(bad)


def test_parse_modtime_nanoseconds():
    assert parse_modtime("2017-05-31T16:15:57.034468261+01:00") == parse_modtime("2017-05-31T15:15:57.034468Z")
    assert parse_modtime(None) is None and parse_modtime("garbage") is None


def _cloud_world(catalog, tmp_path, drives):
    photo, song = drives["photo"], drives["song"]
    ssd = catalog.add_store("ssd", str(drives["ssd"]), provider="ssd", priority=20)
    g = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=5)
    o = catalog.add_store("onedrive", "onedrive:", provider="onedrive", priority=5)
    cloud_only = os.urandom(777)
    import_entries(catalog, g, [
        {"Path": "Pictures/IMG_0001.jpg", "Size": len(photo), "ModTime": "2015-01-01T00:00:00Z",
         "Hashes": {"md5": hashlib.md5(photo).hexdigest()}},
        {"Path": "Shared/Budget", "Size": -1, "Hashes": {}},  # Google Sheet
        {"Path": "only-in-google.bin", "Size": 777, "Hashes": {"md5": hashlib.md5(cloud_only).hexdigest()}},
        {"Path": "folder", "IsDir": True},
    ])
    import_entries(catalog, o, [
        {"Path": "Music/song.mp3", "Size": len(song),
         "Hashes": {"quickxor": base64.b64encode(QuickXorHash(song).digest()).decode()}},  # Graph style
        {"Path": "Camera Roll/IMG_0001.jpg", "Size": len(photo),
         "Hashes": {"quickxor": QuickXorHash(photo).hexdigest()}},  # rclone style hex
        {"Path": "only-in-onedrive.bin", "Size": 777, "Hashes": {"quickxor": QuickXorHash(cloud_only).hexdigest()}},
    ])
    scan_store(catalog, ssd)
    hash_store(catalog, ssd)
    return ssd, g, o


def test_local_file_bridges_google_md5_and_onedrive_quickxor(catalog, tmp_path, drives):
    _cloud_world(catalog, tmp_path, drives)
    groups = {frozenset(m.display for m in gr.members) for gr in find_groups(catalog)}
    assert frozenset({
        str(drives["ssd"] / "Photos/2009/IMG_0001.jpg"),
        "gdrive:Pictures/IMG_0001.jpg",
        "onedrive:Camera Roll/IMG_0001.jpg",
    }) in groups
    assert frozenset({str(drives["ssd"] / "Music/song.mp3"), "onedrive:Music/song.mp3"}) in groups


def test_cloud_only_pairs_reported_as_unresolved(catalog, tmp_path, drives):
    _cloud_world(catalog, tmp_path, drives)
    pairs = {frozenset((a.display, b.display)) for a, b in unresolved_candidates(catalog)}
    assert frozenset(("gdrive:only-in-google.bin", "onedrive:only-in-onedrive.bin")) in pairs
    report = build_report(catalog, cloud_only=True)
    assert "Cloud files without any hash (e.g. Google Docs): 1" in report
    assert "gdrive:only-in-google.bin" in report
    assert "gdrive:Pictures/IMG_0001.jpg" not in report.split("ONLY in the cloud")[1]


def test_import_from_saved_json_and_missing_detection(catalog, tmp_path):
    g = catalog.add_store("gdrive", "gdrive:", provider="rclone")
    f = tmp_path / "g.json"
    f.write_text(lsjson([{"Path": "a.txt", "Size": 3, "Hashes": {"md5": "A" * 32}},
                         {"Path": "b.txt", "Size": 3, "Hashes": {"md5": "b" * 32}}]))
    st = scan_store(catalog, g, json_file=f)
    assert st.files == 2
    assert {r["md5"] for r in catalog.files(g.id)} == {"a" * 32, "b" * 32}  # lowercased
    f.write_text(lsjson([{"Path": "a.txt", "Size": 3, "Hashes": {"md5": "a" * 32}}]))
    st = scan_store(catalog, g, json_file=f)
    assert st.missing == 1 and [r["rel_path"] for r in catalog.files(g.id)] == ["a.txt"]


def test_scan_store_cloud_json_and_failed_rclone(catalog, tmp_path, monkeypatch):
    import pytest

    g = catalog.add_store("gdrive", "gdrive:", provider="gdrive")
    f = tmp_path / "g.json"
    f.write_text(
        lsjson(
            [
                {"Path": "a.txt", "Size": 3, "Hashes": {"md5": "A" * 32}},
                {"Path": "doc.gdoc", "Size": -1, "Hashes": {}},
                {"Path": "folder", "IsDir": True},
            ]
        )
    )
    st = scan_store(catalog, g, json_file=f)
    assert st.files == 2
    assert st.unhashable == 1
    assert st.skipped == 1
    assert st.bytes == 3
    by_path = {r["rel_path"]: r for r in catalog.files(g.id)}
    assert by_path["a.txt"]["md5"] == "a" * 32
    assert by_path["doc.gdoc"]["size"] == -1

    # Local store rejects --json
    local_root = tmp_path / "local"
    local_root.mkdir()
    local = catalog.add_store("ssd", str(local_root), provider="ssd")
    with pytest.raises(ValueError, match="does not accept --json"):
        scan_store(catalog, local, json_file=f)

    # Failed remote rclone raises and marks nothing missing
    monkeypatch.setattr(
        "keepone.stores.cloud.RcloneCloudStore.is_available", lambda self: True
    )
    fake = tmp_path / "bin" / "rclone"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho '['\necho 'auth expired' >&2\nexit 3\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(RuntimeError, match="auth expired"):
        scan_store(catalog, g)
    assert sorted(r["rel_path"] for r in catalog.files(g.id)) == ["a.txt", "doc.gdoc"]


def test_import_entries_duplicate_paths_keep_first_and_suppress_mark_missing(catalog):
    g = catalog.add_store("gdrive", "gdrive:", provider="gdrive")
    catalog.upsert_file(g.id, "gone.txt", 5, 1.0, hashes={"md5": "0" * 32}, seen_at=1.0)
    catalog.commit()

    stats = import_entries(
        catalog,
        g,
        [
            {"Path": "dup.txt", "Size": 10, "Hashes": {"md5": "a" * 32}},
            {"Path": "dup.txt", "Size": 20, "Hashes": {"md5": "b" * 32}},
            {"Path": "dup.txt", "Size": 30, "Hashes": {"md5": "c" * 32}},
            {"Path": "ok.txt", "Size": 4, "Hashes": {"md5": "d" * 32}},
        ],
    )
    assert stats.files == 2
    assert stats.missing == 0
    assert len(stats.errors) == 1
    assert "dup.txt" in stats.errors[0] and "rclone dedupe" in stats.errors[0]
    by_path = {r["rel_path"]: r for r in catalog.files(g.id)}
    assert sorted(by_path) == ["dup.txt", "gone.txt", "ok.txt"]
    assert by_path["dup.txt"]["size"] == 10
    assert by_path["dup.txt"]["md5"] == "a" * 32


def test_scan_store_duplicate_paths_json_and_remote_suppress_mark_missing(
    catalog, tmp_path, fake_rclone, monkeypatch
):
    # Part A: --json dump with duplicate path keeps first and suppresses mark_missing
    g_json = catalog.add_store("gdrive-json", "gdrive:", provider="gdrive")
    catalog.upsert_file(g_json.id, "gone.txt", 5, 1.0, hashes={"md5": "0" * 32}, seen_at=1.0)
    catalog.commit()
    dump = tmp_path / "dup.json"
    dump.write_text(
        lsjson(
            [
                {"Path": "dup.txt", "Size": 10, "Hashes": {"md5": "a" * 32}},
                {"Path": "dup.txt", "Size": 20, "Hashes": {"md5": "b" * 32}},
                {"Path": "dup.txt", "Size": 30, "Hashes": {"md5": "c" * 32}},
                {"Path": "ok.txt", "Size": 4, "Hashes": {"md5": "d" * 32}},
            ]
        )
    )
    store_json = catalog.open_store(g_json.name)
    assert isinstance(store_json, RcloneCloudStore)
    st = scan_store(catalog, store_json, json_file=dump)
    assert st.files == 2
    assert st.missing == 0
    assert st.duplicate_paths == frozenset({"dup.txt"})
    assert store_json.duplicate_paths == frozenset({"dup.txt"})
    assert len(st.errors) == 1
    assert "dup.txt" in st.errors[0] and "rclone dedupe" in st.errors[0]
    by_path = {r["rel_path"]: r for r in catalog.files(g_json.id)}
    assert sorted(by_path) == ["dup.txt", "gone.txt", "ok.txt"]
    assert by_path["dup.txt"]["size"] == 10
    assert by_path["dup.txt"]["md5"] == "a" * 32

    # Part B: live remote duplicate detection via fake_rclone
    cloud_root = tmp_path / "cloud"
    write(cloud_root, "dup.txt", b"first-copy")
    write(cloud_root, "ok.txt", b"ok")
    dup_marker = cloud_root / ".fake-rclone-duplicates"
    dup_marker.write_text("dup.txt\n")
    rec = catalog.add_store("gdrive-remote", str(cloud_root), provider="gdrive")
    catalog.upsert_file(rec.id, "gone.txt", 5, 1.0, hashes={"md5": "0" * 32}, seen_at=1.0)
    catalog.commit()

    store = catalog.open_store(rec.name)
    assert isinstance(store, RcloneCloudStore)
    st = scan_store(catalog, store)
    assert st.missing == 0
    assert "gone.txt" in {r["rel_path"] for r in catalog.files(rec.id)}
    assert store.duplicate_paths == frozenset({"dup.txt"})
    assert len(st.errors) == 1
    assert "dup.txt" in st.errors[0] and "rclone dedupe" in st.errors[0]

    # Failed subsequent list_entries preserves previously observed duplicate_paths
    dup_marker.unlink()

    with monkeypatch.context() as mp:
        mp.setattr(
            subprocess,
            "Popen",
            lambda args, *, stderr=None, **_kw: FailingPopen(
                args, returncode=3, stdout="[]\n", stderr_msg="auth expired\n", stderr=stderr
            ),
        )
        with pytest.raises(RuntimeError, match="auth expired"):
            list(store.list_entries())
    assert store.duplicate_paths == frozenset({"dup.txt"})

    # Rescanning cleanly after removing the duplicate clears duplicate_paths
    st = scan_store(catalog, store)
    assert st.errors == []
    assert store.duplicate_paths == frozenset()
