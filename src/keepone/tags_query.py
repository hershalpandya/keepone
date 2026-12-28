"""Query, bulk ``--where`` resolution, and summary helpers for catalog tags."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from .catalog import Catalog, KnownPath
from .matching import Member
from .tags import (
    ResolvedTarget,
    TagRecord,
    _build_content_index,
    _candidate_wins,
    _ContentIndex,
    _row_to_tag,
    known_paths_by_key,
    reconcile_keys,
)

QueryKind = Literal["tag", "not_tag", "has_facet", "not_facet", "text"]


@dataclass(frozen=True)
class QueryTerm:
    kind: QueryKind
    facet: str | None = None
    value_norm: str | None = None
    text_norm: str | None = None


@dataclass(frozen=True)
class FindResult:
    content_key: str
    members: list[Member]
    size: int
    tags: list[TagRecord]

    def to_dict(self) -> dict[str, object]:
        return {
            "content_key": self.content_key,
            "size": self.size,
            "copy_count": len(self.members),
            "primary_copy": (
                f"{self.members[0].store.name}:{self.members[0].rel_path}"
                if self.members
                else None
            ),
            "copies": [
                {"store": m.store.name, "rel_path": m.rel_path, "priority": m.store.priority}
                for m in self.members
            ],
            "tags": [
                {"facet": t.facet, "value": t.value, "origin": t.origin}
                for t in self.tags
            ],
        }


@dataclass(frozen=True)
class TagSummary:
    total_items: int
    tagged_items: int
    untagged_items: int
    facets: dict[str, list[tuple[str, int]]]


def parse_query(raw_terms: Sequence[str]) -> list[QueryTerm]:
    """Parse ``find`` / ``--where`` query terms into structured predicates."""
    parsed: list[QueryTerm] = []
    for raw in raw_terms:
        term = raw.strip()
        if not term:
            raise ValueError(f"invalid query term {raw!r}: term cannot be empty")
        if ":" in term:
            negated = term.startswith("-")
            body = term[1:] if negated else term
            facet_raw, val_raw = body.split(":", 1)
            facet = facet_raw.strip().lower()
            val = val_raw.strip()
            if not facet:
                raise ValueError(f"invalid query term {raw!r}: facet cannot be empty")
            if any(ch.isspace() for ch in facet):
                raise ValueError(f"invalid query term {raw!r}: facet cannot contain whitespace")
            if not val:
                raise ValueError(f"invalid query term {raw!r}: value cannot be empty")
            if val == "*":
                kind: QueryKind = "not_facet" if negated else "has_facet"
                parsed.append(QueryTerm(kind=kind, facet=facet))
            else:
                kind = "not_tag" if negated else "tag"
                parsed.append(QueryTerm(kind=kind, facet=facet, value_norm=val.casefold()))
        else:
            parsed.append(QueryTerm(kind="text", text_norm=term.casefold()))
    return parsed


def _load_active_tags_by_key(
    catalog: Catalog, idx: _ContentIndex, *, reconcile: bool
) -> dict[str, list[TagRecord]]:
    if reconcile:
        by_key: dict[str, list[TagRecord]] = defaultdict(list)
        for row in catalog.db.execute(
            "SELECT * FROM tags WHERE status = 'active' ORDER BY facet, value_norm"
        ):
            rec = _row_to_tag(row)
            by_key[rec.content_key].append(rec)
        return by_key

    # Dry-run path: project stale Content Keys onto their canonical key in memory
    # using the same origin/updated_at precedence rules without mutating the DB.
    merged: dict[str, dict[tuple[str, str], TagRecord]] = defaultdict(dict)
    for row in catalog.db.execute("SELECT * FROM tags"):
        rec = _row_to_tag(row)
        target_ck = idx.alias_to_canonical.get(rec.content_key, rec.content_key)
        tag_key = (rec.facet, rec.value_norm)
        existing = merged[target_ck].get(tag_key)
        if existing is None or _candidate_wins(
            rec.origin, rec.updated_at, existing.origin, existing.updated_at
        ):
            merged[target_ck][tag_key] = TagRecord(
                content_key=target_ck,
                facet=rec.facet,
                value=rec.value,
                value_norm=rec.value_norm,
                origin=rec.origin,
                status=rec.status,
                updated_at=rec.updated_at,
            )

    out: dict[str, list[TagRecord]] = {}
    for ck, recs in merged.items():
        active = [r for r in recs.values() if r.status == "active"]
        if active:
            active.sort(key=lambda r: (r.facet, r.value_norm))
            out[ck] = active
    return out


def _matches_term(
    term: QueryTerm,
    members: Sequence[Member],
    tag_keys: set[tuple[str, str]],
    facets: set[str],
    active_tags: Sequence[TagRecord],
    known_paths: Sequence[KnownPath] = (),
) -> bool:
    if term.kind == "tag":
        assert term.facet is not None and term.value_norm is not None
        return (term.facet, term.value_norm) in tag_keys
    if term.kind == "not_tag":
        assert term.facet is not None and term.value_norm is not None
        return (term.facet, term.value_norm) not in tag_keys
    if term.kind == "has_facet":
        assert term.facet is not None
        return term.facet in facets
    if term.kind == "not_facet":
        assert term.facet is not None
        return term.facet not in facets
    needle = term.text_norm or ""
    for m in members:
        if needle in m.rel_path.casefold():
            return True
        if any(needle in alias.casefold() for alias in m.aliases):
            return True
    if any(needle in kp.rel_path.casefold() for kp in known_paths):
        return True
    return any(needle in t.value_norm for t in active_tags)


def find_items(
    catalog: Catalog,
    terms: Sequence[str] = (),
    *,
    store: str | None = None,
    _index: _ContentIndex | None = None,
    reconcile: bool = True,
) -> list[FindResult]:
    """Search present hashed non-conflict items grouped by Content Key."""
    if store is not None:
        catalog.store(store)
    parsed = parse_query(terms)
    idx = _index if _index is not None else _build_content_index(catalog)
    if reconcile:
        reconcile_keys(catalog, _index=idx)

    tags_by_key = _load_active_tags_by_key(catalog, idx, reconcile=reconcile)
    known_by_key: dict[str, list[KnownPath]] = (
        known_paths_by_key(catalog, _index=idx)
        if any(t.kind == "text" for t in parsed)
        else {}
    )
    results: list[FindResult] = []
    for ck, ms in idx.group_members.items():
        if store is not None and not any(m.store.name == store for m in ms):
            continue
        active_tags = tags_by_key.get(ck, [])
        tag_keys = {(t.facet, t.value_norm) for t in active_tags}
        facets = {t.facet for t in active_tags}
        item_known_paths = known_by_key.get(ck, ())
        if all(
            _matches_term(t, ms, tag_keys, facets, active_tags, item_known_paths)
            for t in parsed
        ):
            results.append(
                FindResult(
                    content_key=ck,
                    members=list(ms),
                    size=ms[0].size,
                    tags=list(active_tags),
                )
            )

    results.sort(
        key=lambda r: (
            -r.members[0].store.priority,
            r.members[0].store.name,
            r.members[0].rel_path,
            r.content_key,
        )
    )
    return results


def resolve_where(
    catalog: Catalog,
    where_terms: Sequence[str],
    *,
    _index: _ContentIndex | None = None,
    reconcile: bool = True,
) -> ResolvedTarget:
    """Resolve ``--where`` query terms to matching canonical Content Keys."""
    if not where_terms:
        raise ValueError("at least one --where query term is required")
    results = find_items(catalog, where_terms, _index=_index, reconcile=reconcile)
    return ResolvedTarget(content_keys=[r.content_key for r in results])


def tags_summary(catalog: Catalog, *, facet: str | None = None) -> TagSummary:
    """Summarize tagging coverage and active facet/value counts across the catalog."""
    facet_filter: str | None = None
    if facet is not None:
        facet_filter = facet.strip().lower()
        if not facet_filter:
            raise ValueError("facet filter cannot be empty")

    idx = _build_content_index(catalog)
    reconcile_keys(catalog, _index=idx)

    present_keys = set(idx.group_members)
    tagged_present_keys: set[str] = set()
    display_by_norm: dict[tuple[str, str], str] = {}
    counts: dict[tuple[str, str], set[str]] = defaultdict(set)

    for row in catalog.db.execute(
        "SELECT content_key, facet, value, value_norm FROM tags"
        " WHERE status = 'active' ORDER BY facet, value_norm"
    ):
        ck = row["content_key"]
        if ck in present_keys:
            tagged_present_keys.add(ck)
        row_facet = row["facet"]
        if facet_filter is not None and row_facet != facet_filter:
            continue
        key = (row_facet, row["value_norm"])
        display_by_norm.setdefault(key, row["value"])
        counts[key].add(ck)

    grouped: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for (row_facet, value_norm), cks in counts.items():
        display = display_by_norm[(row_facet, value_norm)]
        grouped[row_facet].append((display, len(cks)))

    facets_sorted: dict[str, list[tuple[str, int]]] = {}
    for f in sorted(grouped):
        facets_sorted[f] = sorted(grouped[f], key=lambda pair: (-pair[1], pair[0].casefold()))

    total_items = len(present_keys)
    tagged_items = len(tagged_present_keys)
    return TagSummary(
        total_items=total_items,
        tagged_items=tagged_items,
        untagged_items=total_items - tagged_items,
        facets=facets_sorted,
    )
