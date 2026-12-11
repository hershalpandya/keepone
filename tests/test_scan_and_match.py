import os

from conftest import write

from datasafe.matching import find_groups
from datasafe.scanner import files_needing_hash, hash_source, scan_source


def setup_sources(catalog, drives):
    ssd = catalog.add_source("ssd", str(drives["ssd"]), priority=20)
    hdd = catalog.add_source("hdd", str(drives["hdd"]), priority=10)
    scan_source(catalog, ssd)
    scan_source(catalog, hdd)
    return ssd, hdd


def paths(catalog, source):
    return sorted(r["rel_path"] for r in catalog.files(source.id))


def test_scan_skips_os_junk(catalog, drives):
    ssd, hdd = setup_sources(catalog, drives)
    hp = paths(catalog, hdd)
    assert ".DS_Store" not in hp and "._IMG_0001.jpg" not in hp
    assert "Backup 2012/Photos/IMG_0001.jpg" in hp


def test_scan_does_not_follow_symlinks(catalog, tmp_path):
    root = tmp_path / "d"
    write(root, "real.txt", b"data")
    os.symlink(root / "real.txt", root / "link.txt")
    s = catalog.add_source("d", str(root))
    st = scan_source(catalog, s)
    assert st.files == 1 and paths(catalog, s) == ["real.txt"]


def test_size_first_hashing_only_reads_collisions(catalog, drives):
    ssd, hdd = setup_sources(catalog, drives)
    todo = {r["rel_path"] for r in files_needing_hash(catalog, ssd)}
    assert "Docs/unique_ssd.txt" not in todo  # unique size -> cannot be a duplicate
    assert "Docs/taxes.txt" not in todo  # unique size too
    assert "Photos/2009/IMG_0001.jpg" in todo
    hash_source(catalog, ssd)
    hash_source(catalog, hdd)
    assert files_needing_hash(catalog, ssd) == []
    assert len(files_needing_hash(catalog, ssd, all_files=True)) == 2


def test_groups_ignore_names_dates_and_folders(catalog, drives):
    ssd, hdd = setup_sources(catalog, drives)
    hash_source(catalog, ssd)
    hash_source(catalog, hdd)
    groups = find_groups(catalog)
    displays = [sorted(m.rel_path for m in g.members) for g in groups]
    assert [
        "Backup 2012/Photos/Copy of IMG_0001.jpg",
        "Backup 2012/Photos/IMG_0001.jpg",
        "Photos/2009/IMG_0001.jpg",
    ] in displays
    assert ["Music/song.mp3", "old/song (1).mp3"] in displays
    # same size but different bytes is NOT a duplicate; empty files are ignored
    assert not any("old/same_size_different.bin" in d for d in displays)
    assert not any("empty1.txt" in d for d in displays)
    assert groups[0].size == 50_000  # biggest waste first
    assert groups[0].wasted_bytes == 100_000


def test_rescan_is_incremental_and_detects_changes(catalog, drives):
    ssd, hdd = setup_sources(catalog, drives)
    hash_source(catalog, ssd)
    before = {r["rel_path"]: r["sha256"] for r in catalog.files(ssd.id)}
    assert before["Music/song.mp3"]
    write(drives["ssd"], "Music/song.mp3", b"changed!" * 10, mtime=1)
    (drives["ssd"] / "Docs" / "taxes.txt").unlink()
    st = scan_source(catalog, ssd)
    after = {r["rel_path"]: r for r in catalog.files(ssd.id)}
    assert after["Music/song.mp3"]["sha256"] is None  # stale hash cleared
    assert after["Photos/2009/IMG_0001.jpg"]["sha256"] == before["Photos/2009/IMG_0001.jpg"]  # kept
    assert "Docs/taxes.txt" not in after and st.missing == 1


def test_hardlinks_are_not_duplicates(catalog, tmp_path):
    root = tmp_path / "d"
    a = write(root, "a.bin", os.urandom(1000))
    os.link(a, root / "hardlink.bin")
    s = catalog.add_source("d", str(root))
    scan_source(catalog, s)
    hash_source(catalog, s, all_files=True)
    assert find_groups(catalog) == []


def test_hash_skips_files_changed_since_scan(catalog, tmp_path):
    root = tmp_path / "d"
    write(root, "a.bin", b"1" * 100)
    write(root, "b.bin", b"2" * 100)
    s = catalog.add_source("d", str(root))
    scan_source(catalog, s)
    write(root, "a.bin", b"3" * 101)
    st = hash_source(catalog, s)
    assert st.hashed == 1 and "changed since scan" in st.errors[0]


def test_report_warns_when_hashing_ran_too_early(catalog, drives):
    from datasafe.report import build_report

    ssd = catalog.add_source("ssd", str(drives["ssd"]), priority=20)
    scan_source(catalog, ssd)
    hash_source(catalog, ssd)  # hdd not scanned yet: no cross-drive collisions known
    hdd = catalog.add_source("hdd", str(drives["hdd"]))
    scan_source(catalog, hdd)
    hash_source(catalog, hdd)
    report = build_report(catalog)
    assert "NOT COMPLETE" in report and "datasafe hash ssd" in report
    hash_source(catalog, ssd)  # re-running picks up the new collisions
    assert "NOT COMPLETE" not in build_report(catalog)
    assert len(find_groups(catalog)) == 2
