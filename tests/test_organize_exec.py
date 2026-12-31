from __future__ import annotations

import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import FailingPopen, record_rclone_calls, write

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
        assert int(ver) == SCHEMA_VERSION == 6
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


def test_sidecar_skipped_when_parent_vetoed_in_plan(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)

    id_photo = _seed_file(catalog, store.id, root, "inbox/IMG_1001.jpg", b"jpg-bytes")
    id_xmp = _seed_file(catalog, store.id, root, "inbox/IMG_1001.jpg.xmp", b"xmp-bytes")

    rows = [
        _plan_row(
            "skip",
            id_photo,
            "lib",
            "inbox/IMG_1001.jpg",
            "Photos/2024/2024-05/IMG_1001.jpg",
            rule="photo",
        ),
        _plan_row(
            "move",
            id_xmp,
            "lib",
            "inbox/IMG_1001.jpg.xmp",
            "Photos/2024/2024-05/IMG_1001.jpg.xmp",
            rule="sidecar",
            reason="sidecar of inbox/IMG_1001.jpg",
        ),
    ]

    # Dry run skips the Sidecar in lockstep.
    dry = apply_organize_plan(catalog, rows, dry_run=True)
    assert dry.moved == []
    assert dry.skipped == [("inbox/IMG_1001.jpg.xmp", "parent skipped in plan")]
    assert (root / "inbox/IMG_1001.jpg").exists()
    assert (root / "inbox/IMG_1001.jpg.xmp").exists()

    # Real apply skips and journals the Sidecar without moving either file.
    res = apply_organize_plan(catalog, rows)
    assert res.run_id is not None
    assert res.moved == []
    assert res.skipped == [("inbox/IMG_1001.jpg.xmp", "parent skipped in plan")]
    assert (root / "inbox/IMG_1001.jpg").read_bytes() == b"jpg-bytes"
    assert (root / "inbox/IMG_1001.jpg.xmp").read_bytes() == b"xmp-bytes"
    assert catalog.file(id_photo)["rel_path"] == "inbox/IMG_1001.jpg"
    assert catalog.file(id_xmp)["rel_path"] == "inbox/IMG_1001.jpg.xmp"

    entries = catalog.journal_entries(res.run_id, "move")
    assert len(entries) == 1
    assert entries[0]["original_path"] == "inbox/IMG_1001.jpg.xmp"
    assert entries[0]["status"] == "skipped"
    assert entries[0]["detail"] == "parent skipped in plan"


def test_sidecar_follows_edited_parent_dst_and_undoes_in_lockstep(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)

    id_photo = _seed_file(catalog, store.id, root, "inbox/IMG_2001.jpg", b"jpg-2001")
    id_xmp = _seed_file(catalog, store.id, root, "inbox/IMG_2001.jpg.xmp", b"xmp-2001")
    id_vid = _seed_file(catalog, store.id, root, "inbox/clip.mp4", b"mp4-bytes")
    id_vid_xmp = _seed_file(catalog, store.id, root, "inbox/clip.xmp", b"clip-xmp")

    # User edited parent dst_path to custom folder + renamed filename, leaving Sidecar rows untouched.
    rows = [
        _plan_row(
            "move",
            id_photo,
            "lib",
            "inbox/IMG_2001.jpg",
            "Custom/Trip/sunset.jpg",
            rule="photo",
        ),
        _plan_row(
            "move",
            id_xmp,
            "lib",
            "inbox/IMG_2001.jpg.xmp",
            "Photos/2024/IMG_2001.jpg.xmp",
            rule="sidecar",
            reason="sidecar of inbox/IMG_2001.jpg",
        ),
        _plan_row(
            "move",
            id_vid,
            "lib",
            "inbox/clip.mp4",
            "Custom/Videos/beach.mp4",
            rule="video",
        ),
        _plan_row(
            "move",
            id_vid_xmp,
            "lib",
            "inbox/clip.xmp",
            "Videos/2024/clip.xmp",
            rule="sidecar",
            reason="sidecar of inbox/clip.mp4",
        ),
    ]

    res = apply_organize_plan(catalog, rows)
    assert res.run_id is not None
    assert not res.skipped
    assert not res.failed
    assert sorted(res.moved) == [
        ("inbox/IMG_2001.jpg", "Custom/Trip/sunset.jpg"),
        ("inbox/IMG_2001.jpg.xmp", "Custom/Trip/sunset.jpg.xmp"),
        ("inbox/clip.mp4", "Custom/Videos/beach.mp4"),
        ("inbox/clip.xmp", "Custom/Videos/beach.xmp"),
    ]
    assert (root / "Custom/Trip/sunset.jpg").read_bytes() == b"jpg-2001"
    assert (root / "Custom/Trip/sunset.jpg.xmp").read_bytes() == b"xmp-2001"
    assert (root / "Custom/Videos/beach.mp4").read_bytes() == b"mp4-bytes"
    assert (root / "Custom/Videos/beach.xmp").read_bytes() == b"clip-xmp"
    assert not (root / "inbox").exists()

    undo = undo_organize_run(catalog, res.run_id)
    assert not undo.conflicts
    assert not undo.failed
    assert (root / "inbox/IMG_2001.jpg").read_bytes() == b"jpg-2001"
    assert (root / "inbox/IMG_2001.jpg.xmp").read_bytes() == b"xmp-2001"
    assert (root / "inbox/clip.mp4").read_bytes() == b"mp4-bytes"
    assert (root / "inbox/clip.xmp").read_bytes() == b"clip-xmp"
    assert not (root / "Custom").exists()
    assert catalog.file(id_photo)["rel_path"] == "inbox/IMG_2001.jpg"
    assert catalog.file(id_xmp)["rel_path"] == "inbox/IMG_2001.jpg.xmp"
    assert catalog.file(id_vid)["rel_path"] == "inbox/clip.mp4"
    assert catalog.file(id_vid_xmp)["rel_path"] == "inbox/clip.xmp"


def test_sidecar_skipped_when_parent_hits_live_collision(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)

    id_photo = _seed_file(catalog, store.id, root, "inbox/IMG_3001.jpg", b"new-jpg")
    id_xmp = _seed_file(catalog, store.id, root, "inbox/IMG_3001.jpg.xmp", b"new-xmp")
    write(root, "Photos/2024/IMG_3001.jpg", b"existing-jpg")

    rows = [
        _plan_row(
            "move",
            id_photo,
            "lib",
            "inbox/IMG_3001.jpg",
            "Photos/2024/IMG_3001.jpg",
            rule="photo",
        ),
        _plan_row(
            "move",
            id_xmp,
            "lib",
            "inbox/IMG_3001.jpg.xmp",
            "Photos/2024/IMG_3001.jpg.xmp",
            rule="sidecar",
            reason="sidecar of inbox/IMG_3001.jpg",
        ),
    ]

    # Dry run skips both parent and Sidecar.
    dry = apply_organize_plan(catalog, rows, dry_run=True)
    assert dry.moved == []
    assert dry.skipped == [
        ("inbox/IMG_3001.jpg", "destination already exists"),
        ("inbox/IMG_3001.jpg.xmp", "parent move was not executed"),
    ]

    # Real apply skips both parent and Sidecar and leaves neither moved.
    res = apply_organize_plan(catalog, rows)
    assert res.run_id is not None
    assert res.moved == []
    assert res.skipped == [
        ("inbox/IMG_3001.jpg", "destination already exists"),
        ("inbox/IMG_3001.jpg.xmp", "parent move was not executed"),
    ]
    assert (root / "inbox/IMG_3001.jpg").read_bytes() == b"new-jpg"
    assert (root / "inbox/IMG_3001.jpg.xmp").read_bytes() == b"new-xmp"
    assert (root / "Photos/2024/IMG_3001.jpg").read_bytes() == b"existing-jpg"
    assert not (root / "Photos/2024/IMG_3001.jpg.xmp").exists()
    assert catalog.file(id_photo)["rel_path"] == "inbox/IMG_3001.jpg"
    assert catalog.file(id_xmp)["rel_path"] == "inbox/IMG_3001.jpg.xmp"


def test_sidecar_keeps_collision_suffix_when_parent_unedited(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)

    id_p1 = _seed_file(catalog, store.id, root, "a/IMG_1234.jpg", b"p1")
    id_s1 = _seed_file(catalog, store.id, root, "a/IMG_1234.jpg.xmp", b"s1")
    id_p2 = _seed_file(catalog, store.id, root, "b/IMG_1234.jpg", b"p2")
    id_s2 = _seed_file(catalog, store.id, root, "b/IMG_1234.jpg.xmp", b"s2")

    rows = [
        _plan_row("move", id_p1, "lib", "a/IMG_1234.jpg", "Photos/2024/IMG_1234.jpg"),
        _plan_row(
            "move",
            id_s1,
            "lib",
            "a/IMG_1234.jpg.xmp",
            "Photos/2024/IMG_1234.jpg.xmp",
            rule="sidecar",
            reason="sidecar of a/IMG_1234.jpg",
        ),
        _plan_row(
            "move",
            id_p2,
            "lib",
            "b/IMG_1234.jpg",
            "Photos/2024/IMG_1234 (2).jpg",
            reason="collision resolved",
        ),
        _plan_row(
            "move",
            id_s2,
            "lib",
            "b/IMG_1234.jpg.xmp",
            "Photos/2024/IMG_1234 (2).jpg.xmp",
            rule="sidecar",
            reason="sidecar of b/IMG_1234.jpg",
        ),
    ]

    res = apply_organize_plan(catalog, rows)
    assert res.run_id is not None
    assert not res.skipped
    assert not res.failed
    assert (root / "Photos/2024/IMG_1234.jpg").read_bytes() == b"p1"
    assert (root / "Photos/2024/IMG_1234.jpg.xmp").read_bytes() == b"s1"
    assert (root / "Photos/2024/IMG_1234 (2).jpg").read_bytes() == b"p2"
    assert (root / "Photos/2024/IMG_1234 (2).jpg.xmp").read_bytes() == b"s2"


def test_cloud_organize_apply_and_undo_preserve_git_empty_dirs(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    root = tmp_path / "gdrive-git"
    root.mkdir()
    store = catalog.add_store("gd", str(root), provider="gdrive", priority=100)

    id_head = _seed_file(catalog, store.id, root, "inbox/repo/.git/HEAD", b"ref: refs/heads/main\n")
    id_readme = _seed_file(catalog, store.id, root, "inbox/repo/README.md", b"# Repo\n")
    (root / "inbox/repo/.git/refs/heads").mkdir(parents=True)

    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_head, "gd", "inbox/repo/.git/HEAD", "Code/repo/.git/HEAD"),
            _plan_row("move", id_readme, "gd", "inbox/repo/README.md", "Code/repo/README.md"),
        ],
        prune=True,
    )
    assert res.run_id is not None
    assert not res.failed
    assert not res.warnings
    assert (root / "Code/repo/.git/HEAD").read_bytes() == b"ref: refs/heads/main\n"
    assert (root / "Code/repo/README.md").read_bytes() == b"# Repo\n"
    assert (root / "Code/repo/.git/refs/heads").is_dir()
    assert not (root / "inbox/repo").exists()

    undo = undo_organize_run(catalog, res.run_id, prune=True)
    assert not undo.conflicts
    assert not undo.failed
    assert not undo.warnings
    assert (root / "inbox/repo/.git/HEAD").read_bytes() == b"ref: refs/heads/main\n"
    assert (root / "inbox/repo/README.md").read_bytes() == b"# Repo\n"
    assert (root / "inbox/repo/.git/refs/heads").is_dir()
    assert not (root / "Code/repo").exists()


def test_cloud_organize_apply_mkdir_failure_warns_and_keeps_old_repo_root(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    root = tmp_path / "gdrive-git-fail"
    root.mkdir()
    store = catalog.add_store("gd", str(root), provider="gdrive", priority=100)

    id_head = _seed_file(catalog, store.id, root, "inbox/repo/.git/HEAD", b"ref: refs/heads/main\n")
    id_readme = _seed_file(catalog, store.id, root, "inbox/repo/README.md", b"# Repo\n")
    (root / "inbox/repo/.git/refs/heads").mkdir(parents=True)

    fake_rclone.setenv("FAKE_RCLONE_MKDIR_FAIL", "1")
    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_head, "gd", "inbox/repo/.git/HEAD", "Code/repo/.git/HEAD"),
            _plan_row("move", id_readme, "gd", "inbox/repo/README.md", "Code/repo/README.md"),
        ],
        prune=True,
    )
    assert res.run_id is not None
    assert not res.failed
    assert (root / "Code/repo/.git/HEAD").read_bytes() == b"ref: refs/heads/main\n"
    assert (root / "Code/repo/README.md").read_bytes() == b"# Repo\n"
    assert any("could not copy empty folders" in w for w in res.warnings)
    assert (root / "inbox/repo/.git/refs/heads").is_dir()


def test_sidecar_skipped_when_parent_fails_validation(
    catalog: Catalog, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)

    id_photo = _seed_file(catalog, store.id, root, "inbox/bad.jpg", b"bad-jpg")
    id_xmp = _seed_file(catalog, store.id, root, "inbox/bad.jpg.xmp", b"bad-xmp")

    rows = [
        _plan_row("move", id_photo, "lib", "inbox/bad.jpg", "../escape.jpg"),
        _plan_row(
            "move",
            id_xmp,
            "lib",
            "inbox/bad.jpg.xmp",
            "Photos/2024/bad.jpg.xmp",
            rule="sidecar",
            reason="sidecar of inbox/bad.jpg",
        ),
    ]

    res = apply_organize_plan(catalog, rows)
    assert res.run_id is not None
    assert res.moved == []
    assert any(src == "inbox/bad.jpg" for src, _ in res.skipped)
    assert ("inbox/bad.jpg.xmp", "parent move was not executed") in res.skipped
    assert (root / "inbox/bad.jpg").exists()
    assert (root / "inbox/bad.jpg.xmp").exists()


def test_sidecar_waits_for_chained_parent_and_skips_when_parent_blocked(
    catalog: Catalog, tmp_path: Path
) -> None:
    """When a parent is behind a chain move that hits a live collision, the Sidecar
    must wait for the parent and stay unmoved rather than executing early."""
    root = tmp_path / "lib"
    root.mkdir()
    store = catalog.add_store("lib", str(root), provider="ssd", priority=100)

    id_other = _seed_file(catalog, store.id, root, "b/IMG_1.jpg", b"other-jpg")
    id_parent = _seed_file(catalog, store.id, root, "a/IMG_1.jpg", b"parent-jpg")
    id_sidecar = _seed_file(catalog, store.id, root, "a/IMG_1.jpg.xmp", b"sidecar-xmp")

    # Pre-create an unexpected live file blocking the head of the chain (c/IMG_1.jpg).
    (root / "c").mkdir(parents=True, exist_ok=True)
    (root / "c/IMG_1.jpg").write_bytes(b"live-blocker")

    rows = [
        _plan_row("move", id_other, "lib", "b/IMG_1.jpg", "c/IMG_1.jpg"),
        _plan_row("move", id_parent, "lib", "a/IMG_1.jpg", "b/IMG_1.jpg"),
        _plan_row(
            "move",
            id_sidecar,
            "lib",
            "a/IMG_1.jpg.xmp",
            "b/IMG_1.jpg.xmp",
            rule="sidecar",
            reason="sidecar of a/IMG_1.jpg",
        ),
    ]

    # Dry run: chain head collides -> parent collides -> sidecar stays unmoved.
    dry = apply_organize_plan(catalog, rows, dry_run=True)
    assert dry.moved == []
    assert ("b/IMG_1.jpg", "destination already exists") in dry.skipped
    assert ("a/IMG_1.jpg", "destination already exists") in dry.skipped
    assert ("a/IMG_1.jpg.xmp", "parent move was not executed") in dry.skipped

    # Real apply: neither parent nor Sidecar moves.
    res = apply_organize_plan(catalog, rows)
    assert res.run_id is not None
    assert res.moved == []
    assert ("b/IMG_1.jpg", "destination already exists") in res.skipped
    assert ("a/IMG_1.jpg", "destination already exists") in res.skipped
    assert ("a/IMG_1.jpg.xmp", "parent move was not executed") in res.skipped
    assert (root / "a/IMG_1.jpg").read_bytes() == b"parent-jpg"
    assert (root / "a/IMG_1.jpg.xmp").read_bytes() == b"sidecar-xmp"
    assert not (root / "b/IMG_1.jpg.xmp").exists()


def _assert_batch_call_counts(calls: list[list[str]], *, expected_moveto: int) -> None:
    lsjson_recursive = [
        c
        for c in calls
        if c[:4] == ["lsjson", "-R", "--no-mimetype", "--no-modtime"]
    ]
    lsjson_stat = [c for c in calls if c and c[0] == "lsjson" and "--stat" in c]
    lsjson_maxdepth = [c for c in calls if c and c[0] == "lsjson" and "--max-depth" in c]
    moveto = [c for c in calls if c and c[0] == "moveto"]

    assert len(lsjson_recursive) == 1
    assert lsjson_stat == []
    assert lsjson_maxdepth == []
    assert len(moveto) == expected_moveto
    assert all("--ignore-existing" not in c for c in moveto)


def test_cloud_organize_batch_listing_call_counts_and_dry_run(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd-batch"
    root.mkdir()
    store = catalog.add_store("gd", str(root), provider="gdrive", priority=100)

    id_a = _seed_file(catalog, store.id, root, "chain/a.txt", b"from-a")
    id_b = _seed_file(catalog, store.id, root, "chain/b.txt", b"from-b")
    id_x = _seed_file(catalog, store.id, root, "swap/x.txt", b"from-x")
    id_y = _seed_file(catalog, store.id, root, "swap/y.txt", b"from-y")

    rows = [
        _plan_row("move", id_a, "gd", "chain/a.txt", "chain/b.txt"),
        _plan_row("move", id_b, "gd", "chain/b.txt", "chain/c.txt"),
        _plan_row("move", id_x, "gd", "swap/x.txt", "swap/y.txt"),
        _plan_row("move", id_y, "gd", "swap/y.txt", "swap/x.txt"),
    ]

    calls = record_rclone_calls(fake_rclone)

    dry = apply_organize_plan(catalog, rows, dry_run=True)
    assert dry.dry_run is True
    assert not dry.failed
    assert not dry.skipped
    assert not [c for c in calls if c and c[0] == "lsjson" and "-R" in c]

    calls.clear()
    res = apply_organize_plan(catalog, rows, prune=False)
    assert res.run_id is not None
    assert not res.failed
    assert not res.skipped
    assert not res.warnings
    assert not (root / "chain/a.txt").exists()
    assert (root / "chain/b.txt").read_bytes() == b"from-a"
    assert (root / "chain/c.txt").read_bytes() == b"from-b"
    assert (root / "swap/x.txt").read_bytes() == b"from-y"
    assert (root / "swap/y.txt").read_bytes() == b"from-x"
    # 2 chain steps + 3 swap steps via temp sibling
    _assert_batch_call_counts(calls, expected_moveto=5)

    calls.clear()
    undo = undo_organize_run(catalog, res.run_id, prune=False)
    assert not undo.conflicts
    assert not undo.failed
    assert not undo.warnings
    assert (root / "chain/a.txt").read_bytes() == b"from-a"
    assert (root / "chain/b.txt").read_bytes() == b"from-b"
    assert not (root / "chain/c.txt").exists()
    assert (root / "swap/x.txt").read_bytes() == b"from-x"
    assert (root / "swap/y.txt").read_bytes() == b"from-y"
    _assert_batch_call_counts(calls, expected_moveto=5)


def test_cloud_organize_duplicate_path_refused_without_locate_probes(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd-dup"
    root.mkdir()
    store = catalog.add_store("gd", str(root), provider="gdrive", priority=100)

    id_dup = _seed_file(catalog, store.id, root, "dup.txt", b"dup-data")
    id_ok = _seed_file(catalog, store.id, root, "ok.txt", b"ok-data")
    dup_marker = root / ".fake-rclone-duplicates"
    dup_marker.write_text("dup.txt\n")

    calls = record_rclone_calls(fake_rclone)
    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_dup, "gd", "dup.txt", "out/dup.txt"),
            _plan_row("move", id_ok, "gd", "ok.txt", "out/ok.txt"),
        ],
        prune=False,
    )
    assert res.run_id is not None
    assert len(res.failed) == 1
    assert res.failed[0][0] == "dup.txt"
    assert "rclone dedupe" in res.failed[0][1]
    assert (root / "dup.txt").read_bytes() == b"dup-data"
    assert (root / "out/ok.txt").read_bytes() == b"ok-data"
    assert [c for c in calls if c and c[0] == "lsjson" and "--stat" in c] == []

    # Now mark the moved ok.txt path as a duplicate before undo.
    # Since A6/B6, _UndoCheck._check() detects duplicate now_at up front via
    # is_duplicate() and reports it in conflicts before moving any Sidecar.
    dup_marker.write_text("out/ok.txt\n")
    calls.clear()
    undo = undo_organize_run(catalog, res.run_id, prune=False)
    assert len(undo.conflicts) == 1
    assert undo.conflicts[0][0] == "out/ok.txt"
    assert "rclone dedupe" in undo.conflicts[0][1]
    assert undo.failed == []
    assert (root / "out/ok.txt").read_bytes() == b"ok-data"
    assert [c for c in calls if c and c[0] == "lsjson" and "--stat" in c] == []


def test_cloud_organize_locate_bypasses_snapshot_after_ambiguous_moveto_error(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd-locate"
    root.mkdir()
    store = catalog.add_store("gd", str(root), provider="gdrive", priority=100)
    id_file = _seed_file(catalog, store.id, root, "src.txt", b"payload")

    prev_run = subprocess.run
    stat_calls: list[list[str]] = []
    fail_next_moveto = False

    def spy_run(args: Any, *pos: Any, **kw: Any) -> Any:
        nonlocal fail_next_moveto
        if isinstance(args, (list, tuple)) and args and args[0] == "rclone":
            argv = [str(a) for a in args[1:]]
            if argv and argv[0] == "lsjson" and "--stat" in argv:
                stat_calls.append(argv)
            if fail_next_moveto and argv and argv[0] == "moveto":
                fail_next_moveto = False
                # Perform the real move first, then report a transient error.
                real_res = prev_run(args, *pos, **kw)
                assert real_res.returncode == 0
                return subprocess.CompletedProcess(args, 7, "", "connection reset")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", spy_run)

    fail_next_moveto = True
    res = apply_organize_plan(
        catalog,
        [_plan_row("move", id_file, "gd", "src.txt", "dst.txt")],
        prune=False,
    )
    assert res.run_id is not None
    assert not res.failed
    assert res.moved == [("src.txt", "dst.txt")]
    assert not (root / "src.txt").exists()
    assert (root / "dst.txt").read_bytes() == b"payload"
    assert catalog.file(id_file)["rel_path"] == "dst.txt"
    assert len(stat_calls) >= 1

    stat_calls.clear()
    fail_next_moveto = True
    undo = undo_organize_run(catalog, res.run_id, prune=False)
    assert not undo.conflicts
    assert not undo.failed
    assert undo.restored == [("dst.txt", "src.txt")]
    assert (root / "src.txt").read_bytes() == b"payload"
    assert not (root / "dst.txt").exists()
    assert catalog.file(id_file)["rel_path"] == "src.txt"
    assert len(stat_calls) >= 1


def test_cloud_organize_apply_two_stores_second_batch_listing_fails(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root1 = tmp_path / "gd1"
    root2 = tmp_path / "gd2"
    root1.mkdir()
    root2.mkdir()
    s1 = catalog.add_store("gd1", str(root1), provider="gdrive", priority=100)
    s2 = catalog.add_store("gd2", str(root2), provider="gdrive", priority=90)

    id1 = _seed_file(catalog, s1.id, root1, "a.txt", b"one")
    id2 = _seed_file(catalog, s2.id, root2, "b.txt", b"two")
    shutil.rmtree(root2)

    opened: dict[int, Any] = {}
    orig_open = catalog.open_store_by_id

    def capture_open(store_id: int) -> Any:
        st = orig_open(store_id)
        opened[store_id] = st
        return st

    fake_rclone.setattr(catalog, "open_store_by_id", capture_open)

    with pytest.raises(FileNotFoundError):
        apply_organize_plan(
            catalog,
            [
                _plan_row("move", id1, "gd1", "a.txt", "moved/a.txt"),
                _plan_row("move", id2, "gd2", "b.txt", "moved/b.txt"),
            ],
            prune=False,
        )

    assert (root1 / "a.txt").read_bytes() == b"one"
    assert not (root1 / "moved/a.txt").exists()
    run_count = catalog.db.execute(
        "SELECT COUNT(*) FROM runs WHERE kind = 'organize'"
    ).fetchone()[0]
    assert run_count == 0

    # Store 1's snapshot must be torn down so subsequent exists() probes live.
    store1 = opened[s1.id]
    calls = record_rclone_calls(fake_rclone)
    write(root1, "after.txt", b"new")
    assert store1.exists("after.txt") is True
    assert any(c and c[0] == "lsjson" and "--stat" in c for c in calls)


def test_cloud_organize_undo_two_stores_one_missing_or_failing(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root1 = tmp_path / "gd1"
    root2 = tmp_path / "gd2"
    root1.mkdir()
    root2.mkdir()
    s1 = catalog.add_store("gd1", str(root1), provider="gdrive", priority=100)
    s2 = catalog.add_store("gd2", str(root2), provider="gdrive", priority=90)

    id1 = _seed_file(catalog, s1.id, root1, "a.txt", b"one")
    id2 = _seed_file(catalog, s2.id, root2, "b.txt", b"two")
    res1 = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id1, "gd1", "a.txt", "moved/a.txt"),
            _plan_row("move", id2, "gd2", "b.txt", "moved/b.txt"),
        ],
        prune=False,
    )
    assert res1.run_id is not None

    # Case A: store 1 root is missing -> conflict for store 1, store 2 still undoes cleanly.
    shutil.rmtree(root1)
    undo_missing = undo_organize_run(catalog, res1.run_id, prune=False)
    assert not undo_missing.failed
    assert any(src == "a.txt" and "is not connected" in msg for src, msg in undo_missing.conflicts)
    assert undo_missing.restored == [("moved/b.txt", "b.txt")]
    assert (root2 / "b.txt").read_bytes() == b"two"

    # Case B: store 1 batch_listing() raises RuntimeError -> failed once for multi-file
    # photo+sidecar group on store 1 (M80), store 2 still undoes cleanly.
    root1.mkdir()
    id3 = _seed_file(catalog, s1.id, root1, "c.jpg", b"three")
    id3_xmp = _seed_file(catalog, s1.id, root1, "c.jpg.xmp", b"three-xmp")
    res2 = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id3, "gd1", "c.jpg", "moved/c.jpg"),
            _plan_row(
                "move",
                id3_xmp,
                "gd1",
                "c.jpg.xmp",
                "moved/c.jpg.xmp",
                rule="sidecar",
                reason="sidecar of c.jpg",
            ),
            _plan_row("move", id2, "gd2", "b.txt", "moved2/b.txt"),
        ],
        prune=False,
    )
    assert res2.run_id is not None

    prev_popen = subprocess.Popen

    def fail_gd1_lsjson(args: Any, *pos: Any, **kw: Any) -> Any:
        if (
            isinstance(args, (list, tuple))
            and args
            and args[0] == "rclone"
            and "lsjson" in args
            and "-R" in args
            and str(root1) in args
        ):
            return FailingPopen(
                args,
                returncode=7,
                stdout="",
                stderr_msg="backend timeout",
                stderr=kw.get("stderr"),
            )
        return prev_popen(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "Popen", fail_gd1_lsjson)

    undo_err = undo_organize_run(catalog, res2.run_id, prune=False)
    assert not undo_err.conflicts
    assert len([p for p, msg in undo_err.failed if "backend timeout" in msg]) == 1
    assert undo_err.restored == [("moved2/b.txt", "b.txt")]
    assert (root2 / "b.txt").read_bytes() == b"two"


def test_cloud_organize_prune_runs_after_batch_listing_exits_and_locate_uses_exists_live(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    from keepone.organize_exec import _locate
    from keepone.stores.cloud import GoogleDriveStore

    root = tmp_path / "gd-prune"
    root.mkdir()
    store_rec = catalog.add_store("gd", str(root), provider="gdrive", priority=100)
    id_file = _seed_file(catalog, store_rec.id, root, "old/a.txt", b"payload")
    calls = record_rclone_calls(fake_rclone)
    res = apply_organize_plan(
        catalog,
        [_plan_row("move", id_file, "gd", "old/a.txt", "new/a.txt")],
        prune=True,
    )
    assert res.pruned_dirs == 1
    # rmdir runs outside batch_listing(), so is_available() probes lsjson --max-depth 1 (T11 / M76).
    assert any(c and c[:3] == ["lsjson", "--max-depth", "1"] for c in calls)

    # _locate() calls exists_live(), ignoring a stale exists() implementation (T11 / M72, M73).
    class _StaleStore(GoogleDriveStore):
        def exists(self, rel_path: str) -> bool:
            del rel_path
            return False

    stale = _StaleStore(id=99, name="stale", provider="gdrive", root=str(root))
    assert _locate(stale, "missing.txt", "new/a.txt") == "new/a.txt"
    write(root, "only_src.txt", b"s")
    assert _locate(stale, "only_src.txt", "missing.txt") == "only_src.txt"
