from datetime import UTC, datetime

import pytest

from keepone.catalog import Catalog, KnownPath
from keepone.matching import Member
from keepone.tags import add_tags, remove_tags, show_tags
from keepone.tags_auto import auto_tag, classify_kind, extract_date


def _ts(year: int, month: int, day: int) -> float:
    return datetime(year, month, day, 12, 0, tzinfo=UTC).timestamp()


def _tags_map(catalog: Catalog, target: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for t in show_tags(catalog, target)[0].tags:
        out.setdefault(t.facet, []).append(t.value)
    return out


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("IMG_001.JPG", "photo"),
        ("portrait.heic", "photo"),
        ("scan.webp", "photo"),
        ("clip.MP4", "video"),
        ("movie.mkv", "video"),
        ("song.flac", "music"),
        ("track.m4a", "music"),
        ("report.pdf", "document"),
        ("notes.MD", "document"),
        ("budget.xlsx", "document"),
        ("main.py", "code"),
        ("config.yaml", "code"),
        ("app.ts", "code"),
        ("backup.tar.gz", "archive"),
        ("bundle.zip", "archive"),
        ("installer.dmg", "software"),
        ("setup.exe", "software"),
        ("thread.eml", "email"),
        ("archive.mbox", "email"),
        ("data.unknownext", "other"),
        ("README", "other"),
    ],
)
def test_classify_kind_categories_and_fallback(filename: str, expected: str):
    assert classify_kind(filename) == expected


def test_extract_date_tier_precedence_and_backup_skipping(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(tmp_path / "hdd"), provider="hdd", priority=10)

    def make_member(store, rel_path: str, mtime: float | None, aliases: list[str] | None = None) -> Member:
        return Member(1, store, rel_path, 100, mtime, "h1", None, None, None, aliases=aliases or [])

    # Tier 1 (filename) beats Tier 2 (folder) and Tier 3 (mtime)
    ms = [
        make_member(ssd, "2019/photo.jpg", _ts(2018, 1, 1)),
        make_member(hdd, "backup_2015/IMG_20220315_120000.jpg", _ts(2024, 6, 1)),
    ]
    assert extract_date(ms, current_year=2026) == ("2022", "03")

    # Same-tier Tier 1 tie-breaking: oldest valid date wins across copies and aliases
    ms_tie = [
        make_member(ssd, "2023-05-10_trip.jpg", _ts(2025, 1, 1), aliases=["2021-11-02_copy.jpg"]),
        make_member(hdd, "2022_08_trip.jpg", _ts(2025, 1, 1)),
    ]
    assert extract_date(ms_tie, current_year=2026) == ("2021", "11")

    # Tier 1 YYYY-MM without day works when no earlier date exists
    ms_ym = [make_member(ssd, "statement_2020-07.pdf", _ts(2024, 1, 1))]
    assert extract_date(ms_ym, current_year=2026) == ("2020", "07")

    # Full date beats month-only date of same month? Both yield same (year, month)
    ms_sep = [make_member(ssd, "2021.09.04.png", _ts(2025, 1, 1))]
    assert extract_date(ms_sep, current_year=2026) == ("2021", "09")

    # Tier 2: innermost non-backup folder year wins, NO month guessed; backup folders skipped
    ms_folder = [
        make_member(ssd, "2015/backups/2020/vacation/img.jpg", _ts(2025, 3, 1)),
        make_member(hdd, "2018/Time Machine/2017/img.jpg", _ts(2024, 3, 1)),
    ]
    assert extract_date(ms_folder, current_year=2026) == ("2017", None)

    # Backup-only folders fall through to Tier 3 (oldest UTC mtime)
    ms_backup_only = [
        make_member(ssd, "Backups_2019/KeepOne_Quarantine/tmp_2020/file.bin", _ts(2022, 4, 15)),
        make_member(hdd, "old_2018/snapshot_2017/file.bin", _ts(2021, 12, 1)),
    ]
    assert extract_date(ms_backup_only, current_year=2026) == ("2021", "12")

    # Invalid dates and out-of-range years are rejected
    ms_invalid = [
        make_member(ssd, "2023-02-30_bad.jpg", _ts(1969, 12, 31)),
        make_member(hdd, "id_1700000000_2099-01-01_1969-05-05.jpg", _ts(2099, 1, 1)),
    ]
    assert extract_date(ms_invalid, current_year=2026) == (None, None)

    # No mtime, no filename/folder date -> (None, None)
    assert extract_date([make_member(ssd, "plain.bin", None)], current_year=2026) == (None, None)


def test_auto_tag_multi_store_and_kind_fallback(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    gdrive = catalog.add_store("gdrive", "gdrive:", provider="gdrive", priority=10)

    # Higher-priority copy has no extension, lower-priority copy is .jpg -> kind:photo
    catalog.upsert_file(ssd.id, "2020/mystery", 100, _ts(2021, 1, 1), hashes={"sha256": "h1", "md5": "m1"})
    catalog.upsert_file(gdrive.id, "2022/photo.jpg", 100, _ts(2022, 5, 1), hashes={"md5": "m1"})
    catalog.commit()

    res = auto_tag(catalog, now=10.0, current_year=2026)
    assert res.tagged_items == 1
    assert res.tags_written == 4  # kind, year, found-on x2 (no month from folder year)
    assert res.tags_pruned == 0
    assert res.skipped_empty == 0
    assert res.skipped_unhashed == 0
    assert res.skipped_conflicts == 0

    assert _tags_map(catalog, "ssd:2020/mystery") == {
        "found-on": ["gdrive", "ssd"],
        "kind": ["photo"],
        "year": ["2020"],
    }


def test_auto_tag_skips_empty_unhashed_and_conflicts(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(tmp_path / "hdd"), provider="hdd", priority=10)

    catalog.upsert_file(ssd.id, "good.txt", 10, _ts(2023, 6, 1), hashes={"sha256": "good"})
    catalog.upsert_file(ssd.id, "empty.txt", 0, _ts(2023, 6, 1), hashes={"sha256": "empty"})
    catalog.upsert_file(ssd.id, "unhashed.pdf", 25, _ts(2023, 6, 1))
    catalog.upsert_file(ssd.id, "conflict.bin", 30, _ts(2023, 6, 1), hashes={"sha256": "a", "md5": "same"})
    catalog.upsert_file(hdd.id, "conflict.bin", 30, _ts(2023, 6, 1), hashes={"sha256": "b", "md5": "same"})
    catalog.commit()

    res = auto_tag(catalog, now=10.0, current_year=2026)
    assert res.tagged_items == 1
    assert res.skipped_empty == 1
    assert res.skipped_unhashed == 1
    assert res.skipped_conflicts == 1

    keys = {r["content_key"] for r in catalog.db.execute("SELECT DISTINCT content_key FROM tags")}
    assert keys == {"sha256:good"}


def test_auto_tag_idempotent_and_prunes_stale_auto_tags(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(tmp_path / "hdd"), provider="hdd", priority=10)

    catalog.upsert_file(ssd.id, "doc_2022-03-01.pdf", 50, _ts(2022, 3, 1), hashes={"sha256": "h1"})
    catalog.upsert_file(hdd.id, "doc_2022-03-01.pdf", 50, _ts(2022, 3, 1), hashes={"sha256": "h1"})
    catalog.commit()

    first = auto_tag(catalog, now=10.0, current_year=2026)
    assert first.tags_written == 5  # kind, year, month, found-on:hdd, found-on:ssd

    second = auto_tag(catalog, now=20.0, current_year=2026)
    assert second.tags_written == 0
    assert second.tags_pruned == 0

    # Mark hdd copy missing -> found-on:hdd is preserved via Known Paths
    catalog.db.execute("UPDATE files SET present = 0 WHERE store_id = ?", (hdd.id,))
    catalog.commit()

    third = auto_tag(catalog, now=30.0, current_year=2026)
    assert third.tags_written == 0
    assert third.tags_pruned == 0
    assert _tags_map(catalog, "ssd:doc_2022-03-01.pdf")["found-on"] == ["hdd", "ssd"]

    # Mark ssd copy missing -> zero present copies prunes all remaining auto tags
    catalog.db.execute("UPDATE files SET present = 0 WHERE store_id = ?", (ssd.id,))
    catalog.commit()

    fourth = auto_tag(catalog, now=40.0, current_year=2026)
    assert fourth.tagged_items == 0
    assert fourth.tags_pruned == 5
    assert list(catalog.db.execute("SELECT * FROM tags")) == []


def test_auto_tag_respects_tombstones_and_manual_overrides(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    catalog.upsert_file(ssd.id, "2022-08-14_photo.jpg", 100, _ts(2022, 8, 14), hashes={"sha256": "h1"})
    catalog.commit()

    auto_tag(catalog, now=10.0, current_year=2026)
    assert _tags_map(catalog, "ssd:2022-08-14_photo.jpg") == {
        "found-on": ["ssd"],
        "kind": ["photo"],
        "month": ["08"],
        "year": ["2022"],
    }

    # Remove found-on:ssd -> tombstone must prevent resurrection
    remove_tags(catalog, "ssd:2022-08-14_photo.jpg", ["found-on:ssd"], now=20.0)
    # Manually override single-valued facets (kind, year, month) and add multi-valued tag
    add_tags(
        catalog,
        "ssd:2022-08-14_photo.jpg",
        ["kind:scan", "year:1999", "month:01", "person:Mom"],
        now=30.0,
    )

    res = auto_tag(catalog, now=40.0, current_year=2026)
    assert res.tags_written == 0

    tags = _tags_map(catalog, "ssd:2022-08-14_photo.jpg")
    assert tags == {
        "kind": ["scan"],
        "month": ["01"],
        "person": ["Mom"],
        "year": ["1999"],
    }

    # Also verify a direct DB insert of manual single-valued facet prunes prior auto tag on that facet
    catalog.upsert_file(ssd.id, "2021-04-01_clip.mp4", 200, _ts(2021, 4, 1), hashes={"sha256": "h2"})
    catalog.commit()
    auto_tag(catalog, now=50.0, current_year=2026)
    catalog.db.execute(
        "INSERT INTO tags(content_key, facet, value, value_norm, origin, status, updated_at)"
        " VALUES ('sha256:h2', 'kind', 'home-video', 'home-video', 'manual', 'active', 60.0)"
    )
    catalog.commit()

    res2 = auto_tag(catalog, now=70.0, current_year=2026)
    assert res2.tags_pruned == 1
    assert _tags_map(catalog, "ssd:2021-04-01_clip.mp4")["kind"] == ["home-video"]


def test_auto_tag_rules_match_known_paths_after_move_and_dedupe(catalog, tmp_path):
    master = catalog.add_store("master", str(tmp_path / "master"), provider="ssd", priority=100)
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text(
        '[tags.school]\nUCLA = ["ucla"]\n\n[tags.topic]\nAI = ["ai"]\n',
        encoding="utf-8",
    )

    # Current file lives at a neutral path with no matching tokens
    catalog.upsert_file(
        master.id, "Library/docs/notes.txt", 100, _ts(2024, 6, 1), hashes={"sha256": "h1"}
    )
    # Known path has UCLA + AI (plus a duplicate of the current path)
    catalog.record_known_path("sha256:h1", "ssd", "UCLA/AI Notes/notes.txt", _ts(2022, 5, 1))
    catalog.record_known_path("sha256:h1", "master", "Library/docs/notes.txt", _ts(2024, 6, 1))
    catalog.commit()

    auto_tag(catalog, rules_path=rules_file, now=10.0, current_year=2026)
    tags = _tags_map(catalog, "master:Library/docs/notes.txt")
    assert tags["school"] == ["UCLA"]
    assert tags["topic"] == ["AI"]


def test_extract_date_uses_known_paths_all_tiers(catalog, tmp_path):
    master = catalog.add_store("master", str(tmp_path / "master"), provider="ssd", priority=100)
    m_new = Member(1, master, "Library/item.bin", 100, _ts(2025, 8, 1), "h1", None, None, None)

    # Tier 1: filename date from Known Path beats current folder & mtime
    kp_t1 = [KnownPath("sha256:h1", "ssd", "old/IMG_20190412.bin", _ts(2024, 1, 1), 1.0)]
    assert extract_date([m_new], current_year=2026, known_paths=kp_t1) == ("2019", "04")

    # Tier 2: folder date from Known Path beats current mtime
    kp_t2 = [KnownPath("sha256:h1", "ssd", "2017/2017-09 Trip/item.bin", _ts(2024, 1, 1), 1.0)]
    assert extract_date([m_new], current_year=2026, known_paths=kp_t2) == ("2017", "09")

    # Tier 3: older Known Path mtime beats newer current mtime
    kp_t3 = [KnownPath("sha256:h1", "ssd", "plain/item.bin", _ts(2016, 2, 15), 1.0)]
    assert extract_date([m_new], current_year=2026, known_paths=kp_t3) == ("2016", "02")


def test_auto_tag_found_on_includes_known_path_stores(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    master = catalog.add_store("master", str(tmp_path / "master"), provider="ssd", priority=100)

    # File was moved to master; ssd was wiped/refilled with different bytes at the same rel_path
    catalog.upsert_file(
        master.id, "Library/photo.jpg", 100, _ts(2024, 1, 1), hashes={"sha256": "orig"}
    )
    catalog.upsert_file(
        ssd.id, "Photos/a.jpg", 200, _ts(2025, 1, 1), hashes={"sha256": "replacement"}
    )
    catalog.record_known_path("sha256:orig", "ssd", "Photos/a.jpg", _ts(2020, 3, 1))
    catalog.commit()

    auto_tag(catalog, now=10.0, current_year=2026)
    assert _tags_map(catalog, "master:Library/photo.jpg")["found-on"] == ["master", "ssd"]
    assert _tags_map(catalog, "ssd:Photos/a.jpg")["found-on"] == ["ssd"]


def test_auto_tag_kind_prefers_current_falls_back_to_known_path(catalog, tmp_path):
    master = catalog.add_store("master", str(tmp_path / "master"), provider="ssd", priority=100)

    # Current filename is .pdf (document) even though Known Path was .jpg (photo) -> document wins.
    # Use store name "aaa_ssd" (< "master") so kps[0] is the historical .jpg Known Path,
    # proving current-copy precedence rather than alphabetical store order (Hardening T1).
    catalog.upsert_file(
        master.id, "Library/renamed.pdf", 100, _ts(2024, 1, 1), hashes={"sha256": "h_pdf"}
    )
    catalog.record_known_path("sha256:h_pdf", "aaa_ssd", "old/original.jpg", _ts(2020, 1, 1))

    # Current filename has no recognized extension (other) -> falls back to Known Path .mp3 (music)
    catalog.upsert_file(
        master.id, "Library/blob", 100, _ts(2024, 1, 1), hashes={"sha256": "h_blob"}
    )
    catalog.record_known_path("sha256:h_blob", "aaa_ssd", "Music/track.mp3", _ts(2020, 1, 1))
    catalog.commit()

    auto_tag(catalog, now=10.0, current_year=2026)
    assert _tags_map(catalog, "master:Library/renamed.pdf")["kind"] == ["document"]
    assert _tags_map(catalog, "master:Library/blob")["kind"] == ["music"]


def test_extract_date_skips_out_of_range_and_non_finite_mtimes(catalog, tmp_path):
    """Hardening S5: corrupt/huge/non-finite mtime in known_paths must not crash auto_tag."""
    master = catalog.add_store("master", str(tmp_path / "master"), provider="ssd", priority=100)
    # File's only mtime is corrupt/out-of-range (1e15) via known_paths, plus a second file with
    # both an out-of-range mtime and a valid 2023 mtime.
    catalog.upsert_file(master.id, "Library/doc.pdf", 100, None, hashes={"sha256": "h_huge"})
    catalog.db.execute(
        "INSERT INTO known_paths(content_key, store_name, rel_path, mtime, first_seen_at)"
        " VALUES (?, ?, ?, ?, ?)",
        ("sha256:h_huge", "old_usb", "corrupt/doc.pdf", 1e15, 1.0),
    )
    catalog.commit()

    auto_tag(catalog, now=10.0, current_year=2026)
    tags = _tags_map(catalog, "master:Library/doc.pdf")
    assert "year" not in tags
    assert tags["kind"] == ["document"]


def test_auto_tag_manual_and_tombstones_beat_known_path_derivations(catalog, tmp_path):
    master = catalog.add_store("master", str(tmp_path / "master"), provider="ssd", priority=100)
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text('[tags.topic]\nTaxes = ["taxes"]\n', encoding="utf-8")

    catalog.upsert_file(
        master.id, "Library/blob", 100, _ts(2025, 1, 1), hashes={"sha256": "h1"}
    )
    catalog.record_known_path("sha256:h1", "ssd", "Taxes/2018-04-01_doc.pdf", _ts(2018, 4, 1))
    catalog.commit()

    add_tags(catalog, "master:Library/blob", ["year:2001", "kind:scan"], now=5.0)
    remove_tags(
        catalog,
        "master:Library/blob",
        ["topic:Taxes", "found-on:ssd", "month:04"],
        now=6.0,
    )

    auto_tag(catalog, rules_path=rules_file, now=10.0, current_year=2026)
    assert _tags_map(catalog, "master:Library/blob") == {
        "found-on": ["master"],
        "kind": ["scan"],
        "year": ["2001"],
    }


def test_auto_tag_zero_present_copies_prunes_auto_and_rule_keeps_manual_and_known_paths(
    catalog, tmp_path
):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text('[tags.school]\nUCLA = ["ucla"]\n', encoding="utf-8")

    catalog.upsert_file(
        ssd.id, "UCLA/2020/notes.pdf", 100, _ts(2020, 5, 1), hashes={"sha256": "h1"}
    )
    catalog.record_known_path("sha256:h1", "ssd", "UCLA/2020/notes.pdf", _ts(2020, 5, 1))
    catalog.commit()

    add_tags(catalog, "ssd:UCLA/2020/notes.pdf", ["person:Alice"], now=5.0)
    auto_tag(catalog, rules_path=rules_file, now=10.0, current_year=2026)
    assert _tags_map(catalog, "ssd:UCLA/2020/notes.pdf")["school"] == ["UCLA"]

    # Mark file missing -> zero present copies
    catalog.db.execute("UPDATE files SET present = 0 WHERE store_id = ?", (ssd.id,))
    catalog.commit()

    auto_tag(catalog, rules_path=rules_file, now=20.0, current_year=2026)
    rows = list(catalog.db.execute("SELECT origin, facet, value, status FROM tags WHERE content_key = 'sha256:h1'"))
    assert [(r["origin"], r["facet"], r["value"], r["status"]) for r in rows] == [
        ("manual", "person", "Alice", "active")
    ]
    kps = catalog.get_known_paths("sha256:h1")
    assert len(kps) == 1
    assert (kps[0].store_name, kps[0].rel_path) == ("ssd", "UCLA/2020/notes.pdf")
