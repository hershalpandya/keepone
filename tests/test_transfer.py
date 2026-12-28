import os
import shutil
from collections import namedtuple

import pytest
from conftest import write

from keepone.matching import find_groups
from keepone.planner import build_plan
from keepone.scanner import hash_store, scan_store
from keepone.stores import UnsupportedOperation, VolumeInfo, VolumeInspector, create_store
from keepone.stores.local import LocalDiskStore
from keepone.transfer import Transfer, compare_hashes, parse_byte_size

Usage = namedtuple("Usage", "total used free")


class _FixtureInspector(VolumeInspector):
    def __init__(self, mapping):
        self._mapping = {p.resolve(): info for p, info in mapping.items()}

    def inspect(self, path):
        return self._mapping.get(path.resolve())


@pytest.fixture
def local_setup(catalog, drives, tmp_path):
    """ssd + hdd drives plus a local HDD master folder."""
    master_root = tmp_path / "Master"
    master_root.mkdir()
    ssd = catalog.add_store("ssd", str(drives["ssd"]), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(drives["hdd"]), provider="hdd", priority=10)
    master = catalog.add_store("master", str(master_root), provider="hdd", priority=100)
    for s in (ssd, hdd, master):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)
    return catalog, ssd, hdd, master, master_root, drives


@pytest.fixture
def cloud_setup(catalog, drives, tmp_path, fake_rclone):
    """ssd + hdd drives, a Google-like cloud whose 'KeepOne' folder is the Master."""
    cloud = tmp_path / "gcloud"
    (cloud / "KeepOne").mkdir(parents=True)
    write(cloud, "My Drive stuff/old.pdf", b"pdf bytes" * 50)
    ssd = catalog.add_store("ssd", str(drives["ssd"]), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(drives["hdd"]), provider="hdd", priority=10)
    gdrive = catalog.add_store("gdrive", str(cloud), provider="gdrive", priority=5)
    master = catalog.add_store("master", str(cloud / "KeepOne"), provider="gdrive", priority=100)
    for s in (ssd, hdd, gdrive, master):
        scan_store(catalog, s)
    for s in (ssd, hdd):
        hash_store(catalog, s, all_files=True)
    return catalog, ssd, hdd, gdrive, master, cloud, drives


def master_files(cloud):
    root = cloud / "KeepOne"
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# parse_byte_size & compare_hashes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("0", 0),
        ("100", 100),
        ("10b", 10),
        ("10K", 10 * 1024),
        ("10kib", 10 * 1024),
        ("10KB", 10 * 1024),
        ("1.5M", int(1.5 * 1024**2)),
        ("2GiB", 2 * 1024**3),
        ("700g", 700 * 1024**3),
        ("1T", 1024**4),
        ("1PB", 1024**5),
        ("  42 MiB  ", 42 * 1024**2),
    ],
)
def test_parse_byte_size_valid(spec, expected):
    assert parse_byte_size(spec) == expected


@pytest.mark.parametrize("spec", ["", "   ", "-10", "-1G", "abc", "10Z", "10 Mi", "1.2.3M"])
def test_parse_byte_size_invalid(spec):
    with pytest.raises(ValueError, match="invalid byte size"):
        parse_byte_size(spec)


def test_compare_hashes_cases(catalog, tmp_path):
    assert compare_hashes({"sha256": "a", "md5": "b"}, {"sha256": "a", "md5": "b"}) is True
    assert compare_hashes({"sha256": "a", "md5": "b"}, {"sha256": "a", "md5": "c"}) is False
    assert compare_hashes({"sha256": "a"}, {"sha256": "a", "md5": "b"}) is True
    assert compare_hashes({"quickxor": "q1"}, {"md5": "m1", "sha256": "s1"}) is None
    assert compare_hashes({"sha256": None, "md5": ""}, {"sha256": "a"}) is None
    assert compare_hashes({}, {}) is None

    # sqlite3.Row support
    root = tmp_path / "r"
    write(root, "f.txt", b"hello")
    s = catalog.add_store("s", str(root), provider="ssd")
    scan_store(catalog, s)
    hash_store(catalog, s, all_files=True)
    row = next(catalog.files(s.id))
    assert compare_hashes(row, {"sha256": row["sha256"]}) is True
    assert compare_hashes(row, {"sha256": "0" * 64}) is False
    assert compare_hashes(row, {}) is None


# ---------------------------------------------------------------------------
# consolidate: Local -> Local (SSDStore -> HDDStore)
# ---------------------------------------------------------------------------


def test_consolidate_local_to_local_dedups_and_is_idempotent(local_setup):
    catalog, ssd, hdd, master, master_root, drives = local_setup
    tx = Transfer(catalog)

    r1 = tx.consolidate(ssd, master)
    assert r1.complete and len(r1.verified) == 4 and not r1.failed

    r2 = tx.consolidate(hdd, master)
    assert r2.complete
    # hdd's photo and song copies already match ssd's content on master
    assert sorted(dest for _, dest in r2.planned) == [
        "hdd/empty1.txt",
        "hdd/empty2.txt",
        "hdd/old/same_size_different.bin",
    ]
    assert (master_root / "ssd/Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    assert (master_root / "hdd/empty1.txt").read_bytes() == b""
    assert not list(master_root.rglob("*.keepone-partial"))

    # Atomic catalog update: destination rows exist with hashes
    dst_rows = {r["rel_path"]: r for r in catalog.files(master.id)}
    assert "ssd/Photos/2009/IMG_0001.jpg" in dst_rows
    assert dst_rows["ssd/Photos/2009/IMG_0001.jpg"]["sha256"]
    assert dst_rows["hdd/empty1.txt"]["size"] == 0

    # Idempotent rerun
    assert tx.consolidate(ssd, master).planned == []
    assert tx.consolidate(hdd, master).planned == []

    v = create_store(master).verify(catalog)
    assert v.ok == 7 and not v.corrupted and not v.missing


def test_consolidate_local_dry_run_and_name_clash_including_unscanned(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "a.txt", b"new content")
    write(src_root, "b.txt", b"b content")
    write(dst_root, "src/a.txt", b"different existing file")
    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)
    # Unscanned file on disk created after scan
    write(dst_root, "src/b.txt", b"unscanned file on disk")

    tx = Transfer(catalog)
    dry = tx.consolidate(src, dst, dry_run=True)
    assert len(dry.planned) == 2
    assert not (dst_root / "src/a (2).txt").exists()
    assert not (dst_root / "src/b (2).txt").exists()

    res = tx.consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/a.txt").read_bytes() == b"different existing file"
    assert (dst_root / "src/a (2).txt").read_bytes() == b"new content"
    assert (dst_root / "src/b.txt").read_bytes() == b"unscanned file on disk"
    assert (dst_root / "src/b (2).txt").read_bytes() == b"b content"


def test_consolidate_local_skips_unhashed_files(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "a.bin", b"x" * 10)
    dst_root.mkdir()
    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    res = Transfer(catalog).consolidate(src, dst)
    assert res.not_hashed == 1 and res.planned == []
    assert list(dst_root.iterdir()) == []


def test_consolidate_local_free_space_and_force(local_setup, monkeypatch):
    catalog, ssd, _, master, master_root, _ = local_setup
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(1000, 900, 100))
    tx = Transfer(catalog)
    with pytest.raises(RuntimeError, match="free"):
        tx.consolidate(ssd, master)
    assert list(master_root.iterdir()) == []
    assert tx.consolidate(ssd, master, force=True).complete


def test_consolidate_local_refuses_readonly_destination(catalog, tmp_path, monkeypatch):
    src_root = tmp_path / "src"
    master_root = tmp_path / "ntfs-master"
    write(src_root, "doc.txt", b"hello")
    master_root.mkdir()
    inspector = _FixtureInspector(
        {
            master_root: VolumeInfo(filesystem="NTFS", writable=False),
            src_root: VolumeInfo(filesystem="APFS", writable=True),
        }
    )
    monkeypatch.setattr("keepone.stores.local.default_volume_inspector", lambda: inspector)
    src = catalog.add_store("src", str(src_root), provider="ssd")
    master = catalog.add_store("master", str(master_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)
    with pytest.raises(UnsupportedOperation, match="read-only"):
        Transfer(catalog).consolidate(src, master)
    assert list(master_root.iterdir()) == []


def test_consolidate_local_max_transfer_and_resume(local_setup):
    catalog, ssd, _, master, _, _ = local_setup
    tx = Transfer(catalog)
    r1 = tx.consolidate(ssd, master, max_transfer="10K")
    assert not r1.complete
    assert r1.warnings and any("--max-transfer" in w for w in r1.warnings)
    assert 1 <= len(r1.verified) < len(r1.planned)
    assert len(r1.failed) == len(r1.planned) - len(r1.verified)

    r2 = tx.consolidate(ssd, master)
    assert r2.complete and len(r2.planned) == len(r1.failed)
    assert tx.consolidate(ssd, master).planned == []


def test_consolidate_local_detects_changed_source_during_copy(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    p = write(src_root, "doc.bin", b"A" * 100)
    dst_root.mkdir()
    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    # Simulate corruption / modification on source after hashing (same size, different bytes)
    p.write_bytes(b"B" * 100)
    res = Transfer(catalog).consolidate(src, dst, refresh=False)  # changed after the re-scan
    assert not res.complete
    assert len(res.failed) == 1
    assert res.failed[0][0] == "src/doc.bin"
    assert "verification failed" in res.failed[0][1]
    assert not (dst_root / "src/doc.bin").exists()
    assert not list(dst_root.rglob("*.keepone-partial"))


# ---------------------------------------------------------------------------
# consolidate: Local -> Cloud (SSDStore/HDDStore -> GoogleDriveStore)
# ---------------------------------------------------------------------------


def test_consolidate_local_to_cloud_dedups_and_is_idempotent(cloud_setup):
    catalog, ssd, hdd, _, master, cloud, drives = cloud_setup
    tx = Transfer(catalog)
    r1 = tx.consolidate(ssd, master)
    assert r1.complete and len(r1.verified) == 4
    r2 = tx.consolidate(hdd, master)
    assert r2.complete
    # hdd's photo and song copies are already in the Master (same content, other names)
    assert sorted(dest for _, dest in r2.planned) == [
        "hdd/empty1.txt",
        "hdd/empty2.txt",
        "hdd/old/same_size_different.bin",
    ]
    assert (cloud / "KeepOne/ssd/Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    assert tx.consolidate(ssd, master).planned == []
    assert tx.consolidate(hdd, master).planned == []


def test_master_folder_is_not_double_counted_inside_gdrive(cloud_setup):
    catalog, ssd, _, gdrive, master, _, _ = cloud_setup
    Transfer(catalog).consolidate(ssd, master)
    scan_store(catalog, gdrive)
    assert all(not r["rel_path"].startswith("KeepOne/") for r in catalog.files(gdrive.id))


def test_consolidate_cloud_name_clash_never_overwrites(cloud_setup):
    catalog, ssd, _, _, master, cloud, drives = cloud_setup
    write(cloud, "KeepOne/ssd/Docs/taxes.txt", b"a different file that is already in the Master")
    res = Transfer(catalog).consolidate(ssd, master)
    assert res.complete
    assert (cloud / "KeepOne/ssd/Docs/taxes.txt").read_bytes().startswith(b"a different file")
    assert (cloud / "KeepOne/ssd/Docs/taxes (2).txt").read_bytes() == drives["doc"]


def test_consolidate_cloud_dry_run_uploads_nothing(cloud_setup):
    catalog, ssd, _, _, master, cloud, _ = cloud_setup
    res = Transfer(catalog).consolidate(ssd, master, dry_run=True)
    assert len(res.planned) == 4 and master_files(cloud) == []


def test_consolidate_cloud_free_space_and_force(cloud_setup, fake_rclone):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    fake_rclone.setenv("FAKE_RCLONE_FREE", "1000")
    tx = Transfer(catalog)
    with pytest.raises(RuntimeError, match="free"):
        tx.consolidate(ssd, master)
    assert tx.consolidate(ssd, master, force=True).complete


def test_consolidate_cloud_corrupted_upload_is_reported(cloud_setup, fake_rclone):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    fake_rclone.setenv("FAKE_RCLONE_CORRUPT", "song.mp3")
    res = Transfer(catalog).consolidate(ssd, master)
    assert not res.complete
    assert res.failed == [("ssd/Music/song.mp3", "hash mismatch after transfer")]


def test_consolidate_cloud_interrupted_upload_resumes(cloud_setup, fake_rclone):
    catalog, ssd, _, _, master, cloud, _ = cloud_setup
    fake_rclone.setenv("FAKE_RCLONE_FAIL_AFTER", "2")
    tx = Transfer(catalog)
    res = tx.consolidate(ssd, master)
    assert not res.complete and len(res.verified) == 2 and res.warnings
    fake_rclone.delenv("FAKE_RCLONE_FAIL_AFTER")
    res = tx.consolidate(ssd, master)
    assert res.complete and len(res.planned) == 2
    assert len(master_files(cloud)) == 4


def test_consolidate_cloud_skips_unhashed_files(catalog, tmp_path, fake_rclone):
    root = tmp_path / "d"
    write(root, "a.bin", b"x" * 10)
    (tmp_path / "cloud").mkdir()
    d = catalog.add_store("d", str(root), provider="ssd")
    m = catalog.add_store("m", str(tmp_path / "cloud"), provider="gdrive", priority=100)
    scan_store(catalog, d)
    res = Transfer(catalog).consolidate(d, m)
    assert res.not_hashed == 1 and res.planned == []


def test_master_is_protected_from_cleanup(cloud_setup):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    Transfer(catalog).consolidate(ssd, master)
    rows = build_plan(find_groups(catalog), include_cloud=True)
    assert not [r for r in rows if r.member.store.name == "master" and r.action != "keep"]


def test_consolidate_cloud_max_transfer_and_resume(cloud_setup):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    tx = Transfer(catalog)
    r1 = tx.consolidate(ssd, master, max_transfer="10K")
    assert not r1.complete
    assert any("--max-transfer" in w for w in r1.warnings)
    assert not any("exited with 8" in w for w in r1.warnings)
    assert 1 <= len(r1.verified) < len(r1.planned)
    assert len(r1.failed) == len(r1.planned) - len(r1.verified)

    r2 = tx.consolidate(ssd, master)
    assert r2.complete and len(r2.planned) == len(r1.failed)
    assert tx.consolidate(ssd, master).planned == []


# ---------------------------------------------------------------------------
# consolidate: Cloud -> Cloud (OneDriveStore -> GoogleDriveStore)
# ---------------------------------------------------------------------------


def test_consolidate_cloud_to_cloud_byte_check_and_hash_promotion(cloud_setup, tmp_path):
    catalog, _, _, _, master, _, _ = cloud_setup
    od_root = tmp_path / "onedrive"
    write(od_root, ".fake-rclone-hashes", b"quickxor")
    write(od_root, "Camera Roll/only-here.jpg", os.urandom(4000))
    onedrive = catalog.add_store("onedrive", str(od_root), provider="onedrive")
    scan_store(catalog, onedrive)
    assert [r["md5"] for r in catalog.files(onedrive.id)] == [None]

    tx = Transfer(catalog)
    res = tx.consolidate(onedrive, master)
    assert res.complete and res.verified == ["onedrive/Camera Roll/only-here.jpg"]
    # Proven-identical Master copy now carries quickxor -> nothing to redo and linked
    assert tx.consolidate(onedrive, master).planned == []
    assert find_groups(catalog)


def test_consolidate_cloud_to_cloud_detects_corruption(cloud_setup, tmp_path, fake_rclone):
    catalog, _, _, _, master, _, _ = cloud_setup
    od_root = tmp_path / "onedrive"
    write(od_root, ".fake-rclone-hashes", b"quickxor")
    write(od_root, "Camera Roll/only-here.jpg", os.urandom(4000))
    onedrive = catalog.add_store("onedrive", str(od_root), provider="onedrive")
    scan_store(catalog, onedrive)

    fake_rclone.setenv("FAKE_RCLONE_CORRUPT", "only-here.jpg")
    res = Transfer(catalog).consolidate(onedrive, master)
    assert not res.complete
    assert res.failed == [
        ("onedrive/Camera Roll/only-here.jpg", "byte comparison by rclone check failed")
    ]


# ---------------------------------------------------------------------------
# consolidate: Cloud -> Local (GoogleDriveStore -> SSDStore)
# ---------------------------------------------------------------------------


def test_consolidate_cloud_to_local(cloud_setup, tmp_path):
    catalog, ssd, _, _, master, _, drives = cloud_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    local_root = tmp_path / "local-mirror"
    local_root.mkdir()
    local_dst = catalog.add_store("local-mirror", str(local_root), provider="ssd", priority=50)
    res = tx.consolidate(master, local_dst)
    assert res.complete and len(res.verified) == 4
    assert (local_root / "master/ssd/Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    dst_rows = {r["rel_path"]: r for r in catalog.files(local_dst.id)}
    assert dst_rows["master/ssd/Photos/2009/IMG_0001.jpg"]["sha256"]
    assert tx.consolidate(master, local_dst).planned == []


# ---------------------------------------------------------------------------
# consolidate error cases
# ---------------------------------------------------------------------------


def test_consolidate_error_cases(local_setup, tmp_path):
    catalog, ssd, _, master, _, _ = local_setup
    tx = Transfer(catalog)
    with pytest.raises(ValueError, match="same"):
        tx.consolidate(ssd, ssd)
    offline = catalog.add_store("offline", str(tmp_path / "missing"), provider="hdd")
    with pytest.raises(FileNotFoundError):
        tx.consolidate(offline, master)
    with pytest.raises(FileNotFoundError):
        tx.consolidate(ssd, offline)
    with pytest.raises(ValueError, match="invalid byte size"):
        tx.consolidate(ssd, master, max_transfer="bogus")


# ---------------------------------------------------------------------------
# restore: Cloud -> Local
# ---------------------------------------------------------------------------


def test_restore_cloud_to_local_full_with_subdir(cloud_setup, tmp_path):
    catalog, ssd, hdd, _, master, _, drives = cloud_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)
    tx.consolidate(hdd, master)

    new = tmp_path / "SSD-wiped"
    new.mkdir()
    target = catalog.add_store("ssd-new", str(new), provider="ssd", priority=50)
    res = tx.restore(master, target, subdir="Library")
    assert res.complete and not res.failed and res.verified == res.files == 7
    assert (new / "Library/ssd/Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    assert (new / "Library/hdd/empty1.txt").read_bytes() == b""
    # Every restored file is hashed in the catalog
    rows = list(catalog.files(target.id))
    assert len(rows) == 7
    assert all(r["sha256"] for r in rows if r["size"] > 0)


def test_restore_cloud_partial_dry_run_and_corruption(cloud_setup, tmp_path, fake_rclone):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    new = tmp_path / "HDD-wiped"
    new.mkdir()
    target = catalog.add_store("hdd-new", str(new), provider="hdd")

    dry = tx.restore(master, target, only="ssd/Photos", dry_run=True)
    assert dry.files == 1 and list(new.iterdir()) == []

    fake_rclone.setenv("FAKE_RCLONE_CORRUPT", "IMG_0001")
    res = tx.restore(master, target, only="ssd/Photos")
    assert res.files == 1
    assert res.failed == [("ssd/Photos/2009/IMG_0001.jpg", "content differs from the Master")]
    assert not (new / "ssd/Music").exists()


def test_restore_cloud_missing_file_and_safe_resume(cloud_setup, tmp_path, fake_rclone):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    new = tmp_path / "resume"
    new.mkdir()
    target = catalog.add_store("resume", str(new), provider="ssd")

    fake_rclone.setenv("FAKE_RCLONE_FAIL_AFTER", "2")
    r1 = tx.restore(master, target)
    assert not r1.complete and r1.warnings and r1.verified == 2 and len(r1.failed) == 2

    # The owner edited a restored file: resuming reports it and keeps the edit.
    existing = sorted(p for p in new.rglob("*") if p.is_file())[0]
    existing.write_bytes(b"edited by the owner")

    fake_rclone.delenv("FAKE_RCLONE_FAIL_AFTER")
    r2 = tx.restore(master, target)
    assert r2.verified == 3 and len(r2.failed) == 1
    assert existing.read_bytes() == b"edited by the owner"


def test_restore_cloud_free_space_and_force(cloud_setup, tmp_path, monkeypatch):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    new = tmp_path / "small"
    new.mkdir()
    target = catalog.add_store("small", str(new), provider="ssd")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100, 90, 10))
    with pytest.raises(RuntimeError, match="--only"):
        tx.restore(master, target)
    assert tx.restore(master, target, force=True).complete


def test_restore_cloud_refuses_readonly_destination(cloud_setup, tmp_path, monkeypatch):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    ro_root = tmp_path / "ro-drive"
    ro_root.mkdir()
    inspector = _FixtureInspector({ro_root: VolumeInfo(filesystem="NTFS", writable=False)})
    monkeypatch.setattr("keepone.stores.local.default_volume_inspector", lambda: inspector)
    target = catalog.add_store("ro", str(ro_root), provider="hdd")
    with pytest.raises(UnsupportedOperation, match="read-only"):
        tx.restore(master, target)
    assert list(ro_root.iterdir()) == []


# ---------------------------------------------------------------------------
# restore: Local -> Local (HDDStore -> SSDStore)
# ---------------------------------------------------------------------------


def test_restore_local_to_local_full_and_only(local_setup, tmp_path):
    catalog, ssd, hdd, master, _, drives = local_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)
    tx.consolidate(hdd, master)

    new = tmp_path / "SSD-restored"
    new.mkdir()
    target = catalog.add_store("ssd-restored", str(new), provider="ssd")

    dry = tx.restore(master, target, dry_run=True)
    assert dry.files == 7 and list(new.iterdir()) == []

    part = tx.restore(master, target, only="ssd/Photos")
    assert part.complete and part.files == 1 and part.verified == 1
    assert (new / "ssd/Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    assert not (new / "ssd/Music").exists()

    full = tx.restore(master, target)
    assert full.complete and full.files == 7 and full.verified == 7
    rows = list(catalog.files(target.id))
    assert len(rows) == 7
    assert all(r["sha256"] for r in rows if r["size"] > 0)


def test_restore_local_never_overwrites_existing_file(local_setup, tmp_path):
    catalog, ssd, _, master, _, _ = local_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    new = tmp_path / "dst"
    write(new, "ssd/Docs/taxes.txt", b"keep my existing version")
    target = catalog.add_store("dst", str(new), provider="ssd")
    res = tx.restore(master, target)
    assert (new / "ssd/Docs/taxes.txt").read_bytes() == b"keep my existing version"
    assert not res.complete
    assert any(p == "ssd/Docs/taxes.txt" for p, _ in res.failed)


def test_restore_local_max_transfer_and_resume(local_setup, tmp_path):
    catalog, ssd, _, master, _, _ = local_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    new = tmp_path / "dst"
    new.mkdir()
    target = catalog.add_store("dst", str(new), provider="ssd")
    r1 = tx.restore(master, target, max_transfer="10K")
    assert not r1.complete
    assert r1.warnings and any("--max-transfer" in w for w in r1.warnings)
    assert 1 <= r1.verified < r1.files

    r2 = tx.restore(master, target)
    assert r2.complete and r2.verified == 4 and not r2.failed


def test_restore_local_free_space_force_and_readonly(local_setup, tmp_path, monkeypatch):
    catalog, ssd, _, master, _, _ = local_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    new = tmp_path / "small"
    new.mkdir()
    target = catalog.add_store("small", str(new), provider="ssd")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(100, 90, 10))
    with pytest.raises(RuntimeError, match="--only"):
        tx.restore(master, target)
    assert tx.restore(master, target, force=True).complete

    ro_root = tmp_path / "ro"
    ro_root.mkdir()
    inspector = _FixtureInspector({ro_root: VolumeInfo(filesystem="NTFS", writable=False)})
    monkeypatch.setattr("keepone.stores.local.default_volume_inspector", lambda: inspector)
    ro_target = catalog.add_store("ro", str(ro_root), provider="hdd")
    with pytest.raises(UnsupportedOperation, match="read-only"):
        tx.restore(master, ro_target)


# ---------------------------------------------------------------------------
# restore error cases
# ---------------------------------------------------------------------------


def test_restore_error_cases(cloud_setup, tmp_path):
    catalog, ssd, _, gdrive, master, _, _ = cloud_setup
    tx = Transfer(catalog)
    with pytest.raises(ValueError, match="local"):
        tx.restore(master, gdrive)
    with pytest.raises(ValueError, match="same"):
        tx.restore(ssd, ssd)
    offline = catalog.add_store("offline", str(tmp_path / "missing"), provider="hdd")
    with pytest.raises(FileNotFoundError):
        tx.restore(master, offline)


# ---------------------------------------------------------------------------
# consolidate: Atomic Folders (Slice 2.2.2)
# ---------------------------------------------------------------------------


def test_consolidate_atomic_folders_copied_whole_with_shared_file_and_nested_markers(
    catalog, tmp_path
):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    shared_license = b"MIT License\nCopyright 2026\n"
    write(src_root, "proj_a/pyproject.toml", b"[project]\nname = 'a'\n")
    write(src_root, "proj_a/LICENSE", shared_license)
    write(src_root, "proj_a/sub/package.json", b'{"name": "nested"}')
    write(src_root, "proj_a/sub/index.js", b"export default 1;\n")
    write(src_root, "proj_b/.keepone-bundle", b"")
    write(src_root, "proj_b/LICENSE", shared_license)
    write(src_root, "proj_b/notes.txt", b"bundle notes\n")
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/proj_a/pyproject.toml").read_bytes() == b"[project]\nname = 'a'\n"
    assert (dst_root / "src/proj_a/LICENSE").read_bytes() == shared_license
    assert (dst_root / "src/proj_a/sub/package.json").read_bytes() == b'{"name": "nested"}'
    assert (dst_root / "src/proj_a/sub/index.js").read_bytes() == b"export default 1;\n"
    assert (dst_root / "src/proj_b/.keepone-bundle").read_bytes() == b""
    assert (dst_root / "src/proj_b/LICENSE").read_bytes() == shared_license
    assert (dst_root / "src/proj_b/notes.txt").read_bytes() == b"bundle notes\n"


def test_consolidate_atomic_folder_carries_empty_dirs_and_reports_errors(
    catalog, tmp_path, monkeypatch
):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "repo_ok/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo_ok/README.md", b"# OK\n")
    (src_root / "repo_ok/.git/refs/heads").mkdir(parents=True)
    # Symlinked directory inside the source repo must NOT be followed or created on dst
    outside = tmp_path / "outside"
    outside.mkdir()
    (src_root / "repo_ok/.git/link_dir").symlink_to(outside)

    write(src_root, "repo_bad/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo_bad/README.md", b"# Bad\n")
    (src_root / "repo_bad/.git/refs/tags").mkdir(parents=True)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    # T2: dry_run=True must NOT carry empty directories.
    dry = Transfer(catalog).consolidate(src, dst, dry_run=True)
    assert dry.planned
    assert not (dst_root / "src/repo_ok/.git/refs/heads").exists()

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/repo_ok/.git/refs/heads").is_dir()
    assert not (dst_root / "src/repo_ok/.git/link_dir").exists()
    assert (dst_root / "src/repo_bad/.git/refs/tags").is_dir()

    # T3: real unreadable subdirectory exercises os.walk(onerror=_onerror) without monkeypatching.
    if os.geteuid() != 0:
        unreadable = src_root / "repo_bad/.git/refs/secret"
        unreadable.mkdir(parents=True)
        os.chmod(unreadable, 0o000)
        try:
            res_unreadable = Transfer(catalog).consolidate(src, dst, refresh=False)
        finally:
            os.chmod(unreadable, 0o755)
        assert not res_unreadable.complete
        assert any(
            p == "src/repo_bad" and "failed to carry empty directories" in why
            for p, why in res_unreadable.failed
        )

    # Re-run when carry_empty_dirs raises OSError on one unit only: must record in res.failed
    # without aborting the other unit.
    real_carry = LocalDiskStore.carry_empty_dirs

    def flaky_carry(self, src_dir, dst_dir, *, src_store=None):
        if src_dir == "repo_bad":
            raise PermissionError(13, "Permission denied")
        return real_carry(self, src_dir, dst_dir, src_store=src_store)

    monkeypatch.setattr(LocalDiskStore, "carry_empty_dirs", flaky_carry)
    res2 = Transfer(catalog).consolidate(src, dst)
    assert not res2.complete
    assert len(res2.failed) == 1
    assert res2.failed[0][0] == "src/repo_bad"
    assert "failed to carry empty directories" in res2.failed[0][1]
    assert "Permission denied" in res2.failed[0][1]


def test_consolidate_cloned_atomic_folders_across_two_stores(catalog, tmp_path):
    s1_root, s2_root, dst_root = tmp_path / "s1", tmp_path / "s2", tmp_path / "dst"
    for root in (s1_root, s2_root):
        write(root, "app/package.json", b'{"name": "app"}\n')
        write(root, "app/src/main.js", b"console.log('hi');\n")
    dst_root.mkdir()

    s1 = catalog.add_store("s1", str(s1_root), provider="ssd")
    s2 = catalog.add_store("s2", str(s2_root), provider="hdd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (s1, s2):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    tx = Transfer(catalog)
    r1 = tx.consolidate(s1, dst)
    r2 = tx.consolidate(s2, dst)
    assert r1.complete and r2.complete
    assert (dst_root / "s1/app/package.json").read_bytes() == b'{"name": "app"}\n'
    assert (dst_root / "s1/app/src/main.js").read_bytes() == b"console.log('hi');\n"
    assert (dst_root / "s2/app/package.json").read_bytes() == b'{"name": "app"}\n'
    assert (dst_root / "s2/app/src/main.js").read_bytes() == b"console.log('hi');\n"


def test_consolidate_loose_file_dedup_depends_on_atomic_folder_outcome(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    shared_queued = b"shared with queued project\n"
    shared_verified = b"shared with verified project\n"
    shared_colliding = b"shared with colliding project\n"
    shared_unhashed = b"shared with unhashed project\n"

    # Loose files inserted before projects in scan order (alphabetical 'a_loose/...').
    write(src_root, "a_loose/queued.txt", shared_queued)
    write(src_root, "a_loose/verified.txt", shared_verified)
    write(src_root, "a_loose/colliding.txt", shared_colliding)
    write(src_root, "a_loose/unhashed.txt", shared_unhashed)

    write(src_root, "proj_ok/pyproject.toml", b"[project]\n")
    write(src_root, "proj_ok/queued.txt", shared_queued)

    write(src_root, "proj_ver/pyproject.toml", b"[project]\n")
    write(src_root, "proj_ver/verified.txt", shared_verified)
    write(dst_root, "src/proj_ver/pyproject.toml", b"[project]\n")
    write(dst_root, "src/proj_ver/verified.txt", shared_verified)

    write(src_root, "proj_bad/pyproject.toml", b"[project]\n")
    write(src_root, "proj_bad/colliding.txt", shared_colliding)
    write(dst_root, "src/proj_bad/pyproject.toml", b"[project]\nDIFFERENT\n")

    write(src_root, "proj_unhashed/pyproject.toml", b"[project]\n")
    write(src_root, "proj_unhashed/unhashed.txt", shared_unhashed)

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    # Clear hashes on proj_unhashed/unhashed.txt to simulate an unhashed project member.
    with catalog.db:
        catalog.db.execute(
            "UPDATE files SET sha256 = NULL, md5 = NULL, sha1 = NULL, quickxor = NULL "
            "WHERE store_id = ? AND rel_path = ?",
            (src.id, "proj_unhashed/unhashed.txt"),
        )

    res = Transfer(catalog).consolidate(src, dst, refresh=False)
    planned_dests = {dest for _, dest in res.planned}
    # Loose files matching queued or verified project members are skipped.
    assert "src/a_loose/queued.txt" not in planned_dests
    assert "src/a_loose/verified.txt" not in planned_dests
    assert "src/proj_ok/queued.txt" in planned_dests
    # Loose files matching colliding or unhashed project members are NOT skipped.
    assert "src/a_loose/colliding.txt" in planned_dests
    assert "src/a_loose/unhashed.txt" in planned_dests
    assert "src/proj_bad/colliding.txt" not in planned_dests
    assert "src/proj_unhashed/unhashed.txt" not in planned_dests


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("size_mismatch", "(size "),
        ("hash_mismatch", "hash differs"),
        ("empty_vs_nonempty", "empty file vs non-empty destination"),
        ("untracked_local", "untracked local file"),
    ],
)
def test_consolidate_atomic_folder_whole_unit_collision_refusal(
    catalog, tmp_path, case, expected_reason
):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "proj/pyproject.toml", b"[project]\n")
    write(src_root, "proj/keep.txt", b"should not be copied when sibling collides\n")
    write(src_root, "proj/clash.txt", b"" if case == "empty_vs_nonempty" else b"source123")
    (src_root / "proj/.git/refs/heads").mkdir(parents=True)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")

    if case == "size_mismatch":
        write(dst_root, "src/proj/clash.txt", b"longer destination content")
    elif case == "hash_mismatch":
        write(dst_root, "src/proj/clash.txt", b"other_123")
    elif case == "empty_vs_nonempty":
        write(dst_root, "src/proj/clash.txt", b"not empty")

    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    if case == "untracked_local":
        write(dst_root, "src/proj/clash.txt", b"untracked file on disk")

    res = Transfer(catalog).consolidate(src, dst, refresh=False)
    assert not res.complete
    assert not (dst_root / "src/proj/pyproject.toml").exists()
    assert not (dst_root / "src/proj/keep.txt").exists()
    # T1: empty dirs must NOT be carried for a refused/colliding Atomic Folder.
    assert not (dst_root / "src/proj/.git/refs/heads").exists()
    assert not list(dst_root.rglob("* (2).*"))
    assert len(res.failed) == 1
    assert res.failed[0][0] == "src/proj/clash.txt"
    assert "proj" in res.failed[0][1]
    assert "src/proj/clash.txt" in res.failed[0][1]
    assert expected_reason in res.failed[0][1]


def test_consolidate_atomic_folder_unverifiable_hash_collision_refusal(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    src = catalog.add_store("src", str(src_root), provider="onedrive")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")

    with catalog.db:
        catalog.upsert_file(
            src.id,
            "proj/package.json",
            10,
            100.0,
            hashes={"quickxor": "qx_pkg"},
        )
        catalog.upsert_file(
            src.id,
            "proj/clash.bin",
            10,
            100.0,
            hashes={"quickxor": "qx_clash"},
        )
        catalog.upsert_file(
            dst.id,
            "src/proj/clash.bin",
            10,
            100.0,
            hashes={"md5": "md5_clash"},
        )

    res, todo = Transfer(catalog).plan_consolidate(src, dst, "src")
    assert not res.complete
    assert todo == []
    assert res.planned == []
    assert len(res.failed) == 1
    assert res.failed[0][0] == "src/proj/clash.bin"
    assert "proj" in res.failed[0][1]
    assert "unverifiable hash" in res.failed[0][1]


def test_consolidate_atomic_folder_unhashed_and_cloud_doc_do_not_block_siblings(
    catalog, tmp_path
):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "proj/pyproject.toml", b"[project]\n")
    write(src_root, "proj/hashed.txt", b"good content\n")
    write(src_root, "proj/unhashed.txt", b"needs hash\n")
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    with catalog.db:
        catalog.db.execute(
            "UPDATE files SET sha256 = NULL, md5 = NULL, sha1 = NULL, quickxor = NULL "
            "WHERE store_id = ? AND rel_path = ?",
            (src.id, "proj/unhashed.txt"),
        )
        catalog.upsert_file(src.id, "proj/doc.gdoc", -1, 100.0)

    res = Transfer(catalog).consolidate(src, dst, refresh=False)
    assert not res.complete
    assert res.not_hashed == 1
    assert res.no_content == 1
    assert (dst_root / "src/proj/pyproject.toml").read_bytes() == b"[project]\n"
    assert (dst_root / "src/proj/hashed.txt").read_bytes() == b"good content\n"
    assert not (dst_root / "src/proj/unhashed.txt").exists()


def test_consolidate_atomic_folder_max_transfer_cutoff_and_resume(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "proj/pyproject.toml", b"[project]\n")
    write(src_root, "proj/big1.bin", b"A" * 2048)
    write(src_root, "proj/big2.bin", b"B" * 2048)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    tx = Transfer(catalog)
    r1 = tx.consolidate(src, dst, max_transfer="1K")
    assert not r1.complete
    assert 1 <= len(r1.verified) < 3
    assert any("--max-transfer" in w for w in r1.warnings)

    r2 = tx.consolidate(src, dst)
    assert r2.complete
    assert (dst_root / "src/proj/pyproject.toml").read_bytes() == b"[project]\n"
    assert (dst_root / "src/proj/big1.bin").read_bytes() == b"A" * 2048
    assert (dst_root / "src/proj/big2.bin").read_bytes() == b"B" * 2048

    # Re-run idempotency
    r3 = tx.consolidate(src, dst)
    assert r3.complete and r3.planned == [] and r3.already_present == 3


def test_consolidate_atomic_folder_hard_links_bypass_alias_skip_and_dedup_loose(
    catalog, tmp_path
):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    base_file = write(src_root, "a_loose/shared.txt", b"hardlinked bytes\n")
    (src_root / "proj1").mkdir(parents=True)
    (src_root / "proj2").mkdir(parents=True)
    write(src_root, "proj1/pyproject.toml", b"[project]\nname = '1'\n")
    write(src_root, "proj2/pyproject.toml", b"[project]\nname = '2'\n")
    os.link(base_file, src_root / "proj1/shared.txt")
    os.link(base_file, src_root / "proj2/shared.txt")
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/proj1/shared.txt").read_bytes() == b"hardlinked bytes\n"
    assert (dst_root / "src/proj2/shared.txt").read_bytes() == b"hardlinked bytes\n"
    assert not (dst_root / "src/a_loose/shared.txt").exists()


def test_consolidate_known_store_names_container_rule_parity(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    shared = b"identical file content\n"
    # Bare Makefile directly under <store_name>/ and _Review/<store_name>/ must NOT
    # make the container an Atomic Folder.
    write(src_root, "other/Makefile", b"all:\n")
    write(src_root, "other/dup.txt", shared)
    write(src_root, "_Review/other/Makefile", b"all:\n")
    write(src_root, "_Review/other/dup.txt", shared)
    # Explicit .keepone-bundle IS honored inside a container.
    write(src_root, "bundle_store/.keepone-bundle", b"")
    write(src_root, "bundle_store/dup.txt", shared)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    catalog.add_store("other", str(tmp_path / "other_root"), provider="hdd")
    catalog.add_store("bundle_store", str(tmp_path / "bundle_root"), provider="hdd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    planned_dests = {dest for _, dest in res.planned}
    # bundle_store is an Atomic Folder -> its dup.txt is always copied and seeds dst_content.
    assert "src/bundle_store/dup.txt" in planned_dests
    # Bare Makefile containers are NOT Atomic Folders -> their dup.txt files are deduped.
    assert "src/other/dup.txt" not in planned_dests
    assert "src/_Review/other/dup.txt" not in planned_dests


# ---------------------------------------------------------------------------
# consolidate: Sidecar pairs (Slice 2.2.3)
# ---------------------------------------------------------------------------


def test_consolidate_sidecar_pair_copied_whole_when_primary_exists_elsewhere(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    photo_bytes = b"\xff\xd8\xff\xe0photo-data-123"
    xmp_bytes = b"<xmpmeta>rating=5</xmpmeta>"
    write(src_root, "photos/IMG_1.jpg", photo_bytes)
    write(src_root, "photos/IMG_1.jpg.xmp", xmp_bytes)
    # Primary already exists elsewhere in the Master without the Sidecar.
    write(dst_root, "archive/IMG_1.jpg", photo_bytes)

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/photos/IMG_1.jpg").read_bytes() == photo_bytes
    assert (dst_root / "src/photos/IMG_1.jpg.xmp").read_bytes() == xmp_bytes


def test_consolidate_sidecar_pair_copied_whole_when_sidecar_exists_elsewhere(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    photo_bytes = b"\xff\xd8\xff\xe0new-photo-456"
    xmp_bytes = b"<xmpmeta>preset=bw</xmpmeta>"
    write(src_root, "photos/IMG_2.jpg", photo_bytes)
    write(src_root, "photos/IMG_2.jpg.xmp", xmp_bytes)
    # Identical Sidecar already exists elsewhere in the Master, primary is new.
    write(dst_root, "archive/old.xmp", xmp_bytes)

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/photos/IMG_2.jpg").read_bytes() == photo_bytes
    assert (dst_root / "src/photos/IMG_2.jpg.xmp").read_bytes() == xmp_bytes


def test_consolidate_sidecar_pair_multiple_sidecars_stay_together(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    photo_bytes = b"\xff\xd8\xff\xe0multi-sidecar"
    xmp_full = b"<xmpmeta>full-name</xmpmeta>"
    xmp_stem = b"<xmpmeta>stem-name</xmpmeta>"
    write(src_root, "photos/IMG_1.jpg", photo_bytes)
    write(src_root, "photos/IMG_1.jpg.xmp", xmp_full)
    write(src_root, "photos/IMG_1.xmp", xmp_stem)
    # Primary exists elsewhere; both Sidecars must bring the primary with them.
    write(dst_root, "archive/IMG_1.jpg", photo_bytes)

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    tx = Transfer(catalog)
    res = tx.consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/photos/IMG_1.jpg").read_bytes() == photo_bytes
    assert (dst_root / "src/photos/IMG_1.jpg.xmp").read_bytes() == xmp_full
    assert (dst_root / "src/photos/IMG_1.xmp").read_bytes() == xmp_stem

    # Re-run is idempotent with no duplicate copies.
    res2 = tx.consolidate(src, dst)
    assert res2.complete
    assert res2.planned == []
    assert res2.already_present == 3
    assert not list(dst_root.rglob("* (2).*"))


@pytest.mark.parametrize(
    ("case", "collides_on", "expected_reason"),
    [
        ("size_mismatch", "IMG_1.jpg.xmp", "(size "),
        ("hash_mismatch", "IMG_1.jpg.xmp", "hash differs"),
        ("empty_vs_nonempty", "IMG_1.jpg.xmp", "empty file vs non-empty destination"),
        ("untracked_local", "IMG_1.jpg.xmp", "untracked local file"),
        ("hash_mismatch", "IMG_1.jpg", "hash differs"),
    ],
)
def test_consolidate_sidecar_pair_collision_refusal(
    catalog, tmp_path, case, collides_on, expected_reason
):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    photo_bytes = b"photo-bytes-01"
    xmp_bytes = b"" if case == "empty_vs_nonempty" else b"xmp-bytes-001"
    write(src_root, "photos/IMG_1.jpg", photo_bytes)
    write(src_root, "photos/IMG_1.jpg.xmp", xmp_bytes)
    # Loose duplicate of the primary should NOT be deduped when the Sidecar pair is skipped.
    write(src_root, "a_loose/IMG_1_copy.jpg", photo_bytes)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")

    if case == "size_mismatch":
        write(dst_root, f"src/photos/{collides_on}", b"much longer stale sidecar")
    elif case == "hash_mismatch":
        content = b"other-bytes-01" if collides_on == "IMG_1.jpg" else b"other-xmp-001"
        write(dst_root, f"src/photos/{collides_on}", content)
    elif case == "empty_vs_nonempty":
        write(dst_root, f"src/photos/{collides_on}", b"non-empty stale")

    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    if case == "untracked_local":
        write(dst_root, f"src/photos/{collides_on}", b"untracked file on disk")

    res = Transfer(catalog).consolidate(src, dst, refresh=False)
    assert not res.complete
    planned_dests = {dest for _, dest in res.planned}
    # Entire pair skipped without writing (2) copies.
    assert "src/photos/IMG_1.jpg" not in planned_dests
    assert "src/photos/IMG_1.jpg.xmp" not in planned_dests
    assert not list(dst_root.rglob("* (2).*"))
    # Skipped member did NOT seed dst_content, so loose copy is still planned.
    assert "src/a_loose/IMG_1_copy.jpg" in planned_dests
    # Failure names the Sidecar pair / primary and colliding destination path.
    assert len(res.failed) == 1
    assert res.failed[0][0] == f"src/photos/{collides_on}"
    assert "Sidecar pair" in res.failed[0][1]
    assert "photos/IMG_1.jpg" in res.failed[0][1]
    assert f"src/photos/{collides_on}" in res.failed[0][1]
    assert expected_reason in res.failed[0][1]


def test_consolidate_sidecar_pair_unverifiable_hash_and_unverified_dst(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    src_root.mkdir()
    dst_root.mkdir()
    src = catalog.add_store("src", str(src_root), provider="onedrive")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")

    with catalog.db:
        catalog.upsert_file(
            src.id, "photos/IMG_1.jpg", 10, 100.0, hashes={"quickxor": "qx_img"}
        )
        catalog.upsert_file(
            src.id, "photos/IMG_1.jpg.xmp", 10, 100.0, hashes={"quickxor": "qx_xmp"}
        )
        catalog.upsert_file(
            dst.id, "src/photos/IMG_1.jpg.xmp", 10, 100.0, hashes={"md5": "md5_xmp"}
        )

    res, todo = Transfer(catalog).plan_consolidate(src, dst, "src")
    assert not res.complete
    assert todo == []
    assert len(res.failed) == 1
    assert res.failed[0][0] == "src/photos/IMG_1.jpg.xmp"
    assert "Sidecar pair" in res.failed[0][1]
    assert "unverifiable hash" in res.failed[0][1]

    # Now test unverified destination entry (seen_since newer than dst row).
    res2, todo2 = Transfer(catalog).plan_consolidate(src, dst, "src", seen_since=1e12)
    assert not res2.complete
    assert todo2 == []
    assert len(res2.failed) == 1
    assert "unverified destination entry" in res2.failed[0][1]


def test_consolidate_sidecar_pair_unhashed_cloud_doc_and_max_transfer(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "photos/IMG_1.jpg", b"A" * 2048)
    write(src_root, "photos/IMG_1.jpg.xmp", b"B" * 2048)
    write(src_root, "photos/IMG_1.xmp", b"unhashed-sidecar")
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    with catalog.db:
        catalog.db.execute(
            "UPDATE files SET sha256 = NULL, md5 = NULL, sha1 = NULL, quickxor = NULL "
            "WHERE store_id = ? AND rel_path = ?",
            (src.id, "photos/IMG_1.xmp"),
        )
        catalog.upsert_file(src.id, "photos/IMG_1.gdoc.xmp", -1, 100.0)

    tx = Transfer(catalog)
    r1 = tx.consolidate(src, dst, refresh=False, max_transfer="1K")
    assert not r1.complete
    assert r1.not_hashed == 1
    assert r1.no_content == 1
    assert len(r1.verified) == 1
    assert any("--max-transfer" in w for w in r1.warnings)

    # Re-run without max_transfer transfers the remaining hashed sibling; still not complete
    # because of the unhashed Sidecar.
    r2 = tx.consolidate(src, dst, refresh=False)
    assert not r2.complete
    assert r2.not_hashed == 1
    assert (dst_root / "src/photos/IMG_1.jpg").read_bytes() == b"A" * 2048
    assert (dst_root / "src/photos/IMG_1.jpg.xmp").read_bytes() == b"B" * 2048
    assert not (dst_root / "src/photos/IMG_1.xmp").exists()


def test_consolidate_sidecar_pair_hard_links_bypass_alias_skip_and_dedup_loose(
    catalog, tmp_path
):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    # Keep loose hard-link copies in separate directories so they don't form a second pair.
    loose_photo = write(src_root, "a_loose_photo/IMG_1.jpg", b"hardlinked-photo")
    loose_xmp = write(src_root, "a_loose_xmp/IMG_1.jpg.xmp", b"hardlinked-xmp")
    (src_root / "photos").mkdir(parents=True)
    os.link(loose_photo, src_root / "photos/IMG_1.jpg")
    os.link(loose_xmp, src_root / "photos/IMG_1.jpg.xmp")
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/photos/IMG_1.jpg").read_bytes() == b"hardlinked-photo"
    assert (dst_root / "src/photos/IMG_1.jpg.xmp").read_bytes() == b"hardlinked-xmp"
    assert not (dst_root / "src/a_loose_photo/IMG_1.jpg").exists()
    assert not (dst_root / "src/a_loose_xmp/IMG_1.jpg.xmp").exists()


def test_consolidate_standalone_xmp_deduplicated_as_loose_file(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    xmp_bytes = b"<xmpmeta>standalone</xmpmeta>"
    write(src_root, "presets/look.xmp", xmp_bytes)
    write(dst_root, "archive/other_look.xmp", xmp_bytes)

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert res.planned == []
    assert res.already_present == 1
    assert not (dst_root / "src/presets/look.xmp").exists()


def test_consolidate_sidecar_inside_atomic_folder_governed_by_atomic_folder(catalog, tmp_path):
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "proj/pyproject.toml", b"[project]\n")
    write(src_root, "proj/IMG_1.jpg", b"photo-in-proj")
    write(src_root, "proj/IMG_1.jpg.xmp", b"xmp-in-proj")
    # Collide on pyproject.toml: the whole Atomic Folder (including IMG_1) must be refused,
    # and the failure must name Atomic Folder (not Sidecar pair).
    write(dst_root, "src/proj/pyproject.toml", b"[project]\nDIFFERENT\n")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    res = Transfer(catalog).consolidate(src, dst, refresh=False)
    assert not res.complete
    assert not (dst_root / "src/proj/IMG_1.jpg").exists()
    assert not (dst_root / "src/proj/IMG_1.jpg.xmp").exists()
    assert len(res.failed) == 1
    assert "Atomic Folder" in res.failed[0][1]
    assert "Sidecar pair" not in res.failed[0][1]


def test_consolidate_refuses_ancestor_file_and_symlink_collisions(catalog, tmp_path):
    # S2: regular file at ancestor path src/proj/sub must skip whole unit and not poison dst_content.
    src_root, dst_root, outside = tmp_path / "src", tmp_path / "dst", tmp_path / "outside"
    shared = b"shared leaf content\n"
    write(src_root, "a_loose/shared.txt", shared)
    write(src_root, "proj_file/pyproject.toml", b"[project]\n")
    write(src_root, "proj_file/sub/leaf.txt", shared)

    write(src_root, "proj_link/pyproject.toml", b"[project]\n")
    write(src_root, "proj_link/sub/leaf.txt", b"link leaf content\n")

    write(dst_root, "src/proj_file/sub", b"i am a regular file blocking a dir")
    outside.mkdir()
    (dst_root / "src/proj_link").mkdir(parents=True)
    os.symlink(outside, dst_root / "src/proj_link/sub")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    res = Transfer(catalog).consolidate(src, dst, refresh=False)
    assert not res.complete
    # Neither colliding Atomic Folder is half-copied.
    assert not (dst_root / "src/proj_file/pyproject.toml").exists()
    assert not (dst_root / "src/proj_link/pyproject.toml").exists()
    assert not (outside / "leaf.txt").exists()
    # Skipped proj_file did NOT poison dst_content, so loose copy IS transferred.
    assert (dst_root / "src/a_loose/shared.txt").read_bytes() == shared

    # S3: untrusted subdir="../escape" is refused during planning without probing outside dst_root.
    res_bad_sub, todo_bad = Transfer(catalog).plan_consolidate(src, dst, "../escape")
    assert not res_bad_sub.complete
    assert any("invalid destination path" in why for _, why in res_bad_sub.failed)


def test_consolidate_colliding_sidecar_pair_reserves_taken_against_loose_rename(catalog, tmp_path):
    # A4: skipped colliding Sidecar pair (IMG (2).jpg + stale IMG (2).jpg.xmp) must reserve
    # src/Photos/IMG (2).jpg in `taken` so a colliding loose IMG.jpg is NOT renamed next to
    # the stale Sidecar.
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "Photos/IMG.jpg", b"loose-photo-bytes")
    write(src_root, "Photos/IMG (2).jpg", b"paired-photo-bytes")
    write(src_root, "Photos/IMG (2).jpg.xmp", b"paired-xmp-new")

    write(dst_root, "src/Photos/IMG.jpg", b"existing-different-photo")
    write(dst_root, "src/Photos/IMG (2).jpg.xmp", b"stale-xmp-different")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    res = Transfer(catalog).consolidate(src, dst, refresh=False)
    assert not res.complete
    assert not (dst_root / "src/Photos/IMG (2).jpg").exists()
    assert (dst_root / "src/Photos/IMG (3).jpg").read_bytes() == b"loose-photo-bytes"


def test_consolidate_posix_backslash_filename_does_not_escape_or_fail(catalog, tmp_path):
    # S5: literal ..\pyproject.toml at store root must not be parsed as folder_rel="..".
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, r"..\pyproject.toml", b"[project]\n")
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src" / r"..\pyproject.toml").read_bytes() == b"[project]\n"


def test_consolidate_case_insensitive_collision_within_atomic_folder_refused(catalog, tmp_path):
    # S6: cloud Atomic Folder with proj/README.md + proj/readme.md consolidating to a
    # case-insensitive local volume must be refused whole instead of half-copied.
    dst_root = tmp_path / "DstVol"
    dst_root.mkdir()
    if not (
        (tmp_path / "dstvol").exists()
        and os.path.samefile(dst_root, tmp_path / "dstvol")
    ):
        pytest.skip("requires a case-insensitive filesystem")

    src = catalog.add_store("gsrc", "gdrive:src", provider="gdrive")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    with catalog.db:
        catalog.upsert_file(
            src.id, "proj/pyproject.toml", 10, 100.0, hashes={"md5": "m1"}
        )
        catalog.upsert_file(
            src.id, "proj/README.md", 12, 100.0, hashes={"md5": "m2"}
        )
        catalog.upsert_file(
            src.id, "proj/readme.md", 14, 100.0, hashes={"md5": "m3"}
        )

    res, todo = Transfer(catalog).plan_consolidate(src, dst, "gsrc")
    assert not res.complete
    assert todo == []
    assert any("case-insensitive collision" in why for _, why in res.failed)


def test_consolidate_max_transfer_does_not_carry_empty_dirs_for_unstarted_folder(catalog, tmp_path):
    # A6/B4: when --max-transfer stops before any file of proj_b is transferred,
    # proj_b's empty directories are not created prematurely.
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "proj_a/pyproject.toml", b"[project]\n")
    write(src_root, "proj_a/big.bin", b"A" * 2048)
    (src_root / "proj_a/.git/refs/heads").mkdir(parents=True)
    write(src_root, "proj_b/pyproject.toml", b"[project]\n")
    write(src_root, "proj_b/big.bin", b"B" * 2048)
    (src_root / "proj_b/.git/refs/heads").mkdir(parents=True)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    r1 = Transfer(catalog).consolidate(src, dst, max_transfer="1K")
    assert not r1.complete
    assert (dst_root / "src/proj_a/.git/refs/heads").is_dir()
    assert not (dst_root / "src/proj_b/.git/refs/heads").exists()

    r2 = Transfer(catalog).consolidate(src, dst)
    assert r2.complete
    assert (dst_root / "src/proj_b/.git/refs/heads").is_dir()


def test_consolidate_pass2_respects_taken_ci_on_case_insensitive_dst(catalog, tmp_path):
    # V1: Pass 2 _free_rel must check taken_ci so loose files cannot collide case-insensitively
    # with skipped colliding units (Case 2a) or queued whole units (Case 2b).
    dst_root = tmp_path / "DstVol"
    dst_root.mkdir()
    if not (
        (tmp_path / "dstvol").exists()
        and os.path.samefile(dst_root, tmp_path / "dstvol")
    ):
        pytest.skip("requires a case-insensitive filesystem")

    src = catalog.add_store("gsrc", "gdrive:src", provider="gdrive")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    with catalog.db:
        # Case 2a: colliding Sidecar pair Photos/IMG (2).jpg + .xmp + loose Photos/img.jpg
        catalog.upsert_file(src.id, "Photos/img.jpg", 10, 100.0, hashes={"md5": "m_loose"})
        catalog.upsert_file(src.id, "Photos/IMG (2).jpg", 12, 100.0, hashes={"md5": "m_pair"})
        catalog.upsert_file(src.id, "Photos/IMG (2).jpg.xmp", 14, 100.0, hashes={"md5": "m_xmp"})
        catalog.upsert_file(dst.id, "gsrc/Photos/img.jpg", 10, 100.0, hashes={"md5": "m_dst_img"})
        catalog.upsert_file(
            dst.id, "gsrc/Photos/IMG (2).jpg.xmp", 19, 100.0, hashes={"md5": "m_dst_xmp"}
        )
        # Case 2b: queued Sidecar pair Album/PIC.jpg + .xmp + loose Album/pic.jpg (different bytes)
        catalog.upsert_file(src.id, "Album/PIC.jpg", 11, 100.0, hashes={"md5": "m_pic_hi"})
        catalog.upsert_file(src.id, "Album/PIC.jpg.xmp", 13, 100.0, hashes={"md5": "m_pic_xmp"})
        catalog.upsert_file(src.id, "Album/pic.jpg", 15, 100.0, hashes={"md5": "m_pic_lo"})

    res, _ = Transfer(catalog).plan_consolidate(src, dst, "gsrc")
    planned_dests = {d for _, d in res.planned}
    assert "gsrc/Photos/img (2).jpg" not in planned_dests
    assert "gsrc/Photos/img (3).jpg" in planned_dests
    assert "gsrc/Album/PIC.jpg" in planned_dests
    assert "gsrc/Album/pic.jpg" not in planned_dests
    assert "gsrc/Album/pic (2).jpg" in planned_dests


def test_consolidate_cloud_refuses_directory_at_destination_path(catalog):
    # V2: on cloud destinations, a catalogued child under dest means dest is a directory;
    # a whole-unit member targeting dest must refuse the entire unit.
    src = catalog.add_store("gsrc", "gdrive:src", provider="gdrive")
    dst = catalog.add_store("master", "gdrive:master", provider="gdrive")
    with catalog.db:
        catalog.upsert_file(src.id, "proj/pyproject.toml", 10, 100.0, hashes={"md5": "m1"})
        catalog.upsert_file(src.id, "proj/sub", 12, 100.0, hashes={"md5": "m2"})
        catalog.upsert_file(
            dst.id, "gsrc/proj/sub/child.txt", 15, 100.0, hashes={"md5": "m3"}
        )

    res, todo = Transfer(catalog).plan_consolidate(src, dst, "gsrc")
    assert not res.complete
    assert todo == []
    assert any("is a directory on destination" in why for _, why in res.failed)


def test_consolidate_zero_byte_loose_files_respect_taken_and_taken_ci(catalog, tmp_path):
    # V4: 0-byte loose files in Pass 2 must route through _free_rel(..., taken, taken_ci)
    # so they cannot collide with Pass 1 units or Pass 2 renames.
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    write(src_root, "a/foo", b"new-foo-bytes")
    write(src_root, "a/foo (2)", b"")
    write(dst_root, "src/a/foo", b"existing-different-foo")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    for s in (src, dst):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    res = Transfer(catalog).consolidate(src, dst, refresh=False)
    assert res.complete
    assert (dst_root / "src/a/foo (2)").read_bytes() == b"new-foo-bytes"
    assert (dst_root / "src/a/foo (2) (2)").read_bytes() == b""


def test_consolidate_case_insensitive_file_vs_dir_inside_atomic_folder_refused(catalog, tmp_path):
    # V5: intra-unit case-folded file-vs-directory collision (proj/SUB/leaf.txt + proj/sub)
    # on a case-insensitive local destination must refuse the whole unit.
    dst_root = tmp_path / "DstVol"
    dst_root.mkdir()
    if not (
        (tmp_path / "dstvol").exists()
        and os.path.samefile(dst_root, tmp_path / "dstvol")
    ):
        pytest.skip("requires a case-insensitive filesystem")

    src = catalog.add_store("gsrc", "gdrive:src", provider="gdrive")
    dst = catalog.add_store("dst", str(dst_root), provider="hdd")
    with catalog.db:
        catalog.upsert_file(src.id, "proj/pyproject.toml", 10, 100.0, hashes={"md5": "m1"})
        catalog.upsert_file(src.id, "proj/SUB/leaf.txt", 12, 100.0, hashes={"md5": "m2"})
        catalog.upsert_file(src.id, "proj/sub", 14, 100.0, hashes={"md5": "m3"})

    res, todo = Transfer(catalog).plan_consolidate(src, dst, "gsrc")
    assert not res.complete
    assert todo == []
    assert any("case-insensitive collision" in why for _, why in res.failed)


def test_consolidate_cloud_dst_refresh_duplicate_fails_closed(catalog, tmp_path, fake_rclone):
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    dup_bytes = b"same loose file\n"
    proj_toml = b"[project]\nname = 'demo'\n"
    app_py = b"print('hi')\n"

    write(src_root, "dup.txt", dup_bytes)
    write(src_root, "proj/pyproject.toml", proj_toml)
    write(src_root, "proj/app.py", app_py)

    write(dst_root, "src/dup.txt", dup_bytes)
    write(dst_root, "src/proj/pyproject.toml", proj_toml)
    write(dst_root, "src/proj/app.py", app_py)
    (dst_root / ".fake-rclone-duplicates").write_text("src/dup.txt\nsrc/proj/app.py\n")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)
    catalog.upsert_file(dst.id, "src/gone.txt", 5, 1.0, hashes={"md5": "0" * 32}, seen_at=1.0)
    catalog.commit()

    res = Transfer(catalog).consolidate(src, dst, dry_run=True)
    assert "src/gone.txt" in {r["rel_path"] for r in catalog.files(dst.id)}
    assert any("src/dup.txt" in w and "rclone dedupe" in w for w in res.warnings)
    assert any("src/proj/app.py" in w and "rclone dedupe" in w for w in res.warnings)
    assert all("could not read" not in w for w in res.warnings)
    assert res.already_present == 1  # src/proj/pyproject.toml only; src/dup.txt is not trusted
    assert ("dup.txt", "src/dup (2).txt") in res.planned
    assert ("dup.txt", "src/dup.txt") not in res.planned
    assert not res.complete
    assert any(
        p == "src/proj/app.py" and "rclone dedupe" in why and "proj" in why
        for p, why in res.failed
    )


def test_consolidate_cloud_post_transfer_duplicate_fails_verification(
    catalog, tmp_path, fake_rclone, monkeypatch
):
    import keepone.transfer as transfer_mod

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    write(src_root, "newfile.txt", b"brand new payload\n")
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    real_run = transfer_mod.run_rclone
    dup_marker = dst_root / ".fake-rclone-duplicates"

    def run_and_inject_dup(args, *, capture=False, check=True):
        proc = real_run(args, capture=capture, check=check)
        if args and args[0] == "copy":
            dup_marker.write_text("src/newfile.txt\n")
        return proc

    monkeypatch.setattr(transfer_mod, "run_rclone", run_and_inject_dup)

    res = Transfer(catalog).consolidate(src, dst)
    assert not res.complete
    assert res.verified == []
    assert any(
        p == "src/newfile.txt" and "rclone dedupe" in why for p, why in res.failed
    )
    assert any("src/newfile.txt" in w and "rclone dedupe" in w for w in res.warnings)


# ---------------------------------------------------------------------------
# Issue #65: Cloud carry_empty_dirs, --drive-skip-gdocs gating, exit code 8
# ---------------------------------------------------------------------------


def test_consolidate_local_to_cloud_carries_empty_dirs_and_skips_symlinks(
    catalog, tmp_path, fake_rclone
):
    src_root = tmp_path / "src"
    dst_root = tmp_path / "gcloud"
    write(src_root, "repo/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo/README.md", b"# Repo\n")
    (src_root / "repo/.git/refs/heads").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (src_root / "repo/.git/link_dir").symlink_to(outside)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    tx = Transfer(catalog)
    dry = tx.consolidate(src, dst, dry_run=True)
    assert dry.planned
    assert not (dst_root / "src/repo/.git/refs/heads").exists()

    res = tx.consolidate(src, dst)
    assert res.complete
    assert (dst_root / "src/repo/.git/refs/heads").is_dir()
    assert not (dst_root / "src/repo/.git/link_dir").exists()

    # Remove the empty dir on dst and re-run with todo == []: must recreate it.
    (dst_root / "src/repo/.git/refs/heads").rmdir()
    res2 = tx.consolidate(src, dst)
    assert res2.complete
    assert res2.planned == []
    assert (dst_root / "src/repo/.git/refs/heads").is_dir()


def test_consolidate_cloud_to_cloud_carries_empty_dirs(catalog, tmp_path, fake_rclone):
    src_root = tmp_path / "onedrive"
    dst_root = tmp_path / "gcloud"
    write(src_root, ".fake-rclone-hashes", b"quickxor")
    write(src_root, "repo/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo/README.md", b"# Cloud Repo\n")
    (src_root / "repo/.git/refs/heads").mkdir(parents=True)
    dst_root.mkdir()

    src = catalog.add_store("od", str(src_root), provider="onedrive")
    dst = catalog.add_store("gd", str(dst_root), provider="gdrive")
    scan_store(catalog, src)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete
    assert (dst_root / "od/repo/.git/refs/heads").is_dir()


def test_consolidate_cloud_empty_dir_active_unit_and_collision_guards(
    catalog, tmp_path, fake_rclone
):
    src_root = tmp_path / "src"
    dst_root = tmp_path / "gcloud"

    write(src_root, "proj_a/pyproject.toml", b"[project]\n")
    write(src_root, "proj_a/big.bin", b"A" * 2048)
    (src_root / "proj_a/.git/refs/heads").mkdir(parents=True)

    write(src_root, "proj_b/pyproject.toml", b"[project]\n")
    write(src_root, "proj_b/big.bin", b"B" * 2048)
    (src_root / "proj_b/.git/refs/heads").mkdir(parents=True)

    write(src_root, "proj_clash/pyproject.toml", b"[project]\n")
    write(src_root, "proj_clash/clash.txt", b"source-bytes")
    (src_root / "proj_clash/.git/refs/heads").mkdir(parents=True)

    write(dst_root, "src/proj_clash/clash.txt", b"different-dst-bytes")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    r1 = Transfer(catalog).consolidate(src, dst, max_transfer="1K")
    assert not r1.complete
    assert (dst_root / "src/proj_a/.git/refs/heads").is_dir()
    assert not (dst_root / "src/proj_b/.git/refs/heads").exists()
    assert not (dst_root / "src/proj_clash/.git/refs/heads").exists()


@pytest.mark.parametrize(
    ("provider", "expect_complete"),
    [
        ("rclone", True),
        ("gdrive", False),
        ("onedrive", False),
    ],
)
def test_consolidate_cloud_empty_dir_mkdir_failure_by_provider(
    catalog, tmp_path, fake_rclone, provider, expect_complete
):
    src_root = tmp_path / "src"
    dst_root = tmp_path / f"dst-{provider}"
    write(src_root, "repo/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo/README.md", b"# Repo\n")
    (src_root / "repo/.git/refs/heads").mkdir(parents=True)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider=provider)
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    fake_rclone.setenv("FAKE_RCLONE_MKDIR_FAIL", "1")
    tx = Transfer(catalog)
    res = tx.consolidate(src, dst)

    if expect_complete:
        assert res.complete is True
        assert res.failed == []
        assert any("empty directories" in w for w in res.warnings)
    else:
        assert res.complete is False
        assert any(
            p == "src/repo" and "failed to carry empty directories" in why
            for p, why in res.failed
        )
        assert not (dst_root / "src/repo/.git/refs/heads").exists()
        # Re-run after clearing the failure completes and creates the empty dirs.
        fake_rclone.delenv("FAKE_RCLONE_MKDIR_FAIL")
        res2 = tx.consolidate(src, dst)
        assert res2.complete is True
        assert res2.planned == []
        assert (dst_root / "src/repo/.git/refs/heads").is_dir()


def test_consolidate_generic_rclone_non_mkdir_error_still_fails(
    catalog, tmp_path, fake_rclone, monkeypatch
):
    from keepone.stores.cloud import RcloneCloudStore

    src_root = tmp_path / "src"
    dst_root = tmp_path / "generic-dst"
    write(src_root, "repo/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo/README.md", b"# Repo\n")
    (src_root / "repo/.git/refs/heads").mkdir(parents=True)
    dst_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="rclone")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    def boom(self, src_dir, dst_dir, *, src_store=None):
        raise RuntimeError("source listing failed")

    monkeypatch.setattr(RcloneCloudStore, "carry_empty_dirs", boom)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete is False
    assert len(res.failed) == 1
    assert res.failed[0][0] == "src/repo"
    assert "failed to carry empty directories" in res.failed[0][1]
    assert "source listing failed" in res.failed[0][1]


@pytest.mark.parametrize(
    ("provider", "expect_flag"),
    [
        ("gdrive", True),
        ("onedrive", False),
        ("rclone", False),
    ],
)
def test_drive_skip_gdocs_flag_gating(
    catalog, tmp_path, fake_rclone, monkeypatch, provider, expect_flag
):
    import keepone.transfer as transfer_mod

    src_root = tmp_path / f"src-{provider}"
    dst_root = tmp_path / f"dst-{provider}"
    restore_root = tmp_path / f"restore-{provider}"
    write(src_root, "straight.txt", b"straight content\n")
    write(src_root, "dup.txt", b"source dup content\n")
    write(dst_root, "src/dup.txt", b"existing different dup\n")
    restore_root.mkdir()

    src = catalog.add_store("src", str(src_root), provider=provider)
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")
    local_dst = catalog.add_store("local", str(restore_root), provider="ssd")
    scan_store(catalog, src)
    scan_store(catalog, dst)

    calls: list[list[str]] = []
    real_run = transfer_mod.run_rclone

    def spy_run(args, *, capture=False, check=True):
        calls.append(list(args))
        return real_run(args, capture=capture, check=check)

    monkeypatch.setattr(transfer_mod, "run_rclone", spy_run)

    tx = Transfer(catalog)
    tx.consolidate(src, dst, refresh=False)
    copy_calls = [c for c in calls if c and c[0] == "copy"]
    copyto_calls = [c for c in calls if c and c[0] == "copyto"]
    assert copy_calls and copyto_calls
    for argv in copy_calls + copyto_calls:
        assert ("--drive-skip-gdocs" in argv) is expect_flag

    calls.clear()
    tx.restore(src, local_dst, refresh=False)
    restore_copy_calls = [c for c in calls if c and c[0] == "copy"]
    assert restore_copy_calls
    for argv in restore_copy_calls:
        assert ("--drive-skip-gdocs" in argv) is expect_flag


def test_consolidate_exit_8_on_copy_skips_renamed_copyto(
    catalog, tmp_path, fake_rclone, monkeypatch
):
    import keepone.transfer as transfer_mod

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    write(src_root, "big1.bin", b"A" * 2048)
    write(src_root, "big2.bin", b"B" * 2048)
    write(src_root, "dup.txt", b"new dup content\n")
    write(dst_root, "src/dup.txt", b"existing different dup\n")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)
    scan_store(catalog, dst)

    calls: list[list[str]] = []
    real_run = transfer_mod.run_rclone

    def spy_run(args, *, capture=False, check=True):
        calls.append(list(args))
        return real_run(args, capture=capture, check=check)

    monkeypatch.setattr(transfer_mod, "run_rclone", spy_run)

    res = Transfer(catalog).consolidate(src, dst, max_transfer="1K", refresh=False)
    assert not res.complete
    assert any("reached --max-transfer limit" in w for w in res.warnings)
    assert not any("exited with 8" in w for w in res.warnings)
    assert any(c and c[0] == "copy" for c in calls)
    assert not any(c and c[0] == "copyto" for c in calls)


def test_consolidate_exit_8_on_copyto_breaks_before_remaining(
    catalog, tmp_path, fake_rclone, monkeypatch
):
    import keepone.transfer as transfer_mod

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    write(src_root, "dup1.txt", b"A" * 2048)
    write(src_root, "dup2.txt", b"B" * 2048)
    write(dst_root, "src/dup1.txt", b"existing-1")
    write(dst_root, "src/dup2.txt", b"existing-2")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)
    scan_store(catalog, dst)

    calls: list[list[str]] = []
    real_run = transfer_mod.run_rclone

    def spy_run(args, *, capture=False, check=True):
        calls.append(list(args))
        if args and args[0] == "copyto":
            proc = real_run(args, capture=capture, check=False)
            # Simulate hitting the transfer limit on the first copyto.
            proc.returncode = 8
            return proc
        return real_run(args, capture=capture, check=check)

    monkeypatch.setattr(transfer_mod, "run_rclone", spy_run)

    res = Transfer(catalog).consolidate(src, dst, max_transfer="1K", refresh=False)
    assert not res.complete
    assert any("reached --max-transfer limit" in w for w in res.warnings)
    assert not any("exited with 8" in w for w in res.warnings)
    copyto_calls = [c for c in calls if c and c[0] == "copyto"]
    assert len(copyto_calls) == 1


def test_restore_cloud_max_transfer_exit_8_warning(cloud_setup, tmp_path):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    tx = Transfer(catalog)
    tx.consolidate(ssd, master)

    new = tmp_path / "restore-limit"
    new.mkdir()
    target = catalog.add_store("restore-limit", str(new), provider="ssd")

    res = tx.restore(master, target, max_transfer="10K")
    assert not res.complete
    assert any(
        "reached --max-transfer limit" in w and "restore remaining files" in w
        for w in res.warnings
    )
    assert not any("exited with 8" in w for w in res.warnings)


def test_exit_8_without_max_transfer_warning(cloud_setup, tmp_path, fake_rclone):
    catalog, ssd, _, _, master, _, _ = cloud_setup
    tx = Transfer(catalog)

    fake_rclone.setenv("FAKE_RCLONE_FAIL_AFTER", "1")
    r_cons = tx.consolidate(ssd, master)
    assert not r_cons.complete
    assert any("stopped at transfer limit (exit code 8)" in w for w in r_cons.warnings)

    fake_rclone.delenv("FAKE_RCLONE_FAIL_AFTER")
    assert tx.consolidate(ssd, master).complete

    new = tmp_path / "restore-stop"
    new.mkdir()
    target = catalog.add_store("restore-stop", str(new), provider="ssd")
    fake_rclone.setenv("FAKE_RCLONE_FAIL_AFTER", "1")
    r_rest = tx.restore(master, target)
    assert not r_rest.complete
    assert any("stopped at transfer limit (exit code 8)" in w for w in r_rest.warnings)


def test_consolidate_duplicate_warning_deduped_and_copyto_non_8_warning(
    catalog, tmp_path, fake_rclone, monkeypatch
):
    import keepone.transfer as transfer_mod

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    write(src_root, "dup1.txt", b"new-payload")
    write(src_root, "other.txt", b"other-new")
    write(dst_root, "src/dup1.txt", b"old-different")
    write(dst_root, "src/other.txt", b"other-old")
    (dst_root / ".fake-rclone-duplicates").write_text("src/dup1.txt\n")

    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("dst", str(dst_root), provider="gdrive")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    real_run = transfer_mod.run_rclone

    def fail_copyto_rc5(args, *, capture=False, check=True):
        if args and args[0] == "copyto":
            proc = real_run(args, capture=capture, check=False)
            proc.returncode = 5
            return proc
        return real_run(args, capture=capture, check=check)

    monkeypatch.setattr(transfer_mod, "run_rclone", fail_copyto_rc5)

    res = Transfer(catalog).consolidate(src, dst, refresh=True)
    dup_warnings = [w for w in res.warnings if "duplicate cloud filename 'src/dup1.txt'" in w]
    assert len(dup_warnings) == 1
    assert any("rclone copyto" in w and "exited with 5" in w for w in res.warnings)
