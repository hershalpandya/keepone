"""Content-keyed tags stored externally in catalog.db.

Tags are attached to a Content Key (<algo>:<digest>, preferring sha256 -> md5
-> sha1 -> quickxor) rather than file paths or embedded bytes, so original
files and their hashes remain untouched across Stores.
"""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from . import matching
from .catalog import HASH_COLUMNS, Catalog, KnownPath
from .matching import Member
from .metadata import get_metadata, merge_metadata, save_metadata

SINGLE_VALUED_FACETS = frozenset(
    {
        "kind", "year", "month", "camera",
        "video_type", "album_artist", "artist", "album", "title", "show", "season",
    }
)
ORIGIN_RANK: dict[str, int] = {"auto": 1, "rule": 2, "manual": 3}


@dataclass(frozen=True)
class TagRecord:
    content_key: str
    facet: str
    value: str
    value_norm: str
    origin: str
    status: str
    updated_at: float


@dataclass(frozen=True)
class ContentTags:
    content_key: str
    members: list[Member]
    tags: list[TagRecord]
    known_paths: list[KnownPath] = field(default_factory=list)


@dataclass(frozen=True)
class ResolvedTarget:
    content_keys: list[str]
    skipped_unhashed: int = 0
    skipped_conflicts: int = 0


@dataclass(frozen=True)
class TagMutationResult:
    content_keys: list[str]
    tags: list[tuple[str, str, str]]
    affected_rows: int
    skipped_unhashed: int
    skipped_conflicts: int
    dry_run: bool


@dataclass
class _ContentIndex:
    alias_to_canonical: dict[str, str] = field(default_factory=dict)
    path_to_canonical: dict[tuple[int, str], str] = field(default_factory=dict)
    group_members: dict[str, list[Member]] = field(default_factory=dict)
    conflict_group_by_path: dict[tuple[int, str], int] = field(default_factory=dict)
    conflict_keys: set[str] = field(default_factory=set)


def parse_tag(raw: str) -> tuple[str, str, str]:
    """Parse ``facet:value`` into ``(facet, value, value_norm)``.

    Facet is lowercased; value preserves display casing and ``value_norm`` is
    casefolded for case-insensitive matching and deduplication.
    """
    if ":" not in raw:
        raise ValueError(f"invalid tag {raw!r}: expected 'facet:value'")
    facet_raw, value_raw = raw.split(":", 1)
    facet = facet_raw.strip().lower()
    value = value_raw.strip()
    if not facet:
        raise ValueError(f"invalid tag {raw!r}: facet cannot be empty")
    if any(ch.isspace() for ch in facet):
        raise ValueError(f"invalid tag {raw!r}: facet cannot contain whitespace")
    if not value:
        raise ValueError(f"invalid tag {raw!r}: value cannot be empty")
    return facet, value, value.casefold()


def _parse_and_dedupe_tags(raw_tags: Sequence[str]) -> list[tuple[str, str, str]]:
    parsed: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_tags:
        facet, value, value_norm = parse_tag(raw)
        key = (facet, value_norm)
        if key not in seen:
            seen.add(key)
            parsed.append((facet, value, value_norm))
    return parsed


def _canonical_key(members: Sequence[Member]) -> str:
    for col in HASH_COLUMNS:
        for m in members:
            digest = getattr(m, col)
            if digest:
                return f"{col}:{digest}"
    raise ValueError("cannot derive content key for group with no hashes")


def _build_content_index(catalog: Catalog) -> _ContentIndex:
    members, uf = matching.link_all(catalog, min_size=0)
    buckets: dict[int, list[Member]] = defaultdict(list)
    for m in members.values():
        buckets[uf.find(m.file_id)].append(m)

    idx = _ContentIndex()
    for group_id, ms in buckets.items():
        if not matching._consistent(ms):
            for m in ms:
                idx.conflict_group_by_path[(m.store.id, m.rel_path)] = group_id
                for alias in m.aliases:
                    idx.conflict_group_by_path[(m.store.id, alias)] = group_id
                for col in HASH_COLUMNS:
                    digest = getattr(m, col)
                    if digest:
                        idx.conflict_keys.add(f"{col}:{digest}")
            continue

        canonical = _canonical_key(ms)
        sorted_ms = sorted(ms, key=lambda m: (-m.store.priority, m.store.name, m.rel_path))
        idx.group_members[canonical] = sorted_ms
        for m in sorted_ms:
            idx.path_to_canonical[(m.store.id, m.rel_path)] = canonical
            for alias in m.aliases:
                idx.path_to_canonical[(m.store.id, alias)] = canonical
            for col in HASH_COLUMNS:
                digest = getattr(m, col)
                if digest:
                    idx.alias_to_canonical[f"{col}:{digest}"] = canonical

    return idx


def _row_to_tag(row: sqlite3.Row) -> TagRecord:
    return TagRecord(
        content_key=row["content_key"],
        facet=row["facet"],
        value=row["value"],
        value_norm=row["value_norm"],
        origin=row["origin"],
        status=row["status"],
        updated_at=row["updated_at"],
    )


def _candidate_wins(
    cand_origin: str, cand_updated_at: float, exist_origin: str, exist_updated_at: float
) -> bool:
    cand_rank = ORIGIN_RANK[cand_origin]
    exist_rank = ORIGIN_RANK[exist_origin]
    if cand_rank != exist_rank:
        return cand_rank > exist_rank
    return cand_updated_at > exist_updated_at


def _merge_known_path_mtime(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def reconcile_keys(catalog: Catalog, *, _index: _ContentIndex | None = None) -> int:
    """Promote stale/weaker Content Keys to their canonical key.

    Covers ``tags``, ``known_paths`` and ``media_metadata``.

    Collisions in ``tags`` on ``(facet, value_norm)`` are merged deterministically
    by origin precedence (``manual > rule > auto``), breaking same-origin ties by
    newer ``updated_at``. Collisions in ``known_paths`` on ``(store_name, rel_path)``
    preserve the oldest non-null ``mtime`` and earliest ``first_seen_at``. Media
    Metadata rows are combined by ``metadata.merge_metadata``. Conflict
    groups are skipped. Returns the number of distinct stale keys migrated.
    """
    idx = _index if _index is not None else _build_content_index(catalog)
    tag_keys = [r["content_key"] for r in catalog.db.execute("SELECT DISTINCT content_key FROM tags")]
    kp_keys = [
        r["content_key"] for r in catalog.db.execute("SELECT DISTINCT content_key FROM known_paths")
    ]
    stale_tag_pairs = [
        (old_key, idx.alias_to_canonical[old_key])
        for old_key in tag_keys
        if old_key in idx.alias_to_canonical and idx.alias_to_canonical[old_key] != old_key
    ]
    stale_kp_pairs = [
        (old_key, idx.alias_to_canonical[old_key])
        for old_key in kp_keys
        if old_key in idx.alias_to_canonical and idx.alias_to_canonical[old_key] != old_key
    ]
    stale_meta_pairs = [
        (old_key, idx.alias_to_canonical[old_key])
        for (old_key,) in catalog.db.execute(
            "SELECT content_key FROM media_metadata ORDER BY content_key"
        )
        if old_key in idx.alias_to_canonical and idx.alias_to_canonical[old_key] != old_key
    ]
    if not stale_tag_pairs and not stale_kp_pairs and not stale_meta_pairs:
        return 0

    for old_key, new_key in stale_tag_pairs:
        rows = list(catalog.db.execute("SELECT * FROM tags WHERE content_key = ?", (old_key,)))
        for row in rows:
            existing = catalog.db.execute(
                "SELECT origin, updated_at FROM tags WHERE content_key = ? AND facet = ? AND value_norm = ?",
                (new_key, row["facet"], row["value_norm"]),
            ).fetchone()
            if existing is None:
                catalog.db.execute(
                    "INSERT INTO tags(content_key, facet, value, value_norm, origin, status, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_key,
                        row["facet"],
                        row["value"],
                        row["value_norm"],
                        row["origin"],
                        row["status"],
                        row["updated_at"],
                    ),
                )
            elif _candidate_wins(row["origin"], row["updated_at"], existing["origin"], existing["updated_at"]):
                catalog.db.execute(
                    "UPDATE tags SET value = ?, origin = ?, status = ?, updated_at = ?"
                    " WHERE content_key = ? AND facet = ? AND value_norm = ?",
                    (
                        row["value"],
                        row["origin"],
                        row["status"],
                        row["updated_at"],
                        new_key,
                        row["facet"],
                        row["value_norm"],
                    ),
                )
        catalog.db.execute("DELETE FROM tags WHERE content_key = ?", (old_key,))

    for old_key, new_key in stale_kp_pairs:
        kp_rows = list(
            catalog.db.execute(
                "SELECT store_name, rel_path, mtime, first_seen_at"
                " FROM known_paths WHERE content_key = ?",
                (old_key,),
            )
        )
        for kp_row in kp_rows:
            catalog.record_known_path(
                new_key,
                kp_row["store_name"],
                kp_row["rel_path"],
                kp_row["mtime"],
                first_seen_at=kp_row["first_seen_at"],
            )
        catalog.db.execute("DELETE FROM known_paths WHERE content_key = ?", (old_key,))

    for old_key, new_key in stale_meta_pairs:
        stale = get_metadata(catalog, old_key)
        assert stale is not None
        save_metadata(catalog, merge_metadata(get_metadata(catalog, new_key), stale, new_key))
        catalog.db.execute("DELETE FROM media_metadata WHERE content_key = ?", (old_key,))

    catalog.commit()
    migrated = {old for old, _ in [*stale_tag_pairs, *stale_kp_pairs, *stale_meta_pairs]}
    return len(migrated)


def known_paths_by_key(
    catalog: Catalog, *, _index: _ContentIndex | None = None
) -> dict[str, list[KnownPath]]:
    """Return Known Paths grouped by canonical Content Key without mutating the Catalog.

    Stale/weaker keys are projected onto their canonical Content Key in memory;
    collisions on ``(canonical_key, store_name, rel_path)`` merge by oldest
    non-null ``mtime`` and earliest ``first_seen_at``. Conflict groups are
    excluded.
    """
    idx = _index if _index is not None else _build_content_index(catalog)
    merged: dict[tuple[str, str, str], KnownPath] = {}
    for kp in catalog.get_known_paths():
        if kp.content_key in idx.conflict_keys:
            continue
        canonical = idx.alias_to_canonical.get(kp.content_key, kp.content_key)
        if canonical in idx.conflict_keys:
            continue
        slot = (canonical, kp.store_name, kp.rel_path)
        existing = merged.get(slot)
        if existing is None:
            merged[slot] = KnownPath(
                content_key=canonical,
                store_name=kp.store_name,
                rel_path=kp.rel_path,
                mtime=kp.mtime,
                first_seen_at=kp.first_seen_at,
            )
        else:
            merged[slot] = KnownPath(
                content_key=canonical,
                store_name=kp.store_name,
                rel_path=kp.rel_path,
                mtime=_merge_known_path_mtime(existing.mtime, kp.mtime),
                first_seen_at=min(existing.first_seen_at, kp.first_seen_at),
            )
    grouped: dict[str, list[KnownPath]] = defaultdict(list)
    for kp in merged.values():
        grouped[kp.content_key].append(kp)
    return {
        key: sorted(grouped[key], key=lambda item: (item.store_name, item.rel_path))
        for key in sorted(grouped)
    }


def resolve_target(
    catalog: Catalog, target: str, *, _index: _ContentIndex | None = None
) -> ResolvedTarget:
    """Resolve ``<store>:<rel_path>`` or raw Content Key to canonical keys."""
    if ":" not in target:
        raise ValueError(
            f"invalid target {target!r}: expected '<store>:<rel_path>' or '<algo>:<digest>'"
        )
    prefix, rest = target.split(":", 1)
    idx = _index if _index is not None else _build_content_index(catalog)
    stores_by_name = {s.name: s for s in catalog.stores()}

    if prefix in stores_by_name:
        store = stores_by_name[prefix]
        rel_prefix = rest.strip("/")
        matched = [
            r["rel_path"]
            for r in catalog.files(store.id, present_only=True)
            if not rel_prefix or r["rel_path"] == rel_prefix or r["rel_path"].startswith(rel_prefix + "/")
        ]
        if not matched:
            raise FileNotFoundError(f"no present files match {target!r}")

        keys: list[str] = []
        seen_keys: set[str] = set()
        skipped_unhashed = 0
        skipped_conflict_groups: set[int] = set()

        for rel_path in matched:
            path_key = (store.id, rel_path)
            if path_key in idx.path_to_canonical:
                ck = idx.path_to_canonical[path_key]
                if ck not in seen_keys:
                    seen_keys.add(ck)
                    keys.append(ck)
            elif path_key in idx.conflict_group_by_path:
                skipped_conflict_groups.add(idx.conflict_group_by_path[path_key])
            else:
                skipped_unhashed += 1

        return ResolvedTarget(
            content_keys=keys,
            skipped_unhashed=skipped_unhashed,
            skipped_conflicts=len(skipped_conflict_groups),
        )

    if prefix in HASH_COLUMNS and rest.strip():
        raw_key = f"{prefix}:{rest.strip()}"
        if raw_key in idx.alias_to_canonical:
            return ResolvedTarget(content_keys=[idx.alias_to_canonical[raw_key]])
        if raw_key in idx.conflict_keys:
            return ResolvedTarget(content_keys=[], skipped_conflicts=1)
        exists = catalog.db.execute(
            "SELECT 1 FROM tags WHERE content_key = ? LIMIT 1", (raw_key,)
        ).fetchone()
        if exists is not None:
            return ResolvedTarget(content_keys=[raw_key])
        raise FileNotFoundError(f"unknown content key {raw_key!r}")

    raise KeyError(f"unknown store {prefix!r}")


def _resolve_target_or_where(
    catalog: Catalog,
    target: str | None,
    where: Sequence[str] | None,
    *,
    _index: _ContentIndex,
    reconcile: bool,
) -> ResolvedTarget:
    if target is not None and where:
        raise ValueError("specify either a target or --where, not both")
    if target is None and not where:
        raise ValueError("specify a target or --where")
    if where:
        return resolve_where(catalog, where, _index=_index, reconcile=reconcile)
    assert target is not None
    return resolve_target(catalog, target, _index=_index)


def add_tags(
    catalog: Catalog,
    target: str | None,
    raw_tags: Sequence[str],
    *,
    where: Sequence[str] | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> TagMutationResult:
    """Attach manual Tags to every Content Key resolved from ``target`` or ``where``."""
    parsed = _parse_and_dedupe_tags(raw_tags)
    idx = _build_content_index(catalog)
    if not dry_run:
        reconcile_keys(catalog, _index=idx)
    resolved = _resolve_target_or_where(catalog, target, where, _index=idx, reconcile=False)
    ts = time.time() if now is None else now
    affected = 0

    for content_key in resolved.content_keys:
        if dry_run:
            state: dict[tuple[str, str], tuple[str, str, str]] = {
                (r["facet"], r["value_norm"]): (r["value"], r["origin"], r["status"])
                for r in catalog.db.execute("SELECT * FROM tags WHERE content_key = ?", (content_key,))
            }
            for facet, value, value_norm in parsed:
                if facet in SINGLE_VALUED_FACETS:
                    for (f, vn), (v, _o, st) in list(state.items()):
                        if f == facet and vn != value_norm and st == "active":
                            state[(f, vn)] = (v, "manual", "removed")
                            affected += 1
                existing = state.get((facet, value_norm))
                if existing is None or existing[1] != "manual" or existing[2] != "active":
                    state[(facet, value_norm)] = (value, "manual", "active")
                    affected += 1
        else:
            for facet, value, value_norm in parsed:
                if facet in SINGLE_VALUED_FACETS:
                    cur = catalog.db.execute(
                        "UPDATE tags SET origin = 'manual', status = 'removed', updated_at = ?"
                        " WHERE content_key = ? AND facet = ? AND value_norm != ? AND status = 'active'",
                        (ts, content_key, facet, value_norm),
                    )
                    affected += cur.rowcount
                existing_row = catalog.db.execute(
                    "SELECT origin, status FROM tags WHERE content_key = ? AND facet = ? AND value_norm = ?",
                    (content_key, facet, value_norm),
                ).fetchone()
                if existing_row is None:
                    catalog.db.execute(
                        "INSERT INTO tags(content_key, facet, value, value_norm, origin, status, updated_at)"
                        " VALUES (?, ?, ?, ?, 'manual', 'active', ?)",
                        (content_key, facet, value, value_norm, ts),
                    )
                    affected += 1
                elif existing_row["origin"] != "manual" or existing_row["status"] != "active":
                    catalog.db.execute(
                        "UPDATE tags SET value = ?, origin = 'manual', status = 'active', updated_at = ?"
                        " WHERE content_key = ? AND facet = ? AND value_norm = ?",
                        (value, ts, content_key, facet, value_norm),
                    )
                    affected += 1

    if not dry_run:
        catalog.commit()

    return TagMutationResult(
        content_keys=resolved.content_keys,
        tags=parsed,
        affected_rows=affected,
        skipped_unhashed=resolved.skipped_unhashed,
        skipped_conflicts=resolved.skipped_conflicts,
        dry_run=dry_run,
    )


def remove_tags(
    catalog: Catalog,
    target: str | None,
    raw_tags: Sequence[str],
    *,
    where: Sequence[str] | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> TagMutationResult:
    """Record manual ``removed`` tombstones for Tags on ``target`` or ``where``."""
    parsed = _parse_and_dedupe_tags(raw_tags)
    idx = _build_content_index(catalog)
    if not dry_run:
        reconcile_keys(catalog, _index=idx)
    resolved = _resolve_target_or_where(catalog, target, where, _index=idx, reconcile=False)
    ts = time.time() if now is None else now
    affected = 0

    for content_key in resolved.content_keys:
        for facet, value, value_norm in parsed:
            existing_row = catalog.db.execute(
                "SELECT origin, status FROM tags WHERE content_key = ? AND facet = ? AND value_norm = ?",
                (content_key, facet, value_norm),
            ).fetchone()
            if existing_row is None:
                affected += 1
                if not dry_run:
                    catalog.db.execute(
                        "INSERT INTO tags(content_key, facet, value, value_norm, origin, status, updated_at)"
                        " VALUES (?, ?, ?, ?, 'manual', 'removed', ?)",
                        (content_key, facet, value, value_norm, ts),
                    )
            elif existing_row["origin"] != "manual" or existing_row["status"] != "removed":
                affected += 1
                if not dry_run:
                    catalog.db.execute(
                        "UPDATE tags SET origin = 'manual', status = 'removed', updated_at = ?"
                        " WHERE content_key = ? AND facet = ? AND value_norm = ?",
                        (ts, content_key, facet, value_norm),
                    )

    if not dry_run:
        catalog.commit()

    return TagMutationResult(
        content_keys=resolved.content_keys,
        tags=parsed,
        affected_rows=affected,
        skipped_unhashed=resolved.skipped_unhashed,
        skipped_conflicts=resolved.skipped_conflicts,
        dry_run=dry_run,
    )


def show_tags(
    catalog: Catalog,
    target: str | None = None,
    *,
    where: Sequence[str] | None = None,
) -> list[ContentTags]:
    """Return present copies and active Tags for each Content Key in ``target`` or ``where``."""
    idx = _build_content_index(catalog)
    reconcile_keys(catalog, _index=idx)
    resolved = _resolve_target_or_where(catalog, target, where, _index=idx, reconcile=False)
    kp_by_key = known_paths_by_key(catalog, _index=idx)
    out: list[ContentTags] = []
    for content_key in resolved.content_keys:
        rows = catalog.db.execute(
            "SELECT * FROM tags WHERE content_key = ? AND status = 'active' ORDER BY facet, value_norm",
            (content_key,),
        ).fetchall()
        out.append(
            ContentTags(
                content_key=content_key,
                members=list(idx.group_members.get(content_key, [])),
                tags=[_row_to_tag(r) for r in rows],
                known_paths=list(kp_by_key.get(content_key, [])),
            )
        )
    return out


from .tags_auto import AutoTagResult, auto_tag, classify_kind, extract_date  # noqa: E402
from .tags_io import ExportResult, ImportResult, export_tags, import_tags  # noqa: E402
from .tags_query import (  # noqa: E402
    FindResult,
    QueryTerm,
    TagSummary,
    find_items,
    parse_query,
    resolve_where,
    tags_summary,
)
from .tags_rules import (  # noqa: E402
    TagRule,
    TagRuleSet,
    default_rules_path,
    load_rules,
    matches_segment,
    parse_rules_toml,
    tokenize,
)
from .tags_suggest import (  # noqa: E402
    FolderSuggestion,
    SuggestResult,
    guess_facet,
    render_suggested_rules,
    suggest_rules,
    write_suggested_rules,
)

__all__ = [
    "ORIGIN_RANK",
    "SINGLE_VALUED_FACETS",
    "AutoTagResult",
    "ContentTags",
    "ExportResult",
    "FindResult",
    "FolderSuggestion",
    "ImportResult",
    "QueryTerm",
    "ResolvedTarget",
    "SuggestResult",
    "TagMutationResult",
    "TagRecord",
    "TagRule",
    "TagRuleSet",
    "TagSummary",
    "add_tags",
    "auto_tag",
    "classify_kind",
    "default_rules_path",
    "export_tags",
    "extract_date",
    "find_items",
    "guess_facet",
    "import_tags",
    "known_paths_by_key",
    "load_rules",
    "matches_segment",
    "parse_query",
    "parse_rules_toml",
    "parse_tag",
    "reconcile_keys",
    "remove_tags",
    "render_suggested_rules",
    "resolve_target",
    "resolve_where",
    "show_tags",
    "suggest_rules",
    "tags_summary",
    "tokenize",
    "write_suggested_rules",
]
