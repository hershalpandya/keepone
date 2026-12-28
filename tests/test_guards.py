"""Every check that stands between a plan and a lost file, tested one by one.

A mutation run in the December 2026 audit showed that most of these checks could be
deleted without any test noticing.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import write

from keepone import transfer
from keepone.catalog import Catalog
from keepone.executor import apply_plan, purge_run, undo_run
from keepone.matching import find_groups
from keepone.organize_exec import apply_organize_plan
from keepone.planner import build_plan
from keepone.scanner import hash_store, scan_store
from keepone.stores.local import LocalDiskStore
from keepone.transfer import Transfer

Rows = list[dict[str, str]]


def _index(catalog: Catalog, name: str) -> None:
    scan_store(catalog, catalog.store(name))
    hash_store(catalog, catalog.store(name), all_files=True)


def _add(catalog: Catalog, root: Path, name: str, **kwargs: int) -> Path:
    root.mkdir(exist_ok=True)
    catalog.add_store(name, str(root), provider="ssd", **kwargs)
    return root


@pytest.fixture
def pair(catalog: Catalog, tmp_path: Path) -> tuple[Path, Rows]:
    """A drive with ``a/f`` (kept) and ``b/f`` (planned for quarantine)."""
    root = tmp_path / "ssd"
    write(root, "a/f", b"same bytes")
    write(root, "b/f", b"same bytes")
    _add(catalog, root, "ssd")
    _index(catalog, "ssd")
    rows = [{k: str(v) for k, v in r.as_dict().items()} for r in build_plan(find_groups(catalog))]
    assert [r["path"] for r in rows if r["action"] == "quarantine"] == ["b/f"]
    return root, rows


# --- apply: each reason to refuse a row -------------------------------------------------


def _hard_link(c: Catalog, root: Path, rows: Rows) -> None:
    (root / "b/f").unlink()
    os.link(root / "a/f", root / "b/f")


def _symlink(c: Catalog, root: Path, rows: Rows) -> None:
    (root / "b/f").rename(root / "b/real")
    (root / "b/f").symlink_to(root / "b/real")


def _both_changed_same_size(c: Catalog, root: Path, rows: Rows) -> None:
    for d in ("a", "b"):
        (root / d / "f").write_bytes(b"SAME BYTES")


def _both_grown(c: Catalog, root: Path, rows: Rows) -> None:
    for d in ("a", "b"):
        (root / d / "f").write_bytes(b"same bytes and more")


def _catalog_hash_differs(c: Catalog, root: Path, rows: Rows) -> None:
    c.db.execute("UPDATE files SET sha256 = ? WHERE rel_path = 'a/f'", ("0" * 64,))


def _plan_hash_differs(c: Catalog, root: Path, rows: Rows) -> None:
    for r in rows:
        r["sha256"] = "0" * 64


def _marked_missing(c: Catalog, root: Path, rows: Rows) -> None:
    c.db.execute("UPDATE files SET present = 0 WHERE rel_path = 'a/f'")


def _keeper_in_quarantine(c: Catalog, root: Path, rows: Rows) -> None:
    dest = root / ".Keepone-Quarantine/x/f"
    dest.parent.mkdir(parents=True)
    (root / "a/f").rename(dest)
    c.db.execute(
        "UPDATE files SET rel_path = '.Keepone-Quarantine/x/f' WHERE rel_path = 'a/f'"
    )


def _keeper_in_cloud(c: Catalog, root: Path, rows: Rows) -> None:
    cloud = c.add_store("g", "g:", provider="gdrive")
    c.db.execute("UPDATE files SET store_id = ? WHERE rel_path = 'a/f'", (cloud.id,))


def _on_master(c: Catalog, root: Path, rows: Rows) -> None:
    c.db.execute("UPDATE stores SET priority = 100")


def _keeper_is_itself(c: Catalog, root: Path, rows: Rows) -> None:
    for r in rows:
        r["keeper_file_id"] = r["file_id"]


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        (_hard_link, "hard link"),
        (_symlink, "not found on disk"),
        (_both_changed_same_size, "SHA-256 changed"),
        (_both_grown, "size changed"),
        (_catalog_hash_differs, "no matching SHA-256"),
        (_plan_hash_differs, "plan SHA-256 differs"),
        (_marked_missing, "marked missing"),
        (_keeper_in_quarantine, "quarantine folder"),
        (_keeper_in_cloud, "both be on local drives"),
        (_on_master, "protected Master"),
        (_keeper_is_itself, "its own keeper"),
    ],
)
def test_apply_refuses(
    catalog: Catalog,
    pair: tuple[Path, Rows],
    spoil: Callable[[Catalog, Path, Rows], None],
    reason: str,
) -> None:
    root, rows = pair
    spoil(catalog, root, rows)
    catalog.commit()
    res = apply_plan(catalog, rows)
    assert res.done == []
    assert reason in res.skipped[0][1]
    assert os.path.lexists(root / "b/f")


def test_two_files_cannot_be_each_others_keeper(catalog, pair):
    root, rows = pair
    victim = next(r for r in rows if r["action"] == "quarantine")
    keeper_row = {
        **victim,
        "file_id": victim["keeper_file_id"],
        "keeper_file_id": victim["file_id"],
        "path": "a/f",
    }
    preview = apply_plan(catalog, [victim, keeper_row], dry_run=True)
    assert len(preview.done) == 1
    res = apply_plan(catalog, [victim, keeper_row])
    assert len(res.done) == 1 and "quarantined earlier" in res.skipped[0][1]
    assert (root / "a/f").exists()


def test_quarantined_file_is_no_longer_counted_and_purge_is_final(catalog, pair):
    root, rows = pair
    run_id = apply_plan(catalog, rows).run_id
    assert [r["rel_path"] for r in catalog.files(catalog.store("ssd").id)] == ["a/f"]
    assert len(purge_run(catalog, run_id).deleted) == 1
    again = purge_run(catalog, run_id)
    assert again.deleted == [] and again.problems == []
    assert undo_run(catalog, run_id).restored == []


def test_purge_only_deletes_inside_its_own_run_folder(catalog, pair):
    root, rows = pair
    run_id = apply_plan(catalog, rows).run_id
    precious = write(root, "precious.txt", b"precious")
    catalog.db.execute("UPDATE journal SET quarantine_path = ?", (str(precious),))
    catalog.commit()
    res = purge_run(catalog, run_id)
    assert res.deleted == [] and "refusing" in res.problems[0][1]
    assert precious.exists()


def test_undo_reports_a_quarantined_file_that_vanished(catalog, pair):
    root, rows = pair
    res = apply_plan(catalog, rows)
    next((root / ".keepone-quarantine").rglob("f")).unlink()
    undone = undo_run(catalog, res.run_id)
    assert undone.restored == [] and "not found" in undone.problems[0][1]
    assert [r["rel_path"] for r in catalog.files(catalog.store("ssd").id)] == ["a/f"]


# --- organise: rows that do not match the catalog ---------------------------------------


@pytest.mark.parametrize("spoil", ["src_path", "store", "duplicate"])
def test_organise_refuses_rows_that_do_not_match_the_catalog(catalog, tmp_path, spoil):
    root, other = _add(catalog, tmp_path / "lib", "lib"), _add(catalog, tmp_path / "o", "other")
    write(root, "a.txt", b"a")
    write(root, "b.txt", b"b")
    write(other, "a.txt", b"other")
    _index(catalog, "lib")
    file_id = next(r["id"] for r in catalog.files(catalog.store("lib").id) if r["rel_path"] == "a.txt")
    row = {"action": "move", "file_id": file_id, "store": "lib", "src_path": "a.txt",
           "dst_path": "x/a.txt", "rule": "", "reason": ""}
    rows = [row]
    if spoil == "src_path":
        rows = [{**row, "src_path": "b.txt"}]
    elif spoil == "store":
        rows = [{**row, "store": "other"}]
    else:
        rows = [row, {**row, "dst_path": "y/a.txt"}]
    res = apply_organize_plan(catalog, rows)
    assert len(res.moved) == (1 if spoil == "duplicate" else 0)
    assert len(res.skipped) == 1
    assert (root / "b.txt").exists() and (other / "a.txt").exists()


@pytest.mark.parametrize("trouble", ["destination taken", "photo deleted", "move fails"])
def test_sidecar_never_moves_without_its_photo(catalog, tmp_path, monkeypatch, trouble):
    root = _add(catalog, tmp_path / "lib", "lib")
    write(root, "in/p.jpg", b"photo")
    write(root, "in/p.xmp", b"xmp")
    _index(catalog, "lib")
    ids = {r["rel_path"]: r["id"] for r in catalog.files(catalog.store("lib").id)}
    base = {"action": "move", "store": "lib"}
    rows = [
        {**base, "file_id": ids["in/p.jpg"], "src_path": "in/p.jpg", "dst_path": "out/p.jpg",
         "rule": "", "reason": ""},
        {**base, "file_id": ids["in/p.xmp"], "src_path": "in/p.xmp", "dst_path": "out/p.xmp",
         "rule": "sidecar", "reason": "sidecar of in/p.jpg"},
    ]
    if trouble == "destination taken":
        write(root, "out/p.jpg", b"stranger")
    elif trouble == "photo deleted":
        (root / "in/p.jpg").unlink()
    else:
        def broken(*_a: object, **_k: object) -> str:
            raise OSError("disk error")

        monkeypatch.setattr(LocalDiskStore, "move", broken)
    res = apply_organize_plan(catalog, rows)
    assert res.moved == []
    assert (root / "in/p.xmp").exists()


# --- local Stores -----------------------------------------------------------------------


def test_move_and_quarantine_never_follow_symlinks(catalog, tmp_path):
    root = _add(catalog, tmp_path / "lib", "lib")
    outside = write(tmp_path, "outside/keep.txt", b"keep")
    write(root, "a.txt", b"a")
    (root / "dangling.txt").symlink_to(root / "nowhere")
    (root / "link.txt").symlink_to(root / "a.txt")
    (root / "door").symlink_to(outside.parent)
    store = catalog.open_store("lib")
    assert isinstance(store, LocalDiskStore)
    with pytest.raises(FileExistsError):
        store.move("a.txt", "dangling.txt")
    with pytest.raises(FileNotFoundError):
        store.move("link.txt", "b.txt")
    with pytest.raises(FileNotFoundError):
        store.quarantine("link.txt", "run")
    with pytest.raises(ValueError):
        store.move("a.txt", "door/a.txt")
    (root / ".keepone-quarantine").symlink_to(outside.parent)
    with pytest.raises(ValueError):
        store.quarantine("a.txt", "run")
    assert sorted(p.name for p in outside.parent.iterdir()) == ["keep.txt"]
    assert (root / "a.txt").read_bytes() == b"a"


def test_rescan_forgets_hashes_when_only_the_date_changed(catalog, tmp_path):
    root = _add(catalog, tmp_path / "lib", "lib")
    f = write(root, "a.txt", b"aaaa", mtime=1_600_000_000)
    _index(catalog, "lib")
    f.write_bytes(b"bbbb")
    os.utime(f, (1_700_000_000, 1_700_000_000))
    scan_store(catalog, catalog.store("lib"))
    assert [r["sha256"] for r in catalog.files(catalog.store("lib").id)] == [None]


def test_store_inside_another_store_is_not_counted_twice(catalog, tmp_path):
    root = _add(catalog, tmp_path / "drive", "drive")
    write(root, "a.txt", b"a")
    write(root, "Library/b.txt", b"b")
    _add(catalog, root / "Library", "lib")
    scan_store(catalog, catalog.store("drive"))
    assert [r["rel_path"] for r in catalog.files(catalog.store("drive").id)] == ["a.txt"]


# --- copying ----------------------------------------------------------------------------


def test_copy_never_replaces_a_file_that_appears_meanwhile(catalog, tmp_path, monkeypatch):
    src, dst = _add(catalog, tmp_path / "ssd", "ssd"), _add(catalog, tmp_path / "lib", "lib")
    write(src, "a.txt", b"payload")
    _index(catalog, "ssd")
    real = transfer.hash_file

    def slow_hash(path: Path):
        found = real(path)
        write(dst, "ssd/a.txt", b"written by someone else")
        return found

    monkeypatch.setattr(transfer, "hash_file", slow_hash)
    res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("lib"))
    assert res.verified == [] and res.failed == [("ssd/a.txt", "destination already exists")]
    assert (dst / "ssd/a.txt").read_bytes() == b"written by someone else"
    assert not list(dst.rglob("*.keepone-partial"))


def test_failed_copy_leaves_no_partial_file(catalog, tmp_path, monkeypatch):
    src, dst = _add(catalog, tmp_path / "ssd", "ssd"), _add(catalog, tmp_path / "lib", "lib")
    write(src, "a.txt", b"payload")
    _index(catalog, "ssd")

    def broken(*_a: object, **_k: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(transfer.shutil, "copystat", broken)
    res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("lib"))
    assert res.failed == [("ssd/a.txt", "No space left on device")]
    assert [p for p in dst.rglob("*") if p.is_file()] == []


def test_every_rclone_copy_refuses_to_overwrite(catalog, tmp_path, fake_rclone, monkeypatch):
    src, cloud = _add(catalog, tmp_path / "ssd", "ssd"), tmp_path / "cloud"
    cloud.mkdir()
    write(src, "a.txt", b"one")
    write(src, "line\nbreak.txt", b"two")  # copied on its own, not through the list
    catalog.add_store("g", str(cloud), provider="gdrive")
    _index(catalog, "ssd")
    calls: list[list[str]] = []
    real = transfer.run_rclone

    def spy(args: list[str], **kwargs: object):
        calls.append(args)
        return real(args, **kwargs)

    monkeypatch.setattr(transfer, "run_rclone", spy)
    Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("g"))
    empty = _add(catalog, tmp_path / "new", "new")
    Transfer(catalog).restore(catalog.store("g"), catalog.store("new"))
    copies = [c for c in calls if c[0] in ("copy", "copyto")]
    assert {c[0] for c in copies} == {"copy", "copyto"}
    assert all("--ignore-existing" in c for c in copies)
    assert (empty / "ssd/a.txt").read_bytes() == b"one"


def test_content_deleted_from_the_destination_is_copied_again(catalog, tmp_path):
    src, dst = _add(catalog, tmp_path / "ssd", "ssd"), _add(catalog, tmp_path / "lib", "lib")
    write(src, "a.txt", b"payload")
    write(dst, "old/a.txt", b"payload")
    _index(catalog, "ssd")
    _index(catalog, "lib")
    (dst / "old/a.txt").unlink()  # the catalog does not know yet
    res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("lib"))
    assert res.already_present == 0 and res.verified == ["ssd/a.txt"]


def test_leftover_partial_copy_is_not_catalogued(catalog, tmp_path):
    root = _add(catalog, tmp_path / "lib", "lib")
    write(root, "a.txt", b"a")
    write(root, ".x1.keepone-partial", b"half")
    scan_store(catalog, catalog.store("lib"))
    assert [r["rel_path"] for r in catalog.files(catalog.store("lib").id)] == ["a.txt"]


def test_transfers_without_a_shared_hash_are_not_called_verified(catalog, tmp_path, fake_rclone):
    cloud = tmp_path / "cloud"
    write(cloud, ".fake-rclone-hashes", b"")  # a provider that reports no hashes
    write(cloud, "f", b"x")
    catalog.add_store("c", str(cloud), provider="rclone")
    scan_store(catalog, catalog.store("c"))
    _add(catalog, tmp_path / "new", "new")
    res = Transfer(catalog).restore(catalog.store("c"), catalog.store("new"))
    assert res.unverifiable == ["f"] and res.verified == 0


def _cloud_move(catalog: Catalog, root: Path, dst: str):
    write(root, "in/f", b"x")
    write(root, "blocked", b"a file, so nothing can be created below it")
    store = catalog.add_store("lib", str(root), provider="gdrive")
    scan_store(catalog, store)
    file_id = next(r["id"] for r in catalog.files(store.id) if r["rel_path"] == "in/f")
    row = {"action": "move", "file_id": file_id, "store": "lib", "src_path": "in/f",
           "dst_path": dst, "rule": "", "reason": ""}
    return file_id, apply_organize_plan(catalog, [row])


def test_failed_cloud_move_is_not_recorded(catalog, tmp_path, fake_rclone):
    file_id, res = _cloud_move(catalog, tmp_path / "cloud", "blocked/f")
    assert res.moved == [] and len(res.failed) == 1
    assert catalog.file(file_id)["rel_path"] == "in/f"


def test_dry_run_predicts_a_chain_of_moves(catalog, tmp_path):
    root = _add(catalog, tmp_path / "lib", "lib")
    write(root, "a", b"A")
    write(root, "b", b"B")
    _index(catalog, "lib")
    ids = {r["rel_path"]: r["id"] for r in catalog.files(catalog.store("lib").id)}
    rows = [
        {"action": "move", "file_id": ids[s], "store": "lib", "src_path": s, "dst_path": d,
         "rule": "", "reason": ""}
        for s, d in (("a", "b"), ("b", "c"))
    ]
    res = apply_organize_plan(catalog, rows, dry_run=True)
    assert sorted(res.moved) == [("a", "b"), ("b", "c")] and res.skipped == []


@pytest.mark.parametrize("which", ["b/f", "a/f"])
def test_apply_refuses_a_link_to_an_identical_file(catalog, pair, tmp_path, which):
    """Same bytes behind the link, so only the symlink check itself can refuse."""
    root, rows = pair
    outside = write(tmp_path / "outside", "f", b"same bytes")
    (root / which).unlink()
    (root / which).symlink_to(outside)
    res = apply_plan(catalog, rows)
    assert res.done == [] and res.skipped
    assert (root / which).is_symlink() and outside.exists()


def test_rclone_copy_that_arrives_damaged_is_not_verified(
    catalog, tmp_path, fake_rclone, monkeypatch
):
    ssd = tmp_path / "ssd"
    write(ssd, "f", b"0123456789")
    _add(catalog, ssd, "ssd")
    _index(catalog, "ssd")
    cloud = tmp_path / "cloud"
    cloud.mkdir()
    write(cloud, ".fake-rclone-hashes", b"")  # no hashes, so only the size can tell
    catalog.add_store("c", str(cloud), provider="rclone")
    real = transfer.run_rclone

    def truncating(args, **kwargs):
        done = real(args, **kwargs)
        for p in cloud.rglob("f"):
            p.write_bytes(b"01234")
        return done

    monkeypatch.setattr(transfer, "run_rclone", truncating)
    res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("c"))
    assert res.verified == [] and res.failed and not res.complete


def test_interrupted_move_is_settled_by_the_next_apply(catalog, tmp_path):
    root = _add(catalog, tmp_path / "lib", "lib")
    write(root, "a", b"a")
    _index(catalog, "lib")
    file_id = next(iter(catalog.files(catalog.store("lib").id)))["id"]
    run_id = catalog.new_run("organize")
    catalog.journal(run_id, "move", "a", "pending", file_id=file_id, dest_path="d/a")
    (root / "d").mkdir()
    (root / "a").rename(root / "d/a")
    apply_organize_plan(catalog, [])
    assert catalog.file(file_id)["rel_path"] == "d/a"
    assert [e["status"] for e in catalog.journal_entries(run_id)] == ["done"]


def test_unhashed_source_files_keep_a_consolidation_incomplete(catalog, tmp_path):
    ssd = _add(catalog, tmp_path / "ssd", "ssd")
    write(ssd, "old", b"old")
    _index(catalog, "ssd")
    _add(catalog, tmp_path / "hdd", "hdd")
    write(ssd, "added-later", b"new")
    res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("hdd"))
    assert res.not_hashed == 1 and not res.complete


def test_renamed_copy_without_a_shared_hash_is_not_called_verified(
    catalog, tmp_path, fake_rclone
):
    ssd = _add(catalog, tmp_path / "ssd", "ssd")
    write(ssd, "f", b"mine")
    _index(catalog, "ssd")
    cloud = tmp_path / "cloud"
    write(cloud, ".fake-rclone-hashes", b"")
    write(cloud, "ssd/f", b"a different file at the same path")
    catalog.add_store("c", str(cloud), provider="rclone")
    res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("c"))
    assert res.verified == [] and "by hand" in res.failed[0][1]
    assert (cloud / "ssd/f").read_bytes() == b"a different file at the same path"
