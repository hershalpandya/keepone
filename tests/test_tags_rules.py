from datetime import UTC, datetime

import pytest

from keepone.catalog import Catalog
from keepone.tags import add_tags, remove_tags, show_tags
from keepone.tags_auto import auto_tag
from keepone.tags_rules import (
    default_rules_path,
    load_rules,
    matches_segment,
    parse_rules_toml,
    tokenize,
)


def _ts(year: int, month: int, day: int) -> float:
    return datetime(year, month, day, 12, 0, tzinfo=UTC).timestamp()


def _tags_with_origin(catalog: Catalog, target: str) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for t in show_tags(catalog, target)[0].tags:
        out.setdefault(t.facet, []).append((t.value, t.origin))
    return out


def test_parse_rules_toml_valid_and_ignores_organiser_sections():
    text = """
[layout]
default = "{kind}/{year}/{name}"

[[override]]
match = "school:UCLA"
dest = "Education/UCLA/{name}"

[tags.school]
UCLA = ["ucla", "bruins", "cs-31"]
Stanford = "stanford"

[tags.Person]
Mom = ["mom", "mother"]
"""
    rs = parse_rules_toml(text)
    assert len(rs.rules) == 3
    assert [(r.facet, r.value, r.patterns) for r in rs.rules] == [
        ("school", "UCLA", ("ucla", "bruins", "cs-31")),
        ("school", "Stanford", ("stanford",)),
        ("person", "Mom", ("mom", "mother")),
    ]


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("[tags\nbroken", "invalid TOML"),
        ('tags = "not-a-table"', r"\[tags\]"),
        ('[tags]\nschool = "ucla"', r"\[tags\.school\]"),
        ('[tags."bad facet"]\nVal = ["x"]', "whitespace"),
        ('[tags.""]\nVal = ["x"]', "cannot be empty"),
        ('[tags.school]\n"" = ["x"]', "cannot be empty"),
        ("[tags.school]\nUCLA = []", "cannot be empty"),
        ("[tags.school]\nUCLA = [123]", "must be strings"),
        ("[tags.school]\nUCLA = 42", "string or list"),
        ('[tags.school]\nUCLA = ["   "]', "cannot be empty"),
        ('[tags.school]\nUCLA = ["---"]', "letter or digit"),
        ('[tags.school]\nUCLA = ["ucla"]\nucla = ["bruins"]', "duplicate tag rule"),
        ('[tags.School]\nUCLA = ["ucla"]\n[tags.school]\nUSC = ["usc"]', "duplicate facet table"),
    ],
)
def test_parse_rules_toml_rejects_invalid_schema(text: str, match: str):
    with pytest.raises(ValueError, match=match):
        parse_rules_toml(text)


def test_tokenize_and_word_boundary_matching():
    assert tokenize("New_York-2022/AI Notes.pdf") == ("new", "york", "2022", "ai", "notes", "pdf")

    rs = parse_rules_toml(
        """
[tags.topic]
AI = ["ai"]
"New York" = ["new york"]

[tags.school]
UCLA = ["ucla", "cs-31"]
"UCLA 2020" = ["2020/ucla"]
"""
    )

    # Short word "ai" matches on boundaries, never as a substring
    for positive in (
        "AI Notes/doc.pdf",
        "my_ai_project/file.txt",
        "ai-2024/x.jpg",
        "2024 AI.pdf",
    ):
        assert rs.match_paths([positive]) == [("topic", "AI", "ai")], positive

    for negative in (
        "Spain/photo.jpg",
        "Email/msg.pdf",
        "daily_report.pdf",
        "train.jpg",
        "main.py",
    ):
        assert rs.match_paths([negative]) == [], negative

    # Multi-token patterns
    assert rs.match_paths(["Photos/New_York_2022/img.jpg"]) == [
        ("topic", "New York", "new york")
    ]
    assert rs.match_paths(["York/New/img.jpg"]) == []
    assert rs.match_paths(["Courses/CS 31/hw1.pdf"]) == [("school", "UCLA", "ucla")]

    # Multi-segment pattern matches adjacent path segments
    assert rs.match_paths(["archive/2020_fall/UCLA_notes/doc.pdf"]) == [
        ("school", "UCLA", "ucla"),
        ("school", "UCLA 2020", "ucla 2020"),
    ]
    assert rs.match_paths(["2020/other/ucla/doc.pdf"]) == [("school", "UCLA", "ucla")]

    # Helper for #18 (`tags suggest`)
    assert matches_segment("UCLA_Fall_2020", rs) is True
    assert matches_segment("Spain_2022", rs) is False
    assert matches_segment("New-York-Trip", rs) is True
    assert matches_segment("", rs) is False


def test_load_rules_missing_and_invalid(tmp_path):
    missing = tmp_path / "rules.toml"
    assert load_rules(None) == load_rules(missing, required=False)
    assert not load_rules(missing, required=False)

    with pytest.raises(FileNotFoundError, match="rules file not found"):
        load_rules(missing, required=True)

    bad = tmp_path / "bad.toml"
    bad.write_text("[tags.school\nUCLA = ['ucla']\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid TOML"):
        load_rules(bad, required=False)


def test_auto_tag_rules_cross_copy_and_pruning(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    hdd = catalog.add_store("hdd", str(tmp_path / "hdd"), provider="hdd", priority=10)

    # Informative path on lower-priority copy tags generic copy on higher-priority store
    catalog.upsert_file(ssd.id, "unsorted/file1.pdf", 100, _ts(2023, 5, 1), hashes={"sha256": "h1"})
    catalog.upsert_file(hdd.id, "UCLA_Fall_2020/CS-31/hw1.pdf", 100, _ts(2023, 5, 1), hashes={"sha256": "h1"})
    # Alias on same store also triggers rule matching
    catalog.upsert_file(ssd.id, "unsorted/file2.pdf", 200, _ts(2023, 5, 1), hashes={"sha256": "h2"})
    catalog.upsert_file(ssd.id, "AI Notes/summary.pdf", 200, _ts(2023, 5, 1), hashes={"sha256": "h2"})
    # Non-matching substring must NOT be tagged
    catalog.upsert_file(ssd.id, "Spain/photo.jpg", 300, _ts(2023, 5, 1), hashes={"sha256": "h3"})
    catalog.commit()

    rules_file = default_rules_path(catalog.path)
    rules_file.write_text(
        """
[layout]
default = "{kind}/{year}/{name}"

[tags.school]
UCLA = ["ucla", "bruins"]

[tags.topic]
AI = ["ai"]
""",
        encoding="utf-8",
    )

    res = auto_tag(catalog, now=10.0, current_year=2026)
    assert res.tagged_items == 3
    assert _tags_with_origin(catalog, "ssd:unsorted/file1.pdf")["school"] == [("UCLA", "rule")]
    assert _tags_with_origin(catalog, "ssd:unsorted/file2.pdf")["topic"] == [("AI", "rule")]
    assert "topic" not in _tags_with_origin(catalog, "ssd:Spain/photo.jpg")

    # Idempotent re-run
    res2 = auto_tag(catalog, now=20.0, current_year=2026)
    assert res2.tags_written == 0
    assert res2.tags_pruned == 0

    # Edit rules: remove AI rule, rename UCLA -> Bruins
    rules_file.write_text(
        """
[tags.school]
Bruins = ["ucla", "bruins"]
""",
        encoding="utf-8",
    )
    res3 = auto_tag(catalog, now=30.0, current_year=2026)
    assert res3.tags_written == 1
    assert res3.tags_pruned == 2  # school:UCLA and topic:AI
    assert _tags_with_origin(catalog, "ssd:unsorted/file1.pdf")["school"] == [("Bruins", "rule")]
    assert "topic" not in _tags_with_origin(catalog, "ssd:unsorted/file2.pdf")

    # Delete default rules.toml -> succeeds silently and prunes remaining rule tags
    rules_file.unlink()
    res4 = auto_tag(catalog, now=40.0, current_year=2026)
    assert res4.tags_written == 0
    assert res4.tags_pruned == 1
    assert "school" not in _tags_with_origin(catalog, "ssd:unsorted/file1.pdf")


def test_auto_tag_precedence_manual_over_rule_over_auto_and_tombstones(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    catalog.upsert_file(ssd.id, "scans/ucla_2021-05-01.jpg", 100, _ts(2021, 5, 1), hashes={"sha256": "h1"})
    catalog.commit()

    rules_file = tmp_path / "custom_rules.toml"
    rules_file.write_text(
        """
[tags.kind]
scan = ["scans"]

[tags.year]
2020 = ["ucla"]

[tags.school]
UCLA = ["ucla"]
""",
        encoding="utf-8",
    )

    # First run with no rules creates auto tags
    auto_tag(catalog, now=10.0, current_year=2026)
    assert _tags_with_origin(catalog, "ssd:scans/ucla_2021-05-01.jpg") == {
        "found-on": [("ssd", "auto")],
        "kind": [("photo", "auto")],
        "month": [("05", "auto")],
        "year": [("2021", "auto")],
    }

    # Now apply rules: rule single-valued facets (kind:scan, year:2020) supersede auto (kind:photo, year:2021)
    auto_tag(catalog, rules_path=rules_file, now=20.0, current_year=2026)
    assert _tags_with_origin(catalog, "ssd:scans/ucla_2021-05-01.jpg") == {
        "found-on": [("ssd", "auto")],
        "kind": [("scan", "rule")],
        "month": [("05", "auto")],
        "school": [("UCLA", "rule")],
        "year": [("2020", "rule")],
    }

    # Tombstone school:UCLA -> must never be resurrected
    remove_tags(catalog, "ssd:scans/ucla_2021-05-01.jpg", ["school:UCLA"], now=30.0)
    # Manual override on year:2019 supersedes rule year:2020
    add_tags(catalog, "ssd:scans/ucla_2021-05-01.jpg", ["year:2019"], now=40.0)

    auto_tag(catalog, rules_path=rules_file, now=50.0, current_year=2026)
    assert _tags_with_origin(catalog, "ssd:scans/ucla_2021-05-01.jpg") == {
        "found-on": [("ssd", "auto")],
        "kind": [("scan", "rule")],
        "month": [("05", "auto")],
        "year": [("2019", "manual")],
    }

    # Also test auto -> rule upgrade and rule -> auto downgrade when rule matches an auto value
    catalog.upsert_file(ssd.id, "photo_dir/pic.jpg", 200, _ts(2022, 1, 1), hashes={"sha256": "h2"})
    catalog.commit()
    auto_tag(catalog, now=60.0, current_year=2026)
    assert _tags_with_origin(catalog, "ssd:photo_dir/pic.jpg")["kind"] == [("photo", "auto")]

    upgrade_rules = tmp_path / "upgrade.toml"
    upgrade_rules.write_text('[tags.kind]\nphoto = ["photo_dir"]\n', encoding="utf-8")
    auto_tag(catalog, rules_path=upgrade_rules, now=70.0, current_year=2026)
    assert _tags_with_origin(catalog, "ssd:photo_dir/pic.jpg")["kind"] == [("photo", "rule")]

    # Removing the rule downgrades kind:photo back to auto
    auto_tag(catalog, now=80.0, current_year=2026)
    assert _tags_with_origin(catalog, "ssd:photo_dir/pic.jpg")["kind"] == [("photo", "auto")]


def test_auto_tag_prunes_rule_tags_for_inactive_keys(catalog, tmp_path):
    ssd = catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd", priority=20)
    catalog.upsert_file(ssd.id, "UCLA/notes.txt", 50, _ts(2022, 1, 1), hashes={"sha256": "h1"})
    catalog.commit()

    rules_file = tmp_path / "rules.toml"
    rules_file.write_text('[tags.school]\nUCLA = ["ucla"]\n', encoding="utf-8")
    auto_tag(catalog, rules_path=rules_file, now=10.0, current_year=2026)
    assert _tags_with_origin(catalog, "ssd:UCLA/notes.txt")["school"] == [("UCLA", "rule")]

    catalog.db.execute("UPDATE files SET present = 0 WHERE store_id = ?", (ssd.id,))
    catalog.commit()
    res = auto_tag(catalog, rules_path=rules_file, now=20.0, current_year=2026)
    assert res.tagged_items == 0
    assert res.tags_pruned == 5  # kind, year, month, found-on, school
    assert list(catalog.db.execute("SELECT * FROM tags")) == []
