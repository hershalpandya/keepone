import json

import pytest

from keepone.catalog import Catalog
from keepone.tags import add_tags, remove_tags
from keepone.tags_query import (
    QueryTerm,
    find_items,
    parse_query,
    resolve_where,
    tags_summary,
)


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


def test_parse_query_variants_and_errors():
    assert parse_query(
        [
            "Person:Mom",
            "-person:Dad",
            "Place:*",
            "-event:*",
            "Vacation",
        ]
    ) == [
        QueryTerm(kind="tag", facet="person", value_norm="mom"),
        QueryTerm(kind="not_tag", facet="person", value_norm="dad"),
        QueryTerm(kind="has_facet", facet="place"),
        QueryTerm(kind="not_facet", facet="event"),
        QueryTerm(kind="text", text_norm="vacation"),
    ]

    for bad in ("", "   ", ":value", "bad facet:value", "facet:", "-:value", "facet:   "):
        with pytest.raises(ValueError):
            parse_query([bad])


def test_find_query_operators_and_combinations(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    catalog.upsert_file(ssd.id, "trips/paris_01.jpg", 100, 1.0, hashes={"sha256": "k1"})
    catalog.upsert_file(ssd.id, "trips/paris_02.jpg", 200, 1.0, hashes={"sha256": "k2"})
    catalog.upsert_file(ssd.id, "home/receipt.pdf", 300, 1.0, hashes={"sha256": "k3"})
    catalog.upsert_file(ssd.id, "home/notes.txt", 400, 1.0, hashes={"sha256": "k4"})
    catalog.commit()

    add_tags(catalog, "ssd:trips/paris_01.jpg", ["person:Mom", "place:Paris", "year:2024"])
    add_tags(catalog, "ssd:trips/paris_02.jpg", ["person:Dad", "place:Paris"])
    add_tags(catalog, "ssd:home/receipt.pdf", ["topic:Tax", "year:2024"])

    # facet:value (case-insensitive)
    assert [r.content_key for r in find_items(catalog, ["PLACE:paris"])] == [
        "sha256:k1",
        "sha256:k2",
    ]

    # -facet:value
    assert [r.content_key for r in find_items(catalog, ["-person:dad"])] == [
        "sha256:k4",
        "sha256:k3",
        "sha256:k1",
    ]

    # facet:* and -facet:*
    assert [r.content_key for r in find_items(catalog, ["year:*"])] == ["sha256:k3", "sha256:k1"]
    assert [r.content_key for r in find_items(catalog, ["-year:*"])] == ["sha256:k4", "sha256:k2"]

    # bare-word matches path OR active tag value (case-insensitive)
    assert [r.content_key for r in find_items(catalog, ["RECEIPT"])] == ["sha256:k3"]
    assert [r.content_key for r in find_items(catalog, ["MOM"])] == ["sha256:k1"]

    # AND combination of all operator types
    combined = find_items(
        catalog,
        ["place:paris", "-person:dad", "year:*", "-topic:*", "paris_01"],
    )
    assert [r.content_key for r in combined] == ["sha256:k1"]


def test_find_and_summary_ignore_removed_tombstones(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    catalog.upsert_file(ssd.id, "a.jpg", 10, 1.0, hashes={"sha256": "ka"})
    catalog.upsert_file(ssd.id, "b.jpg", 20, 1.0, hashes={"sha256": "kb"})
    catalog.commit()

    add_tags(catalog, "ssd:a.jpg", ["person:Mom", "place:Rome"])
    remove_tags(catalog, "ssd:a.jpg", ["person:Mom"])
    add_tags(catalog, "ssd:b.jpg", ["person:Dad"])
    remove_tags(catalog, "ssd:b.jpg", ["person:Dad"])

    assert find_items(catalog, ["person:mom"]) == []
    assert find_items(catalog, ["person:*"]) == []
    assert [r.content_key for r in find_items(catalog, ["mom"])] == []
    assert [r.content_key for r in find_items(catalog, ["-person:*"])] == ["sha256:ka", "sha256:kb"]

    summary = tags_summary(catalog)
    assert summary.total_items == 2
    assert summary.tagged_items == 1  # only ka still has active place:Rome
    assert summary.untagged_items == 1
    assert summary.facets == {"place": [("Rome", 1)]}


def test_find_reconciles_weaker_content_keys(catalog, tmp_path):
    gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=30)

    catalog.upsert_file(gdrive.id, "photo.jpg", 50, 1.0, hashes={"md5": "md5_p"})
    catalog.commit()
    _insert_tag(catalog, "md5:md5_p", "event", "Wedding", origin="manual", updated_at=10.0)

    # Later local copy introduces sha256 bridge
    catalog.upsert_file(
        ssd.id, "photo.jpg", 50, 1.0, hashes={"sha256": "sha_p", "md5": "md5_p"}
    )
    catalog.commit()

    results = find_items(catalog, ["event:wedding"])
    assert len(results) == 1
    assert results[0].content_key == "sha256:sha_p"
    assert [m.store.name for m in results[0].members] == ["ssd", "gdrive"]

    keys_in_db = {
        r["content_key"] for r in catalog.db.execute("SELECT DISTINCT content_key FROM tags")
    }
    assert keys_in_db == {"sha256:sha_p"}


def test_find_grouping_priority_store_filter_and_to_dict(catalog, tmp_path):
    gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)
    hdd = catalog.add_store("hdd", str(tmp_path / "hdd"), provider="hdd", priority=20)
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=30)

    catalog.upsert_file(gdrive.id, "cloud/doc.pdf", 1234, 1.0, hashes={"sha256": "kd", "md5": "md"})
    catalog.upsert_file(hdd.id, "backup/doc.pdf", 1234, 1.0, hashes={"sha256": "kd"})
    catalog.upsert_file(ssd.id, "work/doc.pdf", 1234, 1.0, hashes={"sha256": "kd"})
    catalog.upsert_file(gdrive.id, "only_cloud.txt", 50, 1.0, hashes={"md5": "mc"})
    catalog.commit()

    add_tags(catalog, "ssd:work/doc.pdf", ["project:Alpha", "year:2025"])

    results = find_items(catalog, ["project:alpha"])
    assert len(results) == 1
    payload = results[0].to_dict()
    assert json.loads(json.dumps(payload)) == payload
    assert payload == {
        "content_key": "sha256:kd",
        "size": 1234,
        "copy_count": 3,
        "primary_copy": "ssd:work/doc.pdf",
        "copies": [
            {"store": "ssd", "rel_path": "work/doc.pdf", "priority": 30},
            {"store": "hdd", "rel_path": "backup/doc.pdf", "priority": 20},
            {"store": "gdrive", "rel_path": "cloud/doc.pdf", "priority": 10},
        ],
        "tags": [
            {"facet": "project", "value": "Alpha", "origin": "manual"},
            {"facet": "year", "value": "2025", "origin": "manual"},
        ],
    }

    # --store filter keeps only items with at least one copy on that store
    assert [r.content_key for r in find_items(catalog, store="ssd")] == ["sha256:kd"]
    assert [r.content_key for r in find_items(catalog, store="gdrive")] == [
        "sha256:kd",
        "md5:mc",
    ]
    with pytest.raises(KeyError):
        find_items(catalog, store="does_not_exist")


def test_find_matches_hardlink_aliases(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    catalog.upsert_file(
        ssd.id, "primary.jpg", 10, 1.0, device=1, inode=42, hashes={"sha256": "kh"}
    )
    catalog.upsert_file(
        ssd.id, "alias_vacation.jpg", 10, 1.0, device=1, inode=42, hashes={"sha256": "kh"}
    )
    catalog.commit()

    assert [r.content_key for r in find_items(catalog, ["vacation"])] == ["sha256:kh"]


def test_resolve_where_and_dry_run_no_reconcile(catalog, tmp_path):
    gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=30)

    catalog.upsert_file(gdrive.id, "clip.mp4", 99, 1.0, hashes={"md5": "md5_c"})
    catalog.commit()
    _insert_tag(catalog, "md5:md5_c", "kind", "Video", origin="auto", updated_at=1.0)
    catalog.upsert_file(
        ssd.id, "clip.mp4", 99, 1.0, hashes={"sha256": "sha_c", "md5": "md5_c"}
    )
    catalog.commit()

    with pytest.raises(ValueError):
        resolve_where(catalog, [])

    # Dry-run resolution sees promoted tags without mutating tags table
    target = resolve_where(catalog, ["kind:video"], reconcile=False)
    assert target.content_keys == ["sha256:sha_c"]
    keys_in_db = {
        r["content_key"] for r in catalog.db.execute("SELECT DISTINCT content_key FROM tags")
    }
    assert keys_in_db == {"md5:md5_c"}

    # Reconciling resolution promotes the key in DB
    target_reconciled = resolve_where(catalog, ["kind:video"], reconcile=True)
    assert target_reconciled.content_keys == ["sha256:sha_c"]
    keys_in_db = {
        r["content_key"] for r in catalog.db.execute("SELECT DISTINCT content_key FROM tags")
    }
    assert keys_in_db == {"sha256:sha_c"}


def test_resolve_where_dry_run_respects_tombstone_precedence(catalog, tmp_path):
    gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=30)

    catalog.upsert_file(gdrive.id, "a.jpg", 50, 1.0, hashes={"md5": "md5_a"})
    catalog.upsert_file(ssd.id, "a.jpg", 50, 1.0, hashes={"sha256": "sha_a", "md5": "md5_a"})
    catalog.commit()

    _insert_tag(
        catalog, "md5:md5_a", "person", "Mom", origin="auto", status="active", updated_at=10.0
    )
    _insert_tag(
        catalog, "sha256:sha_a", "person", "Mom", origin="manual", status="removed", updated_at=5.0
    )

    assert resolve_where(catalog, ["person:mom"], reconcile=False).content_keys == []


def test_tags_summary_counts_sorting_and_facet_filter(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(tmp_path / "hdd"), provider="hdd", priority=10)

    catalog.upsert_file(ssd.id, "f1.jpg", 10, 1.0, hashes={"sha256": "k1"})
    catalog.upsert_file(hdd.id, "f1_copy.jpg", 10, 1.0, hashes={"sha256": "k1"})
    catalog.upsert_file(ssd.id, "f2.jpg", 20, 1.0, hashes={"sha256": "k2"})
    catalog.upsert_file(ssd.id, "f3.jpg", 30, 1.0, hashes={"sha256": "k3"})
    catalog.upsert_file(ssd.id, "unhashed.txt", 40, 1.0)
    catalog.commit()

    add_tags(catalog, "ssd:f1.jpg", ["person:Bob", "place:Paris"])
    add_tags(catalog, "ssd:f2.jpg", ["person:Alice", "place:Paris"])
    add_tags(catalog, "ssd:f3.jpg", ["person:Bob"])

    summary = tags_summary(catalog)
    assert summary.total_items == 3  # unhashed ignored; k1 copies counted once
    assert summary.tagged_items == 3
    assert summary.untagged_items == 0
    assert list(summary.facets.keys()) == ["person", "place"]
    assert summary.facets["person"] == [("Bob", 2), ("Alice", 1)]
    assert summary.facets["place"] == [("Paris", 2)]

    # Add an untagged hashed item and verify coverage + facet filter
    catalog.upsert_file(ssd.id, "f4.jpg", 50, 1.0, hashes={"sha256": "k4"})
    catalog.commit()

    filtered = tags_summary(catalog, facet="PLACE")
    assert filtered.total_items == 4
    assert filtered.tagged_items == 3  # overall coverage regardless of facet filter
    assert filtered.untagged_items == 1
    assert filtered.facets == {"place": [("Paris", 2)]}

    with pytest.raises(ValueError):
        tags_summary(catalog, facet="   ")


def test_find_matches_known_paths_case_insensitive(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    catalog.upsert_file(ssd.id, "Library/photo/IMG_0001.jpg", 100, 1.0, hashes={"sha256": "kp1"})
    catalog.record_known_path("sha256:kp1", "ssd", "Vacation_2019/Paris/old_sunset.jpg", 1.0)
    catalog.commit()

    results = find_items(catalog, ["vacation_2019"])
    assert [r.content_key for r in results] == ["sha256:kp1"]

    results_file = find_items(catalog, ["OLD_SUNSET"])
    assert [r.content_key for r in results_file] == ["sha256:kp1"]

    # JSON output schema remains unchanged (no known_paths key)
    payload = results[0].to_dict()
    assert set(payload.keys()) == {
        "content_key",
        "size",
        "copy_count",
        "primary_copy",
        "copies",
        "tags",
    }
    assert "known_paths" not in payload


def test_find_matches_unreconciled_known_paths_without_mutating(catalog, tmp_path):
    gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=30)

    catalog.upsert_file(gdrive.id, "Library/clip.mp4", 99, 1.0, hashes={"md5": "md5_kp"})
    catalog.record_known_path("md5:md5_kp", "gdrive", "Originals/Hawaii_2018/beach_clip.mp4", 1.0)
    catalog.upsert_file(
        ssd.id, "Library/clip.mp4", 99, 1.0, hashes={"sha256": "sha_kp", "md5": "md5_kp"}
    )
    catalog.commit()

    # reconcile=False still projects weaker Known Path key onto canonical key without mutating DB
    results = find_items(catalog, ["hawaii_2018"], reconcile=False)
    assert [r.content_key for r in results] == ["sha256:sha_kp"]

    kp_keys_for_hawaii = {
        r["content_key"]
        for r in catalog.db.execute(
            "SELECT content_key FROM known_paths WHERE rel_path = ?",
            ("Originals/Hawaii_2018/beach_clip.mp4",),
        )
    }
    assert kp_keys_for_hawaii == {"md5:md5_kp"}
