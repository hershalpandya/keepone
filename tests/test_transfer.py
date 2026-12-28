import os
import shutil
from collections import namedtuple

import pytest
from conftest import write

from keepone.matching import find_groups
from keepone.planner import build_plan
from keepone.scanner import hash_store, scan_store
from keepone.stores import UnsupportedOperation, VolumeInfo, VolumeInspector, create_store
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
