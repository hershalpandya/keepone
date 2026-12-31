from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

from test_known_paths import V4_SCHEMA

from keepone.catalog import Catalog, KnownPath
from keepone.metadata import (
    MediaMetadata,
    all_metadata,
    get_metadata,
    merge_metadata,
    metadata_by_key,
    save_metadata,
)
from keepone.tags import _build_content_index, reconcile_keys

V5_EXTRA = """
CREATE TABLE known_paths (
    content_key   TEXT NOT NULL,
    store_name    TEXT NOT NULL,
    rel_path      TEXT NOT NULL,
    mtime         REAL,
    first_seen_at REAL NOT NULL,
    PRIMARY KEY (content_key, store_name, rel_path)
);
"""


def test_v5_catalog_opens_as_v6_keeping_tags_and_known_paths(tmp_path: Path) -> None:
    db_path = tmp_path / "v5.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(V4_SCHEMA + V5_EXTRA)
    conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '5')")
    conn.execute(
        "INSERT INTO tags VALUES ('sha256:s', 'person', 'Asha', 'asha', 'manual', 'active', 5.0)"
    )
    conn.execute("INSERT INTO known_paths VALUES ('sha256:s', 'ssd', 'old/a.jpg', 1.0, 2.0)")
    conn.commit()
    conn.close()

    row = MediaMetadata("sha256:s", taken_year=2020, gps_lat=1.5, show="Invented", updated_at=3.0)
    with Catalog(db_path) as catalog:
        ver = catalog.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
        assert ver == "6"
        assert [tuple(r) for r in catalog.db.execute("SELECT content_key, value FROM tags")] == [
            ("sha256:s", "Asha")
        ]
        assert catalog.get_known_paths() == [KnownPath("sha256:s", "ssd", "old/a.jpg", 1.0, 2.0)]
        assert all_metadata(catalog) == []
        save_metadata(catalog, row)
        catalog.commit()
    with Catalog(db_path) as catalog:
        assert get_metadata(catalog, "sha256:s") == row


def test_reconcile_moves_and_merges_metadata_and_leaves_conflicts(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.db") as catalog:
        ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=10)
        gd = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=100)
        # Local copies link md5:m1 -> sha256:s1 and md5:m2 -> sha256:s2.
        for name, size, sha, md5 in (("a.jpg", 10, "s1", "m1"), ("b.jpg", 20, "s2", "m2")):
            catalog.upsert_file(gd.id, name, size, 1.0, hashes={"md5": md5})
            catalog.upsert_file(ssd.id, name, size, 1.0, hashes={"sha256": sha, "md5": md5})
        # A hash conflict: one md5, two different sha256.
        catalog.upsert_file(gd.id, "c.jpg", 30, 1.0, hashes={"md5": "mc"})
        catalog.upsert_file(ssd.id, "c1.jpg", 30, 1.0, hashes={"sha256": "c1", "md5": "mc"})
        catalog.upsert_file(ssd.id, "c2.jpg", 30, 1.0, hashes={"sha256": "c2", "md5": "mc"})
        # No tag or Known Path is stale: Media Metadata alone must be reconciled.
        catalog.db.execute("DELETE FROM known_paths")
        moved = MediaMetadata("md5:m1", camera="Lumen One", exif_checked=1, updated_at=5.0)
        save_metadata(catalog, moved)
        save_metadata(catalog, MediaMetadata("md5:m2", camera="Old", album="Kept", updated_at=1.0))
        save_metadata(catalog, MediaMetadata("sha256:s2", camera="New", updated_at=2.0))
        conflict = MediaMetadata("md5:mc", camera="Either", updated_at=1.0)
        save_metadata(catalog, conflict)
        catalog.commit()

        idx = _build_content_index(catalog)
        before = all_metadata(catalog)
        changes = catalog.db.total_changes
        projected = metadata_by_key(catalog, idx.alias_to_canonical, idx.conflict_keys)
        assert catalog.db.total_changes == changes
        assert all_metadata(catalog) == before

        assert reconcile_keys(catalog) == 2
        expected = [
            MediaMetadata("sha256:s1", camera="Lumen One", exif_checked=1, updated_at=5.0),
            MediaMetadata("sha256:s2", camera="New", album="Kept", updated_at=2.0),
        ]
        assert projected == {row.content_key: row for row in expected}
        assert all_metadata(catalog) == [conflict, *expected]
        assert reconcile_keys(catalog) == 0


def test_merge_prefers_newer_and_fills_missing_units_from_older() -> None:
    old = MediaMetadata(
        "md5:a", taken_year=2001, taken_month=2, taken_at="2001-02-03T04:05:06",
        camera="Old Cam", artist="Old Artist", album="Old Album", title="Old Title",
        updated_at=1.0,
    )
    new = MediaMetadata("sha256:a", taken_year=2010, album="New Album", updated_at=2.0)
    expected = MediaMetadata(
        # The date is one unit: the older month and time do not join the newer year.
        "sha256:a", taken_year=2010, camera="Old Cam", artist="Old Artist",
        album="New Album", title="Old Title", updated_at=2.0,
    )
    assert merge_metadata(old, new, "sha256:a") == expected
    assert merge_metadata(new, old, "sha256:a") == expected

    tie = MediaMetadata("md5:a", album="Stale Album", updated_at=2.0)
    assert merge_metadata(new, tie, "sha256:a").album == "New Album"


def test_merge_keeps_location_with_its_coordinates() -> None:
    old = MediaMetadata(
        "md5:a", gps_lat=10.0, gps_lon=20.0, location="Oldtown, ZZ",
        exif_checked=1, geo_checked=1, updated_at=1.0,
    )

    def merged(**newer: object) -> tuple[object, ...]:
        row = MediaMetadata("sha256:a", updated_at=2.0, **newer)  # type: ignore[arg-type]
        got = merge_metadata(row, old, "sha256:a")
        return got.gps_lat, got.gps_lon, got.location, got.geo_checked

    # Newer row has no coordinates: a place name of its own does not attach to the older pair.
    assert merged(location="Elsewhere, ZZ", geo_checked=2) == (10.0, 20.0, "Oldtown, ZZ", 1)
    # Newer coordinates differ: the older place name does not follow them.
    assert merged(gps_lat=30.0, gps_lon=40.0) == (30.0, 40.0, None, 0)
    # Identical coordinates, not yet named on the newer row.
    assert merged(gps_lat=10.0, gps_lon=20.0) == (10.0, 20.0, "Oldtown, ZZ", 1)
    # A lookup of the same coordinates that found no place is not forgotten either.
    old = replace(old, location=None)
    assert merged(gps_lat=10.0, gps_lon=20.0) == (10.0, 20.0, None, 1)


def test_merge_checked_versions_describe_the_values_kept() -> None:
    old = MediaMetadata("md5:a", camera="Old Cam", exif_checked=1, video_checked=1, updated_at=1.0)
    new = MediaMetadata("sha256:a", exif_checked=2, audio_checked=2, updated_at=2.0)

    got = merge_metadata(new, old, "sha256:a")

    # The camera came from version 1, so it is not labelled as inspected by version 2.
    assert got.exif_checked == 1
    # Attempts that found nothing survive, whichever row made them.
    assert (got.audio_checked, got.video_checked) == (2, 1)
