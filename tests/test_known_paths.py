from __future__ import annotations

import sqlite3
from pathlib import Path

from keepone.catalog import SCHEMA_VERSION, Catalog, KnownPath

V4_SCHEMA = """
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
    dest_path        TEXT,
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


def test_new_catalog_initializes_schema_v5_with_known_paths(tmp_path: Path) -> None:
    db_path = tmp_path / "catalog.db"
    with Catalog(db_path) as catalog:
        assert SCHEMA_VERSION == 5
        ver = catalog.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
        assert ver == "5"
        tables = {
            r["name"]
            for r in catalog.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "known_paths" in tables
        indexes = {
            r["name"]
            for r in catalog.db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert "ix_known_paths_store_path" in indexes
        assert catalog.get_known_paths() == []


def test_schema_v4_to_v5_migration_backfills_files_and_journal(tmp_path: Path) -> None:
    db_path = tmp_path / "v4.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(V4_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '4')")
    conn.execute(
        "INSERT INTO stores(id, name, provider, root, priority, added_at)"
        " VALUES (1, 'ssd', 'ssd', '/tmp/ssd', 10, 1.0)"
    )
    conn.execute(
        "INSERT INTO stores(id, name, provider, root, priority, added_at)"
        " VALUES (2, 'gdrive', 'gdrive', 'gdrive:', 100, 1.0)"
    )
    # 1: present hashed file with sha256 + md5 -> strongest key sha256
    conn.execute(
        "INSERT INTO files(id, store_id, rel_path, size, mtime, sha256, md5, seen_at, present)"
        " VALUES (1, 1, 'Photos/2024/a.jpg', 100, 500.0, 'sha_a', 'md5_a', 1000.0, 1)"
    )
    # 2: missing (present=0) hashed file with only md5 -> still backfilled
    conn.execute(
        "INSERT INTO files(id, store_id, rel_path, size, mtime, md5, seen_at, present)"
        " VALUES (2, 2, '_Review/_Review/old/b.pdf', 200, 400.0, 'md5_b', 900.0, 0)"
    )
    # 3: empty file -> excluded
    conn.execute(
        "INSERT INTO files(id, store_id, rel_path, size, mtime, sha256, seen_at, present)"
        " VALUES (3, 1, 'empty.txt', 0, 10.0, 'sha_empty', 100.0, 1)"
    )
    # 4: cloud-native doc (size=-1) -> excluded
    conn.execute(
        "INSERT INTO files(id, store_id, rel_path, size, mtime, md5, seen_at, present)"
        " VALUES (4, 2, 'doc.gdoc', -1, 10.0, 'md5_doc', 100.0, 1)"
    )
    # 5: unhashed file -> excluded
    conn.execute(
        "INSERT INTO files(id, store_id, rel_path, size, mtime, seen_at, present)"
        " VALUES (5, 1, 'unhashed.bin', 50, 10.0, 100.0, 1)"
    )
    # 6 & 7: hash conflict group (same size + same md5, different sha256) -> excluded
    conn.execute(
        "INSERT INTO files(id, store_id, rel_path, size, mtime, sha256, md5, seen_at, present)"
        " VALUES (6, 1, 'conflict1.bin', 99, 10.0, 'sha_c1', 'md5_c', 100.0, 1)"
    )
    conn.execute(
        "INSERT INTO files(id, store_id, rel_path, size, mtime, sha256, md5, seen_at, present)"
        " VALUES (7, 1, 'conflict2.bin', 99, 10.0, 'sha_c2', 'md5_c', 100.0, 0)"
    )
    # 8: protected path in files -> excluded
    conn.execute(
        "INSERT INTO files(id, store_id, rel_path, size, mtime, sha256, seen_at, present)"
        " VALUES (8, 1, '.keepone-quarantine/r1/dup.txt', 50, 10.0, 'sha_q', 100.0, 1)"
    )
    # Runs and journal entries
    conn.execute("INSERT INTO runs(id, kind, created_at) VALUES ('r-move', 'organize', 800.0)")
    conn.execute("INSERT INTO runs(id, kind, created_at) VALUES ('r-quar', 'apply', 700.0)")
    # Move journal entry for file 1 with earlier journal.at than files.seen_at
    conn.execute(
        "INSERT INTO journal(run_id, file_id, action, original_path, dest_path, status, at)"
        " VALUES ('r-move', 1, 'move', 'Inbox/a.jpg', 'Photos/2024/a.jpg', 'done', 800.0)"
    )
    # Quarantine journal entry for file 2 with later journal.at than files.seen_at
    conn.execute(
        "INSERT INTO journal(run_id, file_id, action, original_path, status, at)"
        " VALUES ('r-quar', 2, 'quarantine', 'Backup/b.pdf', 'done', 1200.0)"
    )
    # Excluded journal entry (temp swap name)
    conn.execute(
        "INSERT INTO journal(run_id, file_id, action, original_path, dest_path, status, at)"
        " VALUES ('r-move', 1, 'move', 'Inbox/a.jpg.__keepone_tmp_r1_1', 'Photos/2024/a.jpg', 'done', 810.0)"
    )
    # Excluded journal entry (conflict file)
    conn.execute(
        "INSERT INTO journal(run_id, file_id, action, original_path, dest_path, status, at)"
        " VALUES ('r-move', 6, 'move', 'old/conflict1.bin', 'conflict1.bin', 'done', 820.0)"
    )
    conn.commit()
    conn.close()

    with Catalog(db_path) as catalog:
        assert catalog.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "5"
        got = catalog.get_known_paths()
        assert got == [
            KnownPath("md5:md5_b", "gdrive", "Backup/b.pdf", 400.0, 900.0),
            KnownPath("md5:md5_b", "gdrive", "old/b.pdf", 400.0, 900.0),
            KnownPath("sha256:sha_a", "ssd", "Inbox/a.jpg", 500.0, 800.0),
            KnownPath("sha256:sha_a", "ssd", "Photos/2024/a.jpg", 500.0, 1000.0),
        ]


def test_record_known_path_merges_oldest_non_null_mtime_and_earliest_first_seen(
    tmp_path: Path,
) -> None:
    with Catalog(tmp_path / "catalog.db") as catalog:
        assert catalog.record_known_path("sha256:aaa", "ssd", "a/b.txt", None, first_seen_at=500.0)
        assert catalog.record_known_path("sha256:aaa", "ssd", "a/b.txt", 300.0, first_seen_at=600.0)
        assert catalog.record_known_path("sha256:aaa", "ssd", "a/b.txt", 200.0, first_seen_at=400.0)
        assert catalog.record_known_path("sha256:aaa", "ssd", "a/b.txt", None, first_seen_at=450.0)
        assert catalog.record_known_path("sha256:aaa", "ssd", "a/b.txt", 400.0, first_seen_at=300.0)
        catalog.commit()

        assert catalog.get_known_paths("sha256:aaa") == [
            KnownPath("sha256:aaa", "ssd", "a/b.txt", 200.0, 300.0)
        ]


def test_record_known_path_exclusions_and_review_stripping(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.db") as catalog:
        excluded = [
            "",
            "   ",
            "/",
            "_Review",
            "_Review/",
            "_Review/_Review/",
            ".keepone-quarantine/run1/a.txt",
            ".keepone/state.json",
            ".keepone/replaced/1/a.txt",
            "_Review/.keepone/replaced/2/b.txt",
            "_Review/.keepone-quarantine/run1/c.txt",
            "folder/file.jpg.__keepone_tmp_run1_1",
            "_Review/folder/file.jpg.__keepone_tmp_run1_1",
            ".KEEPONE/secret.txt",
            "_Review/.KEEPONE/secret.txt",
        ]
        for path in excluded:
            assert catalog.record_known_path("sha256:x", "ssd", path, 1.0, 1.0) is False

        assert catalog.record_known_path("sha256:x", "ssd", "_Review/_Review/docs/note.md", 10.0, 20.0)
        catalog.commit()

        assert catalog.get_known_paths() == [
            KnownPath("sha256:x", "ssd", "docs/note.md", 10.0, 20.0)
        ]


def test_recording_across_local_scan_hash_and_cloud_import(tmp_path: Path) -> None:
    from keepone.cloud import import_entries
    from keepone.hashing import hash_file
    from keepone.scanner import hash_store, scan_store

    local_root = tmp_path / "ssd"
    local_root.mkdir()
    p = local_root / "Photos" / "trip.jpg"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"hello photo bytes")
    (local_root / "empty.txt").write_bytes(b"")
    expected_sha = hash_file(p).sha256

    with Catalog(tmp_path / "catalog.db") as catalog:
        ssd = catalog.add_store("ssd", str(local_root), provider="ssd", priority=10)
        gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=100)

        scan_store(catalog, ssd)
        # Unhashed local files and empty files are not recorded yet.
        assert catalog.get_known_paths() == []

        hash_store(catalog, ssd, all_files=True)
        got = catalog.get_known_paths()
        assert len(got) == 1
        assert got[0].content_key == f"sha256:{expected_sha}"
        assert got[0].store_name == "ssd"
        assert got[0].rel_path == "Photos/trip.jpg"

        import_entries(
            catalog,
            gdrive,
            [
                {
                    "Path": "_Review/Docs/cloud.pdf",
                    "Size": 42,
                    "ModTime": "2024-01-02T03:04:05Z",
                    "Hashes": {"md5": "ABCDEF"},
                },
                {
                    "Path": "Docs/empty.txt",
                    "Size": 0,
                    "ModTime": "2024-01-02T03:04:05Z",
                    "Hashes": {"md5": "d41d8cd98f00b204e9800998ecf8427e"},
                },
                {
                    "Path": "Docs/sheet.gsheet",
                    "Size": -1,
                    "ModTime": "2024-01-02T03:04:05Z",
                    "Hashes": {"md5": "deadbeef"},
                },
                {
                    "Path": "Docs/nohash.bin",
                    "Size": 100,
                    "ModTime": "2024-01-02T03:04:05Z",
                },
            ],
        )
        got_cloud = catalog.get_known_paths("md5:abcdef")
        assert len(got_cloud) == 1
        assert got_cloud[0].store_name == "gdrive"
        assert got_cloud[0].rel_path == "Docs/cloud.pdf"
        # Excluded entries were not recorded.
        keys = {kp.content_key for kp in catalog.get_known_paths()}
        assert "md5:d41d8cd98f00b204e9800998ecf8427e" not in keys
        assert "md5:deadbeef" not in keys


def test_recording_skips_hash_conflicts(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.db") as catalog:
        ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=10)
        catalog.upsert_file(
            ssd.id, "a.bin", 100, 10.0, hashes={"sha256": "s1", "md5": "m_shared"}, seen_at=1.0
        )
        catalog.upsert_file(
            ssd.id, "b.bin", 100, 20.0, hashes={"sha256": "s2", "md5": "m_shared"}, seen_at=2.0
        )
        catalog.commit()
        paths = [kp.rel_path for kp in catalog.get_known_paths()]
        assert "b.bin" not in paths


def test_recording_during_consolidate_and_restore(tmp_path: Path) -> None:
    from keepone.hashing import hash_file
    from keepone.scanner import hash_store, scan_store
    from keepone.transfer import Transfer

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    restore_root = tmp_path / "restore"
    src_root.mkdir()
    dst_root.mkdir()
    restore_root.mkdir()
    f = src_root / "docs" / "hello.txt"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"unique transfer content")
    sha = hash_file(f).sha256

    with Catalog(tmp_path / "catalog.db") as catalog:
        src = catalog.add_store("src", str(src_root), provider="ssd", priority=10)
        dst = catalog.add_store("dst", str(dst_root), provider="ssd", priority=100)
        rst = catalog.add_store("rst", str(restore_root), provider="ssd", priority=5)
        scan_store(catalog, src)
        hash_store(catalog, src, all_files=True)

        tx = Transfer(catalog)
        res = tx.consolidate(src, dst, subdir="lib", refresh=False)
        assert res.complete
        got = {(kp.store_name, kp.rel_path) for kp in catalog.get_known_paths(f"sha256:{sha}")}
        assert ("src", "docs/hello.txt") in got
        assert ("dst", "lib/docs/hello.txt") in got

        rres = tx.restore(dst, rst, refresh=False)
        assert rres.complete
        got = {(kp.store_name, kp.rel_path) for kp in catalog.get_known_paths(f"sha256:{sha}")}
        assert ("rst", "lib/docs/hello.txt") in got


def test_organize_apply_records_source_not_destination_and_undo_clean(tmp_path: Path) -> None:
    from keepone.organize_exec import apply_organize_plan, undo_organize_run

    root = tmp_path / "lib"
    root.mkdir()
    photo = root / "Inbox" / "IMG_1.jpg"
    sidecar = root / "Inbox" / "IMG_1.xmp"
    bundle_file = root / "Projects" / "app" / "main.py"
    photo.parent.mkdir(parents=True)
    bundle_file.parent.mkdir(parents=True)
    photo.write_bytes(b"photo bytes")
    sidecar.write_bytes(b"<xmp>meta</xmp>")
    bundle_file.write_bytes(b"print('hi')")

    with Catalog(tmp_path / "catalog.db") as catalog:
        store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
        # Insert directly as hashed rows WITHOUT calling upsert_file's recording
        # path, to prove organize apply itself records the pre-move source path.
        catalog.db.executemany(
            "INSERT INTO files(store_id, rel_path, size, mtime, sha256, seen_at, present)"
            " VALUES (?, ?, ?, ?, ?, ?, 1)",
            [
                (store.id, "Inbox/IMG_1.jpg", 11, 100.0, "sha_photo", 200.0),
                (store.id, "Inbox/IMG_1.xmp", 15, 101.0, "sha_xmp", 200.0),
                (store.id, "Projects/app/main.py", 11, 102.0, "sha_main", 200.0),
            ],
        )
        catalog.commit()
        ids = {
            r["rel_path"]: r["id"]
            for r in catalog.files(store.id)
        }

        rows = [
            {
                "action": "move",
                "store": "lib",
                "file_id": ids["Inbox/IMG_1.jpg"],
                "src_path": "Inbox/IMG_1.jpg",
                "dst_path": "Photos/2024/IMG_1.jpg",
                "rule": "photo",
                "reason": "matched",
            },
            {
                "action": "move",
                "store": "lib",
                "file_id": ids["Inbox/IMG_1.xmp"],
                "src_path": "Inbox/IMG_1.xmp",
                "dst_path": "Photos/2024/IMG_1.xmp",
                "rule": "sidecar",
                "reason": "sidecar of Inbox/IMG_1.jpg",
            },
            {
                "action": "move",
                "store": "lib",
                "file_id": ids["Projects/app/main.py"],
                "src_path": "Projects/app/main.py",
                "dst_path": "Code/app/main.py",
                "rule": "code",
                "reason": "atomic folder",
            },
        ]
        res = apply_organize_plan(catalog, rows)
        assert res.run_id is not None
        assert len(res.moved) == 3

        by_key = {kp.content_key: kp for kp in catalog.get_known_paths()}
        assert by_key["sha256:sha_photo"].rel_path == "Inbox/IMG_1.jpg"
        assert by_key["sha256:sha_photo"].mtime == 100.0
        assert by_key["sha256:sha_xmp"].rel_path == "Inbox/IMG_1.xmp"
        assert by_key["sha256:sha_main"].rel_path == "Projects/app/main.py"
        all_paths = {kp.rel_path for kp in catalog.get_known_paths()}
        assert "Photos/2024/IMG_1.jpg" not in all_paths
        assert "Photos/2024/IMG_1.xmp" not in all_paths
        assert "Code/app/main.py" not in all_paths

        undo_res = undo_organize_run(catalog, res.run_id)
        assert len(undo_res.restored) == 3
        all_paths_after_undo = {kp.rel_path for kp in catalog.get_known_paths()}
        assert "Photos/2024/IMG_1.jpg" not in all_paths_after_undo
        assert "Photos/2024/IMG_1.xmp" not in all_paths_after_undo
        assert "Code/app/main.py" not in all_paths_after_undo


def test_organize_apply_cycle_swap_records_initial_source_not_temp(tmp_path: Path) -> None:
    from keepone.organize_exec import apply_organize_plan

    root = tmp_path / "lib"
    root.mkdir()
    (root / "a.txt").write_bytes(b"aaa")
    (root / "b.txt").write_bytes(b"bbb")

    with Catalog(tmp_path / "catalog.db") as catalog:
        store = catalog.add_store("lib", str(root), provider="ssd", priority=100)
        catalog.db.executemany(
            "INSERT INTO files(store_id, rel_path, size, mtime, sha256, seen_at, present)"
            " VALUES (?, ?, ?, ?, ?, ?, 1)",
            [
                (store.id, "a.txt", 3, 50.0, "sha_a", 100.0),
                (store.id, "b.txt", 3, 60.0, "sha_b", 100.0),
            ],
        )
        catalog.commit()
        ids = {r["rel_path"]: r["id"] for r in catalog.files(store.id)}

        rows = [
            {
                "action": "move",
                "store": "lib",
                "file_id": ids["a.txt"],
                "src_path": "a.txt",
                "dst_path": "b.txt",
                "rule": "swap",
                "reason": "swap",
            },
            {
                "action": "move",
                "store": "lib",
                "file_id": ids["b.txt"],
                "src_path": "b.txt",
                "dst_path": "a.txt",
                "rule": "swap",
                "reason": "swap",
            },
        ]
        res = apply_organize_plan(catalog, rows)
        assert len(res.moved) == 2
        got = {(kp.content_key, kp.rel_path) for kp in catalog.get_known_paths()}
        assert got == {("sha256:sha_a", "a.txt"), ("sha256:sha_b", "b.txt")}


def test_reconcile_keys_promotes_and_merges_known_paths_with_tags(tmp_path: Path) -> None:
    from keepone.tags import add_tags, reconcile_keys

    with Catalog(tmp_path / "catalog.db") as catalog:
        ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=10)
        gd = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=100)

        # Cloud copy with md5 only; local copy bridges md5 -> sha256.
        catalog.upsert_file(
            gd.id, "cloud/doc.pdf", 500, 300.0, hashes={"md5": "m1"}, seen_at=200.0
        )
        # Another weaker key (quickxor) that also only exists in known_paths (no tag).
        catalog.upsert_file(
            gd.id, "cloud/pic.jpg", 600, 400.0, hashes={"quickxor": "qx1"}, seen_at=250.0
        )
        catalog.commit()
        add_tags(catalog, "md5:m1", ["topic:tax"], now=100.0)

        # Add local copies bridging md5:m1 -> sha256:s1 and quickxor:qx1 -> sha256:s2.
        catalog.upsert_file(
            ssd.id,
            "cloud/doc.pdf",
            500,
            100.0,
            hashes={"sha256": "s1", "md5": "m1"},
            seen_at=500.0,
        )
        catalog.upsert_file(
            ssd.id,
            "local/pic.jpg",
            600,
            200.0,
            hashes={"sha256": "s2", "quickxor": "qx1"},
            seen_at=500.0,
        )
        # Also record a colliding path directly under md5:m1 with a newer mtime and earlier first_seen_at
        # AND a colliding path under sha256:s1 with an older mtime and later first_seen_at.
        catalog.record_known_path("md5:m1", "gdrive", "cloud/doc.pdf", 400.0, first_seen_at=100.0)
        catalog.record_known_path("sha256:s1", "gdrive", "cloud/doc.pdf", 250.0, first_seen_at=300.0)
        # Conflict group: must NOT be reconciled.
        catalog.upsert_file(
            gd.id, "conflict/a.bin", 77, 10.0, hashes={"md5": "mc"}, seen_at=1.0
        )
        catalog.record_known_path("md5:mc", "gdrive", "conflict/a.bin", 10.0, first_seen_at=1.0)
        catalog.upsert_file(
            ssd.id, "conflict/b.bin", 77, 20.0, hashes={"sha256": "sc1", "md5": "mc"}, seen_at=2.0
        )
        catalog.upsert_file(
            ssd.id, "conflict/c.bin", 77, 30.0, hashes={"sha256": "sc2", "md5": "mc"}, seen_at=3.0
        )
        catalog.commit()

        # Distinct stale keys: md5:m1 (in BOTH tags and known_paths) + quickxor:qx1 (only in known_paths) = 2
        migrated = reconcile_keys(catalog)
        assert migrated == 2

        # No stale md5:m1 or quickxor:qx1 rows remain in known_paths
        assert catalog.get_known_paths("md5:m1") == []
        assert catalog.get_known_paths("quickxor:qx1") == []
        # Merged collision kept oldest non-null mtime (250.0) and earliest first_seen_at (100.0)
        assert catalog.get_known_paths("sha256:s1") == [
            KnownPath("sha256:s1", "gdrive", "cloud/doc.pdf", 250.0, 100.0),
            KnownPath("sha256:s1", "ssd", "cloud/doc.pdf", 100.0, 500.0),
        ]
        assert catalog.get_known_paths("sha256:s2") == [
            KnownPath("sha256:s2", "gdrive", "cloud/pic.jpg", 400.0, 250.0),
            KnownPath("sha256:s2", "ssd", "local/pic.jpg", 200.0, 500.0),
        ]
        # Conflict key untouched
        assert catalog.get_known_paths("md5:mc") == [
            KnownPath("md5:mc", "gdrive", "conflict/a.bin", 10.0, 1.0)
        ]


def test_known_paths_by_key_projects_without_mutating_db(tmp_path: Path) -> None:
    from keepone.tags import known_paths_by_key

    with Catalog(tmp_path / "catalog.db") as catalog:
        ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=10)
        gd = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=100)

        catalog.upsert_file(
            gd.id, "cloud/doc.pdf", 500, 300.0, hashes={"md5": "m1"}, seen_at=200.0
        )
        catalog.upsert_file(
            ssd.id,
            "local/doc.pdf",
            500,
            150.0,
            hashes={"sha256": "s1", "md5": "m1"},
            seen_at=400.0,
        )
        # Same store/path under both keys with different mtime / first_seen_at
        catalog.record_known_path("sha256:s1", "gdrive", "cloud/doc.pdf", 220.0, first_seen_at=350.0)
        catalog.commit()

        projected = known_paths_by_key(catalog)
        assert list(projected.keys()) == ["sha256:s1"]
        assert projected["sha256:s1"] == [
            KnownPath("sha256:s1", "gdrive", "cloud/doc.pdf", 220.0, 200.0),
            KnownPath("sha256:s1", "ssd", "local/doc.pdf", 150.0, 400.0),
        ]

        # DB was NOT mutated: md5:m1 row is still stored under md5:m1.
        raw_md5 = catalog.get_known_paths("md5:m1")
        assert len(raw_md5) == 1
        assert raw_md5[0].content_key == "md5:m1"


def test_normalize_and_record_known_path_hardening(tmp_path: Path) -> None:
    """Hardening S2/S3/S5/C6/T6/T7: path validation, store_name, non-finite mtime, size==-1, backslashes."""
    with Catalog(tmp_path / "catalog.db") as catalog:
        bad_paths = [
            "../../etc/passwd",
            "./.keepone/catalog.db",
            "Photos/../../.keepone/catalog.db",
            "C:/Windows/System32/cmd.exe",
            "c:\\Users\\x\\a.txt",
            "/etc/passwd",
            "\\etc\\passwd",
            "Photos/\x00hidden/a.jpg",
            "Photos/\x1b[31mRED\x1b[0m/a.jpg",
            "Photos/a.jpg\n  copy: master:fake.jpg",
            r"_Review\.keepone\secret.txt",
            "a/./b.jpg",
        ]
        for bad in bad_paths:
            assert catalog.record_known_path("sha256:x", "ssd", bad, 10.0) is False, f"accepted {bad!r}"

        # Invalid store_name rejected
        for bad_store in ("", "   ", "bad\nstore", "bad\x00store", "bad\x1bstore"):
            assert catalog.record_known_path("sha256:x", bad_store, "docs/a.pdf", 10.0) is False

        # Backslash normalization + case-insensitive _Review stripping
        assert catalog.record_known_path("sha256:x", "ssd", r"_Review\docs\note.md", 10.0, 20.0) is True
        assert catalog.record_known_path("sha256:x", "ssd", "_review/docs/note2.md", 10.0, 20.0) is True

        # Non-finite mtime is coerced to None; non-finite first_seen_at falls back to current time (V3)
        assert catalog.record_known_path("sha256:nf", "ssd", "docs/inf.pdf", float("inf"), 20.0) is True
        assert catalog.record_known_path("sha256:nan", "ssd", "docs/nan.pdf", float("nan"), float("nan")) is True

        # Direct record_file_known_path rejects cloud-native size == -1 (T6)
        gd = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)
        catalog.upsert_file(gd.id, "gdoc.gdoc", -1, 10.0, hashes={"md5": "m_gdoc"})
        fid = next(catalog.files(gd.id))["id"]
        assert catalog.record_file_known_path(fid) is False

        catalog.commit()

        assert [(kp.rel_path, kp.mtime) for kp in catalog.get_known_paths("sha256:x")] == [
            ("docs/note.md", 10.0),
            ("docs/note2.md", 10.0),
        ]
        assert catalog.get_known_paths("sha256:nf")[0].mtime is None
        assert catalog.get_known_paths("sha256:nan")[0].mtime is None
        assert catalog.get_known_paths("md5:m_gdoc") == []


def test_known_paths_by_key_excludes_hash_conflict_keys(tmp_path: Path) -> None:
    """Hardening A2: known_paths_by_key must not leak keys belonging to a hash-conflict group."""
    from keepone.tags import known_paths_by_key

    with Catalog(tmp_path / "catalog.db") as catalog:
        ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=10)
        # First file inserted before conflict exists -> recorded in known_paths under sha256:s1.
        catalog.upsert_file(
            ssd.id, "Secret/a.bin", 100, 1.0, hashes={"sha256": "s1", "md5": "m_shared"}
        )
        # Second file creates a hash conflict on m_shared.
        catalog.upsert_file(
            ssd.id, "Secret/b.bin", 100, 1.0, hashes={"sha256": "s2", "md5": "m_shared"}
        )
        catalog.commit()

        projected = known_paths_by_key(catalog)
        assert "sha256:s1" not in projected
        assert "sha256:s2" not in projected
        assert "md5:m_shared" not in projected
