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


def test_suggest_rules_mines_known_paths_after_files_removed(tmp_path):
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        store = c.add_store("ssd", "/fake/ssd", provider="ssd")
        for i in range(5):
            c.upsert_file(
                store.id,
                f"Taxes/Receipts/f{i}.pdf",
                size=100,
                mtime=10.0,
                hashes={"sha256": f"{i:064x}"},
                seen_at=100.0,
            )
        # Simulate files being organised/moved and store wiped from files table
        c.db.execute("DELETE FROM files")
        c.commit()

        res = suggest_rules(c, min_files=5)
        by_name = {s.name: s for s in res.suggestions}
        assert set(by_name) == {"Taxes", "Receipts"}
        assert by_name["Taxes"].file_count == 5
        assert by_name["Receipts"].file_count == 5


def test_suggest_rules_dedupes_present_files_and_known_paths_with_weaker_key(tmp_path):
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        store = c.add_store("ssd", "/fake/ssd", provider="ssd")
        for i in range(3):
            sha = f"{i + 1:064x}"
            md5 = f"{i + 1:032x}"
            rel = f"Kyoto Trip/f{i}.jpg"
            c.upsert_file(
                store.id,
                rel,
                size=200,
                mtime=20.0,
                hashes={"sha256": sha, "md5": md5},
                seen_at=100.0,
            )
            # Also insert a weaker unreconciled md5: key for the same path
            c.record_known_path(f"md5:{md5}", "ssd", rel, mtime=15.0, first_seen_at=50.0)
        # One additional path that exists only in known_paths
        c.record_known_path(
            f"sha256:{99:064x}", "ssd", "Kyoto Trip/f3.jpg", mtime=15.0, first_seen_at=50.0
        )
        c.commit()

        res = suggest_rules(c, min_files=3)
        by_name = {s.name: s for s in res.suggestions}
        assert by_name["Kyoto Trip"].file_count == 4
        assert by_name["Kyoto Trip"].facet == "event"

        # suggest_rules must be read-only: weaker md5: key must remain unreconciled
        raw_keys = {kp.content_key for kp in c.get_known_paths()}
        assert f"md5:{1:032x}" in raw_keys


def test_suggest_rules_counts_unhashed_present_files(tmp_path):
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        _seed_paths(c, "ssd", [f"Woodworking/p{i}.jpg" for i in range(5)], present=True)

        res = suggest_rules(c, min_files=5)
        assert [s.name for s in res.suggestions] == ["Woodworking"]
        assert res.suggestions[0].file_count == 5


def test_suggest_rules_excludes_protected_temp_and_strips_review_prefix(tmp_path):
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        store = c.add_store("ssd", "/fake/ssd", provider="ssd")
        for i in range(5):
            sha = f"{i + 10:064x}"
            c.upsert_file(
                store.id,
                f"_Review/Taxes/r{i}.pdf",
                size=100,
                mtime=10.0,
                hashes={"sha256": sha},
                seen_at=100.0,
            )
        # Duplicate known_path already stripped of _Review/ must not double-count
        c.record_known_path(
            f"sha256:{10:064x}", "ssd", "Taxes/r0.pdf", mtime=10.0, first_seen_at=90.0
        )
        protected_and_temp = (
            [f".keepone/meta/f{i}.txt" for i in range(5)]
            + [f".keepone-quarantine/dup/f{i}.txt" for i in range(5)]
            + [f"TempFolder/file_{i}.__keepone_tmp_run_1" for i in range(5)]
        )
        for rel in protected_and_temp:
            c.upsert_file(store.id, rel, size=10, mtime=1.0, device=1, inode=1, seen_at=100.0)
        c.commit()

        res = suggest_rules(c, min_files=5)
        assert [s.name for s in res.suggestions] == ["Taxes"]
        assert res.suggestions[0].file_count == 5


def test_suggest_rules_does_not_double_count_hash_conflict_files(tmp_path):
    """Hardening A2/B3: a file that later enters a hash-conflict group must not be counted twice."""
    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        store = c.add_store("ssd", "/fake/ssd", provider="ssd")
        c.upsert_file(
            store.id,
            "ConflictFolder/a.bin",
            size=100,
            mtime=10.0,
            hashes={"sha256": "s1", "md5": "m_shared"},
            seen_at=100.0,
        )
        c.upsert_file(
            store.id,
            "ConflictFolder/b.bin",
            size=100,
            mtime=10.0,
            hashes={"sha256": "s2", "md5": "m_shared"},
            seen_at=100.0,
        )
        c.commit()

        res = suggest_rules(c, min_files=1)
        by_name = {s.name: s for s in res.suggestions}
        assert by_name["ConflictFolder"].file_count == 2


def test_render_suggested_rules_escapes_bidi_and_c1_controls(tmp_path):
    """Hardening S6: rules.toml output must escape Unicode bidi overrides and C1 control chars."""
    from keepone.tags_suggest import FolderSuggestion, SuggestResult, render_suggested_rules

    db = tmp_path / "catalog.db"
    with Catalog(db) as c:
        store = c.add_store("ssd", "/fake/ssd", provider="ssd")
        for i in range(5):
            c.upsert_file(
                store.id,
                f"Trip\u202eSecret/p{i}.jpg",
                size=100,
                mtime=10.0,
                device=1,
                inode=i + 1,
                seen_at=100.0,
            )
        c.commit()

        rendered = render_suggested_rules(suggest_rules(c, min_files=5))
        assert "\u202e" not in rendered
        assert "\\u202e" in rendered

    # Also verify C1 control characters are escaped if passed directly to render_suggested_rules.
    c1_rendered = render_suggested_rules(
        SuggestResult(
            suggestions=(
                FolderSuggestion(
                    facet="topic", name="Bad\x9b31m", pattern="bad\x9b31m", file_count=5
                ),
            ),
            min_files=5,
        )
    )
    assert "\x9b" not in c1_rendered
    assert "\\u009b" in c1_rendered
