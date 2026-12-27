import os

import pytest
from conftest import lsjson, write

from keepone.cli import main
from keepone.consolidate import consolidate, verify_store
from keepone.scanner import hash_store, scan_store
from keepone.stores import UnsupportedOperation, VolumeInfo, VolumeInspector


def test_consolidate_copies_unique_content_once(catalog, drives, tmp_path):
    ssd = catalog.add_store("ssd", str(drives["ssd"]), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(drives["hdd"]), provider="hdd", priority=10)
    master_root = tmp_path / "Master"
    master_root.mkdir()
    master = catalog.add_store("master", str(master_root), provider="hdd", priority=100)
    for s in (ssd, hdd, master):
        scan_store(catalog, s)
    for s in (ssd, hdd, master):
        hash_store(catalog, s, all_files=True)
    r1 = consolidate(catalog, ssd, master)
    assert len(r1.copied) == 4 and not r1.errors
    r2 = consolidate(catalog, hdd, master)
    # hdd photo/song copies already on master; only the different file is new
    copied = sorted(os.path.relpath(p, master_root) for p in r2.copied)
    assert copied == ["hdd/old/same_size_different.bin"]
    assert (master_root / "ssd/Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    assert consolidate(catalog, ssd, master).copied == []  # idempotent
    v = verify_store(catalog, master)
    assert v.ok == 5 and not v.corrupted


def test_consolidate_dry_run_and_name_clash(catalog, tmp_path):
    src_root, master_root = tmp_path / "src", tmp_path / "M"
    write(src_root, "a.txt", b"new content")
    write(master_root, "src/a.txt", b"different existing file")
    src = catalog.add_store("src", str(src_root), provider="ssd")
    master = catalog.add_store("master", str(master_root), provider="hdd")
    for s in (src, master):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)
    assert consolidate(catalog, src, master, dry_run=True).copied
    assert not (master_root / "src/a (2).txt").exists()
    consolidate(catalog, src, master)
    assert (master_root / "src/a.txt").read_bytes() == b"different existing file"
    assert (master_root / "src/a (2).txt").read_bytes() == b"new content"


def test_verify_detects_bit_rot(catalog, tmp_path):
    root = tmp_path / "M"
    write(root, "a.bin", b"\x00" * 1000)
    s = catalog.add_store("m", str(root), provider="hdd")
    scan_store(catalog, s)
    hash_store(catalog, s, all_files=True)
    data = bytearray((root / "a.bin").read_bytes())
    data[500] = 1
    (root / "a.bin").write_bytes(bytes(data))
    assert verify_store(catalog, s).corrupted == [str(root / "a.bin")]


def test_cli_end_to_end(drives, tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    def run(*a):
        return main(["--catalog", db, *a])
    assert run("init") == 0
    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "hdd", str(drives["hdd"]), "--provider", "hdd", "--priority", "10") == 0
    assert run("add-store", "gdrive", "gdrive:", "--provider", "rclone") == 0
    assert run("stores") == 0
    stores_out = capsys.readouterr().out
    assert "ssd" in stores_out and "hdd" in stores_out and "gdrive" in stores_out
    listing = tmp_path / "g.lsjson"
    listing.write_text(lsjson([{"Path": "x.bin", "Size": 5, "Hashes": {"md5": "0" * 32}}]))
    assert run("scan", "gdrive", "--json", str(listing)) == 0
    scan_out = capsys.readouterr().out
    assert "Scanned gdrive: 1 files" in scan_out
    assert "without hash 0;" in scan_out
    for s in ("ssd", "hdd"):
        assert run("scan", s) == 0
    for s in ("ssd", "hdd"):
        assert run("hash", s) == 0
    assert run("verify", "ssd") == 0
    assert run("report") == 0
    out = capsys.readouterr().out
    assert "Duplicate groups: 2" in out
    plan = tmp_path / "plan.csv"
    assert run("plan", "--out", str(plan)) == 0
    assert run("apply", str(plan), "--dry-run") == 0
    assert (drives["hdd"] / "old/song (1).mp3").exists()
    assert run("apply", str(plan)) == 0
    out = capsys.readouterr().out
    run_id = out.split("Run id: ")[1].split()[0]
    assert not (drives["hdd"] / "old/song (1).mp3").exists()
    assert run("undo", run_id) == 0
    assert (drives["hdd"] / "old/song (1).mp3").exists()
    assert run("scan", "nope") == 1  # unknown store -> friendly error


def test_cli_purge_requires_typed_confirmation(drives, tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "cat.db")
    def run(*a):
        return main(["--catalog", db, *a])
    run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd", "--priority", "20")
    run("add-store", "hdd", str(drives["hdd"]), "--provider", "hdd")
    for s in ("ssd", "hdd"):
        run("scan", s)
    for s in ("ssd", "hdd"):
        run("hash", s)
    plan = tmp_path / "plan.csv"
    run("plan", "--out", str(plan))
    run("apply", str(plan))
    run_id = capsys.readouterr().out.split("Run id: ")[1].split()[0]
    monkeypatch.setattr("builtins.input", lambda _: "no")
    assert run("purge", run_id) == 1
    assert (drives["hdd"] / ".keepone-quarantine" / run_id).exists()
    monkeypatch.setattr("builtins.input", lambda _: run_id)
    assert run("purge", run_id) == 0
    assert not (drives["hdd"] / ".keepone-quarantine" / run_id).exists()


def test_cli_import_rclone_removed(tmp_path):
    db = str(tmp_path / "cat.db")
    with pytest.raises(SystemExit) as exc:
        main(["--catalog", db, "import-rclone", "gdrive"])
    assert exc.value.code != 0


def test_cli_cloud_scan_hash_verify_and_cloud_list_dir(drives, tmp_path, fake_rclone, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    cloud = tmp_path / "cloud"
    cloud.mkdir()
    write(cloud, "Photos/2009/IMG_0001.jpg", drives["photo"])
    write(cloud, "Music/song.mp3", drives["song"])

    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "gdrive", str(cloud), "--provider", "gdrive", "--priority", "5") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0

    # Live cloud scan via fake_rclone
    assert run("scan", "gdrive") == 0
    out = capsys.readouterr().out
    assert "Scanned gdrive: 2 files" in out
    assert "without hash 0;" in out

    # Offline --json scan on cloud store
    listing = tmp_path / "g.lsjson"
    listing.write_text(
        lsjson(
            [
                {"Path": "doc.gdoc", "Size": -1, "Hashes": {}},
                {"Path": "extra.bin", "Size": 4, "Hashes": {"md5": "a" * 32}},
            ]
        )
    )
    assert run("scan", "gdrive", "--json", str(listing)) == 0
    out = capsys.readouterr().out
    assert "Scanned gdrive: 2 files" in out
    assert "without hash 1;" in out

    # Restore live cloud catalog state
    assert run("scan", "gdrive") == 0
    capsys.readouterr()

    # Cloud hash exits 0 gracefully without downloading
    assert run("hash", "gdrive") == 0
    assert "does not support local hashing" in capsys.readouterr().out

    # Verify clean cloud store returns 0
    assert run("verify", "gdrive") == 0
    assert "OK 2; corrupted 0; missing 0; not hashed 0; new 0" in capsys.readouterr().out

    # Export cloud deletes via apply --cloud-list-dir
    plan = tmp_path / "plan.csv"
    cloud_lists = tmp_path / "cloud-lists"
    assert run("plan", "--out", str(plan), "--include-cloud") == 0
    assert run("apply", str(plan), "--cloud-list-dir", str(cloud_lists)) == 0
    out = capsys.readouterr().out
    assert "Cloud list for gdrive:" in out
    assert any(cloud_lists.iterdir())

    # Verify detects corruption and missing on cloud store (returns 2)
    (cloud / "Music/song.mp3").write_bytes(b"\0" * len(drives["song"]))
    (cloud / "Photos/2009/IMG_0001.jpg").unlink()
    assert run("verify", "gdrive") == 2
    out = capsys.readouterr().out
    assert "corrupted 1; missing 1" in out
    assert "CORRUPTED Music/song.mp3" in out
    assert "missing Photos/2009/IMG_0001.jpg" in out


def test_cli_stores_volume_info_and_offline(tmp_path, monkeypatch, capsys):
    apfs_root = tmp_path / "apfs"
    ntfs_root = tmp_path / "ntfs"
    offline_root = tmp_path / "unplugged"
    apfs_root.mkdir()
    ntfs_root.mkdir()

    class _FixtureInspector(VolumeInspector):
        def inspect(self, path):
            if path.resolve() == apfs_root.resolve():
                return VolumeInfo(filesystem="APFS", writable=True)
            if path.resolve() == ntfs_root.resolve():
                return VolumeInfo(filesystem="NTFS", writable=False)
            return None

    monkeypatch.setattr("keepone.stores.local.default_volume_inspector", lambda: _FixtureInspector())

    db = str(tmp_path / "cat.db")
    assert main(["--catalog", db, "add-store", "fast", str(apfs_root), "--provider", "ssd"]) == 0
    assert main(["--catalog", db, "add-store", "win", str(ntfs_root), "--provider", "hdd"]) == 0
    assert main(["--catalog", db, "add-store", "away", str(offline_root), "--provider", "hdd"]) == 0
    capsys.readouterr()

    assert main(["--catalog", db, "stores"]) == 0
    out = capsys.readouterr().out
    lines = {line.split()[0]: line for line in out.strip().splitlines()}
    assert "rw hashes=sha256/md5/sha1/quickxor fs=APFS" in lines["fast"]
    assert "r hashes=sha256/md5/sha1/quickxor fs=NTFS (read-only)" in lines["win"]
    assert "[offline]" in lines["away"]


def test_consolidate_refuses_readonly_master(catalog, tmp_path, monkeypatch):
    src_root = tmp_path / "src"
    master_root = tmp_path / "ntfs-master"
    write(src_root, "doc.txt", b"hello")
    master_root.mkdir()

    class _ReadOnlyInspector(VolumeInspector):
        def inspect(self, path):
            if path.resolve() == master_root.resolve():
                return VolumeInfo(filesystem="NTFS", writable=False)
            return VolumeInfo(filesystem="APFS", writable=True)

    monkeypatch.setattr("keepone.stores.local.default_volume_inspector", lambda: _ReadOnlyInspector())

    src = catalog.add_store("src", str(src_root), provider="ssd")
    master = catalog.add_store("master", str(master_root), provider="hdd")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    with pytest.raises(UnsupportedOperation, match="read-only"):
        consolidate(catalog, src, master)
    assert list(master_root.iterdir()) == []
