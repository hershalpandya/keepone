import os

from conftest import lsjson, write

from keepone.cli import main
from keepone.consolidate import consolidate, verify_store
from keepone.scanner import hash_store, scan_store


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
    assert run("import-rclone", "gdrive", "--json", str(listing)) == 0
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
