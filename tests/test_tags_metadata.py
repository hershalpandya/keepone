"""``tags auto`` Tier 0: Tags projected from cached Media Metadata."""

import json
import subprocess
from datetime import UTC, datetime

import pytest

from keepone.catalog import Catalog
from keepone.metadata import MediaMetadata, save_metadata
from keepone.organize import build_organize_plan
from keepone.tags import add_tags, export_tags, find_items, import_tags, remove_tags, show_tags
from keepone.tags_auto import auto_tag

MTIME = datetime(2021, 6, 15, 12, tzinfo=UTC).timestamp()
DATED = "2019/2019-03 Trip/IMG_20180102.jpg"  # mtime 2021, folder 2019, name 2018


def _add(catalog, rel_path, store="ssd", size=10, **hashes):
    """Insert a file row on a Store whose root does not exist."""
    if store not in {s.name for s in catalog.stores()}:
        catalog.add_store(store, f"/nonexistent/{store}", provider="ssd", priority=1)
    catalog.upsert_file(catalog.store(store).id, rel_path, size, MTIME, hashes=hashes)


def _cache(catalog, content_key="sha256:a", *, exif_checked=1, **values):
    save_metadata(catalog, MediaMetadata(content_key, exif_checked=exif_checked, **values))
    catalog.commit()


def _auto(catalog, **kwargs):
    return auto_tag(catalog, current_year=2026, **kwargs)


def _tags(catalog, target="sha256:a"):
    out: dict[str, list[str]] = {}
    for t in show_tags(catalog, target)[0].tags:
        out.setdefault(t.facet, []).append(f"{t.value} ({t.origin})")
    return out


def _date(catalog):
    tags = _tags(catalog)
    return tags.get("year"), tags.get("month")


def test_capture_date_is_a_tier_above_the_path_and_mtime(catalog):
    _add(catalog, DATED, sha256="a")
    by_name = (["2018 (auto)"], ["01 (auto)"])

    _auto(catalog)
    assert _date(catalog) == by_name
    _cache(catalog, taken_year=2015, taken_month=7)
    _auto(catalog)
    assert _date(catalog) == (["2015 (auto)"], ["07 (auto)"])
    _cache(catalog, taken_year=2015)  # no month is borrowed from a lower tier
    _auto(catalog)
    assert _date(catalog) == (["2015 (auto)"], None)
    for bad_year in (1969, 2028):
        _cache(catalog, taken_year=bad_year, taken_month=7)
        _auto(catalog)
        assert _date(catalog) == by_name


def test_camera_and_location_are_auto_tags_that_follow_the_cache(catalog):
    _add(catalog, "DCIM/a.jpg", sha256="a")
    _cache(catalog, camera="Acme One", location="Springfield, US")
    _auto(catalog)
    assert _tags(catalog)["camera"] == ["Acme One (auto)"]
    assert _tags(catalog)["location"] == ["Springfield, US (auto)"]
    for term in ("camera:acme one", "location:springfield, us"):
        assert [r.content_key for r in find_items(catalog, [term])] == ["sha256:a"]

    _cache(catalog, camera="Acme Two")
    _auto(catalog)
    assert _tags(catalog)["camera"] == ["Acme Two (auto)"]
    assert "location" not in _tags(catalog)


def test_manual_beats_rule_beats_cached_values(catalog, tmp_path):
    _add(catalog, "Holiday/a.jpg", sha256="a")
    _cache(catalog, taken_year=2015, taken_month=7, camera="Acme One", location="Springfield, US")
    rules = tmp_path / "rules.toml"
    rules.write_text(
        '[tags.camera]\n"Rule Cam" = ["Holiday"]\n'
        '[tags.year]\n"2001" = ["Holiday"]\n'
        '[tags.location]\n"Shelbyville, US" = ["Holiday"]\n'
    )

    _auto(catalog, rules_path=rules)
    tags = _tags(catalog)
    assert tags["camera"] == ["Rule Cam (rule)"]
    assert tags["year"] == ["2001 (rule)"]
    # location holds several values; camera only one
    assert tags["location"] == ["Shelbyville, US (rule)", "Springfield, US (auto)"]

    add_tags(catalog, "sha256:a", ["camera:Old Cam", "year:1999", "location:Home"])
    _auto(catalog, rules_path=rules)
    tags = _tags(catalog)
    assert tags["camera"] == ["Old Cam (manual)"]
    assert tags["year"] == ["1999 (manual)"]
    assert "Home (manual)" in tags["location"]
    assert "Springfield, US (auto)" in tags["location"]


def test_removed_cached_values_stay_removed(catalog):
    _add(catalog, "a.jpg", sha256="a")
    _cache(catalog, taken_year=2015, camera="Acme One", location="Springfield, US")
    _auto(catalog)
    remove_tags(
        catalog, "sha256:a", ["camera:acme one", "year:2015", "location:springfield, us"]
    )
    for _ in range(2):
        _auto(catalog)
        assert not {"camera", "year", "location"} & _tags(catalog).keys()


def test_only_consistent_present_non_empty_content_is_projected(catalog):
    _add(catalog, "weak.jpg", sha256="a", md5="m")  # cached below under the weaker md5
    _add(catalog, "conflict.jpg", sha256="b", md5="same")
    _add(catalog, "conflict.jpg", store="hdd", sha256="c", md5="same")
    _add(catalog, "empty.jpg", size=0, sha256="e")
    _add(catalog, "gone.jpg", store="usb", sha256="g")
    for key in ("md5:m", "sha256:b", "md5:same", "sha256:e", "sha256:g"):
        _cache(catalog, key, camera="Acme One")
    catalog.mark_missing(catalog.store("usb").id, seen_before=float("inf"))

    _auto(catalog)

    rows = catalog.db.execute("SELECT content_key FROM tags WHERE facet = 'camera'")
    assert [r["content_key"] for r in rows] == ["sha256:a"]


def test_projection_reads_only_the_catalog_and_round_trips_as_tags(catalog, tmp_path, monkeypatch):
    _add(catalog, "a.jpg", sha256="a")
    _cache(catalog, taken_year=2015, camera="Acme One", location="Springfield, US")

    def no_process(*args, **kwargs):
        raise AssertionError("tags auto must not start a process")

    monkeypatch.setattr(subprocess, "run", no_process)
    monkeypatch.setattr(subprocess, "Popen", no_process)
    _auto(catalog)

    out = tmp_path / "tags.jsonl"
    export_tags(catalog, out)
    record = json.loads(out.read_text())
    assert set(record) == {"content_key", "hashes", "size", "paths", "tags"}
    catalog.db.execute("DELETE FROM tags")
    import_tags(catalog, out)
    assert _tags(catalog)["camera"] == ["Acme One (auto)"]
    assert _tags(catalog)["location"] == ["Springfield, US (auto)"]


@pytest.fixture
def imported(catalog, tmp_path):
    """Send content ``a``, tagged from its metadata, to a new Catalog that has not inspected it."""
    others = []

    def send(
        *, path="Camera/IMG_1.jpg", other_path=DATED, tag_first=False, rules=None, **cached
    ):
        _add(catalog, path, sha256="a")
        _cache(catalog, **cached)
        _auto(catalog, rules_path=rules)
        out = tmp_path / "tags.jsonl"
        export_tags(catalog, out)

        other = Catalog(tmp_path / "other.db")
        others.append(other)
        (tmp_path / "hdd").mkdir()
        other.add_store("hdd", str(tmp_path / "hdd"), provider="hdd", priority=1)
        if other_path is not None:
            _add(other, other_path, store="hdd", sha256="a")
        if tag_first:
            _auto(other)
        import_tags(other, out)
        return other

    yield send
    for other in others:
        other.close()


ELSEWHERE = {
    "taken_year": 2015, "taken_month": 7, "camera": "Acme One", "location": "Springfield, US"
}


def _planned(catalog):
    (row,) = build_organize_plan(catalog, store_name="hdd").rows
    return row.dst_path


@pytest.mark.parametrize("tag_first", [False, True], ids=["fresh", "already tagged from its name"])
def test_imported_metadata_tags_last_until_the_content_is_inspected_here(imported, tag_first):
    other = imported(tag_first=tag_first, **ELSEWHERE)

    for _ in range(2):
        _auto(other)
        tags = _tags(other)
        assert _date(other) == (["2015 (auto)"], ["07 (auto)"])
        assert tags["camera"] == ["Acme One (auto)"]
        assert tags["location"] == ["Springfield, US (auto)"]
        assert tags["found-on"] == ["hdd (auto)", "ssd (auto)"]  # still computed
        assert _planned(other).startswith("Photos/2015/2015-07")

    _cache(other, taken_year=2016, taken_month=8, camera="Acme Two")
    _auto(other)
    tags = _tags(other)
    assert _date(other) == (["2016 (auto)"], ["08 (auto)"])
    assert tags["camera"] == ["Acme Two (auto)"]
    assert "location" not in tags
    assert _planned(other).startswith("Photos/2016/2016-08")


@pytest.mark.parametrize(
    ("taken", "expected"),
    [
        ({"taken_year": 2015, "taken_month": 7}, (["2015 (auto)"], ["07 (auto)"])),
        ({}, (["2018 (auto)"], ["01 (auto)"])),  # the sender dated it from its name
    ],
)
def test_an_imported_date_replaces_the_one_guessed_here_before(imported, taken, expected):
    other = imported(
        path=DATED, other_path="x.jpg", tag_first=True, camera="Acme One", **taken
    )
    assert _date(other)[0] == sorted(["2021 (auto)", *expected[0]])  # both, until settled
    for _ in range(2):
        _auto(other)
        assert _date(other) == expected


def test_inspecting_and_finding_nothing_removes_imported_metadata_tags(imported):
    other = imported(**ELSEWHERE)
    _cache(other)
    _auto(other)
    assert _date(other) == (["2018 (auto)"], ["01 (auto)"])
    assert not {"camera", "location"} & _tags(other).keys()


@pytest.mark.parametrize("known", ["camera", "location"])
def test_either_tag_marks_imported_metadata_even_beside_an_uninspected_row(imported, known):
    other = imported(taken_year=2015, taken_month=7, **{known: ELSEWHERE[known]})
    _cache(other, exif_checked=0, audio_checked=1, geo_checked=1)  # another extractor's row
    _auto(other)
    assert _date(other) == (["2015 (auto)"], ["07 (auto)"])
    assert _tags(other)[known] == [f"{ELSEWHERE[known]} (auto)"]


def test_manual_rule_and_removed_tags_beat_imported_metadata_tags(imported, tmp_path):
    other = imported(**ELSEWHERE)
    add_tags(other, "sha256:a", ["year:1999"])
    remove_tags(other, "sha256:a", ["location:springfield, us"])
    rules = tmp_path / "rules.toml"
    rules.write_text('[tags.month]\n"12" = ["2019-03 Trip"]\n')
    _auto(other, rules_path=rules)
    assert _date(other) == (["1999 (manual)"], ["12 (rule)"])
    assert _tags(other)["camera"] == ["Acme One (auto)"]
    assert "location" not in _tags(other)


def test_a_second_import_replaces_the_camera(imported, catalog, tmp_path):
    other = imported(**ELSEWHERE)
    _cache(catalog, **{**ELSEWHERE, "camera": "Acme Two"})
    _auto(catalog)
    export_tags(catalog, tmp_path / "again.jsonl")
    import_tags(other, tmp_path / "again.jsonl")
    _auto(other)
    assert _tags(other)["camera"] == ["Acme Two (auto)"]


def test_imported_metadata_tags_wait_for_content_that_is_not_hashed_here_yet(imported):
    other = imported(other_path=None, **ELSEWHERE)
    _auto(other)
    facets = {r["facet"] for r in other.db.execute("SELECT facet FROM tags")}
    assert facets == {"camera", "location", "year", "month"}  # kind and found-on are recomputed

    _add(other, DATED, store="hdd", sha256="a")
    _auto(other)
    assert _date(other) == (["2015 (auto)"], ["07 (auto)"])
    assert _planned(other).startswith("Photos/2015/2015-07")


@pytest.mark.parametrize("why", ["inspected here", "conflicting hashes", "empty"])
def test_other_automatic_tags_go_when_the_content_does(imported, why):
    other = imported(**ELSEWHERE)
    if why == "inspected here":
        _cache(other, **ELSEWHERE)
        other.mark_missing(other.store("hdd").id, seen_before=float("inf"))
    elif why == "empty":
        _add(other, DATED, store="hdd", size=0, sha256="a")
    else:
        _add(other, "x.jpg", store="hdd", sha256="a", md5="same")
        _add(other, "y.jpg", store="hdd", sha256="b", md5="same")
    _auto(other)
    assert other.db.execute("SELECT * FROM tags").fetchall() == []


def _sender_rule(other, tmp_path):
    pass  # the sender's rule Tags have no rule here


def _own_rule(other, tmp_path):
    rules = tmp_path / "own.toml"
    rules.write_text('[tags.year]\n"2001" = ["2019-03 Trip"]\n')
    _auto(other, rules_path=rules)
    assert _date(other) == (["2001 (rule)"], ["07 (auto)"])


def _by_hand(other, tmp_path):
    add_tags(other, "sha256:a", ["year:1999"])
    _auto(other)
    assert _date(other) == (["1999 (manual)"], ["07 (auto)"])
    remove_tags(other, "sha256:a", ["year:1999"])


@pytest.mark.parametrize("lose_year", [_sender_rule, _own_rule, _by_hand])
def test_without_an_imported_year_the_whole_date_is_derived_here(imported, tmp_path, lose_year):
    rules = None
    if lose_year is _sender_rule:
        rules = tmp_path / "sender.toml"
        rules.write_text('[tags.year]\n"2001" = ["Camera"]\n')
    other = imported(rules=rules, **ELSEWHERE)
    lose_year(other, tmp_path)
    for _ in range(2):
        _auto(other)
        assert _date(other) == (["2018 (auto)"], ["01 (auto)"])
        assert _tags(other)["camera"] == ["Acme One (auto)"]
        assert _planned(other).startswith("Photos/2018/2018-01")


@pytest.mark.parametrize("marker", [None, "rule", "removed"])
def test_a_date_is_kept_only_beside_an_active_automatic_camera_or_location(
    catalog, tmp_path, marker
):
    _add(catalog, DATED, sha256="a")
    rules = tmp_path / "rules.toml"
    rules.write_text('[tags.camera]\n"Rule Cam" = ["2019-03 Trip"]\n' if marker == "rule" else "")
    if marker == "removed":
        catalog.db.execute(
            "INSERT INTO tags VALUES ('sha256:a', 'camera', 'X', 'x', 'auto', 'removed', 0)"
        )
    _auto(catalog, rules_path=rules)
    catalog.db.execute("UPDATE files SET rel_path = 'IMG_20170304.jpg'")
    _auto(catalog, rules_path=rules)
    assert _date(catalog) == (["2017 (auto)"], ["03 (auto)"])


def test_every_imported_location_is_kept(imported, catalog, tmp_path):
    other = imported(**ELSEWHERE)
    _cache(catalog, **{**ELSEWHERE, "location": "Shelbyville, US"})
    _auto(catalog)
    export_tags(catalog, tmp_path / "again.jsonl")
    import_tags(other, tmp_path / "again.jsonl")
    _auto(other)
    assert _tags(other)["location"] == ["Shelbyville, US (auto)", "Springfield, US (auto)"]


FACETS = (
    "camera", "location", "year", "month", "video_type", "title", "show", "season",
    "artist", "album_artist", "album",
)
NAMED_TRACK = "rips/2018-01-02 track.mp3"
NAMED_CLIP = "downloads/clip_20180102.mkv"
TRACK = {"exif_checked": 0, "audio_checked": 1, "artist": "Band", "album": "Record", "music_year": 1995}
MOVIE = {
    "exif_checked": 0, "video_checked": 1, "video_type": "movie", "title": "Film",
    "release_year": 1995,
}
EPISODE = {
    "exif_checked": 0, "video_checked": 1, "video_type": "tv", "show": "Serial", "season": 1,
    "episode": 3,
}
NAMED_DATE = {"year": "2018", "month": "01"}
BAND = {"artist": "Band", "album_artist": "Band", "album": "Record"}
# One row for each set of Tags that only one extractor can make.
ROWS = {
    "exif": {
        "sent": {"path": "Camera/IMG_1.jpg", "other_path": DATED, **ELSEWHERE},
        "kept": {
            "camera": "Acme One", "location": "Springfield, US", "year": "2015", "month": "07",
        },
        "here": {"exif_checked": 1, "camera": "Acme Two"},
        "with_here": {"camera": "Acme Two", **NAMED_DATE},
        "nothing": {"exif_checked": 1},
        "with_nothing": NAMED_DATE,
        "unrelated": {"exif_checked": 0, "audio_checked": 1},
    },
    "audio": {
        "sent": {"path": "Music/a.mp3", "other_path": NAMED_TRACK, **TRACK},
        "kept": {**BAND, "year": "1995"},
        "here": {**TRACK, "artist": "Duo", "music_year": 2001},
        "with_here": {"artist": "Duo", "album_artist": "Duo", "album": "Record", "year": "2001"},
        "nothing": {"exif_checked": 0, "audio_checked": 1},
        "with_nothing": NAMED_DATE,
        "unrelated": {"exif_checked": 1},
    },
    "movie": {
        "sent": {"path": "Films/a.mkv", "other_path": NAMED_CLIP, **MOVIE},
        "kept": {"video_type": "movie", "title": "Film", "year": "1995"},
        "here": {**MOVIE, "title": "Other Film", "release_year": 2001},
        "with_here": {"video_type": "movie", "title": "Other Film", "year": "2001"},
        "nothing": {"exif_checked": 0, "video_checked": 1},
        "with_nothing": {"video_type": "home", **NAMED_DATE},
        "unrelated": {"exif_checked": 1},
    },
    "tv": {
        "sent": {"path": "Shows/a.mkv", "other_path": NAMED_CLIP, **EPISODE},
        "kept": {"video_type": "tv", "show": "Serial", "season": "01"},
        "here": {**EPISODE, "show": "Other Serial", "season": 12},
        "with_here": {"video_type": "tv", "show": "Other Serial", "season": "12", **NAMED_DATE},
        "nothing": {"exif_checked": 0, "video_checked": 1},
        "with_nothing": {"video_type": "home", **NAMED_DATE},
        "unrelated": {"exif_checked": 1},
    },
}


def _projected(catalog):
    """The auto Tags that Media Metadata has a say in, one value per facet."""
    tags = _tags(catalog)
    assert all(len(tags[f]) == 1 for f in FACETS if f in tags), tags
    return {f: tags[f][0].removesuffix(" (auto)") for f in FACETS if f in tags}


def _imported_view(row):
    # The date of a TV episode is not imported: it is derived from the names here.
    return row["kept"] | (NAMED_DATE if row["kept"].get("video_type") == "tv" else {})


@pytest.mark.parametrize("tag_first", [False, True], ids=["fresh", "already tagged from its name"])
@pytest.mark.parametrize("row", ROWS.values(), ids=ROWS.keys())
def test_each_kind_of_imported_tags_stays_and_is_stable(imported, row, tag_first):
    other = imported(tag_first=tag_first, **row["sent"])
    _auto(other)
    assert _projected(other) == _imported_view(row)
    _auto(other)
    third = _auto(other)
    assert (third.tags_written, third.tags_pruned) == (0, 0)
    assert _projected(other) == _imported_view(row)


@pytest.mark.parametrize("row", ROWS.values(), ids=ROWS.keys())
def test_each_kind_of_imported_tags_waits_until_the_content_is_hashed_here(imported, row):
    sent = row["sent"]
    other = imported(**sent | {"other_path": None})
    _auto(other)
    assert {r["facet"] for r in other.db.execute("SELECT facet FROM tags")} == row["kept"].keys()

    _add(other, sent["other_path"], store="hdd", sha256="a")
    _auto(other)
    assert _projected(other) == _imported_view(row)


@pytest.mark.parametrize("found", ["here", "nothing", "unrelated"])
@pytest.mark.parametrize("row", ROWS.values(), ids=ROWS.keys())
def test_only_the_same_extractor_replaces_imported_tags(imported, row, found):
    other = imported(**row["sent"])
    _cache(other, **row[found])
    _auto(other)
    expected = {"here": "with_here", "nothing": "with_nothing"}.get(found)
    assert _projected(other) == (row[expected] if expected else _imported_view(row))


@pytest.mark.parametrize("camera", ["cached", "imported"])
def test_an_imported_movie_with_a_camera_is_a_home_video(imported, camera):
    other = imported(**ROWS["movie"]["sent"])
    if camera == "cached":
        _cache(other, camera="Acme One", taken_year=2015, taken_month=7)
    else:
        other.db.execute(
            "INSERT INTO tags VALUES ('sha256:a', 'camera', 'Acme One', 'acme one',"
            " 'auto', 'active', 0)"
        )
    _auto(other)
    tags = _projected(other)
    assert (tags["video_type"], tags["camera"]) == ("home", "Acme One")
    assert "title" not in tags
    if camera == "cached":
        assert (tags["year"], tags["month"]) == ("2015", "07")


def test_two_imported_video_types_settle_on_the_newest(imported, catalog, tmp_path):
    other = imported(**ROWS["movie"]["sent"])
    _cache(catalog, **EPISODE)
    _auto(catalog)
    export_tags(catalog, tmp_path / "again.jsonl")
    import_tags(other, tmp_path / "again.jsonl")
    for _ in range(2):
        _auto(other)
        assert _projected(other) == _imported_view(ROWS["tv"])


@pytest.mark.parametrize("how", ["manual", "rule"])
@pytest.mark.parametrize("row", [ROWS["movie"], ROWS["tv"]], ids=["movie", "tv"])
def test_confirming_an_imported_video_type_keeps_its_names(imported, tmp_path, row, how):
    other = imported(**row["sent"])
    video_type = row["kept"]["video_type"]
    rules = None
    if how == "manual":
        add_tags(other, "sha256:a", [f"video_type:{video_type}"])
    else:
        rules = tmp_path / "rules.toml"
        rules.write_text(f'[tags.video_type]\n"{video_type}" = ["downloads"]\n')
    for _ in range(2):
        _auto(other, rules_path=rules)
        tags = _tags(other)
        assert tags.pop("video_type") == [f"{video_type} ({how})"]
        names = {f: v for f, v in row["kept"].items() if f != "video_type"}
        assert {f: tags[f] for f in names} == {f: [f"{v} (auto)"] for f, v in names.items()}


def test_an_imported_movie_with_a_title_by_hand_stays_a_movie(imported):
    other = imported(**ROWS["movie"]["sent"])
    add_tags(other, "sha256:a", ["title:My Film"])
    _auto(other)
    tags = _tags(other)
    assert (tags["video_type"], tags["title"]) == (["movie (auto)"], ["My Film (manual)"])
    assert _date(other) == (["1995 (auto)"], None)


def test_an_imported_album_without_an_artist_stays(imported):
    other = imported(**ROWS["audio"]["sent"] | {"artist": None})
    _auto(other)
    assert _projected(other) == {"album": "Record", "year": "1995"}


def test_imported_music_tags_do_not_stay_on_a_video(imported):
    other = imported(**ROWS["audio"]["sent"] | {"other_path": NAMED_CLIP})
    _auto(other)
    assert _projected(other) == {"video_type": "home", **NAMED_DATE}


def test_every_video_has_a_type_before_any_metadata_is_read(catalog):
    _add(catalog, NAMED_CLIP, sha256="a")
    _auto(catalog)
    assert _projected(catalog) == {"video_type": "home", **NAMED_DATE}


@pytest.mark.parametrize("guessed_first", [False, True], ids=["new", "month guessed before"])
@pytest.mark.parametrize("name", ["a", "2018-01-02 a"], ids=["mtime", "dated name"])
@pytest.mark.parametrize(("release", "ext"), [(MOVIE, "mkv"), (TRACK, "mp3")], ids=["movie", "track"])
def test_a_release_year_never_has_a_month(catalog, release, ext, name, guessed_first):
    _add(catalog, f"{name}.{ext}", sha256="a")
    if guessed_first:
        _auto(catalog)
        assert _date(catalog)[1] is not None
    # A capture date does not beat the release year either.
    _cache(catalog, **release | {"exif_checked": 1, "taken_year": 2015, "taken_month": 7})
    _auto(catalog)
    assert _date(catalog) == (["1995 (auto)"], None)


@pytest.mark.parametrize(
    ("year", "counts"), [(1899, False), (1942, True), (1959, True), (2027, True), (2028, False)]
)
@pytest.mark.parametrize("kind", ["movie", "track"])
def test_release_years_reach_back_before_capture_dates(catalog, kind, year, counts):
    movie = kind == "movie"
    _add(catalog, NAMED_CLIP if movie else NAMED_TRACK, sha256="a")
    _cache(catalog, **(MOVIE | {"release_year": year} if movie else TRACK | {"music_year": year}))
    _auto(catalog)
    expected = ([f"{year} (auto)"], None) if counts else (["2018 (auto)"], ["01 (auto)"])
    assert _date(catalog) == expected
    if movie:
        assert _projected(catalog)["video_type"] == ("movie" if counts else "home")


@pytest.mark.parametrize(
    "cached",
    [
        MOVIE | {"title": None},
        MOVIE | {"release_year": None},
        EPISODE | {"show": None},
        EPISODE | {"season": None},
    ],
    ids=["movie without title", "movie without year", "tv without show", "tv without season"],
)
def test_an_incomplete_movie_or_episode_is_a_home_video(catalog, cached):
    _add(catalog, NAMED_CLIP, sha256="a")
    _cache(catalog, **cached)
    _auto(catalog)
    assert _projected(catalog) == {"video_type": "home", **NAMED_DATE}


@pytest.mark.parametrize("captured", [True, False], ids=["capture date", "dated name"])
@pytest.mark.parametrize("how", ["manual", "rule", "removed"])
def test_a_movie_corrected_to_home_gets_a_home_date_and_no_title(catalog, tmp_path, how, captured):
    _add(catalog, NAMED_CLIP, sha256="a")
    taken = {"exif_checked": 1, "taken_year": 2015, "taken_month": 7} if captured else {}
    _cache(catalog, **MOVIE | taken)
    _auto(catalog)
    rules = None
    if how == "manual":
        add_tags(catalog, "sha256:a", ["video_type:Home"])
    elif how == "removed":
        remove_tags(catalog, "sha256:a", ["video_type:movie"])
    else:
        rules = tmp_path / "rules.toml"
        rules.write_text('[tags.video_type]\n"Home" = ["downloads"]\n')

    for _ in range(2):
        _auto(catalog, rules_path=rules)
        tags = _tags(catalog)
        assert [v.split()[0].casefold() for v in tags["video_type"]] == ["home"]
        assert "title" not in tags
        assert _date(catalog) == (
            (["2015 (auto)"], ["07 (auto)"]) if captured else (["2018 (auto)"], ["01 (auto)"])
        )


def test_a_movie_by_hand_without_a_release_year_has_no_date(catalog):
    _add(catalog, NAMED_CLIP, sha256="a")
    _auto(catalog)
    add_tags(catalog, "sha256:a", ["video_type:movie"])
    _auto(catalog)
    assert _date(catalog) == (None, None)
    assert "title" not in _tags(catalog)


@pytest.mark.parametrize(
    ("correct", "year"),
    [
        (lambda c: add_tags(c, "sha256:a", ["year:1990"]), ["1990 (manual)"]),
        (lambda c: remove_tags(c, "sha256:a", ["year:1995"]), None),
    ],
    ids=["replaced", "removed"],
)
def test_no_month_appears_when_the_release_year_is_corrected(catalog, correct, year):
    _add(catalog, NAMED_CLIP, sha256="a")
    _cache(catalog, **MOVIE)
    _auto(catalog)
    correct(catalog)
    _auto(catalog)
    assert _date(catalog) == (year, None)


@pytest.mark.parametrize(
    ("path", "cached", "manual", "removed", "ruled", "expected"),
    [
        (
            NAMED_TRACK, TRACK, "album:Mine", "artist:Band", "album_artist",
            {"album": ["Mine (manual)"], "album_artist": ["Ruled (rule)"]},
        ),
        (
            NAMED_CLIP, EPISODE, "show:Mine", "season:01", "title",
            {"show": ["Mine (manual)"], "title": ["Ruled (rule)"]},
        ),
    ],
    ids=["music", "tv"],
)
def test_corrections_beat_cached_names(
    catalog, tmp_path, path, cached, manual, removed, ruled, expected
):
    _add(catalog, path, sha256="a")
    _cache(catalog, **cached)
    _auto(catalog)
    add_tags(catalog, "sha256:a", [manual])
    remove_tags(catalog, "sha256:a", [removed])
    rules = tmp_path / "rules.toml"
    rules.write_text(f'[tags.{ruled}]\n"Ruled" = ["{path.split("/")[0]}"]\n')
    for _ in range(2):
        _auto(catalog, rules_path=rules)
        tags = _tags(catalog)
        assert {f: tags[f] for f in expected} == expected
        assert removed.split(":")[0] not in tags


@pytest.mark.parametrize(("own", "expected"), [(None, "Band"), ("Various", "Various")])
def test_the_album_artist_falls_back_to_the_artist(catalog, own, expected):
    _add(catalog, NAMED_TRACK, sha256="a")
    _cache(catalog, **TRACK, album_artist=own)
    _auto(catalog)
    assert _projected(catalog)["album_artist"] == expected
    assert not {"video_type", "title"} & _tags(catalog).keys()
