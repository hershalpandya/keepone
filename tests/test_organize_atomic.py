"""Behavioral tests for Atomic Folders: code repos and .keepone-bundle (#28)."""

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
    ACTION_SKIP,
    ORGANIZE_PLAN_FIELDS,
    build_organize_plan,
)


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
    mtime: float = 1_700_000_000.0,
) -> int:
    store = cat.store(store_name)
    hashes = {"sha256": sha256} if sha256 is not None else None
    cat.upsert_file(store.id, rel_path, size, mtime, hashes=hashes)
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
) -> None:
    cat.db.execute(
        "INSERT OR REPLACE INTO tags"
        "(content_key, facet, value, value_norm, origin, status, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 'active', ?)",
        (content_key, facet, value, value.casefold(), origin, time.time()),
    )
    cat.commit()


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == ORGANIZE_PLAN_FIELDS
        return list(reader)


# ---------------------------------------------------------------------------
# Built-in defaults
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Code marker detection & precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("marker_rel", "expected_folder", "expected_marker"),
    [
        ("old/repo_git/.git/HEAD", "old/repo_git", ".git"),
        ("old/repo_wt/.git", "old/repo_wt", ".git"),
        ("old/pyproj/pyproject.toml", "old/pyproj", "pyproject.toml"),
        ("old/legacy_py/setup.py", "old/legacy_py", "setup.py"),
        ("old/web/package.json", "old/web", "package.json"),
        ("old/rust/Cargo.toml", "old/rust", "Cargo.toml"),
        ("old/golang/go.mod", "old/golang", "go.mod"),
        ("old/java/pom.xml", "old/java", "pom.xml"),
        ("old/gradle/build.gradle", "old/gradle", "build.gradle"),
        ("old/cproj/Makefile", "old/cproj", "Makefile"),
        ("old/cmake/CMakeLists.txt", "old/cmake", "CMakeLists.txt"),
        ("old/dotnet/MyApp.sln", "old/dotnet", "MyApp.sln"),
        ("old/ios/MyApp.xcodeproj/project.pbxproj", "old/ios", "MyApp.xcodeproj"),
        ("old/ios_file/MyApp.xcodeproj", "old/ios_file", "MyApp.xcodeproj"),
    ],
)
def test_code_markers_detect_atomic_folder_and_beat_overrides(
    tmp_path: Path, marker_rel: str, expected_folder: str, expected_marker: str
) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["old"]
to = "ShouldNotWin/{subpath?}"
""",
        encoding="utf-8",
    )

    with _make_catalog(tmp_path) as cat:
        folder_name = Path(expected_folder).name
        sibling_rel = f"{expected_folder}/src/main.txt"
        _add_file(cat, "master", marker_rel, sha256=None)
        _add_file(cat, "master", sibling_rel, sha256="h1")
        _put_tag(cat, "sha256:h1", "kind", "document")
        _put_tag(cat, "sha256:h1", "topic", "Notes")
        _put_tag(cat, "sha256:h1", "year", "2024")

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        marker_internal = marker_rel[len(expected_folder) + 1 :]
        r_marker = by_src[marker_rel]
        assert r_marker.action == ACTION_MOVE
        assert r_marker.dst_path == f"Code/{folder_name}/{marker_internal}"
        assert r_marker.rule == "atomic.code"
        assert expected_marker in r_marker.reason

        r_sibling = by_src[sibling_rel]
        assert r_sibling.action == ACTION_MOVE
        assert r_sibling.dst_path == f"Code/{folder_name}/src/main.txt"
        assert r_sibling.rule == "atomic.code"


def test_store_root_marker_does_not_make_store_root_atomic(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "pyproject.toml", sha256=None)
        _add_file(cat, "master", ".git/HEAD", sha256=None)
        _add_file(cat, "master", "App.xcodeproj/project.pbxproj", sha256=None)
        _add_file(cat, "master", ".keepone-bundle", sha256=None)

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        for rel in (
            "pyproject.toml",
            ".git/HEAD",
            "App.xcodeproj/project.pbxproj",
            ".keepone-bundle",
        ):
            assert by_src[rel].rule == ""
            assert by_src[rel].action == "review"


# ---------------------------------------------------------------------------
# Outermost-marker-wins nesting & bundle precedence
# ---------------------------------------------------------------------------


def test_outermost_marker_wins_for_nested_repos_and_bundles(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        # Monorepo with nested package.json and nested .keepone-bundle
        _add_file(cat, "master", "work/monorepo/.git/HEAD", sha256=None)
        _add_file(cat, "master", "work/monorepo/web/package.json", sha256=None)
        _add_file(cat, "master", "work/monorepo/web/src/index.ts", sha256=None)
        _add_file(cat, "master", "work/monorepo/data/.keepone-bundle", sha256=None)
        _add_file(cat, "master", "work/monorepo/data/item.bin", sha256=None)

        # Nested .keepone-bundle inside outer .keepone-bundle
        _add_file(cat, "master", "old/outer_bundle/.keepone-bundle", sha256=None)
        _add_file(cat, "master", "old/outer_bundle/inner/.keepone-bundle", sha256=None)
        _add_file(cat, "master", "old/outer_bundle/inner/file.dat", sha256=None)

        # A file tagged as a movie still belongs to its bundle
        _add_file(cat, "master", "old/outer_bundle/heat.mkv", sha256="m1")
        _put_tag(cat, "sha256:m1", "kind", "video")
        _put_tag(cat, "sha256:m1", "video_type", "movie")
        _put_tag(cat, "sha256:m1", "title", "Heat")
        _put_tag(cat, "sha256:m1", "year", "1995")

        # Same directory with both .keepone-bundle and code marker -> bundle wins
        _add_file(cat, "master", "old/hybrid/.keepone-bundle", sha256=None)
        _add_file(cat, "master", "old/hybrid/Makefile", sha256=None)
        _add_file(cat, "master", "old/hybrid/main.c", sha256=None)

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        for rel in (
            "work/monorepo/.git/HEAD",
            "work/monorepo/web/package.json",
            "work/monorepo/web/src/index.ts",
            "work/monorepo/data/.keepone-bundle",
            "work/monorepo/data/item.bin",
        ):
            inner = rel.removeprefix("work/monorepo/")
            assert by_src[rel].dst_path == f"Code/monorepo/{inner}"
            assert by_src[rel].rule == "atomic.code"

        for rel in (
            "old/outer_bundle/.keepone-bundle",
            "old/outer_bundle/inner/.keepone-bundle",
            "old/outer_bundle/inner/file.dat",
            "old/outer_bundle/heat.mkv",
        ):
            inner = rel.removeprefix("old/outer_bundle/")
            assert by_src[rel].dst_path == f"Bundles/outer_bundle/{inner}"
            assert by_src[rel].rule == "atomic.bundle"

        for rel in ("old/hybrid/.keepone-bundle", "old/hybrid/Makefile", "old/hybrid/main.c"):
            inner = rel.removeprefix("old/hybrid/")
            assert by_src[rel].dst_path == f"Bundles/hybrid/{inner}"
            assert by_src[rel].rule == "atomic.bundle"


# ---------------------------------------------------------------------------
# Custom [layout] templates & aliases ({atomic_name}, {project}, {name})
# ---------------------------------------------------------------------------


def test_custom_code_and_bundle_layout_templates_support_aliases(tmp_path: Path) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[layout]
code = "Repos/{project}"
bundle = "Packs/{name}"
""",
        encoding="utf-8",
    )

    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "src/alpha/Cargo.toml", sha256=None)
        _add_file(cat, "master", "src/beta/.keepone-bundle", sha256=None)

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["src/alpha/Cargo.toml"].dst_path == "Repos/alpha/Cargo.toml"
        assert by_src["src/beta/.keepone-bundle"].dst_path == "Packs/beta/.keepone-bundle"


# ---------------------------------------------------------------------------
# .keepone-bundle: empty (override / default), non-empty (local & cloud), validation
# ---------------------------------------------------------------------------


def test_empty_bundle_uses_path_override_then_default_layout(tmp_path: Path) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["ClientA"]
to = "Projects/ClientA"

[[override]]
match = ["Named"]
to = "Custom/{atomic_name}/v1"
""",
        encoding="utf-8",
    )

    with _make_catalog(tmp_path) as cat:
        master_root = tmp_path / "master"
        write(master_root, "ClientA/kit/.keepone-bundle", b"\n   \n")
        write(master_root, "ClientA/kit/logo.svg", b"<svg/>")
        write(master_root, "Named/pkg/.keepone-bundle", b"")
        write(master_root, "Named/pkg/readme.md", b"hi")
        write(master_root, "Loose/box/.keepone-bundle", b"")
        write(master_root, "Loose/box/data.bin", b"123")

        for rel in (
            "ClientA/kit/.keepone-bundle",
            "ClientA/kit/logo.svg",
            "Named/pkg/.keepone-bundle",
            "Named/pkg/readme.md",
            "Loose/box/.keepone-bundle",
            "Loose/box/data.bin",
        ):
            _add_file(cat, "master", rel, sha256=None)

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["ClientA/kit/logo.svg"].dst_path == "Projects/ClientA/kit/logo.svg"
        assert by_src["ClientA/kit/logo.svg"].rule == "atomic.bundle (override[1])"

        assert by_src["Named/pkg/readme.md"].dst_path == "Custom/pkg/v1/readme.md"
        assert by_src["Named/pkg/readme.md"].rule == "atomic.bundle (override[2])"

        assert by_src["Loose/box/data.bin"].dst_path == "Bundles/box/data.bin"
        assert by_src["Loose/box/data.bin"].rule == "atomic.bundle"


def test_nonempty_bundle_local_and_invalid_destinations(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        master_root = tmp_path / "master"
        write(master_root, "inbox/taxes/.keepone-bundle", b"\n  Archive/Taxes 2024 \nsecond line\n")
        write(master_root, "inbox/taxes/return.pdf", b"pdf")

        _add_file(cat, "master", "inbox/taxes/.keepone-bundle", sha256=None)
        _add_file(cat, "master", "inbox/taxes/return.pdf", sha256=None)

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["inbox/taxes/.keepone-bundle"].dst_path == (
            "Archive/Taxes 2024/.keepone-bundle"
        )
        assert by_src["inbox/taxes/return.pdf"].dst_path == "Archive/Taxes 2024/return.pdf"
        assert by_src["inbox/taxes/return.pdf"].rule == "atomic.bundle"
        assert ".keepone-bundle -> Archive/Taxes 2024" in by_src["inbox/taxes/return.pdf"].reason


@pytest.mark.parametrize(
    "bad_content",
    [
        b"../escape\n",
        b"Archive/../escape\n",
        b"/absolute/path\n",
        b"C:/windows/path\n",
        b".keepone/internal\n",
        b".keepone-quarantine/foo\n",
        b"bad\x00path\n",
    ],
)
def test_nonempty_bundle_rejects_invalid_destination(tmp_path: Path, bad_content: bytes) -> None:
    with _make_catalog(tmp_path) as cat:
        master_root = tmp_path / "master"
        write(master_root, "inbox/bad/.keepone-bundle", bad_content)
        _add_file(cat, "master", "inbox/bad/.keepone-bundle", sha256=None)

        with pytest.raises(ValueError, match=r"invalid \.keepone-bundle destination"):
            build_organize_plan(cat)


# ---------------------------------------------------------------------------
# Non-merging name (2) separation, keep, and cloud-native skip
# ---------------------------------------------------------------------------


def test_distinct_atomic_folders_with_same_name_never_merge_and_keep_reserves_root(
    tmp_path: Path,
) -> None:
    with _make_catalog(tmp_path) as cat:
        # Already organized folder reserves Code/app
        _add_file(cat, "master", "Code/app/pyproject.toml", sha256=None)
        _add_file(cat, "master", "Code/app/main.py", sha256=None)

        # Two incoming distinct folders named app -> Code/app (2) and Code/app (3)
        _add_file(cat, "master", "a/app/pyproject.toml", sha256=None)
        _add_file(cat, "master", "a/app/main.py", sha256=None)
        _add_file(cat, "master", "b/app/pyproject.toml", sha256=None)
        _add_file(cat, "master", "b/app/main.py", sha256=None)

        # Dotted folder name collision uses full basename (my.app -> my.app (2))
        _add_file(cat, "master", "x/my.app/package.json", sha256=None)
        _add_file(cat, "master", "y/my.app/package.json", sha256=None)

        # Cloud-native doc inside an atomic folder is still skipped
        _add_file(cat, "master", "a/app/DesignDoc.gdoc", size=-1, sha256=None)

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["Code/app/pyproject.toml"].action == ACTION_KEEP
        assert by_src["Code/app/main.py"].action == ACTION_KEEP
        assert by_src["Code/app/main.py"].reason == "already organized"

        assert by_src["a/app/pyproject.toml"].dst_path == "Code/app (2)/pyproject.toml"
        assert by_src["a/app/main.py"].dst_path == "Code/app (2)/main.py"
        assert "folder collision resolved" in by_src["a/app/main.py"].reason

        assert by_src["b/app/pyproject.toml"].dst_path == "Code/app (3)/pyproject.toml"
        assert by_src["b/app/main.py"].dst_path == "Code/app (3)/main.py"

        assert by_src["x/my.app/package.json"].dst_path == "Code/my.app/package.json"
        assert by_src["y/my.app/package.json"].dst_path == "Code/my.app (2)/package.json"

        assert by_src["a/app/DesignDoc.gdoc"].action == ACTION_SKIP
        assert by_src["a/app/DesignDoc.gdoc"].reason == "cloud-native doc"


# ---------------------------------------------------------------------------
# E2E CLI organize plan tests on BOTH local and fake-rclone cloud Stores
# ---------------------------------------------------------------------------


def test_cli_organize_plan_atomic_folders_local_and_cloud(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    del fake_rclone
    db = str(tmp_path / "cat.db")
    local_root = tmp_path / "local_master"
    cloud_root = tmp_path / "cloud_remote"
    out_local = tmp_path / "local.csv"
    out_cloud = tmp_path / "cloud.csv"

    def run(*args: str) -> int:
        return main(["--catalog", db, *args])

    # Local store: code repo + non-empty bundle
    write(local_root, "dump/myrepo/.git/HEAD", b"ref: refs/heads/main\n")
    write(local_root, "dump/myrepo/app.py", b"print('hello')\n")
    write(local_root, "dump/trip/.keepone-bundle", b"Travel/Japan 2024\n")
    write(local_root, "dump/trip/itinerary.txt", b"Tokyo\n")

    # Cloud store (plain directory backed by fake_rclone): code repo + non-empty bundle
    write(cloud_root, "incoming/svc/Cargo.toml", b"[package]\nname='svc'\n")
    write(cloud_root, "incoming/svc/src/main.rs", b"fn main() {}\n")
    write(cloud_root, "incoming/photoset/.keepone-bundle", b"Archives/Shoot 2025\n")
    write(cloud_root, "incoming/photoset/raw.dng", b"rawbytes")

    assert run("add-store", "local", str(local_root), "--provider", "ssd", "--priority", "100") == 0
    assert (
        run("add-store", "cloud", str(cloud_root), "--provider", "gdrive", "--priority", "50") == 0
    )
    assert run("scan", "local") == 0
    assert run("scan", "cloud") == 0
    capsys.readouterr()

    # Local plan
    assert run("organize", "plan", "--out", str(out_local)) == 0
    local_err = capsys.readouterr().err
    assert "error:" not in local_err
    local_rows = {r["src_path"]: r for r in _read_csv(out_local)}

    assert local_rows["dump/myrepo/.git/HEAD"]["dst_path"] == "Code/myrepo/.git/HEAD"
    assert local_rows["dump/myrepo/app.py"]["dst_path"] == "Code/myrepo/app.py"
    assert local_rows["dump/trip/.keepone-bundle"]["dst_path"] == (
        "Travel/Japan 2024/.keepone-bundle"
    )
    assert local_rows["dump/trip/itinerary.txt"]["dst_path"] == "Travel/Japan 2024/itinerary.txt"

    # Cloud plan (reads .keepone-bundle via fake rclone `cat --head`)
    assert run("organize", "plan", "--store", "cloud", "--out", str(out_cloud)) == 0
    cloud_err = capsys.readouterr().err
    assert "error:" not in cloud_err
    cloud_rows = {r["src_path"]: r for r in _read_csv(out_cloud)}

    assert cloud_rows["incoming/svc/Cargo.toml"]["dst_path"] == "Code/svc/Cargo.toml"
    assert cloud_rows["incoming/svc/src/main.rs"]["dst_path"] == "Code/svc/src/main.rs"
    assert cloud_rows["incoming/photoset/.keepone-bundle"]["dst_path"] == (
        "Archives/Shoot 2025/.keepone-bundle"
    )
    assert cloud_rows["incoming/photoset/raw.dng"]["dst_path"] == "Archives/Shoot 2025/raw.dng"


def test_cli_empty_bundle_override_is_idempotent_after_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    rules = tmp_path / "rules.toml"
    plan1 = tmp_path / "plan1.csv"
    plan2 = tmp_path / "plan2.csv"

    rules.write_text(
        """
[[override]]
match = ["Client Intake"]
to = "Archive/Projects/{atomic_name}"
""",
        encoding="utf-8",
    )

    write(master, "Client Intake/Acme/.keepone-bundle", b"")
    write(master, "Client Intake/Acme/docs/brief.pdf", b"acme brief contents")

    def run(*args: str) -> int:
        return main(["--catalog", db, *args])

    assert run("add-store", "master", str(master), "--provider", "ssd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    capsys.readouterr()

    assert run("organize", "plan", "--rules", str(rules), "--out", str(plan1)) == 0
    rows1 = {r["src_path"]: r for r in _read_csv(plan1)}
    assert rows1["Client Intake/Acme/.keepone-bundle"]["action"] == ACTION_MOVE
    assert rows1["Client Intake/Acme/.keepone-bundle"]["dst_path"] == (
        "Archive/Projects/Acme/.keepone-bundle"
    )
    assert rows1["Client Intake/Acme/docs/brief.pdf"]["dst_path"] == (
        "Archive/Projects/Acme/docs/brief.pdf"
    )

    assert run("organize", "apply", str(plan1)) == 0
    capsys.readouterr()

    # On the second run, "Client Intake" is gone from the current folder path, so the
    # empty .keepone-bundle must match via its hashed file's Known Path prefixes.
    assert run("organize", "plan", "--rules", str(rules), "--out", str(plan2)) == 0
    rows2 = {r["src_path"]: r for r in _read_csv(plan2)}
    assert rows2["Archive/Projects/Acme/.keepone-bundle"]["action"] == ACTION_KEEP
    assert rows2["Archive/Projects/Acme/.keepone-bundle"]["dst_path"] == (
        "Archive/Projects/Acme/.keepone-bundle"
    )
    assert rows2["Archive/Projects/Acme/docs/brief.pdf"]["action"] == ACTION_KEEP
    assert rows2["Archive/Projects/Acme/docs/brief.pdf"]["dst_path"] == (
        "Archive/Projects/Acme/docs/brief.pdf"
    )


def test_empty_bundle_override_precedence_respects_rules_order_on_rerun(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Hardening A1/B1: rules.toml order must win over current-path match on re-run."""
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    rules = tmp_path / "rules.toml"
    plan1 = tmp_path / "plan1.csv"
    plan2 = tmp_path / "plan2.csv"

    rules.write_text(
        """
[[override]]
match = ["Client Intake"]
to = "Archive/Projects/{atomic_name}"

[[override]]
match = ["Archive"]
to = "WrongArchive/{atomic_name}"
""",
        encoding="utf-8",
    )

    write(master, "Client Intake/Acme/.keepone-bundle", b"")
    write(master, "Client Intake/Acme/brief.pdf", b"acme brief contents")

    def run(*args: str) -> int:
        return main(["--catalog", db, *args])

    assert run("add-store", "master", str(master), "--provider", "ssd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("organize", "plan", "--rules", str(rules), "--out", str(plan1)) == 0
    assert run("organize", "apply", str(plan1)) == 0
    capsys.readouterr()

    assert run("organize", "plan", "--rules", str(rules), "--out", str(plan2)) == 0
    rows2 = {r["src_path"]: r for r in _read_csv(plan2)}
    assert rows2["Archive/Projects/Acme/.keepone-bundle"]["action"] == ACTION_KEEP
    assert rows2["Archive/Projects/Acme/.keepone-bundle"]["dst_path"] == (
        "Archive/Projects/Acme/.keepone-bundle"
    )
    assert rows2["Archive/Projects/Acme/brief.pdf"]["action"] == ACTION_KEEP
    assert rows2["Archive/Projects/Acme/brief.pdf"]["dst_path"] == (
        "Archive/Projects/Acme/brief.pdf"
    )


def test_empty_bundle_ignores_empty_and_conflict_known_paths_and_tag_overrides(
    tmp_path: Path,
) -> None:
    """Hardening T2/T4: empty files, hash-conflict files, and tag-gated overrides cannot hijack bundles."""
    master = tmp_path / "master"
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["Client Intake"]
tags = { topic = "Secret" }
to = "TagHijacked/{atomic_name}"

[[override]]
match = ["Client Intake"]
to = "PathHijacked/{atomic_name}"
""",
        encoding="utf-8",
    )

    with Catalog(tmp_path / "cat.db") as cat:
        write(master, "Inbox/PackA/.keepone-bundle", b"")
        write(master, "Inbox/PackB/.keepone-bundle", b"")
        st = cat.add_store("master", str(master), provider="ssd", priority=100)
        # Bundle 1: only has a 0-byte hashed file + a hash-conflict file whose Known Paths match override[2].
        cat.upsert_file(st.id, "Inbox/PackA/.keepone-bundle", 0, 1.0, hashes={"sha256": "e3b0c442"})
        cat.upsert_file(
            st.id, "Inbox/PackA/conflict.bin", 50, 1.0, hashes={"sha256": "s1", "md5": "m_shared"}
        )
        cat.upsert_file(
            st.id, "Other/conflict2.bin", 50, 1.0, hashes={"sha256": "s2", "md5": "m_shared"}
        )
        cat.record_known_path("sha256:e3b0c442", "ssd", "Client Intake/X/.keepone-bundle", 1.0)
        cat.record_known_path("sha256:s1", "ssd", "Client Intake/X/conflict.bin", 1.0)

        # Bundle 2: real hashed file with Known Path matching override[1] (tag-gated) and override[2] (path-only).
        cat.upsert_file(st.id, "Inbox/PackB/.keepone-bundle", 0, 1.0)
        cat.upsert_file(st.id, "Inbox/PackB/doc.pdf", 100, 1.0, hashes={"sha256": "s_real"})
        cat.record_known_path("sha256:s_real", "ssd", "Client Intake/PackB/doc.pdf", 1.0)
        cat.commit()

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        # PackA must NOT be hijacked by empty-file or conflict-file Known Paths -> falls through to default Bundles/.
        assert by_src["Inbox/PackA/conflict.bin"].dst_path == "Bundles/PackA/conflict.bin"
        # PackB must skip tag-gated override[1] ("TagHijacked") and match path-only override[2] ("PathHijacked").
        assert by_src["Inbox/PackB/doc.pdf"].dst_path == "PathHijacked/PackB/doc.pdf"
