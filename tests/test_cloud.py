import base64
import hashlib
import io
import os

from conftest import lsjson

from keepone.cloud import import_entries, iter_lsjson, parse_lsjson_stat, parse_modtime
from keepone.matching import find_groups, unresolved_candidates
from keepone.quickxor import QuickXorHash
from keepone.report import build_report
from keepone.scanner import hash_store, scan_store


def test_iter_lsjson_line_and_pretty_formats():
    entries = [{"Path": "a", "Size": 1}, {"Path": "b, c", "Size": 2}]
    assert list(iter_lsjson(io.StringIO(lsjson(entries)))) == entries
    pretty = '[\n  {\n    "Path": "a",\n    "Size": 1\n  },\n  {\n    "Path": "b",\n    "Size": 2\n  }\n]'
    assert [e["Path"] for e in iter_lsjson(io.StringIO(pretty))] == ["a", "b"]
    assert list(iter_lsjson(io.StringIO("[]"))) == []
    assert list(iter_lsjson(io.StringIO("[\n]\n"))) == []


def test_iter_lsjson_rejects_single_object():
    import pytest

    with pytest.raises(ValueError, match="expected a JSON array"):
        list(iter_lsjson(io.StringIO('{"Path":"a","Size":1,"IsDir":false}')))


def test_parse_lsjson_stat():
    import pytest

    file_obj = {"Path": "a.txt", "Name": "a.txt", "Size": 12, "IsDir": False}
    dir_obj = {"Path": "folder", "Name": "folder", "Size": -1, "IsDir": True}
    assert parse_lsjson_stat('{"Path":"a.txt","Name":"a.txt","Size":12,"IsDir":false}\n') == file_obj
    assert parse_lsjson_stat('  {"Path":"folder","Name":"folder","Size":-1,"IsDir":true}  ') == dir_obj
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
