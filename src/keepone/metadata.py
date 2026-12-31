"""Cached Media Metadata records in the Catalog: load, save and merge.

One row per Content Key. ``<x>_checked`` holds the version of the extractor that
last inspected the content; 0 means never.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import astuple, dataclass, fields, replace
from importlib.machinery import ModuleSpec
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .catalog import Catalog

# Capture dates start at 1970, but albums and films are older.
_MIN_RELEASE_YEAR = 1900


def valid_release_year(year: int | None, max_year: int) -> int | None:
    """``year`` if an album or film can be from it, else None."""
    return year if year is not None and _MIN_RELEASE_YEAR <= year <= max_year else None


def find_extra(package: str) -> ModuleSpec | None:
    """Find an optional package without importing it. None when it is not installed."""
    try:
        return importlib.util.find_spec(package)
    except (ImportError, ValueError):
        return None


@dataclass(frozen=True)
class MediaMetadata:
    content_key: str
    taken_year: int | None = None
    taken_month: int | None = None
    taken_at: str | None = None  # 'YYYY-MM-DDTHH:MM:SS', wall clock as written
    camera: str | None = None
    gps_lat: float | None = None
    gps_lon: float | None = None
    location: str | None = None
    artist: str | None = None
    album_artist: str | None = None
    album: str | None = None
    music_year: int | None = None
    track: int | None = None
    video_type: str | None = None
    title: str | None = None
    show: str | None = None
    season: int | None = None
    episode: int | None = None
    release_year: int | None = None
    exif_checked: int = 0
    audio_checked: int = 0
    video_checked: int = 0
    geo_checked: int = 0
    updated_at: float = 0.0


_COLUMNS = tuple(f.name for f in fields(MediaMetadata))
_SELECT = f"SELECT {', '.join(_COLUMNS)} FROM media_metadata"
_SAVE = (
    f"INSERT OR REPLACE INTO media_metadata({', '.join(_COLUMNS)})"
    f" VALUES ({', '.join('?' * len(_COLUMNS))})"
)

# Fields in one unit are always taken from the same row.
_EXIF_UNITS = (("taken_year", "taken_month", "taken_at"), ("camera",), ("gps_lat", "gps_lon"))
_AUDIO_UNITS = (("artist",), ("album_artist",), ("album",), ("music_year",), ("track",))
_VIDEO_UNITS = (
    ("video_type",), ("title",), ("show",), ("season",), ("episode",), ("release_year",),
)
_GROUPS = (
    ("exif_checked", _EXIF_UNITS),
    ("audio_checked", _AUDIO_UNITS),
    ("video_checked", _VIDEO_UNITS),
)


def keep_unfound(old: MediaMetadata, changes: Mapping[str, Any]) -> dict[str, Any]:
    """``changes`` for a read that saw only part of a file, applied on top of ``old``.

    A unit it found nothing for keeps the old values, and no version goes down.
    """
    kept = dict(changes)
    for checked, units in _GROUPS:
        if checked not in changes:
            continue
        kept[checked] = max(getattr(old, checked), kept[checked])
        for unit in units:
            if all(changes.get(name) is None for name in unit):
                for name in unit:
                    kept.pop(name, None)
    return kept


def _from_row(row: sqlite3.Row) -> MediaMetadata:
    return MediaMetadata(**{name: row[name] for name in _COLUMNS})


def get_metadata(catalog: Catalog, content_key: str) -> MediaMetadata | None:
    row = catalog.db.execute(f"{_SELECT} WHERE content_key = ?", (content_key,)).fetchone()
    return None if row is None else _from_row(row)


def all_metadata(catalog: Catalog) -> list[MediaMetadata]:
    """Return every cached row, ordered by ``content_key``."""
    return [_from_row(r) for r in catalog.db.execute(f"{_SELECT} ORDER BY content_key")]


def save_metadata(catalog: Catalog, row: MediaMetadata) -> None:
    """Insert or fully replace the row for ``row.content_key``. Does not commit."""
    catalog.db.execute(_SAVE, astuple(row))


def merge_metadata(
    a: MediaMetadata | None, b: MediaMetadata, content_key: str
) -> MediaMetadata:
    """Merge two rows for the same content under ``content_key``.

    The row with the larger ``updated_at`` is newer; on a tie ``a`` is. Each unit
    comes from the newer row, or from the older one if the newer has nothing
    for it. ``location`` and ``geo_checked`` follow the coordinates.
    """
    if a is None:
        return replace(b, content_key=content_key)
    newer, older = (b, a) if b.updated_at > a.updated_at else (a, b)

    values: dict[str, Any] = {}
    source: dict[tuple[str, ...], MediaMetadata] = {}
    for checked, units in _GROUPS:
        versions: list[int] = []
        for unit in units:
            for row in (newer, older):
                if any(getattr(row, name) is not None for name in unit):
                    source[unit] = row
                    values.update({name: getattr(row, name) for name in unit})
                    versions.append(getattr(row, checked))
                    break
        # The lowest version that supplied a value, so old values never look newly
        # inspected. With none, an attempt that found nothing still counts.
        values[checked] = min(
            (v for v in versions if v), default=max(getattr(a, checked), getattr(b, checked))
        )

    gps = source.get(("gps_lat", "gps_lon"))
    if gps is None:
        values["location"] = newer.location if newer.location is not None else older.location
        values["geo_checked"] = max(a.geo_checked, b.geo_checked)
    else:
        other = older if gps is newer else newer
        place = gps
        if (
            gps.location is None
            and (other.gps_lat, other.gps_lon) == (gps.gps_lat, gps.gps_lon)
            and (other.location is not None or other.geo_checked > gps.geo_checked)
        ):
            place = other
        values["location"] = place.location
        values["geo_checked"] = place.geo_checked

    values["updated_at"] = newer.updated_at
    return MediaMetadata(content_key, **values)


def metadata_by_key(
    catalog: Catalog,
    alias_to_canonical: Mapping[str, str],
    conflict_keys: Collection[str],
) -> dict[str, MediaMetadata]:
    """Return cached rows by canonical Content Key without writing to the Catalog.

    Rows under weaker keys are merged in memory. Hash-conflict keys are left out.
    """
    stale: list[tuple[str, MediaMetadata]] = []
    merged: dict[str, MediaMetadata] = {}
    for row in all_metadata(catalog):
        canonical = alias_to_canonical.get(row.content_key, row.content_key)
        if row.content_key in conflict_keys or canonical in conflict_keys:
            continue
        if canonical == row.content_key:
            merged[canonical] = row
        else:
            stale.append((canonical, row))
    for canonical, row in stale:
        merged[canonical] = merge_metadata(merged.get(canonical), row, canonical)
    return merged
