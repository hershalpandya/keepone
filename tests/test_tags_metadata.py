"""``tags auto`` Tier 0: Tags projected from cached Media Metadata."""

import json
import subprocess
from datetime import UTC, datetime

from keepone.metadata import MediaMetadata, save_metadata
from keepone.tags import add_tags, export_tags, find_items, import_tags, remove_tags, show_tags
from keepone.tags_auto import auto_tag

MTIME = datetime(2021, 6, 15, 12, tzinfo=UTC).timestamp()
DATED = "2019/2019-03 Trip/IMG_20180102.jpg"  # mtime 2021, folder 2019, name 2018


def _add(catalog, rel_path, store="ssd", size=10, **hashes):
    """Insert a file row on a Store whose root does not exist."""
    if store not in {s.name for s in catalog.stores()}:
        catalog.add_store(store, f"/nonexistent/{store}", provider="ssd", priority=1)
    catalog.upsert_file(catalog.store(store).id, rel_path, size, MTIME, hashes=hashes)


def _cache(catalog, content_key="sha256:a", **values):
    save_metadata(catalog, MediaMetadata(content_key, **values))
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
