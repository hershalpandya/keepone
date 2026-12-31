"""Behavioral tests for the read-only organiser planner (#25)."""

from __future__ import annotations

import csv
import time
from pathlib import Path

import pytest

from keepone.catalog import Catalog
from keepone.organize import (
    ORGANIZE_PLAN_FIELDS,
    build_organize_plan,
    read_organize_plan,
    resolve_organize_store,
    write_organize_plan,
)
from keepone.organize_rules import (
    DEFAULT_LAYOUT,
    load_organize_rules,
    parse_organize_rules_toml,
    parse_template,
    sanitize_filename,
    sanitize_segment,
    sanitize_subpath,
)


def _make_catalog(tmp_path: Path, *, with_master: bool = True) -> Catalog:
    cat = Catalog(tmp_path / "catalog.db")
    if with_master:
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


# ---------------------------------------------------------------------------
# Master store resolution
# ---------------------------------------------------------------------------


def test_resolve_organize_store_defaults_to_highest_priority_master(tmp_path: Path) -> None:
    with _make_catalog(tmp_path, with_master=False) as cat:
        cat.add_store("ssd1", str(tmp_path / "ssd1"), priority=10)
        cat.add_store("master1", str(tmp_path / "m1"), priority=100)
        cat.add_store("master2", str(tmp_path / "m2"), priority=150)

        assert resolve_organize_store(cat).name == "master2"
        assert resolve_organize_store(cat, "ssd1").name == "ssd1"

        with pytest.raises(ValueError, match="unknown store"):
            resolve_organize_store(cat, "nonexistent")


def test_resolve_organize_store_raises_without_master(tmp_path: Path) -> None:
    with _make_catalog(tmp_path, with_master=False) as cat:
        cat.add_store("ssd1", str(tmp_path / "ssd1"), priority=50)
        with pytest.raises(ValueError, match="priority >= 100"):
            resolve_organize_store(cat)


# ---------------------------------------------------------------------------
# rules.toml & [layout] parsing
# ---------------------------------------------------------------------------


def test_load_organize_rules_defaults_and_missing_explicit(tmp_path: Path) -> None:
    cfg = load_organize_rules(tmp_path / "missing.toml", required=False)
    assert cfg.layout == DEFAULT_LAYOUT
    assert not cfg.tag_rules
    assert set(DEFAULT_LAYOUT) == {
        "photo",
        "video",
        "video.movie",
        "video.tv",
        "music",
        "document.school",
        "document.job",
        "document.topic",
        "software",
        "code",
        "bundle",
    }

    with pytest.raises(FileNotFoundError):
        load_organize_rules(tmp_path / "missing.toml", required=True)


def test_parse_layout_nested_and_dotted_keys() -> None:
    toml_text = """
[layout]
photo = "Pics/{year}{ event?}"
"document.job" = "Work/{job}/{subpath?}"

[layout.document]
school = "Uni/{school}/{subpath?}"

[tags.school]
UCLA = ["UCLA", "Bruin"]
"""
    cfg = parse_organize_rules_toml(toml_text)
    assert cfg.layout["photo"] == "Pics/{year}{ event?}"
    assert cfg.layout["document.job"] == "Work/{job}/{subpath?}"
    assert cfg.layout["document.school"] == "Uni/{school}/{subpath?}"
    assert cfg.layout["document.topic"] == DEFAULT_LAYOUT["document.topic"]
    assert cfg.tag_rules.matches_text("UCLA")


@pytest.mark.parametrize(
    "bad_toml",
    [
        "[layout\nbroken",
        "[layout]\nphoto = 123\n",
        '[layout]\nphoto = ""\n',
        '[layout]\nphoto = "Photos/{year"\n',
        '[layout]\nphoto = "Photos/{year}}"\n',
        '[layout]\nphoto = "Photos/{}"\n',
        '[layout]\nphoto = "Photos/{123bad}"\n',
        '[layout]\nphoto = "Photos/{{year}}"\n',
        '[layout]\nphoto = "Photos/{ ({year})}"\n',
        "[layout.document]\nschool = ['not-a-string']\n",
    ],
)
def test_parse_organize_rules_rejects_invalid_inputs(bad_toml: str) -> None:
    with pytest.raises(ValueError):
        parse_organize_rules_toml(bad_toml)


# ---------------------------------------------------------------------------
# Template rendering & sanitisation
# ---------------------------------------------------------------------------


def test_template_optional_collapsing_and_rendering() -> None:
    photo_tpl = parse_template(DEFAULT_LAYOUT["photo"])
    assert photo_tpl.render({"year": "2023", "month": "05", "event": None}) == (
        "Photos/2023/2023-05",
        (),
    )
    assert photo_tpl.render({"year": "2023", "month": "05", "event": "Trip"}) == (
        "Photos/2023/2023-05 Trip",
        (),
    )

    music_tpl = parse_template(DEFAULT_LAYOUT["music"])
    assert music_tpl.render({"album_artist": "Artist", "album": "LP", "year": None}) == (
        "Music/Artist/LP",
        (),
    )
    assert music_tpl.render({"album_artist": "Artist", "album": "LP", "year": "1999"}) == (
        "Music/Artist/LP (1999)",
        (),
    )

    missing_dir, missing = photo_tpl.render({"year": None, "month": "05"})
    assert missing_dir is None
    assert missing == ("year",)

    nested_tpl = parse_template("Items/{pre-{name?}-post}/{subpath?}")
    assert nested_tpl.render({"name": "Alpha", "subpath": ""}) == ("Items/pre-Alpha-post", ())
    assert nested_tpl.render({"name": None, "subpath": None}) == ("Items", ())


def test_sanitization_cross_platform() -> None:
    assert sanitize_segment('CS:31/A*B?"<>|\x00\x7f') == "CS_31_A_B_____"
    assert sanitize_segment("  ..hidden..  ") == "hidden"
    assert sanitize_segment("..") == ""
    assert sanitize_segment(".") == ""
    assert sanitize_subpath("a/../b\\c:d/ /./e") == "a/b/c_d/e"
    assert sanitize_filename('bad:name*.pdf..') == "bad_name_.pdf"
    assert sanitize_filename("..") == "_"


# ---------------------------------------------------------------------------
# Exclusions, cloud-native skip, tags & Review Folder
# ---------------------------------------------------------------------------


def test_exclusions_cloud_docs_and_unhashed(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", ".keepone/state.json", sha256="aaa")
        _add_file(cat, "master", ".keepone-quarantine/old.jpg", sha256="bbb")
        _add_file(cat, "master", "Docs/Budget.gdoc", size=-1)
        _add_file(cat, "master", "Inbox/note.txt", sha256=None)

        plan = build_organize_plan(cat)
        assert not plan.has_tags

        by_src = {r.src_path: r for r in plan.rows}
        assert ".keepone/state.json" not in by_src
        assert ".keepone-quarantine/old.jpg" not in by_src

        assert by_src["Docs/Budget.gdoc"].action == "skip"
        assert by_src["Docs/Budget.gdoc"].dst_path == ""
        assert by_src["Docs/Budget.gdoc"].reason == "cloud-native doc"

        assert by_src["Inbox/note.txt"].action == "review"
        assert by_src["Inbox/note.txt"].dst_path == "_Review/Inbox/note.txt"
        assert by_src["Inbox/note.txt"].reason == "unhashed"


def test_origin_precedence_tombstones_and_ties(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        # manual beats rule/auto; tombstone hides auto/rule
        _add_file(cat, "master", "old/pic.jpg", sha256="h1")
        _put_tag(cat, "sha256:h1", "kind", "photo", origin="auto")
        _put_tag(cat, "sha256:h1", "year", "2020", origin="auto")
        _put_tag(cat, "sha256:h1", "year", "2021", origin="manual")
        _put_tag(cat, "sha256:h1", "month", "03", origin="auto")
        _put_tag(cat, "sha256:h1", "event", "Wrong", origin="rule", status="removed")

        # rule display casing beats auto when value_norm matches
        _add_file(cat, "master", "old/doc.pdf", sha256="h2")
        _put_tag(cat, "sha256:h2", "kind", "document", origin="auto")
        _put_tag(cat, "sha256:h2", "school", "ucla", origin="auto")
        _put_tag(cat, "sha256:h2", "school", "UCLA", origin="rule")

        # intra-facet tie on manual values -> _Review/
        _add_file(cat, "master", "old/tied.jpg", sha256="h3")
        _put_tag(cat, "sha256:h3", "kind", "photo", origin="auto")
        _put_tag(cat, "sha256:h3", "year", "2022", origin="manual")
        _put_tag(cat, "sha256:h3", "year", "2023", origin="manual")
        _put_tag(cat, "sha256:h3", "month", "01", origin="auto")

        # competing document categories -> _Review/
        _add_file(cat, "master", "old/both.pdf", sha256="h4")
        _put_tag(cat, "sha256:h4", "kind", "document", origin="auto")
        _put_tag(cat, "sha256:h4", "school", "UCLA", origin="rule")
        _put_tag(cat, "sha256:h4", "job", "Acme", origin="rule")

        # missing document category -> _Review/
        _add_file(cat, "master", "old/nocat.pdf", sha256="h5")
        _put_tag(cat, "sha256:h5", "kind", "document", origin="auto")

        # missing required placeholder -> _Review/
        _add_file(cat, "master", "old/nomonth.jpg", sha256="h6")
        _put_tag(cat, "sha256:h6", "kind", "photo", origin="auto")
        _put_tag(cat, "sha256:h6", "year", "2024", origin="auto")

        # unknown template kind -> _Review/
        _add_file(cat, "master", "old/arc.zip", sha256="h7")
        _put_tag(cat, "sha256:h7", "kind", "archive", origin="auto")

        plan = build_organize_plan(cat)
        assert plan.has_tags
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["old/pic.jpg"].action == "move"
        assert by_src["old/pic.jpg"].dst_path == "Photos/2021/2021-03/pic.jpg"
        assert by_src["old/pic.jpg"].rule == "photo"

        assert by_src["old/doc.pdf"].action == "move"
        assert by_src["old/doc.pdf"].dst_path == "Documents/School/UCLA/old/doc.pdf"
        assert by_src["old/doc.pdf"].rule == "document.school"

        assert by_src["old/tied.jpg"].action == "review"
        assert "ambiguous tag: year" in by_src["old/tied.jpg"].reason

        assert by_src["old/both.pdf"].action == "review"
        assert "competing document categories: school, job" in by_src["old/both.pdf"].reason

        assert by_src["old/nocat.pdf"].action == "review"
        assert "missing document category" in by_src["old/nocat.pdf"].reason

        assert by_src["old/nomonth.jpg"].action == "review"
        assert "month" in by_src["old/nomonth.jpg"].reason

        assert by_src["old/arc.zip"].action == "review"
        assert "no layout template for kind: archive" in by_src["old/arc.zip"].reason


# ---------------------------------------------------------------------------
# {subpath} trimming & _Review/ idempotency
# ---------------------------------------------------------------------------


def test_subpath_anchor_and_store_prefix_trimming(tmp_path: Path) -> None:
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text(
        """
[tags.school]
UCLA = ["UCLA", "Bruin"]

[tags.job]
Acme = ["Acme Corp"]
""",
        encoding="utf-8",
    )

    with _make_catalog(tmp_path) as cat:
        cat.add_store("laptop", str(tmp_path / "laptop"), priority=10)

        # Anchor match trims through matched segment
        _add_file(cat, "master", "laptop/Backups/UCLA/CS 31/hw1.pdf", sha256="s1")
        _put_tag(cat, "sha256:s1", "kind", "document", origin="auto")
        _put_tag(cat, "sha256:s1", "school", "UCLA", origin="rule")

        # Directly under anchor -> empty subpath
        _add_file(cat, "master", "UCLA/syllabus.pdf", sha256="s2")
        _put_tag(cat, "sha256:s2", "kind", "document", origin="auto")
        _put_tag(cat, "sha256:s2", "school", "UCLA", origin="rule")

        # No anchor match -> strips leading known store name
        _add_file(cat, "master", "laptop/TaxDocs/2023/w2.pdf", sha256="s3")
        _put_tag(cat, "sha256:s3", "kind", "document", origin="auto")
        _put_tag(cat, "sha256:s3", "topic", "Finance", origin="manual")
        _put_tag(cat, "sha256:s3", "year", "2023", origin="auto")

        # Re-run from _Review/_Review/... never nests and resolves once tagged
        _add_file(cat, "master", "_Review/_Review/UCLA/CS 32/proj.pdf", sha256="s4")
        _put_tag(cat, "sha256:s4", "kind", "document", origin="auto")
        _put_tag(cat, "sha256:s4", "school", "UCLA", origin="rule")

        # Already in _Review/ and still unresolved -> keep
        _add_file(cat, "master", "_Review/untagged.bin", sha256=None)

        plan = build_organize_plan(cat, rules_path=rules_file)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["laptop/Backups/UCLA/CS 31/hw1.pdf"].dst_path == (
            "Documents/School/UCLA/CS 31/hw1.pdf"
        )
        assert by_src["UCLA/syllabus.pdf"].dst_path == "Documents/School/UCLA/syllabus.pdf"
        assert by_src["laptop/TaxDocs/2023/w2.pdf"].dst_path == (
            "Documents/Personal/Finance/2023/TaxDocs/2023/w2.pdf"
        )
        assert by_src["_Review/_Review/UCLA/CS 32/proj.pdf"].dst_path == (
            "Documents/School/UCLA/CS 32/proj.pdf"
        )
        assert by_src["_Review/untagged.bin"].action == "keep"
        assert by_src["_Review/untagged.bin"].dst_path == "_Review/untagged.bin"


# ---------------------------------------------------------------------------
# Collision resolution, CSV writer & read-only guarantee
# ---------------------------------------------------------------------------


def test_collision_resolution_reserves_keep_first_and_is_deterministic(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        # Already organized file must keep its path
        _add_file(cat, "master", "Photos/2023/2023-05/img.jpg", sha256="c1")
        # Two incoming files collide on the same target (one with different case)
        _add_file(cat, "master", "a/img.jpg", sha256="c2")
        _add_file(cat, "master", "b/IMG.jpg", sha256="c3")

        for h in ("c1", "c2", "c3"):
            _put_tag(cat, f"sha256:{h}", "kind", "photo", origin="auto")
            _put_tag(cat, f"sha256:{h}", "year", "2023", origin="auto")
            _put_tag(cat, f"sha256:{h}", "month", "05", origin="auto")

        plan = build_organize_plan(cat)
        by_src = {r.src_path: r for r in plan.rows}

        assert by_src["Photos/2023/2023-05/img.jpg"].action == "keep"
        assert by_src["Photos/2023/2023-05/img.jpg"].dst_path == "Photos/2023/2023-05/img.jpg"
        assert by_src["a/img.jpg"].dst_path == "Photos/2023/2023-05/img (2).jpg"
        assert by_src["b/IMG.jpg"].dst_path == "Photos/2023/2023-05/IMG (3).jpg"

        out_csv = tmp_path / "organize.csv"
        write_organize_plan(plan, out_csv)
        with out_csv.open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            assert tuple(reader.fieldnames or ()) == ORGANIZE_PLAN_FIELDS
        loaded = read_organize_plan(out_csv)
        assert len(loaded) == 3


def test_build_organize_plan_is_read_only_and_handles_alias_keys(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "raw/song.mp3", sha256="sha-song", md5="md5-song")
        _put_tag(cat, "md5:md5-song", "kind", "music", origin="auto")
        _put_tag(cat, "md5:md5-song", "album_artist", "Band", origin="manual")
        _put_tag(cat, "md5:md5-song", "album", "Record", origin="manual")

        before_tags = list(
            cat.db.execute("SELECT content_key, facet, value, origin, status FROM tags")
        )
        plan = build_organize_plan(cat)
        after_tags = list(
            cat.db.execute("SELECT content_key, facet, value, origin, status FROM tags")
        )

        # No DB mutation (content_key stays md5:md5-song, not rewritten)
        assert before_tags == after_tags
        assert plan.rows[0].action == "move"
        assert plan.rows[0].dst_path == "Music/Band/Record/song.mp3"


def test_document_subpath_uses_known_path_anchor_on_template_edit(tmp_path: Path) -> None:
    with _make_catalog(tmp_path) as cat:
        other_root = tmp_path / "other"
        other_root.mkdir()
        cat.add_store("other", str(other_root), provider="hdd", priority=50)

        rules = tmp_path / "rules.toml"
        rules.write_text(
            """
[layout]
"document.school" = "Study/{school}/{subpath?}"

[tags.school]
UCLA = ["ucla"]
""",
            encoding="utf-8",
        )

        # Already moved under an old template whose path no longer contains the "UCLA" anchor.
        _add_file(cat, "master", "OldLibrary/CS 32/hw1.pdf", sha256="11" * 32)
        _put_tag(cat, f"sha256:{'11' * 32}", "kind", "document", origin="manual")
        _put_tag(cat, f"sha256:{'11' * 32}", "school", "UCLA", origin="manual")

        # Known Path on "other" has different subpath; Known Path on "master" must win.
        cat.record_known_path(
            f"sha256:{'11' * 32}", "other", "Backup/UCLA/WrongDept/hw1.pdf", mtime=1_700_000_000.0
        )
        cat.record_known_path(
            f"sha256:{'11' * 32}", "master", "Inbox/UCLA/CS 32/hw1.pdf", mtime=1_700_000_000.0
        )
        cat.commit()

        plan = build_organize_plan(cat, rules_path=rules)
        by_src = {r.src_path: r for r in plan.rows}
        row = by_src["OldLibrary/CS 32/hw1.pdf"]
        assert row.action == "move"
        assert row.dst_path == "Study/UCLA/CS 32/hw1.pdf"
        assert row.rule == "document.school"


# ---------------------------------------------------------------------------
# Video dispatch by video_type
# ---------------------------------------------------------------------------

_MOVIE = (("video_type", "movie"), ("title", "Heat"), ("year", "1995"))
_TV = (("video_type", "tv"), ("show", "Lost"), ("season", "02"))
_DATED = (("year", "2019"), ("month", "07"))


@pytest.mark.parametrize(
    ("tags", "rules_toml", "rule", "expected"),
    [
        (_MOVIE, "", "video.movie", "Videos/Movies/Heat (1995)"),
        (_TV, "", "video.tv", "Videos/TV/Lost/Season 02"),
        ((("video_type", "Home"), *_DATED), "", "video", "Videos/Home/2019/2019-07"),
        (_DATED, "", "video", "Videos/Home/2019/2019-07"),
        (
            _DATED,
            '[layout.video]\nhome = "Family/{year}"\n',
            "video.home",
            "Family/2019",
        ),
        (
            _MOVIE,
            '[layout.video]\nmovie = "Films/{title}"\n',
            "video.movie",
            "Films/Heat",
        ),
        (_TV, '[layout]\n"video.tv" = "Series/{show}"\n', "video.tv", "Series/Lost"),
        (
            (("video_type", "Concert"), ("year", "2019")),
            '[layout.video]\nconcert = "Concerts/{year}"\n',
            "video.concert",
            "Concerts/2019",
        ),
        (
            _MOVIE,
            '[[override]]\ntags = { video_type = "movie" }\nto = "Kids/{title}"\n',
            "override[1]",
            "Kids/Heat",
        ),
    ],
)
def test_video_destination_follows_video_type(
    tmp_path: Path,
    tags: tuple[tuple[str, str], ...],
    rules_toml: str,
    rule: str,
    expected: str,
) -> None:
    rules = tmp_path / "rules.toml"
    rules.write_text(rules_toml, encoding="utf-8")
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "in/clip.mkv", sha256="v1")
        _put_tag(cat, "sha256:v1", "kind", "video")
        for facet, value in tags:
            _put_tag(cat, "sha256:v1", facet, value)

        (row,) = build_organize_plan(cat, rules_path=rules).rows

        assert (row.action, row.rule, row.dst_path) == ("move", rule, f"{expected}/clip.mkv")


@pytest.mark.parametrize(
    ("tags", "reason"),
    [
        (
            (*_MOVIE, ("video_type", "tv")),
            "ambiguous tag: video_type (movie, tv)",
        ),
        ((("video_type", "Concert"), *_DATED), "no layout template for video_type: Concert"),
        ((("video_type", "movie"), ("year", "1995")), "missing required tag(s): title"),
        ((("video_type", "movie"), ("title", "Heat")), "missing required tag(s): year"),
        ((("video_type", "tv"), ("season", "02")), "missing required tag(s): show"),
        ((("video_type", "tv"), ("show", "Lost")), "missing required tag(s): season"),
    ],
)
def test_unplaceable_video_goes_to_review_with_original_path(
    tmp_path: Path, tags: tuple[tuple[str, str], ...], reason: str
) -> None:
    with _make_catalog(tmp_path) as cat:
        _add_file(cat, "master", "in/clip.mkv", sha256="v1")
        _put_tag(cat, "sha256:v1", "kind", "video")
        for facet, value in tags:
            _put_tag(cat, "sha256:v1", facet, value)

        (row,) = build_organize_plan(cat).rows

        assert (row.action, row.dst_path, row.reason) == ("review", "_Review/in/clip.mkv", reason)


# ---------------------------------------------------------------------------
# Hostile and over-long tag values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hostile",
    ["a/b\\c", "..", "../../x", "..\\..\\x", "/etc/passwd", "a\x00\n\x1fb", "...", "\x01\x02", "漢" * 200],
)
def test_hostile_tag_values_cannot_escape_or_overflow_a_folder(
    tmp_path: Path, hostile: str
) -> None:
    # facet -> (tags of the file, top folder, path parts including the file name)
    cases: dict[str, tuple[tuple[tuple[str, str], ...], str, int]] = {
        "title": (_MOVIE, "Videos/Movies/", 4),
        "show": (_TV, "Videos/TV/", 5),
        "season": (_TV, "Videos/TV/", 5),
        "album_artist": ((("album_artist", "Band"), ("album", "LP")), "Music/", 4),
        "album": ((("album_artist", "Band"), ("album", "LP")), "Music/", 4),
    }
    with _make_catalog(tmp_path) as cat:
        for facet, (tags, _top, _depth) in cases.items():
            _add_file(cat, "master", f"in/{facet}.bin", sha256=facet)
            kind = "music" if facet.startswith("album") else "video"
            _put_tag(cat, f"sha256:{facet}", "kind", kind)
            for name, value in {**dict(tags), facet: hostile}.items():
                _put_tag(cat, f"sha256:{facet}", name, value)

        by_src = {r.src_path: r for r in build_organize_plan(cat).rows}

        for facet, (_tags, top, depth) in cases.items():
            row = by_src[f"in/{facet}.bin"]
            if row.action == "review":
                assert row.reason == f"missing required tag(s): {facet}"
                assert row.dst_path == f"_Review/in/{facet}.bin"
                continue
            parts = row.dst_path.split("/")
            assert row.dst_path.startswith(top)
            assert len(parts) == depth
            assert not {"", ".", ".."} & set(parts)
            assert "\\" not in row.dst_path
            assert all(len(p.encode("utf-8")) <= 255 for p in parts)


@pytest.mark.parametrize(
    ("title", "folder"),
    [
        ("漢" * 200, "漢" * 66),
        ("a" * 198 + " . tail", "a" * 198),
        ("a" * 200, "a" * 200),
    ],
)
def test_long_placeholder_value_is_cut_to_200_bytes(title: str, folder: str) -> None:
    assert parse_template("{title} (x)").render({"title": title}) == (f"{folder} (x)", ())


def test_a_long_atomic_folder_name_is_not_cut() -> None:
    name = "漢" * 80  # 240 bytes: an existing folder can be called this
    assert parse_template("Code/{atomic_name}").render({"atomic_name": name}) == (f"Code/{name}", ())
