import os

import pytest
from conftest import write

from keepone.cli import main
from keepone.cloud import import_rclone
from keepone.cloudmaster import consolidate_to_remote, restore_from_remote, verify_remote
from keepone.matching import find_groups
from keepone.planner import build_plan
from keepone.scanner import hash_store, scan_store


@pytest.fixture
def setup(catalog, drives, tmp_path, fake_rclone):
    """ssd + hdd drives, a Google-like cloud whose 'KeepOne' folder is the Master."""
    cloud = tmp_path / "gcloud"
    (cloud / "KeepOne").mkdir(parents=True)
    write(cloud, "My Drive stuff/old.pdf", b"pdf bytes" * 50)
    ssd = catalog.add_store("ssd", str(drives["ssd"]), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(drives["hdd"]), provider="hdd", priority=10)
    gdrive = catalog.add_store("gdrive", str(cloud), provider="rclone", priority=5)
    master = catalog.add_store("master", str(cloud / "KeepOne"), provider="rclone", priority=100)
    for s in (ssd, hdd):
        scan_store(catalog, s)
    import_rclone(catalog, gdrive)
    import_rclone(catalog, master)
    for s in (ssd, hdd):
        hash_store(catalog, s, all_files=True)
    return catalog, ssd, hdd, gdrive, master, cloud, drives


def master_files(cloud):
    root = cloud / "KeepOne"
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_upload_everything_once_and_verify(setup):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    r1 = consolidate_to_remote(catalog, ssd, master)
    assert r1.complete and len(r1.verified) == 4
    r2 = consolidate_to_remote(catalog, hdd, master)
    assert r2.complete
    # hdd's photo and song copies are already in the Master (same content, other names)
    assert sorted(dest for _, dest in r2.planned) == ["hdd/empty1.txt", "hdd/empty2.txt", "hdd/old/same_size_different.bin"]
    assert (cloud / "KeepOne/ssd/Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    # running again uploads nothing
    assert consolidate_to_remote(catalog, ssd, master).planned == []
    assert consolidate_to_remote(catalog, hdd, master).planned == []


def test_master_folder_is_not_double_counted_inside_gdrive(setup):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    consolidate_to_remote(catalog, ssd, master)
    import_rclone(catalog, gdrive)
    assert all(not r["rel_path"].startswith("KeepOne/") for r in catalog.files(gdrive.id))


def test_cloud_to_cloud_without_shared_hash_uses_byte_check(setup, tmp_path):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    od_root = tmp_path / "onedrive"
    write(od_root, ".fake-rclone-hashes", b"quickxor")
    write(od_root, "Camera Roll/only-here.jpg", os.urandom(4000))
    onedrive = catalog.add_store("onedrive", str(od_root), provider="rclone")
    import_rclone(catalog, onedrive)
    assert [r["md5"] for r in catalog.files(onedrive.id)] == [None]
    res = consolidate_to_remote(catalog, onedrive, master)
    assert res.complete and res.verified == ["onedrive/Camera Roll/only-here.jpg"]
    # the proven-identical Master copy now carries the quickxor -> nothing to redo
    assert consolidate_to_remote(catalog, onedrive, master).planned == []
    assert find_groups(catalog)  # onedrive file and master copy are linked


def test_corrupted_upload_is_reported(setup, fake_rclone):
    catalog, ssd, *_ = setup
    master = catalog.store("master")
    fake_rclone.setenv("FAKE_RCLONE_CORRUPT", "song.mp3")
    res = consolidate_to_remote(catalog, ssd, master)
    assert not res.complete
    assert res.failed == [("ssd/Music/song.mp3", "hash mismatch after upload")]


def test_interrupted_upload_resumes(setup, fake_rclone):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    fake_rclone.setenv("FAKE_RCLONE_FAIL_AFTER", "2")
    res = consolidate_to_remote(catalog, ssd, master)
    assert not res.complete and len(res.verified) == 2 and res.rclone_warnings
    fake_rclone.delenv("FAKE_RCLONE_FAIL_AFTER")
    res = consolidate_to_remote(catalog, ssd, master)
    assert res.complete and len(res.planned) == 2
    assert len(master_files(cloud)) == 4


def test_name_clash_never_overwrites(setup):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    write(cloud, "KeepOne/ssd/Docs/taxes.txt", b"a different file that is already in the Master")
    res = consolidate_to_remote(catalog, ssd, master)
    assert res.complete
    assert (cloud / "KeepOne/ssd/Docs/taxes.txt").read_bytes().startswith(b"a different file")
    assert (cloud / "KeepOne/ssd/Docs/taxes (2).txt").read_bytes() == drives["doc"]


def test_free_space_check(setup, fake_rclone):
    catalog, ssd, *_ = setup
    fake_rclone.setenv("FAKE_RCLONE_FREE", "1000")
    with pytest.raises(RuntimeError, match="free"):
        consolidate_to_remote(catalog, ssd, catalog.store("master"))
    assert consolidate_to_remote(catalog, ssd, catalog.store("master"), force=True).complete


def test_dry_run_uploads_nothing(setup):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    res = consolidate_to_remote(catalog, ssd, master, dry_run=True)
    assert len(res.planned) == 4 and master_files(cloud) == []


def test_unhashed_files_are_not_uploaded_blindly(catalog, tmp_path, fake_rclone):
    root = tmp_path / "d"
    write(root, "a.bin", b"x" * 10)
    (tmp_path / "cloud").mkdir()
    d = catalog.add_store("d", str(root), provider="ssd")
    m = catalog.add_store("m", str(tmp_path / "cloud"), provider="rclone", priority=100)
    scan_store(catalog, d)
    res = consolidate_to_remote(catalog, d, m)
    assert res.not_hashed == 1 and res.planned == []


def test_master_is_protected_from_cleanup(setup):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    consolidate_to_remote(catalog, ssd, master)
    rows = build_plan(find_groups(catalog), include_cloud=True)
    assert not [r for r in rows if r.member.store.name == "master" and r.action != "keep"]


def test_restore_onto_wiped_drive(setup, tmp_path):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    consolidate_to_remote(catalog, ssd, master)
    consolidate_to_remote(catalog, hdd, master)
    new = tmp_path / "SSD-wiped"
    new.mkdir()
    target = catalog.add_store("ssd-new", str(new), provider="ssd", priority=50)
    res = restore_from_remote(catalog, master, target, subdir="Library")
    assert not res.failed and res.verified == res.files == 7
    assert (new / "Library/ssd/Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    assert (new / "Library/hdd/empty1.txt").read_bytes() == b""


def test_restore_part_and_detect_corruption(setup, tmp_path, fake_rclone):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    consolidate_to_remote(catalog, ssd, master)
    new = tmp_path / "HDD-wiped"
    new.mkdir()
    target = catalog.add_store("hdd-new", str(new), provider="hdd")
    fake_rclone.setenv("FAKE_RCLONE_CORRUPT", "IMG_0001")
    res = restore_from_remote(catalog, master, target, only="ssd/Photos")
    assert res.files == 1 and res.failed == [("ssd/Photos/2009/IMG_0001.jpg", "content differs from the Master")]
    assert not (new / "ssd/Music").exists()


def test_restore_refuses_when_drive_too_small(setup, tmp_path, monkeypatch):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    consolidate_to_remote(catalog, ssd, master)
    new = tmp_path / "small"
    new.mkdir()
    target = catalog.add_store("small", str(new), provider="ssd")
    import shutil
    from collections import namedtuple

    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100, 90, 10))
    with pytest.raises(RuntimeError, match="--only"):
        restore_from_remote(catalog, master, target)


def test_verify_remote_detects_changes(setup):
    catalog, ssd, hdd, gdrive, master, cloud, drives = setup
    consolidate_to_remote(catalog, ssd, master)
    (cloud / "KeepOne/ssd/Music/song.mp3").write_bytes(b"\0" * 30_000)  # same size, damaged
    (cloud / "KeepOne/ssd/Docs/taxes.txt").unlink()
    r = verify_remote(catalog, master)
    assert r.changed == ["ssd/Music/song.mp3"] and r.missing == ["ssd/Docs/taxes.txt"] and r.ok == 2


def test_cli_cloud_consolidate_and_restore(drives, tmp_path, fake_rclone, capsys):
    db = str(tmp_path / "cat.db")
    def run(*a):
        return main(["--catalog", db, *a])
    cloud = tmp_path / "cloud"
    cloud.mkdir()
    run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd", "--priority", "20")
    run("add-store", "master", str(cloud), "--provider", "rclone", "--priority", "100")
    run("scan", "ssd")
    assert run("scan", "master") == 0
    run("hash", "ssd", "--all")
    assert run("hash", "master") == 0
    assert "does not support local hashing" in capsys.readouterr().out
    assert run("consolidate", "--from", "ssd", "--to", "master", "--dry-run") == 0
    assert not any(cloud.iterdir())
    assert run("consolidate", "--from", "ssd", "--to", "master") == 0
    assert "Verified in the Master: 4 of 4" in capsys.readouterr().out
    new = tmp_path / "new"
    new.mkdir()
    run("add-store", "new", str(new), "--provider", "ssd")
    assert run("restore", "--from", "master", "--to", "new") == 0
    assert "Verified on new: 4" in capsys.readouterr().out
    assert run("verify", "master") == 0
    fake_rclone.setenv("FAKE_RCLONE_FREE", "10")
    assert run("consolidate", "--from", "ssd", "--to", "master") == 0  # nothing left to upload
