import csv
import hashlib
import os

import pytest
from conftest import write

from keepone import cli
from keepone.cloud import import_entries
from keepone.executor import apply_plan, export_cloud_deletes, purge_run, undo_run, verify_pair
from keepone.matching import find_groups
from keepone.planner import build_plan, choose_keeper, junk_score, read_plan, write_plan
from keepone.scanner import QUARANTINE_DIR, hash_store, scan_store
from keepone.units import build_unit_protection


@pytest.fixture
def world(catalog, drives):
    ssd = catalog.add_store("ssd", str(drives["ssd"]), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(drives["hdd"]), provider="hdd", priority=10)
    for s in (ssd, hdd):  # scan everything first, then hash (as documented)
        scan_store(catalog, s)
    for s in (ssd, hdd):
        hash_store(catalog, s)
    return catalog, ssd, hdd, drives


def plan_rows(catalog, tmp_path, **kw):
    out = tmp_path / "plan.csv"
    write_plan(build_plan(find_groups(catalog), **kw), out)
    return out, read_plan(out)


def test_junk_score():
    assert junk_score("Backup/Copy of IMG.jpg")
    assert junk_score("old/song (1).mp3")
    assert junk_score("x/report - Copy.docx")
    assert junk_score("$RECYCLE.BIN/a.jpg")
    assert not junk_score("Photos/2009/IMG_0001.jpg")
    assert not junk_score("Copyright/notes.txt")


def test_keeper_prefers_priority_then_clean_path(world):
    catalog, ssd, hdd, drives = world
    for g in find_groups(catalog):
        k = choose_keeper(g)
        assert k.store.name == "ssd"


def test_keeper_prefers_a_clean_path_at_equal_priority(catalog, tmp_path):
    root = tmp_path / "drive"
    for rel in ("Copy of a.jpg", "Photos/Family album/a.jpg"):
        write(root, rel, b"same bytes")
    store = catalog.add_store("drive", str(root), provider="ssd")
    scan_store(catalog, store)
    hash_store(catalog, store)
    (group,) = find_groups(catalog)
    assert choose_keeper(group).rel_path == "Photos/Family album/a.jpg"


def test_plan_never_removes_every_copy(world, tmp_path):
    catalog, *_ = world
    _, rows = plan_rows(catalog, tmp_path)
    by_group = {}
    for r in rows:
        by_group.setdefault(r["group"], []).append(r)
    for rs in by_group.values():
        keeps = [r for r in rs if r["action"] == "keep" and r["file_id"] == r["keeper_file_id"]]
        assert len(keeps) == 1
        assert all(r["file_id"] != r["keeper_file_id"] for r in rs if r["action"] == "quarantine")


def test_delete_from_restricts_cleanup(world, tmp_path):
    catalog, ssd, hdd, drives = world
    _, rows = plan_rows(catalog, tmp_path, delete_from={"ssd"})
    assert not [r for r in rows if r["action"] == "quarantine"]  # keepers are on ssd, others on hdd


def test_full_cycle_apply_undo(world, tmp_path):
    catalog, ssd, hdd, drives = world
    plan, rows = plan_rows(catalog, tmp_path)
    q = [r for r in rows if r["action"] == "quarantine"]
    assert {r["path"] for r in q} == {
        "Backup 2012/Photos/IMG_0001.jpg", "Backup 2012/Photos/Copy of IMG_0001.jpg", "old/song (1).mp3"}

    dry = apply_plan(catalog, rows, dry_run=True)
    assert len(dry.done) == 3 and dry.run_id is None
    assert (drives["hdd"] / "old/song (1).mp3").exists()

    res = apply_plan(catalog, rows)
    assert len(res.done) == 3 and not res.skipped
    assert not (drives["hdd"] / "old/song (1).mp3").exists()
    qfile = drives["hdd"] / QUARANTINE_DIR / res.run_id / "old/song (1).mp3"
    assert qfile.read_bytes() == drives["song"]
    assert (drives["ssd"] / "Music/song.mp3").exists()  # keeper untouched

    # applying the same plan again does nothing harmful
    again = apply_plan(catalog, rows)
    assert not again.done and len(again.skipped) == 3

    u = undo_run(catalog, res.run_id)
    assert len(u.restored) == 3 and not u.problems
    assert (drives["hdd"] / "old/song (1).mp3").read_bytes() == drives["song"]
    assert len(find_groups(catalog)) == 2


def test_apply_then_purge(world, tmp_path):
    catalog, ssd, hdd, drives = world
    _, rows = plan_rows(catalog, tmp_path)
    res = apply_plan(catalog, rows)
    p = purge_run(catalog, res.run_id)
    assert len(p.deleted) == 3 and p.bytes == 130_000
    assert not (drives["hdd"] / QUARANTINE_DIR / res.run_id).exists()
    assert (drives["ssd"] / "Photos/2009/IMG_0001.jpg").read_bytes() == drives["photo"]
    assert undo_run(catalog, res.run_id).restored == []


def test_skips_when_file_modified_after_planning(world, tmp_path):
    catalog, ssd, hdd, drives = world
    _, rows = plan_rows(catalog, tmp_path)
    tampered = bytearray(drives["song"])
    tampered[100] ^= 0xFF
    (drives["hdd"] / "old/song (1).mp3").write_bytes(bytes(tampered))  # same size, different bytes
    res = apply_plan(catalog, rows)
    reasons = dict(res.skipped)
    assert "byte-by-byte comparison FAILED" in reasons["hdd:old/song (1).mp3"]
    assert (drives["hdd"] / "old/song (1).mp3").exists()


def test_skips_when_keeper_changed_or_missing(world, tmp_path):
    catalog, ssd, hdd, drives = world
    _, rows = plan_rows(catalog, tmp_path)
    (drives["ssd"] / "Music/song.mp3").unlink()
    write(drives["ssd"], "Photos/2009/IMG_0001.jpg", b"\0" * 50_000)
    res = apply_plan(catalog, rows)
    assert res.done == []
    assert all(("not found" in why) or ("FAILED" in why) for _, why in res.skipped)


def test_skips_when_drive_unplugged(world, tmp_path):
    catalog, ssd, hdd, drives = world
    _, rows = plan_rows(catalog, tmp_path)
    drives["ssd"].rename(drives["ssd"].with_name("SSD-unplugged"))
    res = apply_plan(catalog, rows)
    assert res.done == [] and all("not plugged in" in why for _, why in res.skipped)


def test_edited_plan_cannot_remove_keeper(world, tmp_path):
    catalog, ssd, hdd, drives = world
    plan, rows = plan_rows(catalog, tmp_path)
    for r in rows:  # user mistakenly marks keepers for quarantine too
        if r["file_id"] == r["keeper_file_id"]:
            r["action"] = "quarantine"
    res = apply_plan(catalog, rows)
    assert (drives["ssd"] / "Photos/2009/IMG_0001.jpg").exists()
    assert (drives["ssd"] / "Music/song.mp3").exists()
    assert any("own keeper" in why for _, why in res.skipped)


def test_user_can_veto_rows_by_editing_csv(world, tmp_path):
    catalog, ssd, hdd, drives = world
    plan, rows = plan_rows(catalog, tmp_path)
    with open(plan, newline="") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        if r["path"] == "old/song (1).mp3":
            r["action"] = "keep"
    res = apply_plan(catalog, rows)
    assert (drives["hdd"] / "old/song (1).mp3").exists() and len(res.done) == 2


def test_rows_with_tampered_paths_are_rejected(world, tmp_path):
    catalog, ssd, hdd, drives = world
    _, rows = plan_rows(catalog, tmp_path)
    for r in rows:
        if r["action"] == "quarantine":
            r["path"] = "Docs/unique_ssd.txt"
    res = apply_plan(catalog, rows)
    assert res.done == [] and all("does not match catalog" in why for _, why in res.skipped)


def test_undo_refuses_to_overwrite(world, tmp_path):
    catalog, ssd, hdd, drives = world
    _, rows = plan_rows(catalog, tmp_path)
    res = apply_plan(catalog, rows)
    write(drives["hdd"], "old/song (1).mp3", b"new file the user made")
    u = undo_run(catalog, res.run_id)
    assert len(u.restored) == 2 and u.problems
    assert (drives["hdd"] / "old/song (1).mp3").read_bytes() == b"new file the user made"


def test_verify_pair(tmp_path):
    a, b = write(tmp_path, "a", b"x" * 5000), write(tmp_path, "b", b"x" * 5000)
    same, ha, hb = verify_pair(a, b, chunk_size=100)
    assert same and ha == hb
    b.write_bytes(b"x" * 4999 + b"y")
    same, ha, hb = verify_pair(a, b, chunk_size=100)
    assert not same


def test_cloud_copies_kept_unless_asked(world, tmp_path):
    catalog, ssd, hdd, drives = world
    import hashlib

    g = catalog.add_store("gdrive", "gdrive:", provider="rclone")
    import_entries(catalog, g, [{"Path": "p.jpg", "Size": 50_000, "Hashes": {"md5": hashlib.md5(drives["photo"]).hexdigest()}}])
    _, rows = plan_rows(catalog, tmp_path)
    assert all(r["action"] == "keep" for r in rows if r["store"] == "gdrive")
    _, rows = plan_rows(catalog, tmp_path, include_cloud=True)
    assert [r["action"] for r in rows if r["store"] == "gdrive"] == ["cloud-delete"]
    lists, skipped = export_cloud_deletes(catalog, rows, tmp_path / "lists")
    assert skipped == []
    assert lists[0][2] == 1 and (tmp_path / "lists/cloud-delete-gdrive.txt").read_text() == "p.jpg\n"
    assert "--dry-run" in lists[0][3]
    apply_plan(catalog, rows)  # cloud rows are never executed by apply
    assert [r["present"] for r in catalog.files(g.id)] == [1]


def test_conflicting_group_is_never_planned(catalog, tmp_path):
    # two cloud files with same md5 but different quickxor: impossible unless corrupt; must be ignored
    s = catalog.add_store("one", "one:", provider="rclone")
    import_entries(catalog, s, [
        {"Path": "a", "Size": 10, "Hashes": {"md5": "1" * 32, "quickxor": "a" * 40}},
        {"Path": "b", "Size": 10, "Hashes": {"md5": "1" * 32, "quickxor": "b" * 40}},
    ])
    groups = find_groups(catalog)
    assert groups[0].conflict
    assert build_plan(groups, include_cloud=True) == []


def _scan_and_hash(catalog, *stores):
    for s in stores:
        scan_store(catalog, s)
    for s in stores:
        hash_store(catalog, s)


def test_plan_protects_atomic_folders_code_bundle_nested_and_container_rule(catalog, tmp_path):
    keep_root = tmp_path / "keep"
    dup_root = tmp_path / "dup"

    # Higher-priority loose copies win keeper, forcing lower-priority dup copies to be evaluated.
    payloads = {
        "code": b"code-bytes-unique-1",
        "bundle": b"bundle-bytes-unique-2",
        "marker": b"bundle-marker-bytes-3",
        "nested": b"nested-bytes-unique-4",
        "container_code": b"container-code-bytes-5",
        "review_code": b"review-code-bytes-6",
        "review_bundle": b"review-bundle-bytes-7",
        "git_file": b"git-file-bytes-8",
    }
    for name, data in payloads.items():
        write(keep_root, f"Loose/{name}.bin", data)

    # Code repo Atomic Folder
    write(dup_root, "repos/app/pyproject.toml", b"[project]\nname='app'\n")
    write(dup_root, "repos/app/src/main.py", payloads["code"])
    write(dup_root, "repos/app/.git/config", payloads["git_file"])

    # .keepone-bundle Atomic Folder (protecting marker file itself + descendant)
    write(dup_root, "bundles/trip/.keepone-bundle", payloads["marker"])
    write(dup_root, "bundles/trip/sub/file.bin", payloads["bundle"])

    # Nested Atomic Folder: outer pyproject.toml wins over inner package.json
    write(dup_root, "outer/pyproject.toml", b"[project]\nname='outer'\n")
    write(dup_root, "outer/inner/package.json", b"{}")
    write(dup_root, "outer/inner/nested.bin", payloads["nested"])

    # Container-folder rule: bare Makefile directly inside <store_name>/ or _Review/<store_name>/
    # must NOT make the container an Atomic Folder, whereas .keepone-bundle MUST.
    write(dup_root, "dup/Makefile", b"all:\n")
    write(dup_root, "dup/loose_in_container.bin", payloads["container_code"])
    write(dup_root, "_Review/dup/Makefile", b"all:\n")
    write(dup_root, "_Review/dup/loose_in_review.bin", payloads["review_code"])

    review_bundle_root = tmp_path / "rb"
    write(review_bundle_root, "Loose/review_bundle.bin", payloads["review_bundle"])
    write(dup_root, "_Review/rb/.keepone-bundle", b"")
    write(dup_root, "_Review/rb/kept_by_bundle.bin", payloads["review_bundle"])

    s_keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    s_dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    s_rb = catalog.add_store("rb", str(review_bundle_root), provider="ssd", priority=60)
    _scan_and_hash(catalog, s_keep, s_dup, s_rb)

    # Also test cloud Atomic Folder with include_cloud=True
    cloud = catalog.add_store("gdrive", "gdrive:", provider="rclone", priority=5)
    import_entries(catalog, cloud, [
        {"Path": "cloud_proj/pyproject.toml", "Size": 10, "Hashes": {"md5": "a" * 32}},
        {
            "Path": "cloud_proj/code.bin",
            "Size": len(payloads["code"]),
            "Hashes": {"md5": hashlib.md5(payloads["code"]).hexdigest()},
        },
    ])

    _, rows = plan_rows(
        catalog,
        tmp_path,
        delete_from={"dup", "gdrive"},
        include_cloud=True,
        unit_protection=build_unit_protection(catalog),
    )
    by_key = {(r["store"], r["path"]): r for r in rows}

    # Protected Atomic Folder members (including delete_from and cloud)
    for key, expected_fragment in [
        (("dup", "repos/app/src/main.py"), "Atomic Folder (repos/app, code: .git)"),
        (("dup", "repos/app/.git/config"), "Atomic Folder (repos/app, code: .git)"),
        (("dup", "bundles/trip/sub/file.bin"), "Atomic Folder (bundles/trip, bundle: .keepone-bundle)"),
        (("dup", "bundles/trip/.keepone-bundle"), "Atomic Folder (bundles/trip, bundle: .keepone-bundle)"),
        (("dup", "outer/inner/nested.bin"), "Atomic Folder (outer, code: pyproject.toml)"),
        (("dup", "_Review/rb/kept_by_bundle.bin"), "Atomic Folder (_Review/rb, bundle: .keepone-bundle)"),
        (("gdrive", "cloud_proj/code.bin"), "Atomic Folder (cloud_proj, code: pyproject.toml)"),
    ]:
        assert by_key[key]["action"] == "keep", key
        assert expected_fragment in by_key[key]["reason"], by_key[key]

    # Bare code markers directly inside <store_name>/ and _Review/<store_name>/ are ignored
    assert by_key[("dup", "dup/loose_in_container.bin")]["action"] == "quarantine"
    assert by_key[("dup", "_Review/dup/loose_in_review.bin")]["action"] == "quarantine"


def test_plan_protects_sidecar_and_primary_with_distinct_reasons_and_precedence(catalog, tmp_path):
    keep_root = tmp_path / "keep"
    dup_root = tmp_path / "dup"

    photo_dup = b"photo-with-unique-sidecar"
    photo_with_dup_xmp = b"photo-with-dup-xmp"
    xmp_dup = b"xmp-sidecar-bytes"
    xmp_orphan = b"xmp-orphan-bytes"
    atomic_photo = b"atomic-photo-bytes"
    atomic_xmp = b"atomic-xmp-bytes"

    for name, data in [
        ("photo_dup.jpg", photo_dup),
        ("photo_with_dup_xmp.jpg", photo_with_dup_xmp),
        ("dup_sidecar.xmp", xmp_dup),
        ("orphan_ref.xmp", xmp_orphan),
        ("atomic_photo.jpg", atomic_photo),
        ("atomic_xmp.xmp", atomic_xmp),
    ]:
        write(keep_root, f"Loose/{name}", data)

    # Unique sidecar (not duplicated anywhere, so absent from plan.csv) still protects its primary
    write(dup_root, "Album1/IMG_001.jpg", photo_dup)
    write(dup_root, "Album1/IMG_001.jpg.xmp", b"unique-xmp-not-in-any-group")

    # Duplicated primary + duplicated sidecar
    write(dup_root, "Album2/IMG_002.jpg", photo_with_dup_xmp)
    write(dup_root, "Album2/IMG_002.xmp", xmp_dup)

    # Orphan .xmp (no matching photo/video sibling) is NOT protected
    write(dup_root, "Orphans/alone.xmp", xmp_orphan)

    # Atomic Folder precedence over Sidecar pairing
    write(dup_root, "Project/pyproject.toml", b"[project]\nname='p'\n")
    write(dup_root, "Project/IMG_003.jpg", atomic_photo)
    write(dup_root, "Project/IMG_003.jpg.xmp", atomic_xmp)

    s_keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    s_dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    _scan_and_hash(catalog, s_keep, s_dup)

    _, rows = plan_rows(catalog, tmp_path, unit_protection=build_unit_protection(catalog))
    by_key = {(r["store"], r["path"]): r for r in rows}

    # Unique sidecar absent from plan.csv
    assert ("dup", "Album1/IMG_001.jpg.xmp") not in by_key

    # Primary with unique sidecar is protected as Sidecar primary
    r_primary1 = by_key[("dup", "Album1/IMG_001.jpg")]
    assert r_primary1["action"] == "keep"
    assert "Sidecar primary" in r_primary1["reason"]

    # Primary + sidecar both protected with distinct reasons
    r_primary2 = by_key[("dup", "Album2/IMG_002.jpg")]
    r_sidecar2 = by_key[("dup", "Album2/IMG_002.xmp")]
    assert r_primary2["action"] == "keep" and "Sidecar primary" in r_primary2["reason"]
    assert r_sidecar2["action"] == "keep" and "Sidecar:" in r_sidecar2["reason"]

    # Orphan .xmp is still quarantined
    assert by_key[("dup", "Orphans/alone.xmp")]["action"] == "quarantine"

    # Atomic Folder takes precedence over Sidecar pairing for both files
    r_ap = by_key[("dup", "Project/IMG_003.jpg")]
    r_ax = by_key[("dup", "Project/IMG_003.jpg.xmp")]
    assert r_ap["action"] == "keep" and "Atomic Folder (Project" in r_ap["reason"]
    assert r_ax["action"] == "keep" and "Atomic Folder (Project" in r_ax["reason"]


def test_plan_protects_hard_link_aliases_both_directions(catalog, tmp_path):
    keep_root = tmp_path / "keep"
    dup_root = tmp_path / "dup"

    data_a = b"hardlink-data-a"
    data_b = b"hardlink-data-b"
    write(keep_root, "a.bin", data_a)
    write(keep_root, "b.bin", data_b)

    # Case 1: primary scanned path sorts before Atomic Folder ("A_loose" < "Z_proj")
    p_a_orig = write(dup_root, "A_loose/file_a.bin", data_a)
    write(dup_root, "Z_proj/pyproject.toml", b"[project]\nname='z'\n")
    (dup_root / "Z_proj/file_a.bin").parent.mkdir(parents=True, exist_ok=True)
    os.link(p_a_orig, dup_root / "Z_proj/file_a.bin")

    # Case 2: primary scanned path is inside Atomic Folder ("A_proj" < "Z_loose")
    write(dup_root, "A_proj/pyproject.toml", b"[project]\nname='a'\n")
    p_b_orig = write(dup_root, "A_proj/file_b.bin", data_b)
    (dup_root / "Z_loose").mkdir(parents=True, exist_ok=True)
    os.link(p_b_orig, dup_root / "Z_loose/file_b.bin")

    s_keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    s_dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    _scan_and_hash(catalog, s_keep, s_dup)

    _, rows = plan_rows(catalog, tmp_path, unit_protection=build_unit_protection(catalog))
    dup_rows = [r for r in rows if r["store"] == "dup"]
    assert len(dup_rows) == 2
    for r in dup_rows:
        assert r["action"] == "keep"
        assert "Atomic Folder" in r["reason"]


def test_choose_keeper_unchanged_when_higher_priority_loose_competes_with_protected(catalog, tmp_path):
    keep_root = tmp_path / "keep"
    dup_root = tmp_path / "dup"
    payload = b"keeper-priority-test"
    write(keep_root, "photo.jpg", payload)
    write(dup_root, "repo/pyproject.toml", b"[project]\nname='r'\n")
    write(dup_root, "repo/photo.jpg", payload)

    s_keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    s_dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    _scan_and_hash(catalog, s_keep, s_dup)

    (group,) = find_groups(catalog)
    assert choose_keeper(group).store.name == "keep"

    _, rows = plan_rows(catalog, tmp_path, unit_protection=build_unit_protection(catalog))
    by_store = {r["store"]: r for r in rows}
    assert by_store["keep"]["action"] == "keep"
    assert by_store["keep"]["reason"].startswith("keeper:")
    assert by_store["dup"]["action"] == "keep"
    assert "Atomic Folder (repo" in by_store["dup"]["reason"]


def test_apply_plan_and_dry_run_refuse_protected_unit_rows(catalog, tmp_path):
    keep_root = tmp_path / "keep"
    dup_root = tmp_path / "dup"

    atomic_data = b"apply-atomic-bytes"
    marker_data = b"apply-marker-bytes"
    primary_data = b"apply-primary-bytes"
    sidecar_data = b"apply-sidecar-bytes"
    alias_data = b"apply-alias-bytes"

    for name, data in [
        ("atomic.bin", atomic_data),
        ("marker.bin", marker_data),
        ("primary.jpg", primary_data),
        ("sidecar.xmp", sidecar_data),
        ("alias.bin", alias_data),
    ]:
        write(keep_root, f"Keep/{name}", data)

    write(dup_root, "bundle/.keepone-bundle", marker_data)
    write(dup_root, "bundle/atomic.bin", atomic_data)
    write(dup_root, "album/primary.jpg", primary_data)
    write(dup_root, "album/primary.jpg.xmp", sidecar_data)

    # Create a loose hard link alias of an Atomic Folder member.
    write(dup_root, "proj/pyproject.toml", b"[project]\nname='proj'\n")
    proj_file = write(dup_root, "proj/in_proj.bin", alias_data)
    (dup_root / "loose").mkdir(parents=True, exist_ok=True)
    os.link(proj_file, dup_root / "loose/alias.bin")

    s_keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    s_dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    _scan_and_hash(catalog, s_keep, s_dup)

    # Build a stale/edited plan without unit_protection so every dup copy is marked quarantine.
    _, rows = plan_rows(catalog, tmp_path)
    q_paths = {r["path"] for r in rows if r["action"] == "quarantine"}
    assert "bundle/.keepone-bundle" in q_paths
    assert "bundle/atomic.bin" in q_paths
    assert "album/primary.jpg" in q_paths
    assert "album/primary.jpg.xmp" in q_paths

    # Replace the dup row for alias_data with the loose hard-link path (as a stale/edited plan could).
    loose_row = catalog.db.execute(
        "SELECT id, rel_path FROM files WHERE store_id = ? AND rel_path = ?",
        (s_dup.id, "loose/alias.bin"),
    ).fetchone()
    for r in rows:
        if r["action"] == "quarantine" and r["path"] == "proj/in_proj.bin":
            r["file_id"] = str(loose_row["id"])
            r["path"] = loose_row["rel_path"]

    dry = apply_plan(catalog, rows, dry_run=True)
    real = apply_plan(catalog, rows, dry_run=False)

    assert dry.done == [] and real.done == []
    assert dry.skipped == real.skipped
    assert len(real.skipped) == 5

    reasons = dict(real.skipped)
    assert "Atomic Folder (bundle, bundle: .keepone-bundle)" in reasons["dup:bundle/.keepone-bundle"]
    assert "Atomic Folder (bundle, bundle: .keepone-bundle)" in reasons["dup:bundle/atomic.bin"]
    assert "Sidecar primary" in reasons["dup:album/primary.jpg"]
    assert "Sidecar:" in reasons["dup:album/primary.jpg.xmp"]
    assert "Atomic Folder (proj, code: pyproject.toml)" in reasons["dup:loose/alias.bin"]
    assert all("stale or edited plan?" in why for why in reasons.values())

    # All files untouched on disk.
    for rel in (
        "bundle/.keepone-bundle",
        "bundle/atomic.bin",
        "album/primary.jpg",
        "album/primary.jpg.xmp",
        "loose/alias.bin",
        "proj/in_proj.bin",
    ):
        assert (dup_root / rel).exists(), rel


def test_export_cloud_deletes_refuses_protected_unit_rows(catalog, tmp_path):
    keep_root = tmp_path / "keep"
    atomic_data = b"cloud-atomic-bytes"
    primary_data = b"cloud-primary-bytes"
    sidecar_data = b"cloud-sidecar-bytes"

    write(keep_root, "atomic.bin", atomic_data)
    write(keep_root, "primary.jpg", primary_data)
    write(keep_root, "sidecar.xmp", sidecar_data)

    s_keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    cloud = catalog.add_store("gdrive", "gdrive:", provider="rclone", priority=5)
    import_entries(catalog, cloud, [
        {"Path": "repo/pyproject.toml", "Size": 10, "Hashes": {"md5": "b" * 32}},
        {
            "Path": "repo/atomic.bin",
            "Size": len(atomic_data),
            "Hashes": {"md5": hashlib.md5(atomic_data).hexdigest()},
        },
        {
            "Path": "pics/primary.jpg",
            "Size": len(primary_data),
            "Hashes": {"md5": hashlib.md5(primary_data).hexdigest()},
        },
        {
            "Path": "pics/primary.jpg.xmp",
            "Size": len(sidecar_data),
            "Hashes": {"md5": hashlib.md5(sidecar_data).hexdigest()},
        },
    ])
    _scan_and_hash(catalog, s_keep)

    # Build stale/edited plan without unit_protection.
    _, rows = plan_rows(catalog, tmp_path, include_cloud=True)
    assert len([r for r in rows if r["action"] == "cloud-delete"]) == 3

    lists, skipped = export_cloud_deletes(catalog, rows, tmp_path / "lists")
    assert lists == []
    reasons = dict(skipped)
    assert "Atomic Folder (repo, code: pyproject.toml)" in reasons["gdrive:repo/atomic.bin"]
    assert "Sidecar primary" in reasons["gdrive:pics/primary.jpg"]
    assert "Sidecar:" in reasons["gdrive:pics/primary.jpg.xmp"]
    assert all("stale or edited plan?" in why for why in reasons.values())


def test_cli_plan_wires_whole_unit_protection(catalog, tmp_path):
    keep_root = tmp_path / "keep"
    dup_root = tmp_path / "dup"
    payload = b"cli-unit-bytes"
    write(keep_root, "a.bin", payload)
    write(dup_root, "repo/pyproject.toml", b"[project]\nname='r'\n")
    write(dup_root, "repo/a.bin", payload)

    s_keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    s_dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    _scan_and_hash(catalog, s_keep, s_dup)
    catalog.close()

    plan_csv = tmp_path / "cli_plan.csv"
    rc = cli.main(["--catalog", str(catalog.path), "plan", "--out", str(plan_csv)])
    assert rc == 0

    rows = read_plan(plan_csv)
    by_store = {r["store"]: r for r in rows}
    assert by_store["dup"]["action"] == "keep"
    assert "Atomic Folder (repo, code: pyproject.toml)" in by_store["dup"]["reason"]


def test_plan_ignores_dir_code_markers_directly_in_store_containers(catalog, tmp_path):
    # A1/B3: stray .git/ or *.xcodeproj/ directly inside <store_name>/ or _Review/<store_name>/
    # must NOT turn the entire container into an Atomic Folder.
    keep_root, dup_root = tmp_path / "keep", tmp_path / "dup"
    payload = b"loose photo bytes inside consolidated store container\n"
    write(keep_root, "photo.jpg", payload)
    write(dup_root, "ssd/.git/config", b"[core]\n")
    write(dup_root, "ssd/photo.jpg", payload)
    write(dup_root, "_Review/ssd/App.xcodeproj/project.pbxproj", b"// xcode\n")
    write(dup_root, "_Review/ssd/photo.jpg", payload)

    catalog.add_store("ssd", str(tmp_path / "ssd_other"), provider="ssd", priority=10)
    keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    for s in (keep, dup):
        scan_store(catalog, s)
    for s in (keep, dup):
        hash_store(catalog, s, all_files=True)

    _, rows = plan_rows(catalog, tmp_path, unit_protection=build_unit_protection(catalog))
    by_path = {r["path"]: r for r in rows if r["store"] == "dup"}
    assert by_path["ssd/photo.jpg"]["action"] == "quarantine"
    assert by_path["_Review/ssd/photo.jpg"]["action"] == "quarantine"


def test_plan_protects_unhashed_hardlink_alias_in_atomic_folder(catalog, tmp_path):
    # A2/S4/B2: hashed loose file hard-linked to an unhashed file inside an Atomic Folder
    # must be protected by plan (matching apply).
    keep_root, dup_root = tmp_path / "keep", tmp_path / "dup"
    payload = b"shared bytes hardlinked into unhashed project\n"
    write(keep_root, "file.bin", payload)
    loose = write(dup_root, "A_loose/file.bin", payload)
    write(dup_root, "Z_proj/pyproject.toml", b"[project]\n")

    keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    for s in (keep, dup):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    # Create hard link inside Z_proj and scan WITHOUT re-hashing.
    os.link(loose, dup_root / "Z_proj/file.bin")
    scan_store(catalog, dup)

    _, rows = plan_rows(catalog, tmp_path, unit_protection=build_unit_protection(catalog))
    dup_rows = [r for r in rows if r["store"] == "dup"]
    assert len(dup_rows) == 1
    assert dup_rows[0]["path"] == "A_loose/file.bin"
    assert dup_rows[0]["action"] == "keep"
    assert "Atomic Folder (Z_proj, code: pyproject.toml)" in dup_rows[0]["reason"]


def test_plan_posix_backslash_filename_does_not_spoof_atomic_folder(catalog, tmp_path):
    # S5: a literal backslash in a POSIX filename must not be split into a directory marker.
    keep_root, dup_root = tmp_path / "keep", tmp_path / "dup"
    payload = b"unrelated file in unrelated dir\n"
    write(keep_root, "f.txt", payload)
    write(dup_root, r"unrelated\pyproject.toml", b"[project]\n")
    write(dup_root, "unrelated/f.txt", payload)

    keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    for s in (keep, dup):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    _, rows = plan_rows(catalog, tmp_path, unit_protection=build_unit_protection(catalog))
    dup_rows = [r for r in rows if r["store"] == "dup" and r["path"] == "unrelated/f.txt"]
    assert len(dup_rows) == 1
    assert dup_rows[0]["action"] == "quarantine"


def test_unit_protection_excludes_quarantine_and_ranks_atomic_over_sidecar(catalog, tmp_path):
    # T6: Sidecar pair inside .keepone-quarantine (and a loose hard-link alias) must be ignored.
    # T7: Single inode hard-linked into both a Sidecar primary and an Atomic Folder gets Atomic rank.
    keep_root, dup_root = tmp_path / "keep", tmp_path / "dup"
    q_photo_bytes = b"quarantined-photo-bytes"
    rank_photo_bytes = b"ranked-photo-bytes"
    write(keep_root, "q.jpg", q_photo_bytes)
    write(keep_root, "r.jpg", rank_photo_bytes)

    loose_q = write(dup_root, "loose/q.jpg", q_photo_bytes)
    (dup_root / QUARANTINE_DIR / "run-1").mkdir(parents=True)
    os.link(loose_q, dup_root / QUARANTINE_DIR / "run-1/q.jpg")
    write(dup_root, f"{QUARANTINE_DIR}/run-1/q.jpg.xmp", b"<xmp/>")

    loose_r = write(dup_root, "a_loose/r.jpg", rank_photo_bytes)
    (dup_root / "album").mkdir(parents=True)
    os.link(loose_r, dup_root / "album/r.jpg")
    write(dup_root, "album/r.jpg.xmp", b"<xmp/>")
    write(dup_root, "z_proj/pyproject.toml", b"[project]\n")
    os.link(loose_r, dup_root / "z_proj/r.jpg")

    keep = catalog.add_store("keep", str(keep_root), provider="ssd", priority=50)
    dup = catalog.add_store("dup", str(dup_root), provider="hdd", priority=10)
    for s in (keep, dup):
        scan_store(catalog, s)
        hash_store(catalog, s, all_files=True)

    # Inject quarantined Sidecar rows directly into catalog to simulate pre-existing quarantine rows.
    st_q = os.stat(dup_root / QUARANTINE_DIR / "run-1/q.jpg")
    with catalog.db:
        catalog.upsert_file(
            dup.id,
            f"{QUARANTINE_DIR}/run-1/q.jpg",
            len(q_photo_bytes),
            100.0,
            device=st_q.st_dev,
            inode=st_q.st_ino,
        )
        catalog.upsert_file(dup.id, f"{QUARANTINE_DIR}/run-1/q.jpg.xmp", 6, 100.0)

    prot = build_unit_protection(catalog)
    _, rows = plan_rows(catalog, tmp_path, unit_protection=prot)
    by_path = {r["path"]: r for r in rows if r["store"] == "dup"}
    # T6: loose/q.jpg is NOT protected by the quarantined Sidecar pair.
    assert by_path["loose/q.jpg"]["action"] == "quarantine"
    # T7: a_loose/r.jpg gets the higher-rank Atomic Folder reason over Sidecar primary.
    assert by_path["a_loose/r.jpg"]["action"] == "keep"
    assert by_path["a_loose/r.jpg"]["reason"].startswith("Atomic Folder (z_proj,")
