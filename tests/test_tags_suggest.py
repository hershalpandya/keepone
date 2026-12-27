from __future__ import annotations

import pytest

from keepone.catalog import Catalog
from keepone.tags import (
    guess_facet,
    matches_segment,
    parse_rules_toml,
    render_suggested_rules,
    suggest_rules,
    write_suggested_rules,
)


def _seed_paths(catalog: Catalog, store_name: str, paths: list[str], *, present: bool = True) -> None:
    try:
        store = catalog.store(store_name)
    except KeyError:
        store = catalog.add_store(store_name, f"/fake/{store_name}", provider="ssd")
    seen_at = 100.0 if present else 50.0
    for rel in paths:
        catalog.upsert_file(store.id, rel, size=10, mtime=1.0, device=1, inode=1, seen_at=seen_at)
    if not present:
        catalog.mark_missing(store.id, 60.0)
    catalog.commit()


def _uncomment_toml(rendered: str) -> str:
    """Strip leading ``# `` from table headers and rule lines."""
    lines: list[str] = []
    for line in rendered.splitlines():
        if line.startswith("# [tags.") or line.startswith('# "'):
            lines.append(line[2:])
    return "\n".join(lines) + "\n"


def test_guess_facet_heuristics():
    assert guess_facet("UCLA") == "school"
    assert guess_facet("CS Lectures") == "school"
    assert guess_facet("Stanford PhD") == "school"
    assert guess_facet("Resume Drafts") == "job"
    assert guess_facet("Acme Corp Invoices") == "job"
    assert guess_facet("Client Consulting") == "job"
    assert guess_facet("Italy Trip") == "event"
    assert guess_facet("Sara Wedding") == "event"
    assert guess_facet("Summer Conference") == "event"
    assert guess_facet("Tax Receipts") == "topic"
    assert guess_facet("Woodworking") == "topic"


def test_suggest_rules_filters_low_signal_and_missing_files(tmp_path):
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        low_signal = [
            "DCIM",
            "Camera Roll",
            "Camera Uploads",
            "Downloads",
            "Documents",
            "My Documents",
            "Pictures",
            "New Folder",
            "New Folder (2)",
            "Untitled Folder",
            "Untitled 3",
            "Backups",
            "KeepOne_Quarantine",
            "Time Machine",
            "WhatsApp Images",
            "100APPLE",
            "101CANON",
            "100MSDCF",
            "102GOPRO",
            "2020",
            "2020-05",
            "2020_05",
            "202005",
            "2020-05-01",
            "20200501",
            "01",
            "123",
            "January",
            "aug",
            "a",
            "---",
        ]
        paths: list[str] = []
        for folder in low_signal:
            for i in range(6):
                paths.append(f"{folder}/f{i}.jpg")
        # Valid signal folder with 5 copies
        for i in range(5):
            paths.append(f"DCIM/100APPLE/Kyoto Trip/img_{i}.jpg")
        # Present copies below threshold (4) + 2 missing copies = should be excluded
        for i in range(4):
            paths.append(f"ShouldSkip/f{i}.txt")
        _seed_paths(c, "ssd", paths, present=True)
        _seed_paths(c, "hdd", [f"ShouldSkip/old_{i}.txt" for i in range(2)], present=False)

        res = suggest_rules(c)
        assert [s.name for s in res.suggestions] == ["Kyoto Trip"]
        assert res.suggestions[0].facet == "event"
        assert res.suggestions[0].file_count == 5


def test_suggest_rules_dedupes_nested_segments_and_picks_frequent_casing(tmp_path):
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        paths = [
            # Nested duplicate name in the same path counts only once
            "Archive/ucla/sub/UCLA/a.txt",
            "UCLA/b.txt",
            "UCLA/c.txt",
            "ucla/d.txt",
            # Tie between "alpha" and "Alpha" -> lexicographically "Alpha" wins
            "alpha/1.txt",
            "Alpha/2.txt",
        ]
        _seed_paths(c, "ssd", paths)

        res = suggest_rules(c, min_files=2)
        by_name = {s.name: s for s in res.suggestions}
        assert "UCLA" in by_name
        assert by_name["UCLA"].file_count == 4
        assert by_name["UCLA"].facet == "school"
        assert "Alpha" in by_name
        assert by_name["Alpha"].file_count == 2
        assert by_name["Alpha"].facet == "topic"


def test_suggest_rules_validates_min_files(tmp_path):
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        with pytest.raises(ValueError, match="min_files must be >= 1"):
            suggest_rules(c, min_files=0)
        with pytest.raises(ValueError, match="min_files must be >= 1"):
            suggest_rules(c, min_files=-3)


def test_suggest_rules_skips_existing_rules_default_and_explicit(tmp_path):
    db = tmp_path / "catalog.db"
    default_rules = tmp_path / "rules.toml"
    default_rules.write_text('[tags.school]\nUCLA = ["ucla"]\n', encoding="utf-8")

    explicit_rules = tmp_path / "custom.toml"
    explicit_rules.write_text('[tags.event]\nItaly = ["italy"]\n', encoding="utf-8")

    with Catalog(db) as c:
        paths = (
            [f"UCLA/f{i}.pdf" for i in range(5)]
            + [f"Italy Trip/f{i}.jpg" for i in range(5)]
            + [f"Resume/f{i}.pdf" for i in range(5)]
        )
        _seed_paths(c, "ssd", paths)

        res_default = suggest_rules(c)
        assert [s.name for s in res_default.suggestions] == ["Resume", "Italy Trip"]
        assert res_default.rules_path == default_rules

        res_explicit = suggest_rules(c, rules_path=explicit_rules)
        assert [s.name for s in res_explicit.suggestions] == ["UCLA", "Resume"]
        assert res_explicit.rules_path == explicit_rules


def test_suggest_rules_missing_explicit_or_invalid_toml_raises(tmp_path):
    db = tmp_path / "catalog.db"
    bad = tmp_path / "bad.toml"
    bad.write_text("[tags.topic\nbroken =", encoding="utf-8")

    with Catalog(db) as c:
        with pytest.raises(FileNotFoundError):
            suggest_rules(c, rules_path=tmp_path / "missing.toml")
        with pytest.raises(ValueError, match="invalid TOML"):
            suggest_rules(c, rules_path=bad)


def test_render_suggested_rules_is_valid_toml_when_uncommented_and_matches(tmp_path):
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        folders = [
            ("UCLA", 7),
            ("MIT Thesis", 5),
            ("Client \"Acme\" Co", 6),
            ("Japan Trip", 8),
            ("Café Notes", 5),
        ]
        paths: list[str] = []
        for folder, count in folders:
            for i in range(count):
                paths.append(f"{folder}/f{i}.txt")
        _seed_paths(c, "ssd", paths)

        res = suggest_rules(c)
        # Canonical facet ordering: school, job, event, topic
        assert list(res.by_facet().keys()) == ["school", "job", "event", "topic"]

        rendered = render_suggested_rules(res)
        assert "# [tags.school]" in rendered
        assert "# [tags.job]" in rendered
        assert "# [tags.event]" in rendered
        assert "# [tags.topic]" in rendered
        assert '# "Café Notes" = ["café notes"]  # 5 files' in rendered
        assert "# 8 files" in rendered

        uncommented = _uncomment_toml(rendered)
        parsed = parse_rules_toml(uncommented)
        assert len(parsed.rules) == len(folders)
        for folder, _count in folders:
            assert matches_segment(folder, parsed), f"expected rule to match {folder!r}"


def test_render_empty_suggestions_and_write_overwrite_guard(tmp_path):
    db = tmp_path / "catalog.db"
    out = tmp_path / "nested" / "rules.toml"
    with Catalog(db) as c:
        res = suggest_rules(c)
        rendered = render_suggested_rules(res)
        assert "No new folder suggestions found." in rendered

        written = write_suggested_rules(res, out)
        assert written == out
        assert out.read_text(encoding="utf-8") == rendered

        with pytest.raises(FileExistsError):
            write_suggested_rules(res, out)

        write_suggested_rules(res, out, force=True)
        assert out.exists()
