import sqlite3

import pytest

from keepone.catalog import SCHEMA_VERSION, Catalog
from keepone.tags import (
    add_tags,
    parse_tag,
    reconcile_keys,
    remove_tags,
    resolve_target,
    show_tags,
)

V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS stores (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL UNIQUE,
    provider  TEXT NOT NULL CHECK (provider IN ('ssd', 'hdd', 'gdrive', 'onedrive', 'rclone')),
    root      TEXT NOT NULL,
    priority  INTEGER NOT NULL DEFAULT 0,
    added_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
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

CREATE TABLE IF NOT EXISTS runs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    created_at  REAL NOT NULL,
    note        TEXT
);

CREATE TABLE IF NOT EXISTS journal (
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
"""


def _insert_tag(
    catalog: Catalog,
    content_key: str,
    facet: str,
    value: str,
    *,
    origin: str = "manual",
    status: str = "active",
    updated_at: float = 100.0,
) -> None:
    catalog.db.execute(
        "INSERT INTO tags(content_key, facet, value, value_norm, origin, status, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (content_key, facet, value, value.casefold(), origin, status, updated_at),
    )
    catalog.commit()


def test_schema_v2_to_v3_migration(tmp_path):
    db_path = tmp_path / "v2.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(V2_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '2')")
    conn.execute(
        "INSERT INTO stores(name, provider, root, priority, added_at) VALUES ('ssd', 'ssd', '/tmp/ssd', 10, 1.0)"
    )
    conn.execute(
        "INSERT INTO files(store_id, rel_path, size, sha256, seen_at, present)"
        " VALUES (1, 'a.txt', 10, 'abc123', 1.0, 1)"
    )
    conn.commit()
    conn.close()

    with Catalog(db_path) as catalog:
        assert SCHEMA_VERSION == 6
        ver = catalog.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()["value"]
        assert ver == "6"

        tables = {
            r["name"]
            for r in catalog.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "tags" in tables

        indexes = {
            r["name"]
            for r in catalog.db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert "ix_tags_facet_value" in indexes

        files = list(catalog.files())
        assert len(files) == 1
        assert files[0]["rel_path"] == "a.txt"
        assert files[0]["sha256"] == "abc123"


def test_content_key_fallback_order(catalog, tmp_path):
    gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=20)
    rclone = catalog.add_store("rclone", "box:", provider="rclone", priority=10)
    onedrive = catalog.add_store("onedrive", "onedrive:", provider="onedrive", priority=5)
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=30)

    catalog.upsert_file(ssd.id, "f1.bin", 10, 1.0, hashes={"sha256": "s256", "md5": "m1", "sha1": "s1"})
    catalog.upsert_file(gdrive.id, "f2.bin", 20, 1.0, hashes={"md5": "m2", "sha1": "s2"})
    catalog.upsert_file(rclone.id, "f3.bin", 30, 1.0, hashes={"sha1": "s3", "quickxor": "qx3"})
    catalog.upsert_file(onedrive.id, "f4.bin", 40, 1.0, hashes={"quickxor": "qx4"})
    catalog.commit()

    assert resolve_target(catalog, "ssd:f1.bin").content_keys == ["sha256:s256"]
    assert resolve_target(catalog, "gdrive:f2.bin").content_keys == ["md5:m2"]
    assert resolve_target(catalog, "rclone:f3.bin").content_keys == ["sha1:s3"]
    assert resolve_target(catalog, "onedrive:f4.bin").content_keys == ["quickxor:qx4"]


def test_auto_promote_weaker_keys_and_merge_precedence(catalog, tmp_path):
    gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=20)
    onedrive = catalog.add_store("onedrive", "onedrive:", provider="onedrive", priority=10)
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=30)

    # Initially two unlinked cloud-only copies
    catalog.upsert_file(gdrive.id, "photo.jpg", 100, 1.0, hashes={"md5": "md5_p"})
    catalog.upsert_file(onedrive.id, "photo.jpg", 100, 1.0, hashes={"quickxor": "qx_p"})
    catalog.commit()

    # Tag them under different weaker keys
    _insert_tag(catalog, "md5:md5_p", "person", "Mom", origin="manual", status="active", updated_at=50.0)
    _insert_tag(catalog, "quickxor:qx_p", "person", "mom", origin="rule", status="active", updated_at=999.0)

    _insert_tag(catalog, "md5:md5_p", "place", "Paris", origin="auto", status="active", updated_at=10.0)
    _insert_tag(catalog, "quickxor:qx_p", "place", "paris", origin="auto", status="active", updated_at=20.0)

    _insert_tag(catalog, "md5:md5_p", "event", "Trip", origin="auto", status="active", updated_at=30.0)
    _insert_tag(catalog, "quickxor:qx_p", "event", "trip", origin="rule", status="active", updated_at=15.0)

    # Local copy arrives with all three hashes, bridging both cloud copies
    catalog.upsert_file(
        ssd.id,
        "photo.jpg",
        100,
        1.0,
        hashes={"sha256": "sha_p", "md5": "md5_p", "quickxor": "qx_p"},
    )
    catalog.commit()

    # Calling show_tags transparently reconciles stale keys
    result = show_tags(catalog, "gdrive:photo.jpg")
    assert len(result) == 1
    item = result[0]
    assert item.content_key == "sha256:sha_p"
    # Present copies ordered by store priority DESC, then name, rel_path
    assert [m.store.name for m in item.members] == ["ssd", "gdrive", "onedrive"]

    by_facet = {t.facet: t for t in item.tags}
    assert by_facet["person"].value == "Mom"
    assert by_facet["person"].origin == "manual"  # manual beats newer rule
    assert by_facet["place"].value == "paris"
    assert by_facet["place"].updated_at == 20.0  # same origin: newer wins
    assert by_facet["event"].value == "trip"
    assert by_facet["event"].origin == "rule"  # rule beats newer auto

    # No stale keys left in the DB
    keys_in_db = {r["content_key"] for r in catalog.db.execute("SELECT DISTINCT content_key FROM tags")}
    assert keys_in_db == {"sha256:sha_p"}

    # Second reconcile is a no-op
    assert reconcile_keys(catalog) == 0


def test_reconcile_promotes_sha1_to_sha256(catalog, tmp_path):
    box = catalog.add_store("box", "box:", provider="rclone", priority=5)
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    catalog.upsert_file(box.id, "doc.pdf", 50, 1.0, hashes={"sha1": "s1doc"})
    catalog.commit()
    add_tags(catalog, "box:doc.pdf", ["topic:Tax"], now=10.0)

    catalog.upsert_file(ssd.id, "doc.pdf", 50, 1.0, hashes={"sha256": "s256doc", "sha1": "s1doc"})
    catalog.commit()

    assert reconcile_keys(catalog) == 1
    shown = show_tags(catalog, "sha1:s1doc")
    assert shown[0].content_key == "sha256:s256doc"
    assert [t.value for t in shown[0].tags] == ["Tax"]


def test_skips_unhashed_and_hash_conflict_groups(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(tmp_path / "hdd"), provider="hdd", priority=10)

    catalog.upsert_file(ssd.id, "dir/good.txt", 10, 1.0, hashes={"sha256": "good"})
    catalog.upsert_file(ssd.id, "dir/unhashed.txt", 20, 1.0)
    # Conflict group: same size and md5, disagreeing sha256
    catalog.upsert_file(ssd.id, "dir/conflict.bin", 30, 1.0, hashes={"sha256": "aaa", "md5": "same_md5"})
    catalog.upsert_file(hdd.id, "conflict.bin", 30, 1.0, hashes={"sha256": "bbb", "md5": "same_md5"})
    catalog.commit()

    res = add_tags(catalog, "ssd:dir", ["project:KeepOne"])
    assert res.content_keys == ["sha256:good"]
    assert res.skipped_unhashed == 1
    assert res.skipped_conflicts == 1

    # Targeting conflict raw Content Key skips it
    raw_conflict = resolve_target(catalog, "sha256:aaa")
    assert raw_conflict.content_keys == []
    assert raw_conflict.skipped_conflicts == 1


def test_casing_normalization_and_deduplication(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
    catalog.upsert_file(ssd.id, "a.jpg", 10, 1.0, hashes={"sha256": "h1"})
    catalog.commit()

    assert parse_tag("  Person : Mom  ") == ("person", "Mom", "mom")
    assert parse_tag("URL:https://example.com:8080/a") == (
        "url",
        "https://example.com:8080/a",
        "https://example.com:8080/a",
    )

    add_tags(catalog, "ssd:a.jpg", ["Person:Mom", "person:mom", "EVENT:Vacation"], now=1.0)
    shown = show_tags(catalog, "ssd:a.jpg")
    assert [(t.facet, t.value, t.value_norm) for t in shown[0].tags] == [
        ("event", "Vacation", "vacation"),
        ("person", "Mom", "mom"),
    ]


def test_tombstones_hide_and_readd_restores(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
    catalog.upsert_file(ssd.id, "a.jpg", 10, 1.0, hashes={"sha256": "h1"})
    catalog.commit()

    _insert_tag(catalog, "sha256:h1", "person", "Dad", origin="auto", status="active", updated_at=1.0)
    rem = remove_tags(catalog, "ssd:a.jpg", ["person:dad"], now=2.0)
    assert rem.affected_rows == 1

    # Hidden from show_tags
    assert show_tags(catalog, "ssd:a.jpg")[0].tags == []
    row = catalog.db.execute(
        "SELECT value, origin, status, updated_at FROM tags"
        " WHERE content_key = 'sha256:h1' AND facet = 'person' AND value_norm = 'dad'"
    ).fetchone()
    assert row["value"] == "Dad"  # preserves existing display casing
    assert row["origin"] == "manual"
    assert row["status"] == "removed"
    assert row["updated_at"] == 2.0

    # Re-adding restores to active with manual origin
    add_tags(catalog, "ssd:a.jpg", ["person:Dad"], now=3.0)
    restored = show_tags(catalog, "ssd:a.jpg")[0].tags
    assert len(restored) == 1
    assert restored[0].status == "active"
    assert restored[0].origin == "manual"
    assert restored[0].updated_at == 3.0


def test_single_valued_vs_multi_valued_facets(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
    catalog.upsert_file(ssd.id, "a.jpg", 10, 1.0, hashes={"sha256": "h1"})
    catalog.commit()

    add_tags(catalog, "ssd:a.jpg", ["kind:Photo", "year:2020", "month:05", "person:Alice", "person:Bob"])
    add_tags(catalog, "ssd:a.jpg", ["kind:Scan", "year:2021", "month:06", "person:Carol"])

    tags = {(t.facet, t.value) for t in show_tags(catalog, "ssd:a.jpg")[0].tags}
    assert tags == {
        ("kind", "Scan"),
        ("year", "2021"),
        ("month", "06"),
        ("person", "Alice"),
        ("person", "Bob"),
        ("person", "Carol"),
    }


def test_target_resolution_folder_store_hardlink_raw_and_dry_run(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
    catalog.upsert_file(
        ssd.id, "photos/a.jpg", 10, 1.0, device=1, inode=100, hashes={"sha256": "ha", "md5": "ma"}
    )
    catalog.upsert_file(
        ssd.id, "photos/a_link.jpg", 10, 1.0, device=1, inode=100, hashes={"sha256": "ha", "md5": "ma"}
    )
    catalog.upsert_file(ssd.id, "photos/sub/b.jpg", 20, 1.0, hashes={"sha256": "hb"})
    catalog.upsert_file(ssd.id, "docs/c.txt", 30, 1.0, hashes={"sha256": "hc"})
    catalog.commit()

    # Hard link alias resolves to same canonical Content Key
    assert resolve_target(catalog, "ssd:photos/a_link.jpg").content_keys == ["sha256:ha"]

    # Folder prefix deduplicates hard link aliases
    assert sorted(resolve_target(catalog, "ssd:photos").content_keys) == ["sha256:ha", "sha256:hb"]

    # Entire store target (empty rel_path)
    assert sorted(resolve_target(catalog, "ssd:").content_keys) == ["sha256:ha", "sha256:hb", "sha256:hc"]

    # Raw weaker alias resolves to canonical key
    assert resolve_target(catalog, "md5:ma").content_keys == ["sha256:ha"]

    # dry_run leaves database completely unmodified even when stale keys exist
    _insert_tag(catalog, "md5:ma", "event", "Old", origin="auto", status="active", updated_at=1.0)
    dry_add = add_tags(catalog, "ssd:photos/a.jpg", ["person:Mom"], dry_run=True)
    assert dry_add.dry_run is True
    assert dry_add.affected_rows == 1
    dry_rem = remove_tags(catalog, "ssd:photos/a.jpg", ["event:Old"], dry_run=True)
    assert dry_rem.dry_run is True
    rows = list(catalog.db.execute("SELECT content_key, facet, value FROM tags"))
    assert len(rows) == 1
    assert (rows[0]["content_key"], rows[0]["facet"], rows[0]["value"]) == ("md5:ma", "event", "Old")


def test_raw_key_existing_only_in_tags_table(catalog):
    _insert_tag(catalog, "sha256:offline_key", "note", "Archived")
    shown = show_tags(catalog, "sha256:offline_key")
    assert len(shown) == 1
    assert shown[0].content_key == "sha256:offline_key"
    assert shown[0].members == []
    assert [t.value for t in shown[0].tags] == ["Archived"]


def test_error_paths(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
    catalog.upsert_file(ssd.id, "a.jpg", 10, 1.0, hashes={"sha256": "ha"})
    catalog.commit()

    with pytest.raises(ValueError):
        parse_tag("no_colon")
    with pytest.raises(ValueError):
        parse_tag(":value")
    with pytest.raises(ValueError):
        parse_tag("bad facet:value")
    with pytest.raises(ValueError):
        parse_tag("facet:   ")
    with pytest.raises(ValueError):
        resolve_target(catalog, "no_colon")
    with pytest.raises(KeyError):
        resolve_target(catalog, "unknown:a.jpg")
    with pytest.raises(FileNotFoundError):
        resolve_target(catalog, "ssd:missing.jpg")
    with pytest.raises(FileNotFoundError):
        resolve_target(catalog, "sha256:does_not_exist")
    # Invalid tag fails before mutating DB
    with pytest.raises(ValueError):
        add_tags(catalog, "ssd:a.jpg", ["person:Mom", "broken"])
    assert list(catalog.db.execute("SELECT * FROM tags")) == []


@pytest.mark.parametrize(
    "facet", ["camera", "video_type", "album_artist", "artist", "album", "title", "show", "season"]
)
def test_media_facets_hold_one_value(catalog, tmp_path, facet):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
    catalog.upsert_file(ssd.id, "a.bin", 10, 1.0, hashes={"sha256": "h1"})
    catalog.commit()

    add_tags(catalog, "ssd:a.bin", [f"{facet}:First", "location:Home"])
    add_tags(catalog, "ssd:a.bin", [f"{facet}:Second", "location:Away"])

    tags = {(t.facet, t.value) for t in show_tags(catalog, "ssd:a.bin")[0].tags}
    assert tags == {(facet, "Second"), ("location", "Home"), ("location", "Away")}
