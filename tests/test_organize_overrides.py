"""Behavioral tests for ``[[override]]`` placement rules (#27)."""

from __future__ import annotations

import csv
import time
from pathlib import Path

import pytest
from conftest import write

from keepone.catalog import Catalog
from keepone.cli import main
from keepone.organize import (
    ACTION_KEEP,
    ACTION_MOVE,
    ACTION_REVIEW,
    ACTION_SKIP,
    ORGANIZE_PLAN_FIELDS,
    build_organize_plan,
)
from keepone.organize_rules import parse_organize_rules_toml


def _make_catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(tmp_path / "catalog.db")
    master_root = tmp_path / "master"
    master_root.mkdir()
    cat.add_store("master", str(master_root), provider="ssd", priority=100)
    return cat


def _add_file(
    cat: Catalog,
    store_name: str,
    rel_path: str,
    *,
    size: int = 100,
    sha256: str | None = None,
    md5: str | None = None,
    mtime: float = 1_700_000_000.0,
) -> int:
    store = cat.store(store_name)
    hashes: dict[str, str] = {}
    if sha256 is not None:
        hashes["sha256"] = sha256
    if md5 is not None:
        hashes["md5"] = md5
    cat.upsert_file(store.id, rel_path, size, mtime, hashes=hashes or None)
    cat.commit()
    row = cat.db.execute(
        "SELECT id FROM files WHERE store_id = ? AND rel_path = ?",
        (store.id, rel_path),
    ).fetchone()
    assert row is not None
    return int(row["id"])


def _put_tag(
    cat: Catalog,
    content_key: str,
    facet: str,
    value: str,
    *,
    origin: str = "manual",
    status: str = "active",
) -> None:
    cat.db.execute(
        "INSERT OR REPLACE INTO tags"
        "(content_key, facet, value, value_norm, origin, status, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (content_key, facet, value, value.casefold(), origin, status, time.time()),
    )
    cat.commit()


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == ORGANIZE_PLAN_FIELDS
        return list(reader)


# ---------------------------------------------------------------------------
# Parsing & validation
# ---------------------------------------------------------------------------


def test_parse_valid_overrides() -> None:
    cfg = parse_organize_rules_toml(
        """
[[override]]
match = ["Tax Returns", "Taxes/2024"]
to = "Archive/Taxes/{subpath?}"

[[override]]
tags = { topic = "Finance", Person = "Alice" }
to = "Vault/Finance/{year?}"

[[override]]
match = ["Inbox"]
tags = { kind = "photo" }
to = "Special/Inbox Photos/{event?}"
"""
    )
    assert len(cfg.overrides) == 3

    o1, o2, o3 = cfg.overrides
    assert o1.index == 1
    assert o1.label == "override[1]"
    assert o1.match == ("Tax Returns", "Taxes/2024")
    assert o1.tags == ()
    assert not o1.requires_tags
    assert o1.to == "Archive/Taxes/{subpath?}"

    assert o2.index == 2
    assert o2.label == "override[2]"
    assert o2.match == ()
    assert o2.tags == (("topic", "Finance", "finance"), ("person", "Alice", "alice"))
    assert o2.requires_tags

    assert o3.index == 3
    assert o3.label == "override[3]"
    assert o3.match == ("Inbox",)
    assert o3.tags == (("kind", "photo", "photo"),)
    assert o3.requires_tags


@pytest.mark.parametrize(
    ("toml_text", "match_err"),
    [
        ('[override]\nto = "X"', "expected an array of tables"),
        ('override = ["not a table"]', "expected a table"),
        ('[[override]]\nmatch = ["foo"]', "'to' must be a non-empty string"),
        ('[[override]]\nmatch = ["foo"]\nto = "   "', "'to' must be a non-empty string"),
        ('[[override]]\nmatch = ["foo"]\nto = "Bad/{unclosed"', "unbalanced"),
        ('[[override]]\nto = "Archive"', "must specify at least one of 'match' or 'tags'"),
        ('[[override]]\nmatch = []\nto = "Archive"', "non-empty list"),
        ('[[override]]\nmatch = [""]\nto = "Archive"', "non-empty strings"),
        ('[[override]]\nmatch = [123]\nto = "Archive"', "non-empty strings"),
        ('[[override]]\nmatch = ["---"]\nto = "Archive"', "letter or digit"),
        ('[[override]]\ntags = {}\nto = "Archive"', "non-empty table"),
        ('[[override]]\ntags = { topic = 42 }\nto = "Archive"', "non-empty string"),
        ('[[override]]\ntags = { topic = "  " }\nto = "Archive"', "non-empty string"),
        ('[[override]]\ntags = { " " = "Finance" }\nto = "Archive"', "non-empty strings"),
        ('[[override]]\nmatch = ["foo"]\nto = "Archive"\nextra = true', "unknown key"),
    ],
)
def test_parse_invalid_overrides_fail_fast(toml_text: str, match_err: str) -> None:
    with pytest.raises(ValueError, match=match_err):
        parse_organize_rules_toml(toml_text)


# ---------------------------------------------------------------------------
# Planner behavior
# ---------------------------------------------------------------------------


def test_override_file_order_precedence_and_beats_layout(tmp_path: Path) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["Important"]
to = "Priority/First/{subpath?}"

[[override]]
match = ["Important"]
to = "Priority/Second/{subpath?}"

[[override]]
tags = { kind = "photo" }
to = "CustomPhotos/{year}"
""",
        encoding="utf-8",
    )

    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "Inbox/Important/sub/doc.pdf", sha256="h1")
        _put_tag(cat, "sha256:h1", "kind", "document")
        _put_tag(cat, "sha256:h1", "topic", "Finance")
        _put_tag(cat, "sha256:h1", "year", "2024")

        _add_file(cat, "master", "Photos/2023/img.jpg", sha256="h2")
        _put_tag(cat, "sha256:h2", "kind", "photo")
        _put_tag(cat, "sha256:h2", "year", "2023")

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        r1 = by_src["Inbox/Important/sub/doc.pdf"]
        assert r1.action == ACTION_MOVE
        assert r1.dst_path == "Priority/First/sub/doc.pdf"
        assert r1.rule == "override[1]"
        assert "override[1]: match Important" in r1.reason

        r2 = by_src["Photos/2023/img.jpg"]
        assert r2.action == ACTION_MOVE
        assert r2.dst_path == "CustomPhotos/2023/img.jpg"
        assert r2.rule == "override[3]"
        assert "override[3]: tags kind=photo" in r2.reason


def test_path_override_places_unhashed_files_but_skips_cloud_and_reviews_conflict(
    tmp_path: Path,
) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["Raw Scans"]
to = "Archive/Scans/{subpath?}"

[[override]]
tags = { topic = "Finance" }
to = "Finance/{year?}"
""",
        encoding="utf-8",
    )

    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "Drop/Raw Scans/2025/receipt.pdf", sha256=None)
        _add_file(cat, "master", "Drop/Other/unknown.bin", sha256=None)
        _add_file(cat, "master", "Drop/Raw Scans/cloud.gdoc", size=-1, sha256=None)
        _add_file(cat, "master", "Drop/Raw Scans/dup_a.pdf", size=100, sha256="same", md5="m1")
        _add_file(cat, "master", "Drop/Raw Scans/dup_b.pdf", size=100, sha256="same", md5="m2")

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        unhashed_matched = by_src["Drop/Raw Scans/2025/receipt.pdf"]
        assert unhashed_matched.action == ACTION_MOVE
        assert unhashed_matched.dst_path == "Archive/Scans/2025/receipt.pdf"
        assert unhashed_matched.rule == "override[1]"

        unhashed_unmatched = by_src["Drop/Other/unknown.bin"]
        assert unhashed_unmatched.action == ACTION_REVIEW
        assert unhashed_unmatched.reason == "unhashed"

        cloud = by_src["Drop/Raw Scans/cloud.gdoc"]
        assert cloud.action == ACTION_SKIP
        assert cloud.reason == "cloud-native doc"

        conflict = by_src["Drop/Raw Scans/dup_a.pdf"]
        assert conflict.action == ACTION_REVIEW
        assert conflict.reason == "hash conflict"


def test_match_and_tags_requires_both_and_handles_multivalued_tags(tmp_path: Path) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["Trips"]
tags = { person = "Alice" }
to = "People/Alice Trips/{event?}"
""",
        encoding="utf-8",
    )

    with _make_catalog(tmp_path) as cat:
        # Both match + tag match (with multi-valued person facet).
        _add_file(cat, "master", "Trips/Rome/a.jpg", sha256="h1")
        _put_tag(cat, "sha256:h1", "kind", "photo")
        _put_tag(cat, "sha256:h1", "year", "2024")
        _put_tag(cat, "sha256:h1", "month", "05")
        _put_tag(cat, "sha256:h1", "person", "Alice")
        _put_tag(cat, "sha256:h1", "person", "Bob")
        _put_tag(cat, "sha256:h1", "event", "Rome")

        # Path matches, tag does not -> falls through to [layout].
        _add_file(cat, "master", "Trips/Rome/b.jpg", sha256="h2")
        _put_tag(cat, "sha256:h2", "kind", "photo")
        _put_tag(cat, "sha256:h2", "year", "2024")
        _put_tag(cat, "sha256:h2", "month", "05")
        _put_tag(cat, "sha256:h2", "person", "Charlie")

        # Tag matches, path does not -> falls through to [layout].
        _add_file(cat, "master", "Home/c.jpg", sha256="h3")
        _put_tag(cat, "sha256:h3", "kind", "photo")
        _put_tag(cat, "sha256:h3", "year", "2024")
        _put_tag(cat, "sha256:h3", "month", "05")
        _put_tag(cat, "sha256:h3", "person", "alice")

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["Trips/Rome/a.jpg"].dst_path == "People/Alice Trips/Rome/a.jpg"
        assert by_src["Trips/Rome/a.jpg"].rule == "override[1]"
        assert "match Trips; tags person=Alice" in by_src["Trips/Rome/a.jpg"].reason

        assert by_src["Trips/Rome/b.jpg"].dst_path == "Photos/2024/2024-05/b.jpg"
        assert by_src["Trips/Rome/b.jpg"].rule == "photo"

        assert by_src["Home/c.jpg"].dst_path == "Photos/2024/2024-05/c.jpg"
        assert by_src["Home/c.jpg"].rule == "photo"


def test_override_template_resolution_sanitisation_and_review_fallback(
    tmp_path: Path,
) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["Contracts"]
to = "Legal/{client}{ ({year?})}"

[[override]]
match = ["Already"]
to = "Archive/Already"

[[override]]
match = ["Notes"]
to = "Notes/{subpath?}"
""",
        encoding="utf-8",
    )

    with _make_catalog(tmp_path) as cat:
        # manual overrides rule/auto, optional missing collapses, unsafe chars sanitised.
        _add_file(cat, "master", "Contracts/nda.pdf", sha256="h1")
        _put_tag(cat, "sha256:h1", "client", "Auto:Co", origin="auto")
        _put_tag(cat, "sha256:h1", "client", "Acme/Corp?", origin="manual")

        # missing required placeholder -> _Review/
        _add_file(cat, "master", "Contracts/untagged.pdf", sha256="h2")

        # ambiguous required placeholder (two manual values) -> _Review/
        _add_file(cat, "master", "Contracts/ambig.pdf", sha256="h3")
        _put_tag(cat, "sha256:h3", "client", "Alpha", origin="manual")
        _put_tag(cat, "sha256:h3", "client", "Beta", origin="manual")

        # unhashed file with required tag placeholder -> _Review/
        _add_file(cat, "master", "Contracts/nohash.pdf", sha256=None)

        # already at target -> keep
        _add_file(cat, "master", "Archive/Already/done.txt", sha256=None)

        # store prefix stripped when match only hits filename
        _add_file(cat, "master", "master/Dir/my_notes_2024.txt", sha256=None)

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        r1 = by_src["Contracts/nda.pdf"]
        assert r1.action == ACTION_MOVE
        assert r1.dst_path == "Legal/Acme_Corp_/nda.pdf"
        assert r1.rule == "override[1]"

        r2 = by_src["Contracts/untagged.pdf"]
        assert r2.action == ACTION_REVIEW
        assert r2.dst_path == "_Review/Contracts/untagged.pdf"
        assert r2.rule == "override[1]"
        assert "missing required tag(s): client" in r2.reason

        r3 = by_src["Contracts/ambig.pdf"]
        assert r3.action == ACTION_REVIEW
        assert r3.dst_path == "_Review/Contracts/ambig.pdf"
        assert r3.rule == "override[1]"
        assert "ambiguous tag: client" in r3.reason

        r4 = by_src["Contracts/nohash.pdf"]
        assert r4.action == ACTION_REVIEW
        assert r4.dst_path == "_Review/Contracts/nohash.pdf"
        assert r4.rule == "override[1]"
        assert "missing required tag(s): client" in r4.reason

        r5 = by_src["Archive/Already/done.txt"]
        assert r5.action == ACTION_KEEP
        assert r5.dst_path == "Archive/Already/done.txt"
        assert r5.rule == "override[2]"
        assert r5.reason == "already organized"

        r6 = by_src["master/Dir/my_notes_2024.txt"]
        assert r6.action == ACTION_MOVE
        assert r6.dst_path == "Notes/Dir/my_notes_2024.txt"
        assert r6.rule == "override[3]"


# ---------------------------------------------------------------------------
# End-to-end CLI test
# ---------------------------------------------------------------------------


def test_cli_organize_plan_with_overrides(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    rules = tmp_path / "rules.toml"
    out_csv = tmp_path / "organize.csv"

    rules.write_text(
        """
[[override]]
match = ["Tax Archive"]
to = "Finance/Taxes/{subpath?}"

[[override]]
tags = { kind = "document", topic = "Medical" }
to = "Health/{year?}"
""",
        encoding="utf-8",
    )

    write(master, "Docs/checkup.pdf", b"medical checkup bytes")

    def run(*args: str) -> int:
        return main(["--catalog", db, *args])

    assert run("add-store", "master", str(master), "--provider", "ssd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "add", "master:Docs/checkup.pdf", "kind:document", "topic:Medical", "year:2025") == 0
    # Add the tax doc after hashing so it stays unhashed in the catalog.
    write(master, "Drop/Tax Archive/2024/w2.pdf", b"unhashed tax doc")
    assert run("scan", "master") == 0
    capsys.readouterr()

    assert run("organize", "plan", "--rules", str(rules), "--out", str(out_csv)) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "2 move" in captured.out

    rows = _read_csv(out_csv)
    by_src = {r["src_path"]: r for r in rows}

    assert by_src["Drop/Tax Archive/2024/w2.pdf"]["action"] == "move"
    assert by_src["Drop/Tax Archive/2024/w2.pdf"]["dst_path"] == "Finance/Taxes/2024/w2.pdf"
    assert by_src["Drop/Tax Archive/2024/w2.pdf"]["rule"] == "override[1]"
    assert "match Tax Archive" in by_src["Drop/Tax Archive/2024/w2.pdf"]["reason"]

    assert by_src["Docs/checkup.pdf"]["action"] == "move"
    assert by_src["Docs/checkup.pdf"]["dst_path"] == "Health/2025/checkup.pdf"
    assert by_src["Docs/checkup.pdf"]["rule"] == "override[2]"
    assert "tags kind=document, topic=Medical" in by_src["Docs/checkup.pdf"]["reason"]


# ---------------------------------------------------------------------------
# Placement memory via Known Paths (#39)
# ---------------------------------------------------------------------------


def test_override_matches_known_path_across_stores_and_unhashed_falls_back(
    tmp_path: Path,
) -> None:
    cat = _make_catalog(tmp_path)
    try:
        other_root = tmp_path / "other"
        other_root.mkdir()
        cat.add_store("other", str(other_root), provider="hdd", priority=50)

        rules = tmp_path / "rules.toml"
        rules.write_text(
            """
[[override]]
match = ["Tax Returns"]
to = "Archive/Taxes/{subpath?}"
""",
            encoding="utf-8",
        )

        # Hashed non-empty file currently at generic path on master,
        # with a Known Path under "Tax Returns" on another Store.
        _add_file(cat, "master", "Organized/Generic/w2.pdf", sha256="aa" * 32)
        cat.record_known_path(
            f"sha256:{'aa' * 32}", "other", "Drop/Tax Returns/2024/w2.pdf", mtime=1_700_000_000.0
        )

        # Unhashed file still matches path-only [[override]] via its current path.
        _add_file(cat, "master", "Inbox/Tax Returns/2025/1099.pdf", sha256=None)

        # Empty (size=0) file does NOT consult Known Paths even if hashed.
        _add_file(cat, "master", "Inbox/empty.txt", size=0, sha256="bb" * 32)
        cat.record_known_path(
            f"sha256:{'bb' * 32}", "other", "Drop/Tax Returns/2024/empty.txt", mtime=1_700_000_000.0
        )
        cat.commit()

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        r_cross = by_src["Organized/Generic/w2.pdf"]
        assert r_cross.action == ACTION_MOVE
        assert r_cross.dst_path == "Archive/Taxes/2024/w2.pdf"
        assert r_cross.rule == "override[1]"

        r_unhashed = by_src["Inbox/Tax Returns/2025/1099.pdf"]
        assert r_unhashed.action == ACTION_MOVE
        assert r_unhashed.dst_path == "Archive/Taxes/2025/1099.pdf"
        assert r_unhashed.rule == "override[1]"

        r_empty = by_src["Inbox/empty.txt"]
        assert r_empty.action == ACTION_REVIEW
        assert r_empty.rule == ""
    finally:
        cat.close()


def test_override_known_path_projects_stale_alias_read_only(tmp_path: Path) -> None:
    cat = _make_catalog(tmp_path)
    try:
        rules = tmp_path / "rules.toml"
        rules.write_text(
            """
[[override]]
match = ["Tax Archive"]
to = "Finance/Taxes/{subpath?}"
""",
            encoding="utf-8",
        )

        # File has both md5 and sha256 (so sha256 is canonical, md5 is alias).
        _add_file(
            cat,
            "master",
            "Finance/Taxes/2023/form.pdf",
            sha256="cc" * 32,
            md5="dd" * 16,
        )
        # Known Path was recorded under the stale md5 key.
        cat.record_known_path(
            f"md5:{'dd' * 16}", "master", "Old/Tax Archive/2023/form.pdf", mtime=1_700_000_000.0
        )
        cat.commit()

        before = {
            table: cat.db.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("files", "tags", "known_paths")
        }

        plan = build_organize_plan(cat, rules_path=rules)
        after = {
            table: cat.db.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("files", "tags", "known_paths")
        }

        assert after == before
        by_src = {r.src_path: r for r in plan.rows}
        row = by_src["Finance/Taxes/2023/form.pdf"]
        assert row.action == ACTION_KEEP
        assert row.dst_path == "Finance/Taxes/2023/form.pdf"
        assert row.rule == "override[1]"
    finally:
        cat.close()


def test_override_subpath_uses_known_path_anchor_and_prefers_organize_store(
    tmp_path: Path,
) -> None:
    cat = _make_catalog(tmp_path)
    try:
        other_root = tmp_path / "aaa_other"
        other_root.mkdir()
        cat.add_store("aaa_other", str(other_root), provider="hdd", priority=50)

        # User edited [[override]] destination from Archive/Taxes/{subpath?}
        # to Vault/TaxDocs/{subpath?}.
        rules = tmp_path / "rules.toml"
        rules.write_text(
            """
[[override]]
match = ["Tax Returns"]
to = "Vault/TaxDocs/{subpath?}"
""",
            encoding="utf-8",
        )

        # File is already under the OLD override base (no "Tax Returns" in current path).
        _add_file(cat, "master", "Archive/Taxes/2024/w2.pdf", sha256="ee" * 32)
        # Both "aaa_other" (alphabetically earlier) and "master" (organised store) have
        # matching Known Paths. Organised store must win.
        cat.record_known_path(
            f"sha256:{'ee' * 32}",
            "aaa_other",
            "Backup/Tax Returns/OtherYear/w2.pdf",
            mtime=1_700_000_000.0,
        )
        cat.record_known_path(
            f"sha256:{'ee' * 32}", "master", "Drop/Tax Returns/2024/w2.pdf", mtime=1_700_000_000.0
        )

        # File with matching Known Path only on another Store ("aaa_other" < "master").
        _add_file(cat, "master", "Archive/Taxes/2023/1099.pdf", sha256="ff" * 32)
        cat.record_known_path(
            f"sha256:{'ff' * 32}",
            "aaa_other",
            "Drop/Tax Returns/2023/1099.pdf",
            mtime=1_700_000_000.0,
        )
        cat.commit()

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        r_tie = by_src["Archive/Taxes/2024/w2.pdf"]
        assert r_tie.action == ACTION_MOVE
        assert r_tie.dst_path == "Vault/TaxDocs/2024/w2.pdf"
        assert r_tie.rule == "override[1]"

        r_other = by_src["Archive/Taxes/2023/1099.pdf"]
        assert r_other.action == ACTION_MOVE
        assert r_other.dst_path == "Vault/TaxDocs/2023/1099.pdf"
        assert r_other.rule == "override[1]"
    finally:
        cat.close()


def test_override_subpath_sanitizes_known_path_segments_and_dedupes_unhashed_base(
    tmp_path: Path,
) -> None:
    """Hardening T3/T8: {subpath?} sanitizes illegal chars from Known Paths and dedupes unhashed base."""
    cat = _make_catalog(tmp_path)
    try:
        rules = tmp_path / "rules.toml"
        rules.write_text(
            """
[[override]]
match = ["Tax Returns"]
to = "Archive/Taxes/{subpath?}"
""",
            encoding="utf-8",
        )

        # T3: Known Path has OS-illegal characters in subpath segments -> must be sanitized.
        _add_file(cat, "master", "Inbox/w2.pdf", sha256="aa" * 32)
        cat.record_known_path(
            f"sha256:{'aa' * 32}",
            "other",
            "Drop/Tax Returns/2024:Q1*/w2.pdf",
            mtime=1_700_000_000.0,
        )

        # T8: Unhashed file already sitting under the override target base -> must plan as KEEP.
        _add_file(cat, "master", "Archive/Taxes/Tax Returns/2024/1099.pdf", sha256=None)
        cat.commit()

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        r_san = by_src["Inbox/w2.pdf"]
        assert r_san.action == ACTION_MOVE
        assert ":" not in r_san.dst_path and "*" not in r_san.dst_path
        assert r_san.dst_path == "Archive/Taxes/2024_Q1_/w2.pdf"

        r_keep = by_src["Archive/Taxes/Tax Returns/2024/1099.pdf"]
        assert r_keep.action == ACTION_KEEP
        assert r_keep.dst_path == "Archive/Taxes/Tax Returns/2024/1099.pdf"
    finally:
        cat.close()

