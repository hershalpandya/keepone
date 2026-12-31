"""Behavioral tests for .xmp Sidecar detection, inheritance, and collisions (#29)."""

from __future__ import annotations

import time
from pathlib import Path

from keepone.catalog import Catalog
from keepone.organize import (
    ACTION_KEEP,
    ACTION_MOVE,
    ACTION_REVIEW,
    ACTION_SKIP,
    REVIEW_FOLDER,
    SIDECAR_REASON_PREFIX,
    SIDECAR_RULE,
    build_organize_plan,
    derive_sidecar_dst,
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


def _tag_media(
    cat: Catalog,
    sha256: str,
    kind: str,
    year: str,
    month: str = "06",
) -> None:
    key = f"sha256:{sha256}"
    _put_tag(cat, key, "kind", kind)
    _put_tag(cat, key, "year", year)
    _put_tag(cat, key, "month", month)


# ---------------------------------------------------------------------------
# Pure helper & constants
# ---------------------------------------------------------------------------


def test_derive_sidecar_dst_full_and_stem_styles() -> None:
    # Full style preserves parent_dst's full filename and original xmp casing.
    assert (
        derive_sidecar_dst(
            "Photos/2024/06/IMG_1234 (2).jpg",
            "inbox/IMG_1234.jpg.xmp",
            "inbox/IMG_1234.jpg",
        )
        == "Photos/2024/06/IMG_1234 (2).jpg.xmp"
    )
    assert (
        derive_sidecar_dst(
            "Photos/2024/06/IMG_1234.JPG",
            "inbox/IMG_1234.jpg.XMP",
            "inbox/IMG_1234.JPG",
        )
        == "Photos/2024/06/IMG_1234.JPG.XMP"
    )
    # Stem style replaces parent_dst's extension with original xmp casing.
    assert (
        derive_sidecar_dst(
            "Photos/2024/06/IMG_1234 (2).jpg",
            "inbox/IMG_1234.xmp",
            "inbox/IMG_1234.jpg",
        )
        == "Photos/2024/06/IMG_1234 (2).xmp"
    )
    assert (
        derive_sidecar_dst(
            "IMG_1234.JPG",
            "IMG_1234.XMP",
            "IMG_1234.JPG",
        )
        == "IMG_1234.XMP"
    )


# ---------------------------------------------------------------------------
# Sidecar binding for photo & video (full and stem, case-insensitive)
# ---------------------------------------------------------------------------


def test_full_and_stem_sidecars_move_with_photo_and_video(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "inbox/IMG_1001.jpg", sha256="p1")
        _add_file(cat, "master", "inbox/IMG_1001.jpg.xmp", sha256="x1")
        _add_file(cat, "master", "inbox/CLIP_2002.mp4", sha256="v1")
        _add_file(cat, "master", "inbox/CLIP_2002.mp4.xmp", sha256="x2")
        _add_file(cat, "master", "inbox/IMG_3003.JPG", sha256="p2")
        _add_file(cat, "master", "inbox/IMG_3003.XMP", sha256="x3")
        _add_file(cat, "master", "inbox/CLIP_4004.MOV", sha256="v2")
        _add_file(cat, "master", "inbox/CLIP_4004.xmp", sha256="x4")

        _tag_media(cat, "p1", "photo", "2024", "06")
        _tag_media(cat, "v1", "video", "2024", "07")
        _tag_media(cat, "p2", "photo", "2023", "01")
        _tag_media(cat, "v2", "video", "2023", "02")
        _add_file(cat, "master", "inbox/heat.mkv", sha256="m1")
        _add_file(cat, "master", "inbox/heat.xmp", sha256="x5")
        _tag_media(cat, "m1", "video", "1995")
        _put_tag(cat, "sha256:m1", "video_type", "movie")
        _put_tag(cat, "sha256:m1", "title", "Heat")

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["inbox/IMG_1001.jpg.xmp"].action == ACTION_MOVE
        assert by_src["inbox/IMG_1001.jpg.xmp"].dst_path == "Photos/2024/2024-06/IMG_1001.jpg.xmp"
        assert by_src["inbox/IMG_1001.jpg.xmp"].rule == SIDECAR_RULE
        assert by_src["inbox/IMG_1001.jpg.xmp"].reason == (
            f"{SIDECAR_REASON_PREFIX}inbox/IMG_1001.jpg"
        )

        assert by_src["inbox/CLIP_2002.mp4.xmp"].action == ACTION_MOVE
        assert by_src["inbox/CLIP_2002.mp4.xmp"].dst_path == (
            "Videos/Home/2024/2024-07/CLIP_2002.mp4.xmp"
        )
        assert by_src["inbox/CLIP_2002.mp4.xmp"].rule == SIDECAR_RULE
        assert by_src["inbox/CLIP_2002.mp4.xmp"].reason == (
            f"{SIDECAR_REASON_PREFIX}inbox/CLIP_2002.mp4"
        )

        assert by_src["inbox/IMG_3003.XMP"].action == ACTION_MOVE
        assert by_src["inbox/IMG_3003.XMP"].dst_path == "Photos/2023/2023-01/IMG_3003.XMP"
        assert by_src["inbox/IMG_3003.XMP"].rule == SIDECAR_RULE
        assert by_src["inbox/IMG_3003.XMP"].reason == (
            f"{SIDECAR_REASON_PREFIX}inbox/IMG_3003.JPG"
        )

        assert by_src["inbox/CLIP_4004.xmp"].action == ACTION_MOVE
        assert by_src["inbox/CLIP_4004.xmp"].dst_path == (
            "Videos/Home/2023/2023-02/CLIP_4004.xmp"
        )
        assert by_src["inbox/CLIP_4004.xmp"].rule == SIDECAR_RULE
        assert by_src["inbox/CLIP_4004.xmp"].reason == (
            f"{SIDECAR_REASON_PREFIX}inbox/CLIP_4004.MOV"
        )

        assert by_src["inbox/heat.mkv"].dst_path == "Videos/Movies/Heat (1995)/heat.mkv"
        assert by_src["inbox/heat.xmp"].dst_path == "Videos/Movies/Heat (1995)/heat.xmp"


def test_full_match_preferred_over_stem_match(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "inbox/IMG_1234.CR2", sha256="raw1")
        _add_file(cat, "master", "inbox/IMG_1234.JPG", sha256="jpg1")
        _add_file(cat, "master", "inbox/IMG_1234.JPG.xmp", sha256=None)

        _tag_media(cat, "raw1", "photo", "2024", "01")
        _tag_media(cat, "jpg1", "photo", "2024", "02")

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        xmp_row = by_src["inbox/IMG_1234.JPG.xmp"]
        assert xmp_row.action == ACTION_MOVE
        assert xmp_row.dst_path == "Photos/2024/2024-02/IMG_1234.JPG.xmp"
        assert xmp_row.reason == f"{SIDECAR_REASON_PREFIX}inbox/IMG_1234.JPG"


def test_sidecar_inherits_keep_and_review_actions(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        # Already organized -> keep
        _add_file(cat, "master", "Photos/2024/2024-06/KEEP.jpg", sha256="k1")
        _add_file(cat, "master", "Photos/2024/2024-06/KEEP.jpg.xmp", sha256=None)
        _tag_media(cat, "k1", "photo", "2024", "06")

        # Parent missing tags -> review
        _add_file(cat, "master", "inbox/REV.jpg", sha256="r1")
        _add_file(cat, "master", "inbox/REV.xmp", sha256=None)

        # Moving file attempting to collide with a kept sidecar path
        _add_file(cat, "master", "other/KEEP.jpg.xmp", sha256="m1")
        _put_tag(cat, "sha256:m1", "kind", "document")
        rules = tmp_path / "rules.toml"
        rules.write_text(
            """
[[override]]
match = ["other"]
to = "Photos/2024/2024-06"
""",
            encoding="utf-8",
        )

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        keep_xmp = by_src["Photos/2024/2024-06/KEEP.jpg.xmp"]
        assert keep_xmp.action == ACTION_KEEP
        assert keep_xmp.dst_path == "Photos/2024/2024-06/KEEP.jpg.xmp"
        assert keep_xmp.rule == SIDECAR_RULE

        rev_xmp = by_src["inbox/REV.xmp"]
        assert rev_xmp.action == ACTION_REVIEW
        assert rev_xmp.dst_path == f"{REVIEW_FOLDER}/inbox/REV.xmp"
        assert rev_xmp.rule == SIDECAR_RULE
        assert rev_xmp.reason == f"{SIDECAR_REASON_PREFIX}inbox/REV.jpg"

        mover = by_src["other/KEEP.jpg.xmp"]
        assert mover.action == ACTION_MOVE
        assert mover.dst_path == "Photos/2024/2024-06/KEEP.jpg (2).xmp"
        assert "collision resolved" in mover.reason


def test_sidecar_inherits_parent_collision_suffix(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "a/IMG_1234.jpg", sha256="p1")
        _add_file(cat, "master", "b/IMG_1234.jpg", sha256="p2")
        _add_file(cat, "master", "b/IMG_1234.jpg.xmp", sha256=None)
        _add_file(cat, "master", "b/IMG_1234.xmp", sha256=None)

        _tag_media(cat, "p1", "photo", "2024", "06")
        _tag_media(cat, "p2", "photo", "2024", "06")

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["b/IMG_1234.jpg"].dst_path == "Photos/2024/2024-06/IMG_1234 (2).jpg"
        assert by_src["b/IMG_1234.jpg.xmp"].dst_path == "Photos/2024/2024-06/IMG_1234 (2).jpg.xmp"
        assert by_src["b/IMG_1234.xmp"].dst_path == "Photos/2024/2024-06/IMG_1234 (2).xmp"


def test_sidecar_excluded_from_standalone_override_and_layout_rules(tmp_path: Path) -> None:
    rules = tmp_path / "override_rules.toml"
    rules.write_text(
        """
[[override]]
match = ["camera"]
to = "OverrideOnly"
""",
        encoding="utf-8",
    )
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "camera/IMG_1.jpg", sha256="p1")
        _add_file(cat, "master", "camera/IMG_1.jpg.xmp", sha256="x1")

        _tag_media(cat, "p1", "photo", "2024", "08")
        # Give sidecar its own unrelated tags that would route to Documents/ if treated standalone.
        _put_tag(cat, "sha256:x1", "kind", "document")
        _put_tag(cat, "sha256:x1", "topic", "Notes")
        _put_tag(cat, "sha256:x1", "year", "2020")

        # Parent matches override -> both go to OverrideOnly
        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}
        assert by_src["camera/IMG_1.jpg"].dst_path == "OverrideOnly/IMG_1.jpg"
        assert by_src["camera/IMG_1.jpg.xmp"].dst_path == "OverrideOnly/IMG_1.jpg.xmp"
        assert by_src["camera/IMG_1.jpg.xmp"].rule == SIDECAR_RULE

        # Without override, sidecar ignores its own document tags and follows photo layout.
        plan_default = build_organize_plan(cat)
        by_src_default = {r.src_path: r for r in plan_default.rows}
        assert by_src_default["camera/IMG_1.jpg.xmp"].dst_path == (
            "Photos/2024/2024-08/IMG_1.jpg.xmp"
        )
        assert by_src_default["camera/IMG_1.jpg.xmp"].rule == SIDECAR_RULE


def test_unhashed_sidecar_binds_to_parent_instead_of_review_unhashed(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "inbox/IMG_9.jpg", sha256="p9")
        _add_file(cat, "master", "inbox/IMG_9.xmp", sha256=None)
        _tag_media(cat, "p9", "photo", "2025", "03")

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        xmp = by_src["inbox/IMG_9.xmp"]
        assert xmp.action == ACTION_MOVE
        assert xmp.dst_path == "Photos/2025/2025-03/IMG_9.xmp"
        assert xmp.rule == SIDECAR_RULE
        assert "unhashed" not in xmp.reason


def test_orphaned_xmp_falls_through_to_normal_rules(tmp_path: Path) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["orphans"]
to = "OrphanBucket"
""",
        encoding="utf-8",
    )
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "alone/lonely.xmp", sha256=None)
        _add_file(cat, "master", "docs/report.pdf", sha256="d1")
        _add_file(cat, "master", "docs/report.pdf.xmp", sha256=None)
        _add_file(cat, "master", "docs/notes.txt", sha256="d2")
        _add_file(cat, "master", "docs/notes.xmp", sha256=None)
        _add_file(cat, "master", "orphans/stray.xmp", sha256=None)

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        for rel in ("alone/lonely.xmp", "docs/report.pdf.xmp", "docs/notes.xmp"):
            row = by_src[rel]
            assert row.action == ACTION_REVIEW
            assert row.rule == ""
            assert row.reason == "unhashed"

        stray = by_src["orphans/stray.xmp"]
        assert stray.action == ACTION_MOVE
        assert stray.dst_path == "OrphanBucket/stray.xmp"
        assert stray.rule != SIDECAR_RULE


def test_cloud_native_doc_never_acts_as_parent_or_sidecar(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "cloud/IMG_1.jpg", size=-1, sha256=None)
        _add_file(cat, "master", "cloud/IMG_1.xmp", size=100, sha256=None)
        _add_file(cat, "master", "cloud/IMG_2.jpg", size=100, sha256="p2")
        _add_file(cat, "master", "cloud/IMG_2.xmp", size=-1, sha256=None)
        _tag_media(cat, "p2", "photo", "2024", "05")

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["cloud/IMG_1.jpg"].action == ACTION_SKIP
        assert by_src["cloud/IMG_1.xmp"].action == ACTION_REVIEW
        assert by_src["cloud/IMG_1.xmp"].rule == ""
        assert by_src["cloud/IMG_1.xmp"].reason == "unhashed"

        assert by_src["cloud/IMG_2.jpg"].action == ACTION_MOVE
        assert by_src["cloud/IMG_2.xmp"].action == ACTION_SKIP
        assert by_src["cloud/IMG_2.xmp"].rule == ""


def test_sidecar_collision_between_different_extension_parents(tmp_path: Path) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[[override]]
match = ["dir_a", "dir_b"]
to = "Shared"
""",
        encoding="utf-8",
    )
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "dir_a/IMG_1234.jpg", sha256="p1")
        _add_file(cat, "master", "dir_a/IMG_1234.xmp", sha256=None)
        _add_file(cat, "master", "dir_b/IMG_1234.mov", sha256="v1")
        _add_file(cat, "master", "dir_b/IMG_1234.xmp", sha256=None)

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["dir_a/IMG_1234.jpg"].dst_path == "Shared/IMG_1234.jpg"
        # The video is numbered with its Sidecar: "IMG_1234 (2).xmp" beside a plain
        # "IMG_1234.mov" would no longer belong to it.
        assert by_src["dir_b/IMG_1234.mov"].dst_path == "Shared/IMG_1234 (2).mov"
        assert by_src["dir_a/IMG_1234.xmp"].dst_path == "Shared/IMG_1234.xmp"
        assert by_src["dir_b/IMG_1234.xmp"].dst_path == "Shared/IMG_1234 (2).xmp"
        assert "collision resolved" in by_src["dir_b/IMG_1234.mov"].reason


def test_raw_jpeg_pair_binds_stem_sidecar_deterministically(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "shoot/IMG_1234.JPG", sha256="jpg1")
        _add_file(cat, "master", "shoot/IMG_1234.CR2", sha256="raw1")
        _add_file(cat, "master", "shoot/IMG_1234.xmp", sha256=None)

        _tag_media(cat, "raw1", "photo", "2024", "03")
        _tag_media(cat, "jpg1", "photo", "2024", "04")

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        # Sorted (rel_path, file_id) puts IMG_1234.CR2 before IMG_1234.JPG.
        xmp = by_src["shoot/IMG_1234.xmp"]
        assert xmp.action == ACTION_MOVE
        assert xmp.dst_path == "Photos/2024/2024-03/IMG_1234.xmp"
        assert xmp.rule == SIDECAR_RULE
        assert xmp.reason == f"{SIDECAR_REASON_PREFIX}shoot/IMG_1234.CR2"


def test_photo_and_xmp_inside_atomic_folder_move_with_folder(tmp_path: Path) -> None:
    master_root = tmp_path / "master"
    bundle_dir = master_root / "inbox" / "shoot_bundle"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / ".keepone-bundle").write_text("", encoding="utf-8")

    cat = Catalog(tmp_path / "catalog.db")
    try:
        cat.add_store("master", str(master_root), provider="ssd", priority=100)
        _add_file(cat, "master", "inbox/shoot_bundle/.keepone-bundle", sha256=None)
        _add_file(cat, "master", "inbox/shoot_bundle/IMG_1.jpg", sha256="p1")
        _add_file(cat, "master", "inbox/shoot_bundle/IMG_1.jpg.xmp", sha256=None)
        _tag_media(cat, "p1", "photo", "2024", "09")

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["inbox/shoot_bundle/IMG_1.jpg"].dst_path == (
            "Bundles/shoot_bundle/IMG_1.jpg"
        )
        assert by_src["inbox/shoot_bundle/IMG_1.jpg"].rule == "atomic.bundle"
        assert by_src["inbox/shoot_bundle/IMG_1.jpg.xmp"].dst_path == (
            "Bundles/shoot_bundle/IMG_1.jpg.xmp"
        )
        assert by_src["inbox/shoot_bundle/IMG_1.jpg.xmp"].rule == "atomic.bundle"
    finally:
        cat.close()
