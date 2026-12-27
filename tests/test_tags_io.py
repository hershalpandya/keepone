import json

import pytest

from keepone.catalog import Catalog
from keepone.tags import add_tags, reconcile_keys, remove_tags, show_tags
from keepone.tags_io import export_tags, import_tags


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


def test_export_import_round_trip_and_schema(tmp_path):
    src_db = tmp_path / "src.db"
    dst_db = tmp_path / "dst.db"
    out_file = tmp_path / "nested" / "tags.jsonl"

    with Catalog(src_db) as src:
        ssd = src.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
        gdrive = src.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)
        src.upsert_file(
            ssd.id,
            "photos/a.jpg",
            1234,
            1.0,
            device=1,
            inode=42,
            hashes={"sha256": "sha_a", "md5": "md5_a", "quickxor": "qx_a"},
        )
        src.upsert_file(
            ssd.id,
            "photos/a_link.jpg",
            1234,
            1.0,
            device=1,
            inode=42,
            hashes={"sha256": "sha_a", "md5": "md5_a", "quickxor": "qx_a"},
        )
        src.upsert_file(gdrive.id, "backup/a.jpg", 1234, 1.0, hashes={"md5": "md5_a"})
        src.commit()

        add_tags(src, "ssd:photos/a.jpg", ["person:Mom", "event:Trip"], now=10.0)
        _insert_tag(src, "sha256:sha_a", "place", "Paris", origin="auto", status="active", updated_at=5.0)
        remove_tags(src, "ssd:photos/a.jpg", ["place:Paris"], now=20.0)

        exp = export_tags(src, out_file)
        assert exp.path == out_file
        assert exp.exported_keys == 1
        assert exp.exported_tags == 3
        assert exp.reconciled_keys == 0

    lines = out_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["content_key"] == "sha256:sha_a"
    assert rec["hashes"] == {"sha256": "sha_a", "md5": "md5_a", "quickxor": "qx_a"}
    assert rec["size"] == 1234
    assert rec["paths"] == [
        "gdrive:backup/a.jpg",
        "ssd:photos/a.jpg",
        "ssd:photos/a_link.jpg",
    ]
    assert rec["tags"] == [
        {"facet": "event", "origin": "manual", "status": "active", "updated_at": 10.0, "value": "Trip"},
        {"facet": "person", "origin": "manual", "status": "active", "updated_at": 10.0, "value": "Mom"},
        {"facet": "place", "origin": "manual", "status": "removed", "updated_at": 20.0, "value": "Paris"},
    ]

    with Catalog(dst_db) as dst:
        local = dst.add_store("laptop", str(tmp_path / "laptop"), provider="ssd")
        dst.upsert_file(local.id, "renamed.jpg", 1234, 2.0, hashes={"sha256": "sha_a"})
        dst.commit()

        imp = import_tags(dst, out_file)
        assert imp.path == out_file
        assert imp.records_read == 1
        assert imp.matched_local == 1
        assert imp.unmatched_preserved == 0
        assert imp.tags_added == 3
        assert imp.tags_updated == 0
        assert imp.tags_unchanged == 0
        assert imp.dry_run is False

        active = show_tags(dst, "laptop:renamed.jpg")[0].tags
        assert [(t.facet, t.value, t.origin) for t in active] == [
            ("event", "Trip", "manual"),
            ("person", "Mom", "manual"),
        ]
        tombstone = dst.db.execute(
            "SELECT status, origin, updated_at FROM tags"
            " WHERE content_key = 'sha256:sha_a' AND facet = 'place' AND value_norm = 'paris'"
        ).fetchone()
        assert tombstone["status"] == "removed"
        assert tombstone["origin"] == "manual"
        assert tombstone["updated_at"] == 20.0


def test_export_reconciles_stale_content_keys(tmp_path):
    src_db = tmp_path / "src.db"
    out_file = tmp_path / "tags.jsonl"

    with Catalog(src_db) as src:
        gdrive = src.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)
        ssd = src.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
        src.upsert_file(gdrive.id, "doc.pdf", 500, 1.0, hashes={"md5": "md5_doc"})
        src.commit()

        add_tags(src, "gdrive:doc.pdf", ["topic:Tax"], now=15.0)
        # Local copy arrives with stronger sha256 bridging the md5
        src.upsert_file(ssd.id, "doc.pdf", 500, 1.0, hashes={"sha256": "sha_doc", "md5": "md5_doc"})
        src.commit()

        exp = export_tags(src, out_file)
        assert exp.reconciled_keys == 1
        assert exp.exported_keys == 1
        assert exp.exported_tags == 1

    rec = json.loads(out_file.read_text(encoding="utf-8").strip())
    assert rec["content_key"] == "sha256:sha_doc"
    assert rec["hashes"] == {"sha256": "sha_doc", "md5": "md5_doc"}


def test_cross_hash_matching_and_size_mismatch_rejected(tmp_path):
    src_db = tmp_path / "src.db"
    dst_db = tmp_path / "dst.db"
    out_file = tmp_path / "tags.jsonl"

    with Catalog(src_db) as src:
        ssd = src.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
        src.upsert_file(
            ssd.id,
            "match_md5.bin",
            100,
            1.0,
            hashes={"sha256": "sha_m", "md5": "md5_m"},
        )
        src.upsert_file(
            ssd.id,
            "match_qx.bin",
            200,
            1.0,
            hashes={"sha256": "sha_q", "quickxor": "qx_q"},
        )
        src.upsert_file(
            ssd.id,
            "bad_size.bin",
            300,
            1.0,
            hashes={"sha256": "sha_b", "md5": "md5_b"},
        )
        src.commit()

        add_tags(src, "ssd:match_md5.bin", ["tag:FromMd5"], now=1.0)
        add_tags(src, "ssd:match_qx.bin", ["tag:FromQx"], now=1.0)
        add_tags(src, "ssd:bad_size.bin", ["tag:WrongSize"], now=1.0)
        export_tags(src, out_file)

    with Catalog(dst_db) as dst:
        gdrive = dst.add_store("gdrive", "gdrive:", provider="gdrive")
        onedrive = dst.add_store("onedrive", "onedrive:", provider="onedrive")
        dst.upsert_file(gdrive.id, "cloud_m.bin", 100, 1.0, hashes={"md5": "md5_m"})
        dst.upsert_file(onedrive.id, "cloud_q.bin", 200, 1.0, hashes={"quickxor": "qx_q"})
        # Same md5, different size -> must NOT match!
        dst.upsert_file(gdrive.id, "colliding.bin", 999, 1.0, hashes={"md5": "md5_b"})
        dst.commit()

        imp = import_tags(dst, out_file)
        assert imp.records_read == 3
        assert imp.matched_local == 2
        assert imp.unmatched_preserved == 1
        assert imp.tags_added == 3

        assert [t.value for t in show_tags(dst, "gdrive:cloud_m.bin")[0].tags] == ["FromMd5"]
        assert [t.value for t in show_tags(dst, "onedrive:cloud_q.bin")[0].tags] == ["FromQx"]
        assert show_tags(dst, "gdrive:colliding.bin")[0].tags == []
        # Preserved under source's best key (sha256:sha_b)
        assert [t.value for t in show_tags(dst, "sha256:sha_b")[0].tags] == ["WrongSize"]


def test_deterministic_merge_precedence_and_tombstones(tmp_path):
    dst_db = tmp_path / "dst.db"
    in_file = tmp_path / "incoming.jsonl"

    with Catalog(dst_db) as dst:
        ssd = dst.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
        dst.upsert_file(ssd.id, "a.jpg", 50, 1.0, hashes={"sha256": "h1"})
        dst.commit()

        # Existing tags
        _insert_tag(dst, "sha256:h1", "person", "Mom", origin="manual", status="active", updated_at=10.0)
        _insert_tag(dst, "sha256:h1", "event", "Old", origin="auto", status="active", updated_at=10.0)
        _insert_tag(dst, "sha256:h1", "place", "Rome", origin="rule", status="active", updated_at=50.0)
        _insert_tag(dst, "sha256:h1", "note", "Keep", origin="rule", status="active", updated_at=10.0)
        _insert_tag(dst, "sha256:h1", "kind", "Scan", origin="auto", status="active", updated_at=10.0)

        record = {
            "content_key": "sha256:h1",
            "hashes": {"sha256": "h1"},
            "size": 50,
            "tags": [
                # Newer rule must NOT beat existing manual
                {"facet": "person", "value": "mom", "origin": "rule", "status": "active", "updated_at": 999.0},
                # Older rule beats newer auto (same value_norm, different casing)
                {"facet": "event", "value": "old", "origin": "rule", "status": "active", "updated_at": 5.0},
                # Older same-origin must NOT overwrite
                {"facet": "place", "value": "rome", "origin": "rule", "status": "active", "updated_at": 40.0},
                # Newer same-origin updates
                {"facet": "note", "value": "keep", "origin": "rule", "status": "active", "updated_at": 20.0},
                # Manual tombstone overrides auto active tag
                {"facet": "kind", "value": "Scan", "origin": "manual", "status": "removed", "updated_at": 1.0},
            ],
        }
        in_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

        imp = import_tags(dst, in_file)
        assert imp.tags_added == 0
        assert imp.tags_updated == 3
        assert imp.tags_unchanged == 2

        by_facet = {t.facet: t for t in show_tags(dst, "ssd:a.jpg")[0].tags}
        assert set(by_facet) == {"person", "event", "place", "note"}
        assert by_facet["person"].value == "Mom"
        assert by_facet["person"].origin == "manual"
        assert by_facet["event"].value == "old"
        assert by_facet["event"].origin == "rule"
        assert by_facet["place"].value == "Rome"
        assert by_facet["place"].updated_at == 50.0
        assert by_facet["note"].value == "keep"
        assert by_facet["note"].updated_at == 20.0

        tomb = dst.db.execute(
            "SELECT status, origin FROM tags"
            " WHERE content_key = 'sha256:h1' AND facet = 'kind' AND value_norm = 'scan'"
        ).fetchone()
        assert tomb["status"] == "removed"
        assert tomb["origin"] == "manual"


def test_import_before_scan_attaches_and_promotes_on_reconcile(tmp_path):
    in_file = tmp_path / "cloud_tags.jsonl"
    record = {
        "content_key": "md5:md5_future",
        "hashes": {"md5": "md5_future"},
        "size": 777,
        "paths": ["gdrive:future.jpg"],
        "tags": [
            {"facet": "person", "value": "Alice", "origin": "manual", "status": "active", "updated_at": 5.0}
        ],
    }
    in_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    with Catalog(tmp_path / "local.db") as cat:
        imp = import_tags(cat, in_file)
        assert imp.matched_local == 0
        assert imp.unmatched_preserved == 1
        assert imp.tags_added == 1

        # Later the file is scanned locally with sha256 + md5
        ssd = cat.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
        cat.upsert_file(ssd.id, "future.jpg", 777, 1.0, hashes={"sha256": "sha_future", "md5": "md5_future"})
        cat.commit()

        assert reconcile_keys(cat) == 1
        shown = show_tags(cat, "ssd:future.jpg")
        assert shown[0].content_key == "sha256:sha_future"
        assert [t.value for t in shown[0].tags] == ["Alice"]


def test_dry_run_simulates_multi_record_merge_without_mutating_db(tmp_path):
    in_file = tmp_path / "multi.jsonl"
    records = [
        {
            "content_key": "sha256:h1",
            "hashes": {"sha256": "h1"},
            "size": 100,
            "tags": [
                {"facet": "person", "value": "Bob", "origin": "auto", "status": "active", "updated_at": 1.0}
            ],
        },
        {
            "content_key": "md5:m1",
            "hashes": {"md5": "m1"},
            "size": 100,
            "tags": [
                {"facet": "person", "value": "Bob", "origin": "manual", "status": "active", "updated_at": 2.0}
            ],
        },
    ]
    in_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    with Catalog(tmp_path / "local.db") as cat:
        ssd = cat.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
        cat.upsert_file(ssd.id, "f.bin", 100, 1.0, hashes={"sha256": "h1", "md5": "m1"})
        cat.commit()

        # Pre-existing stale tag under md5:m1 should be seen as canonical during dry-run
        _insert_tag(cat, "md5:m1", "event", "Old", origin="auto", status="active", updated_at=1.0)

        dry = import_tags(cat, in_file, dry_run=True)
        assert dry.dry_run is True
        assert dry.records_read == 2
        assert dry.matched_local == 2
        assert dry.unmatched_preserved == 0
        assert dry.tags_added == 1
        assert dry.tags_updated == 1
        assert dry.tags_unchanged == 0

        # DB remains completely untouched
        rows = list(cat.db.execute("SELECT content_key, facet, value FROM tags"))
        assert len(rows) == 1
        assert (rows[0]["content_key"], rows[0]["facet"], rows[0]["value"]) == ("md5:m1", "event", "Old")


def test_import_error_handling(tmp_path):
    with Catalog(tmp_path / "local.db") as cat:
        with pytest.raises(FileNotFoundError):
            import_tags(cat, tmp_path / "missing.jsonl")

        bad_json = tmp_path / "bad.jsonl"
        bad_json.write_text("{not valid json\n", encoding="utf-8")
        with pytest.raises(ValueError, match="line 1"):
            import_tags(cat, bad_json)

        bad_record = tmp_path / "bad_record.jsonl"
        valid_line = json.dumps(
            {
                "content_key": "sha256:ok",
                "tags": [
                    {"facet": "note", "value": "Hi", "origin": "manual", "status": "active", "updated_at": 1.0}
                ],
            }
        )
        bad_record.write_text(valid_line + "\n" + json.dumps({"content_key": "sha256:x", "tags": "nope"}) + "\n")
        with pytest.raises(ValueError, match="line 2"):
            import_tags(cat, bad_record)

        # No partial writes from line 1
        assert list(cat.db.execute("SELECT * FROM tags")) == []
