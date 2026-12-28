from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from conftest import write

from keepone.catalog import SCHEMA_VERSION, Catalog
from keepone.organize_exec import (
    OrganizeApplyResult,
    OrganizeUndoResult,
    apply_organize_plan,
    undo_organize_run,
)

V3_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE stores (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL UNIQUE,
    provider  TEXT NOT NULL CHECK (provider IN ('ssd', 'hdd', 'gdrive', 'onedrive', 'rclone')),
    root      TEXT NOT NULL,
    priority  INTEGER NOT NULL DEFAULT 0,
    added_at  REAL NOT NULL
);
CREATE TABLE files (
    id         INTEGER PRIMARY KEY,
    store_id   INTEGER NOT NULL REFERENCES stores(id),
    rel_path   TEXT NOT NULL,
    size       INTEGER NOT NULL,
    mtime      REAL,
    device     INTEGER,
    inode      INTEGER,
    sha256     TEXT,
    md5        TEXT,
    sha1       TEXT,
    quickxor   TEXT,
    hashed_at  REAL,
    seen_at    REAL NOT NULL,
    present    INTEGER NOT NULL DEFAULT 1,
    UNIQUE (store_id, rel_path)
);
CREATE TABLE runs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    created_at  REAL NOT NULL,
    note        TEXT
);
CREATE TABLE journal (
    id               INTEGER PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES runs(id),
    file_id          INTEGER REFERENCES files(id),
    action           TEXT NOT NULL,
    original_path    TEXT NOT NULL,
    quarantine_path  TEXT,
    keeper_path      TEXT,
    sha256           TEXT,
    status           TEXT NOT NULL,
    detail           TEXT,
    at               REAL NOT NULL
);
CREATE TABLE tags (
    content_key TEXT NOT NULL,
    facet       TEXT NOT NULL,
    value       TEXT NOT NULL,
    value_norm  TEXT NOT NULL,
    origin      TEXT NOT NULL CHECK (origin IN ('auto', 'rule', 'manual')),
    status      TEXT NOT NULL CHECK (status IN ('active', 'removed')),
    updated_at  REAL NOT NULL,
    PRIMARY KEY (content_key, facet, value_norm)
);
"""


def _seed_file(
    catalog: Catalog,
    store_id: int,
    root: Path,
    rel_path: str,
    data: bytes,
    *,
    present: bool = True,
) -> int:
    write(root, rel_path, data)
    catalog.upsert_file(store_id, rel_path, len(data), 1_700_000_000.0)
    catalog.commit()
    row = catalog.db.execute(
        "SELECT id FROM files WHERE store_id = ? AND rel_path = ?", (store_id, rel_path)
    ).fetchone()
    assert row is not None
    file_id = int(row["id"])
    if not present:
        catalog.db.execute("UPDATE files SET present = 0 WHERE id = ?", (file_id,))
        catalog.commit()
    return file_id


def _plan_row(
    action: str,
    file_id: int | str,
    store: str,
    src_path: str,
    dst_path: str,
    rule: str = "",
    reason: str = "",
) -> dict[str, str | int]:
    return {
        "action": action,
        "file_id": file_id,
        "store": store,
        "src_path": src_path,
        "dst_path": dst_path,
        "rule": rule,
        "reason": reason,
    }


def test_schema_v3_to_v4_migration_preserves_quarantine_journal(tmp_path: Path) -> None:
    db_path = tmp_path / "v3.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(V3_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '3')")
    conn.execute(
        "INSERT INTO runs(id, kind, created_at, note) VALUES (?, ?, ?, ?)",
        ("run-q", "apply", time.time(), "quarantine run"),
    )
    conn.execute(
        "INSERT INTO journal(run_id, file_id, action, original_path, quarantine_path, keeper_path, sha256, status, detail, at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("run-q", None, "quarantine", "/ssd/dup.txt", "/ssd/.keepone-quarantine/run-q/dup.txt", "/ssd/keep.txt", "abc", "done", None, time.time()),
    )
    conn.commit()
    conn.close()

    with Catalog(db_path) as cat:
        ver = cat.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
        assert int(ver) == SCHEMA_VERSION == 4
        cols = {r[1] for r in cat.db.execute("PRAGMA table_info(journal)")}
        assert "dest_path" in cols

        entries = cat.journal_entries("run-q", "quarantine")
        assert len(entries) == 1
        assert entries[0]["original_path"] == "/ssd/dup.txt"
        assert entries[0]["quarantine_path"] == "/ssd/.keepone-quarantine/run-q/dup.txt"
        assert entries[0]["keeper_path"] == "/ssd/keep.txt"
        assert entries[0]["dest_path"] is None
        assert entries[0]["status"] == "done"

        # New move entries persist dest_path cleanly.
        run_id = cat.new_run("organize")
        cat.journal(run_id, "move", "a.txt", "done", dest_path="b.txt")
        move_entries = cat.journal_entries(run_id, "move")
        assert len(move_entries) == 1
        assert move_entries[0]["dest_path"] == "b.txt"


def test_apply_filters_actions_honors_user_edit_and_rejects_bad_paths(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)

    id_move = _seed_file(catalog, store.id, root, "inbox/doc.pdf", b"pdf-bytes")
    id_review = _seed_file(catalog, store.id, root, "inbox/mystery.bin", b"mystery")
    id_keep = _seed_file(catalog, store.id, root, "Books/keep.epub", b"keep-me")
    id_skip = _seed_file(catalog, store.id, root, "cloud/native.gdoc", b"gdoc")
    id_bad_dst = _seed_file(catalog, store.id, root, "inbox/bad.txt", b"bad")
    id_missing = _seed_file(catalog, store.id, root, "inbox/ghost.txt", b"ghost", present=False)
    id_collide = _seed_file(catalog, store.id, root, "inbox/collide.txt", b"collide")

    rows = [
        # User edited dst_path from what planner might have chosen.
        _plan_row("move", id_move, "lib", "inbox/doc.pdf", "Custom/Edited/doc.pdf"),
        _plan_row("REVIEW", id_review, "lib", "inbox/mystery.bin", "_Review/inbox/mystery.bin"),
        _plan_row("keep", id_keep, "lib", "Books/keep.epub", "Books/keep.epub"),
        _plan_row("skip", id_skip, "lib", "cloud/native.gdoc", ""),
        _plan_row("move", id_bad_dst, "lib", "inbox/bad.txt", "../escape.txt"),
        _plan_row("move", id_missing, "lib", "inbox/ghost.txt", "Docs/ghost.txt"),
        # Duplicate destination in the same plan (second row skipped).
        _plan_row("move", id_collide, "lib", "inbox/collide.txt", "Custom/Edited/doc.pdf"),
        # Unknown file_id.
        _plan_row("move", 99999, "lib", "inbox/unknown.txt", "Docs/unknown.txt"),
        # Protected directory destination.
        _plan_row("move", id_bad_dst, "lib", "inbox/bad.txt", ".keepone/secret.txt"),
    ]

    res = apply_organize_plan(catalog, rows)
    assert isinstance(res, OrganizeApplyResult)
    assert res.run_id is not None
    assert res.store_name == "lib"
    assert res.dry_run is False
    assert sorted(res.moved) == [
        ("inbox/doc.pdf", "Custom/Edited/doc.pdf"),
        ("inbox/mystery.bin", "_Review/inbox/mystery.bin"),
    ]
    assert not res.failed
    assert len(res.skipped) == 5

    # Filesystem reflects only valid move + review rows.
    assert (root / "Custom/Edited/doc.pdf").read_bytes() == b"pdf-bytes"
    assert not (root / "inbox/doc.pdf").exists()
    assert (root / "_Review/inbox/mystery.bin").read_bytes() == b"mystery"
    assert (root / "Books/keep.epub").read_bytes() == b"keep-me"
    assert (root / "cloud/native.gdoc").read_bytes() == b"gdoc"
    assert (root / "inbox/bad.txt").read_bytes() == b"bad"
    assert (root / "inbox/collide.txt").read_bytes() == b"collide"

    # Catalog rel_path updated for moved files only.
    assert catalog.file(id_move)["rel_path"] == "Custom/Edited/doc.pdf"
    assert catalog.file(id_review)["rel_path"] == "_Review/inbox/mystery.bin"
    assert catalog.file(id_bad_dst)["rel_path"] == "inbox/bad.txt"


def test_apply_rejects_unknown_store_and_bad_path_forms(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
    fid = _seed_file(catalog, store.id, root, "a.txt", b"aaa")

    with pytest.raises(ValueError, match="unknown store"):
        apply_organize_plan(
            catalog,
            [_plan_row("move", fid, "nonexistent", "a.txt", "b.txt")],
        )

    for bad_dst in (
        "",
        "/abs/file.txt",
        "C:/win/file.txt",
        "sub/../file.txt",
        ".keepone/file.txt",
        ".keepone-quarantine/run/file.txt",
    ):
        res = apply_organize_plan(
            catalog,
            [_plan_row("move", fid, "lib", "a.txt", bad_dst)],
            dry_run=True,
        )
        assert res.moved == []
        assert len(res.skipped) == 1

    # No-op move (src == dst) is skipped cleanly.
    res = apply_organize_plan(
        catalog,
        [_plan_row("move", fid, "lib", "a.txt", "a.txt")],
        dry_run=True,
    )
    assert res.moved == []
    assert res.skipped == [("a.txt", "source and destination are identical")]


def test_dry_run_makes_zero_fs_and_catalog_changes(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
    fid_ok = _seed_file(catalog, store.id, root, "old/a.txt", b"aaa")
    fid_hit = _seed_file(catalog, store.id, root, "old/b.txt", b"bbb")
    write(root, "new/b.txt", b"already-here")

    rows = [
        _plan_row("move", fid_ok, "lib", "old/a.txt", "new/a.txt"),
        _plan_row("move", fid_hit, "lib", "old/b.txt", "new/b.txt"),
    ]
    res = apply_organize_plan(catalog, rows, dry_run=True)
    assert res.dry_run is True
    assert res.run_id is None
    assert res.moved == [("old/a.txt", "new/a.txt")]
    assert res.skipped == [("old/b.txt", "destination already exists")]
    assert res.pruned_dirs == 0

    # Zero mutations anywhere.
    assert (root / "old/a.txt").read_bytes() == b"aaa"
    assert not (root / "new/a.txt").exists()
    assert (root / "old/b.txt").read_bytes() == b"bbb"
    assert (root / "new/b.txt").read_bytes() == b"already-here"
    assert catalog.file(fid_ok)["rel_path"] == "old/a.txt"
    assert catalog.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert catalog.db.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0


def test_live_collision_and_missing_source_skip_and_journal(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
    fid_hit = _seed_file(catalog, store.id, root, "src/hit.txt", b"new-content")
    fid_gone = _seed_file(catalog, store.id, root, "src/gone.txt", b"vanished")
    write(root, "dst/hit.txt", b"existing-content")
    (root / "src/gone.txt").unlink()

    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", fid_hit, "lib", "src/hit.txt", "dst/hit.txt"),
            _plan_row("move", fid_gone, "lib", "src/gone.txt", "dst/gone.txt"),
        ],
    )
    assert res.run_id is not None
    assert res.moved == []
    assert res.skipped == [
        ("src/gone.txt", "source file not found"),
        ("src/hit.txt", "destination already exists"),
    ]
    assert (root / "dst/hit.txt").read_bytes() == b"existing-content"
    assert (root / "src/hit.txt").read_bytes() == b"new-content"

    entries = catalog.journal_entries(res.run_id, "move")
    assert len(entries) == 2
    by_orig = {e["original_path"]: e for e in entries}
    assert by_orig["src/hit.txt"]["status"] == "skipped"
    assert by_orig["src/hit.txt"]["dest_path"] == "dst/hit.txt"
    assert by_orig["src/gone.txt"]["status"] == "skipped"
    assert by_orig["src/gone.txt"]["dest_path"] == "dst/gone.txt"


def test_move_chain_executes_and_undoes_cleanly(catalog: Catalog, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
    id_a = _seed_file(catalog, store.id, root, "a.txt", b"content-A")
    id_b = _seed_file(catalog, store.id, root, "b.txt", b"content-B")

    rows = [
        _plan_row("move", id_a, "lib", "a.txt", "b.txt"),
        _plan_row("move", id_b, "lib", "b.txt", "c.txt"),
    ]
    res = apply_organize_plan(catalog, rows)
    assert res.run_id is not None
    assert not res.skipped
    assert not res.failed
    assert sorted(res.moved) == [("a.txt", "b.txt"), ("b.txt", "c.txt")]
    assert not (root / "a.txt").exists()
    assert (root / "b.txt").read_bytes() == b"content-A"
    assert (root / "c.txt").read_bytes() == b"content-B"
    assert catalog.file(id_a)["rel_path"] == "b.txt"
    assert catalog.file(id_b)["rel_path"] == "c.txt"

    undo = undo_organize_run(catalog, res.run_id)
    assert isinstance(undo, OrganizeUndoResult)
    assert not undo.conflicts
    assert not undo.failed
    assert (root / "a.txt").read_bytes() == b"content-A"
    assert (root / "b.txt").read_bytes() == b"content-B"
    assert not (root / "c.txt").exists()
    assert catalog.file(id_a)["rel_path"] == "a.txt"
    assert catalog.file(id_b)["rel_path"] == "b.txt"


def test_move_2_cycle_and_3_cycle_execute_and_undo_cleanly(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)

    # 2-cycle: a <-> b
    id_a = _seed_file(catalog, store.id, root, "a.txt", b"orig-A")
    id_b = _seed_file(catalog, store.id, root, "b.txt", b"orig-B")
    res2 = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_a, "lib", "a.txt", "b.txt"),
            _plan_row("move", id_b, "lib", "b.txt", "a.txt"),
        ],
    )
    assert res2.run_id is not None
    assert sorted(res2.moved) == [("a.txt", "b.txt"), ("b.txt", "a.txt")]
    assert (root / "a.txt").read_bytes() == b"orig-B"
    assert (root / "b.txt").read_bytes() == b"orig-A"
    assert catalog.file(id_a)["rel_path"] == "b.txt"
    assert catalog.file(id_b)["rel_path"] == "a.txt"
    # Temp sibling rename was journaled as part of the cycle.
    j2 = catalog.journal_entries(res2.run_id, "move")
    assert len(j2) == 3
    assert any("__keepone_tmp_" in e["dest_path"] for e in j2)

    undo2 = undo_organize_run(catalog, res2.run_id)
    assert not undo2.conflicts
    assert not undo2.failed
    assert (root / "a.txt").read_bytes() == b"orig-A"
    assert (root / "b.txt").read_bytes() == b"orig-B"
    assert catalog.file(id_a)["rel_path"] == "a.txt"
    assert catalog.file(id_b)["rel_path"] == "b.txt"
    assert all(e["status"] == "restored" for e in catalog.journal_entries(res2.run_id, "move"))

    # 3-cycle: x -> y -> z -> x
    id_x = _seed_file(catalog, store.id, root, "x.txt", b"orig-X")
    id_y = _seed_file(catalog, store.id, root, "y.txt", b"orig-Y")
    id_z = _seed_file(catalog, store.id, root, "z.txt", b"orig-Z")
    res3 = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_x, "lib", "x.txt", "y.txt"),
            _plan_row("move", id_y, "lib", "y.txt", "z.txt"),
            _plan_row("move", id_z, "lib", "z.txt", "x.txt"),
        ],
    )
    assert res3.run_id is not None
    assert (root / "y.txt").read_bytes() == b"orig-X"
    assert (root / "z.txt").read_bytes() == b"orig-Y"
    assert (root / "x.txt").read_bytes() == b"orig-Z"

    undo3 = undo_organize_run(catalog, res3.run_id)
    assert not undo3.conflicts
    assert not undo3.failed
    assert (root / "x.txt").read_bytes() == b"orig-X"
    assert (root / "y.txt").read_bytes() == b"orig-Y"
    assert (root / "z.txt").read_bytes() == b"orig-Z"


def test_partial_failure_leaves_completed_moves_committed_and_undoable(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
    id_ok = _seed_file(catalog, store.id, root, "a/ok.txt", b"ok-bytes")
    id_fail = _seed_file(catalog, store.id, root, "b/fail.txt", b"fail-bytes")
    # Place a regular file where the destination parent directory needs to be created.
    write(root, "blocked", b"not-a-dir")

    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_ok, "lib", "a/ok.txt", "done/ok.txt"),
            _plan_row("move", id_fail, "lib", "b/fail.txt", "blocked/fail.txt"),
        ],
    )
    assert res.run_id is not None
    assert res.moved == [("a/ok.txt", "done/ok.txt")]
    assert len(res.failed) == 1
    assert res.failed[0][0] == "b/fail.txt"
    assert catalog.file(id_ok)["rel_path"] == "done/ok.txt"
    assert catalog.file(id_fail)["rel_path"] == "b/fail.txt"

    undo = undo_organize_run(catalog, res.run_id)
    assert not undo.conflicts
    assert not undo.failed
    assert (root / "a/ok.txt").read_bytes() == b"ok-bytes"
    assert (root / "b/fail.txt").read_bytes() == b"fail-bytes"
    assert catalog.file(id_ok)["rel_path"] == "a/ok.txt"


def test_undo_reports_conflicts_without_aborting_remaining_restores(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
    id1 = _seed_file(catalog, store.id, root, "src/one.txt", b"one")
    id2 = _seed_file(catalog, store.id, root, "src/two.txt", b"two")
    id3 = _seed_file(catalog, store.id, root, "src/three.txt", b"three")

    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id1, "lib", "src/one.txt", "dst/one.txt"),
            _plan_row("move", id2, "lib", "src/two.txt", "dst/two.txt"),
            _plan_row("move", id3, "lib", "src/three.txt", "dst/three.txt"),
        ],
    )
    assert res.run_id is not None

    # Create a missing-source conflict for one.txt and an occupied-destination conflict for two.txt.
    (root / "dst/one.txt").unlink()
    write(root, "src/two.txt", b"squatter")

    undo = undo_organize_run(catalog, res.run_id)
    assert len(undo.conflicts) == 2
    assert undo.restored == [("dst/three.txt", "src/three.txt")]
    assert (root / "src/three.txt").read_bytes() == b"three"
    assert (root / "src/two.txt").read_bytes() == b"squatter"
    assert (root / "dst/two.txt").read_bytes() == b"two"

    with pytest.raises(ValueError, match="unknown run"):
        undo_organize_run(catalog, "does-not-exist")


def test_empty_dir_pruning_and_no_prune_flag(catalog: Catalog, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
    fid = _seed_file(catalog, store.id, root, "deep/old/dir/file.txt", b"data")

    # prune=False keeps empty parent directories intact.
    res_no_prune = apply_organize_plan(
        catalog,
        [_plan_row("move", fid, "lib", "deep/old/dir/file.txt", "new/place/file.txt")],
        prune=False,
    )
    assert res_no_prune.run_id is not None
    assert res_no_prune.pruned_dirs == 0
    assert (root / "deep/old/dir").is_dir()

    # undo with prune=False leaves new/place behind.
    undo_no_prune = undo_organize_run(catalog, res_no_prune.run_id, prune=False)
    assert undo_no_prune.pruned_dirs == 0
    assert (root / "new/place").is_dir()

    # prune=True removes vacated directories on apply and on undo.
    res_prune = apply_organize_plan(
        catalog,
        [_plan_row("move", fid, "lib", "deep/old/dir/file.txt", "new/place/file.txt")],
        prune=True,
    )
    assert res_prune.run_id is not None
    assert res_prune.pruned_dirs == 3  # deep/old/dir, deep/old, deep
    assert not (root / "deep").exists()

    undo_prune = undo_organize_run(catalog, res_prune.run_id, prune=True)
    assert undo_prune.pruned_dirs == 2  # new/place, new
    assert not (root / "new").exists()
    assert (root / "deep/old/dir/file.txt").read_bytes() == b"data"


def test_cloud_store_apply_cycle_undo_and_prune(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    root = tmp_path / "gdrive-lib"
    root.mkdir()
    store = catalog.add_store("gd", str(root), provider="gdrive", priority=100)

    id_a = _seed_file(catalog, store.id, root, "inbox/a.txt", b"cloud-A")
    id_b = _seed_file(catalog, store.id, root, "inbox/b.txt", b"cloud-B")
    id_c = _seed_file(catalog, store.id, root, "old/sub/c.txt", b"cloud-C")

    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_a, "gd", "inbox/a.txt", "inbox/b.txt"),
            _plan_row("move", id_b, "gd", "inbox/b.txt", "inbox/a.txt"),
            _plan_row("move", id_c, "gd", "old/sub/c.txt", "Docs/c.txt"),
        ],
        prune=True,
    )
    assert res.run_id is not None
    assert not res.skipped
    assert not res.failed
    assert (root / "inbox/a.txt").read_bytes() == b"cloud-B"
    assert (root / "inbox/b.txt").read_bytes() == b"cloud-A"
    assert (root / "Docs/c.txt").read_bytes() == b"cloud-C"
    assert not (root / "old").exists()

    undo = undo_organize_run(catalog, res.run_id, prune=True)
    assert not undo.conflicts
    assert not undo.failed
    assert (root / "inbox/a.txt").read_bytes() == b"cloud-A"
    assert (root / "inbox/b.txt").read_bytes() == b"cloud-B"
    assert (root / "old/sub/c.txt").read_bytes() == b"cloud-C"
    assert not (root / "Docs").exists()
