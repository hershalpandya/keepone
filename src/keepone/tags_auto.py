"""Automatic tagging using built-in heuristics and ``rules.toml``.

Derives deterministic ``auto`` tags (``kind``, ``year``, ``month``, ``found-on``,
and from cached Media Metadata ``camera``, ``location``, ``video_type`` with
``title`` or ``show`` and ``season``, ``artist``, ``album_artist`` and ``album``)
and user-defined ``rule`` tags from ``[tags.<facet>]`` in ``rules.toml`` for every
non-empty hashed content group in the catalog while respecting
``manual > rule > auto`` precedence and ``removed`` tombstones. It reads only the
Catalog.
"""

from __future__ import annotations

import math
import re
import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath

from .catalog import Catalog, KnownPath
from .matching import Member
from .metadata import MediaMetadata, metadata_by_key, valid_release_year
from .tags import (
    SINGLE_VALUED_FACETS,
    _build_content_index,
    known_paths_by_key,
    reconcile_keys,
)
from .tags_rules import default_rules_path, load_rules
from .units import PHOTO_EXTS, VIDEO_EXTS

_MIN_YEAR = 1970


@dataclass(frozen=True)
class _ImportedRule:
    """``auto`` Tags that only one extractor could have made."""

    checked: str  # MediaMetadata column: the extractor ran in this Catalog
    kind: str | None  # content kind it applies to; None for every kind
    markers: frozenset[tuple[str, str | None]]  # (facet, value_norm or any)
    facets: frozenset[str]


# video_type:home is no marker: it needs no extractor.
_IMPORTED_RULES = (
    _ImportedRule(
        "exif_checked",
        None,
        frozenset({("camera", None), ("location", None)}),
        frozenset({"camera", "location", "year", "month"}),
    ),
    _ImportedRule(
        "audio_checked",
        "music",
        frozenset({("artist", None), ("album_artist", None), ("album", None)}),
        frozenset({"artist", "album_artist", "album", "year"}),
    ),
    _ImportedRule(
        "video_checked",
        "video",
        frozenset({("video_type", "movie"), ("title", None)}),
        frozenset({"video_type", "title", "year"}),
    ),
    _ImportedRule(
        "video_checked",
        "video",
        frozenset({("video_type", "tv"), ("show", None), ("season", None)}),
        frozenset({"video_type", "show", "season"}),
    ),
)
# The facets that name each video type
_VIDEO_NAMES: dict[str, tuple[str, ...]] = {"movie": ("title",), "tv": ("show", "season")}
_VIDEO_FACETS = frozenset({"video_type"}.union(*_VIDEO_NAMES.values()))

_EXT_TO_KIND: dict[str, str] = {}
for _kind, _exts in (
    ("photo", PHOTO_EXTS),
    ("video", VIDEO_EXTS),
    (
        "music",
        (
            ".mp3", ".flac", ".aac", ".m4a", ".wav", ".ogg", ".opus",
            ".wma", ".aiff", ".aif", ".alac", ".mid", ".midi",
        ),
    ),
    (
        "document",
        (
            ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md",
            ".xls", ".xlsx", ".ods", ".csv", ".ppt", ".pptx", ".odp",
            ".pages", ".numbers", ".key", ".epub", ".tex",
        ),
    ),
    (
        "code",
        (
            ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".h",
            ".cpp", ".hpp", ".cc", ".cs", ".go", ".rs", ".rb", ".php",
            ".swift", ".kt", ".kts", ".scala", ".sh", ".bash", ".zsh",
            ".ps1", ".sql", ".html", ".htm", ".css", ".scss", ".json",
            ".yaml", ".yml", ".toml", ".xml", ".ini", ".cfg",
            ".dockerfile", ".makefile",
        ),
    ),
    (
        "archive",
        (
            ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar",
            ".zst", ".lz4", ".cab", ".iso",
        ),
    ),
    (
        "software",
        (
            ".dmg", ".pkg", ".app", ".exe", ".msi", ".deb", ".rpm",
            ".apk", ".ipa", ".appimage", ".whl",
        ),
    ),
    ("email", (".eml", ".msg", ".mbox", ".emlx")),
):
    for _ext in _exts:
        _EXT_TO_KIND[_ext] = _kind

_FULL_DATE_RE = re.compile(
    r"(?<!\d)(\d{4})([-_.])(\d{2})\2(\d{2})(?!\d)|(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)"
)
_YEAR_MONTH_RE = re.compile(r"(?<!\d)(\d{4})([-_.])(\d{2})(?!\2\d{2}|\d)")
_FOLDER_MONTH_RE = re.compile(r"(\d{4})-(\d{2})(?![\d-])")
_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_BACKUP_TOKENS = frozenset(
    {
        "backup",
        "backups",
        "bak",
        "quarantine",
        "timemachine",
        "restore",
        "snapshot",
        "snapshots",
        "old",
        "tmp",
        "temp",
    }
)
_BACKUP_PHRASES = ("time machine", "keepone_quarantine")


@dataclass(frozen=True)
class AutoTagResult:
    tagged_items: int
    tags_written: int
    tags_pruned: int
    skipped_empty: int
    skipped_unhashed: int
    skipped_conflicts: int
    reconciled_keys: int


def classify_kind(filename: str) -> str:
    """Classify a filename into a coarse ``kind`` facet value by extension."""
    ext = PurePosixPath(filename).suffix.lower()
    return _EXT_TO_KIND.get(ext, "other")


def classify_content_kind(paths: Iterable[str]) -> str:
    """Return the ``kind`` of the first path that has one, else ``"other"``."""
    for path in paths:
        kind = classify_kind(PurePosixPath(path).name)
        if kind != "other":
            return kind
    return "other"


def _is_backup_folder(segment: str) -> bool:
    lowered = segment.lower()
    if any(phrase in lowered for phrase in _BACKUP_PHRASES):
        return True
    return any(tok in _BACKUP_TOKENS for tok in _TOKEN_RE.findall(lowered))


def _iter_member_paths(members: Sequence[Member]) -> list[str]:
    paths: list[str] = []
    for m in members:
        paths.append(m.rel_path)
        paths.extend(m.aliases)
    return paths


def _union_paths(members: Sequence[Member], known_paths: Sequence[KnownPath]) -> list[str]:
    paths = _iter_member_paths(members)
    paths.extend(kp.rel_path for kp in known_paths)
    return list(dict.fromkeys(paths))


def _extract_filename_date(name: str, max_year: int) -> tuple[int, int, int] | None:
    best: tuple[int, int, int] | None = None
    full_spans: list[tuple[int, int]] = []

    for match in _FULL_DATE_RE.finditer(name):
        full_spans.append(match.span())
        if match.group(1) is not None:
            y, mo, d = int(match.group(1)), int(match.group(3)), int(match.group(4))
        else:
            y, mo, d = int(match.group(5)), int(match.group(6)), int(match.group(7))
        if not (_MIN_YEAR <= y <= max_year):
            continue
        try:
            date(y, mo, d)
        except ValueError:
            continue
        cand = (y, mo, d)
        if best is None or cand < best:
            best = cand

    for match in _YEAR_MONTH_RE.finditer(name):
        start, end = match.span()
        if any(not (end <= s or start >= e) for s, e in full_spans):
            continue
        y, mo = int(match.group(1)), int(match.group(3))
        if not (_MIN_YEAR <= y <= max_year) or not (1 <= mo <= 12):
            continue
        cand = (y, mo, 99)
        if best is None or cand < best:
            best = cand

    return best


def _extract_folder_date(rel_path: str, max_year: int) -> tuple[int, int | None] | None:
    """``(year, month)`` of the innermost dated folder. Only the organiser's own
    ``2014/2014-07 Event`` form gives a month: a lone ``2010-11`` may be a school year."""
    parts = PurePosixPath(rel_path).parent.parts
    for i in range(len(parts) - 1, -1, -1):
        part = parts[i]
        if part in ("", ".", "/"):
            continue
        if _is_backup_folder(part):
            continue
        named = _FOLDER_MONTH_RE.match(part)
        if named and i > 0 and parts[i - 1] == named.group(1):
            y, mo = int(named.group(1)), int(named.group(2))
            if _MIN_YEAR <= y <= max_year and 1 <= mo <= 12:
                return y, mo
        years = [int(y) for y in _YEAR_RE.findall(part) if _MIN_YEAR <= int(y) <= max_year]
        if years:
            return min(years), None
    return None


def extract_date(
    members: Sequence[Member],
    *,
    current_year: int | None = None,
    known_paths: Sequence[KnownPath] = (),
    taken: tuple[int, int | None] | None = None,
) -> tuple[str | None, str | None]:
    """Derive ``(year, month)`` across copies and Known Paths using strict 4-tier precedence.

    0. ``taken``, the cached capture ``(year, month)``; its month is never filled from below
    1. Filename date (``YYYY[-_.]MM[-_.]DD``, ``YYYYMMDD``, or ``YYYY[-_.]MM``)
    2. Innermost non-backup folder: ``YYYY/YYYY-MM``, else a 4-digit year (no month guessed)
    3. Oldest UTC ``mtime`` across copies and Known Paths

    Oldest valid date wins ties within the same tier.
    """
    ref_year = current_year if current_year is not None else datetime.now(UTC).year
    max_year = ref_year + 1

    # Tier 0: capture date read from the content itself
    if taken is not None and _MIN_YEAR <= taken[0] <= max_year:
        year, month = taken
        return f"{year:04d}", f"{month:02d}" if month is not None else None

    paths = _union_paths(members, known_paths)

    # Tier 1: filename date
    best_t1: tuple[int, int, int] | None = None
    for path in paths:
        cand = _extract_filename_date(PurePosixPath(path).name, max_year)
        if cand is not None and (best_t1 is None or cand < best_t1):
            best_t1 = cand
    if best_t1 is not None:
        return f"{best_t1[0]:04d}", f"{best_t1[1]:02d}"

    # Tier 2: innermost non-backup folder date. A folder with a month beats one without.
    folder_dates = [d for p in paths if (d := _extract_folder_date(p, max_year)) is not None]
    if folder_dates:
        year, month = min(folder_dates, key=lambda d: (d[0], d[1] is None, d[1] or 0))
        return f"{year:04d}", f"{month:02d}" if month is not None else None

    # Tier 3: oldest valid UTC mtime across copies and Known Paths
    mtimes = [m.mtime for m in members if m.mtime is not None and math.isfinite(m.mtime) and m.mtime >= 0]
    mtimes.extend(
        kp.mtime
        for kp in known_paths
        if kp.mtime is not None and math.isfinite(kp.mtime) and kp.mtime >= 0
    )
    for ts_val in sorted(mtimes):
        try:
            dt = datetime.fromtimestamp(ts_val, tz=UTC)
        except (OverflowError, OSError, ValueError):
            continue
        if _MIN_YEAR <= dt.year <= max_year:
            return f"{dt.year:04d}", f"{dt.month:02d}"

    return None, None


def _imported_metadata_tags(
    rows: Sequence[sqlite3.Row], meta: MediaMetadata | None, kind: str | None = None
) -> list[sqlite3.Row]:
    """Active ``auto`` rows that were read from the content in another Catalog.

    Where an extractor never ran here, the Tags that only it could have made came
    from an import. ``kind`` is None for content whose kind is not known here.
    """
    auto = [r for r in rows if r["origin"] == "auto" and r["status"] == "active"]
    facets: set[str] = set()
    for rule in _IMPORTED_RULES:
        if meta is not None and getattr(meta, rule.checked):
            continue
        if kind is not None and rule.kind not in (None, kind):
            continue
        if any(
            (r["facet"], None) in rule.markers or (r["facet"], r["value_norm"]) in rule.markers
            for r in auto
        ):
            facets |= rule.facets
    return [
        r
        for r in auto
        if r["facet"] in facets and (r["facet"], r["value_norm"]) != ("video_type", "home")
    ]


def _settle_imported(
    rows: Sequence[sqlite3.Row],
    *,
    computed: tuple[str | None, str | None],
    own: tuple[str | None, str | None],
) -> dict[tuple[str, str], str]:
    """Keep the imported values, but only one for a single-valued facet.

    A date this Catalog would not derive itself was read from the content and wins. Next
    is ``computed``, then ``own``, which is derived without the imported Known Paths.
    The newest value settles a tie.
    """
    guess_rank = {
        (facet, value): rank
        for rank, date_tags in ((2, own), (1, computed))
        for facet, value in zip(("year", "month"), date_tags, strict=True)
    }
    ranked = sorted(
        rows,
        key=lambda r: (
            guess_rank.get((r["facet"], r["value"]), 0), -r["updated_at"], r["value_norm"]
        ),
    )
    kept: dict[tuple[str, str], str] = {}
    settled: set[str] = set()
    for r in ranked:
        if r["facet"] in SINGLE_VALUED_FACETS and r["facet"] in settled:
            continue
        settled.add(r["facet"])
        kept[(r["facet"], r["value_norm"])] = r["value"]
    return kept


@dataclass(frozen=True)
class _Media:
    """What a video or a track was released as."""

    tags: dict[str, str | None]
    release_year: str | None = None
    release_only: bool = False  # the release year or nothing: no month, no guessed year


def _cached_video(
    meta: MediaMetadata | None, max_year: int
) -> tuple[str, dict[str, str], str | None]:
    """``(video_type, names, release year)``; an incomplete movie or episode is ``home``."""
    if meta is not None:
        if meta.video_type == "movie" and meta.title:
            year = valid_release_year(meta.release_year, max_year)
            if year is not None:
                return "movie", {"title": meta.title}, str(year)
        if meta.video_type == "tv" and meta.show and meta.season is not None:
            return "tv", {"show": meta.show, "season": f"{meta.season:02d}"}, None
    return "home", {}, None


def _video_source(
    meta: MediaMetadata | None, imported: dict[str, str], max_year: int
) -> tuple[str, dict[str, str], str | None]:
    """``_cached_video``, or what was imported. A camera always means ``home``."""
    if (meta is not None and meta.camera) or "camera" in imported:
        return "home", {}, None
    video_type = imported.get("video_type", "").casefold()
    if not video_type:  # set by hand or rule since the import: the names still tell
        video_type = next((t for t, names in _VIDEO_NAMES.items() if imported.keys() & names), "")
    if video_type in _VIDEO_NAMES:
        names = {f: imported[f] for f in _VIDEO_NAMES[video_type] if f in imported}
        return video_type, names, imported.get("year") if video_type == "movie" else None
    return _cached_video(meta, max_year)


def _video_media(
    meta: MediaMetadata | None,
    imported: dict[str, str],
    *,
    chosen: str | None,
    tombstones: set[tuple[str, str]],
    max_year: int,
) -> _Media:
    """``chosen`` is the manual or rule video type. Names and release year belong
    to the source type, so they are dropped when the content is corrected to another."""
    source, names, year = _video_source(meta, imported, max_year)
    effective = chosen or ("home" if ("video_type", source) in tombstones else source)
    if effective != source:
        names, year = {}, None
    return _Media({"video_type": effective, **names}, year, release_only=effective == "movie")


def _music_media(
    meta: MediaMetadata | None, imported: dict[str, str], max_year: int
) -> _Media:
    tags: dict[str, str | None] = {}
    year = None
    if meta is not None:
        tags = {
            "artist": meta.artist,
            "album_artist": meta.album_artist or meta.artist,
            "album": meta.album,
        }
        cached_year = valid_release_year(meta.music_year, max_year)
        year = None if cached_year is None else str(cached_year)
    if year is None and imported.keys() & {"artist", "album_artist", "album"}:
        year = imported.get("year")
    return _Media(tags, year, release_only=year is not None)


def _date_tags(
    media: _Media,
    kept: dict[tuple[str, str], str],
    derived: tuple[str | None, str | None],
    hand_set: set[str],
) -> tuple[dict[tuple[str, str], str], dict[str, str | None]]:
    """Choose between the imported date and the date of this Catalog.

    Returns the imported Tags that stay and the date to add to them.
    """
    facets = {facet for facet, _ in kept}
    # Only beside a camera or location is an imported year a capture date.
    captured = bool(facets & {"camera", "location"})
    dropped: set[str]
    date_tags: dict[str, str | None]
    if media.release_only:
        dropped, date_tags = {"year", "month"}, {"year": media.release_year}
    elif captured and "year" in facets | hand_set:
        dropped, date_tags = set(), {}
    else:
        # Without a year the imported month says little: derive the whole date here.
        dropped = {"month"} if captured else {"year", "month"}
        date_tags = {"year": derived[0], "month": derived[1]}
    return {key: value for key, value in kept.items() if key[0] not in dropped}, date_tags


def auto_tag(
    catalog: Catalog,
    *,
    rules_path: Path | str | None = None,
    now: float | None = None,
    current_year: int | None = None,
) -> AutoTagResult:
    """Compute and persist built-in ``auto`` and ``rules.toml`` ``rule`` tags."""
    if rules_path is not None:
        rules = load_rules(rules_path, required=True)
    else:
        rules = load_rules(default_rules_path(catalog.path), required=False)

    idx = _build_content_index(catalog)
    reconciled = reconcile_keys(catalog, _index=idx)
    known_by_key = known_paths_by_key(catalog, _index=idx)
    metadata = metadata_by_key(catalog, idx.alias_to_canonical, idx.conflict_keys)

    present_files = list(catalog.files(present_only=True))
    skipped_empty = sum(1 for r in present_files if r["size"] == 0)
    skipped_conflicts = len(set(idx.conflict_group_by_path.values()))
    skipped_unhashed = sum(
        1
        for r in present_files
        if r["size"] != 0
        and (r["store_id"], r["rel_path"]) not in idx.path_to_canonical
        and (r["store_id"], r["rel_path"]) not in idx.conflict_group_by_path
    )

    active_non_empty = {
        ck: ms for ck, ms in idx.group_members.items() if ms and ms[0].size > 0
    }
    ts = time.time() if now is None else now
    max_year = (current_year if current_year is not None else datetime.now(UTC).year) + 1
    tags_written = 0
    tags_pruned = 0

    for ck, ms in active_non_empty.items():
        kps = known_by_key.get(ck, ())
        all_paths = _union_paths(ms, kps)

        kind = classify_content_kind(all_paths)

        existing_rows = list(
            catalog.db.execute("SELECT * FROM tags WHERE content_key = ?", (ck,))
        )
        found_on = sorted({m.store.name for m in ms} | {kp.store_name for kp in kps})

        auto_desired: dict[tuple[str, str], str] = {("kind", kind.casefold()): kind}
        for store_name in found_on:
            auto_desired[("found-on", store_name.casefold())] = store_name

        existing_by_key = {(r["facet"], r["value_norm"]): r for r in existing_rows}
        tombstones = {
            (r["facet"], r["value_norm"])
            for r in existing_rows
            if r["status"] == "removed"
        }
        manual_single_facets = {
            r["facet"]
            for r in existing_rows
            if r["origin"] == "manual"
            and r["status"] == "active"
            and r["facet"] in SINGLE_VALUED_FACETS
        }

        rule_desired: dict[tuple[str, str], str] = {}
        rule_single_facets: set[str] = set()
        if rules:
            for facet, value, value_norm in rules.match_paths(all_paths):
                key = (facet, value_norm)
                if key in tombstones or facet in manual_single_facets:
                    continue
                if facet in SINGLE_VALUED_FACETS:
                    if facet in rule_single_facets:
                        continue
                    rule_single_facets.add(facet)
                rule_desired[key] = value

        meta = metadata.get(ck)
        taken = None
        if meta is not None and meta.taken_year is not None:
            taken = (meta.taken_year, meta.taken_month)
        derived = extract_date(ms, current_year=current_year, known_paths=kps, taken=taken)
        kept: dict[tuple[str, str], str] = {}
        imported = _imported_metadata_tags(existing_rows, meta, kind)
        if imported:
            # An earlier run may have dated this content from its own paths alone.
            own = extract_date(ms, current_year=current_year)
            kept = _settle_imported(imported, computed=derived, own=own)

        single = {facet: value for (facet, _), value in kept.items()}
        media = _Media({})
        if kind == "video":
            chosen = next(
                (
                    r["value_norm"]
                    for r in existing_rows
                    if r["facet"] == "video_type"
                    and r["origin"] == "manual"
                    and r["status"] == "active"
                ),
                next((vn for facet, vn in rule_desired if facet == "video_type"), None),
            )
            media = _video_media(
                meta, single, chosen=chosen, tombstones=tombstones, max_year=max_year
            )
        elif kind == "music":
            media = _music_media(meta, single, max_year)

        kept, date_tags = _date_tags(
            media, kept, derived, manual_single_facets | rule_single_facets
        )
        auto_desired.update(
            {key: value for key, value in kept.items() if key[0] not in _VIDEO_FACETS}
        )
        projected = date_tags | media.tags
        if meta is not None:
            projected |= {"camera": meta.camera, "location": meta.location}
        for facet, projected_value in projected.items():
            if projected_value:
                auto_desired[(facet, projected_value.casefold())] = projected_value

        # Precedence: manual > rule > auto
        desired: dict[tuple[str, str], tuple[str, str]] = {}
        for (facet, value_norm), value in auto_desired.items():
            if facet in manual_single_facets or facet in rule_single_facets:
                continue
            desired[(facet, value_norm)] = (value, "auto")
        for (facet, value_norm), value in rule_desired.items():
            desired[(facet, value_norm)] = (value, "rule")

        for (facet, value_norm), (value, origin) in desired.items():
            row = existing_by_key.get((facet, value_norm))
            if row is None:
                catalog.db.execute(
                    "INSERT INTO tags(content_key, facet, value, value_norm, origin, status, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, 'active', ?)",
                    (ck, facet, value, value_norm, origin, ts),
                )
                tags_written += 1
            elif row["status"] == "removed" or (
                row["origin"] == "manual" and row["status"] == "active"
            ):
                continue
            elif row["origin"] == "rule" and origin == "auto" and row["status"] == "active":
                # Rule was removed but built-in auto still derives this tag: downgrade to auto.
                catalog.db.execute(
                    "UPDATE tags SET value = ?, origin = 'auto', updated_at = ?"
                    " WHERE content_key = ? AND facet = ? AND value_norm = ?",
                    (value, ts, ck, facet, value_norm),
                )
                tags_pruned += 1
            elif row["status"] == "active" and (
                row["origin"] != origin or row["value"] != value
            ):
                catalog.db.execute(
                    "UPDATE tags SET value = ?, origin = ?, updated_at = ?"
                    " WHERE content_key = ? AND facet = ? AND value_norm = ?",
                    (value, origin, ts, ck, facet, value_norm),
                )
                tags_written += 1

        for row in existing_rows:
            if (
                row["origin"] in ("auto", "rule")
                and row["status"] == "active"
                and (row["facet"], row["value_norm"]) not in desired
            ):
                catalog.db.execute(
                    "DELETE FROM tags WHERE content_key = ? AND facet = ? AND value_norm = ?",
                    (ck, row["facet"], row["value_norm"]),
                )
                tags_pruned += 1

    # Prune stale active auto/rule tags for content keys no longer active/non-empty.
    # Imported metadata tags wait for content that is not hashed here yet: unlike the
    # others, they cannot be derived again.
    managed_keys = [
        r["content_key"]
        for r in catalog.db.execute(
            "SELECT DISTINCT content_key FROM tags"
            " WHERE origin IN ('auto', 'rule') AND status = 'active'"
        )
    ]
    for ck in managed_keys:
        if ck in active_non_empty:
            continue
        rows = catalog.db.execute(
            "SELECT * FROM tags WHERE content_key = ?"
            " AND origin IN ('auto', 'rule') AND status = 'active'",
            (ck,),
        ).fetchall()
        waiting: list[sqlite3.Row] = []
        if ck not in idx.group_members and ck not in idx.conflict_keys:
            waiting = _imported_metadata_tags(rows, metadata.get(ck))
        for row in rows:
            if row not in waiting:
                catalog.db.execute(
                    "DELETE FROM tags WHERE content_key = ? AND facet = ? AND value_norm = ?",
                    (ck, row["facet"], row["value_norm"]),
                )
                tags_pruned += 1

    catalog.commit()
    return AutoTagResult(
        tagged_items=len(active_non_empty),
        tags_written=tags_written,
        tags_pruned=tags_pruned,
        skipped_empty=skipped_empty,
        skipped_unhashed=skipped_unhashed,
        skipped_conflicts=skipped_conflicts,
        reconciled_keys=reconciled,
    )
