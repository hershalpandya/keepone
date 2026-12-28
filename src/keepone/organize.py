"""Read-only organiser planner for the KeepOne Library.

Turns content-keyed Tags and ``[layout]`` templates from ``rules.toml`` into a
reviewable ``organize.csv`` plan without mutating files on disk or ``catalog.db``.
"""

from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .catalog import HASH_COLUMNS, Catalog, StoreRecord
from .organize_rules import (
    DOCUMENT_CATEGORIES,
    CompiledTemplate,
    OrganizeConfig,
    load_organize_rules,
    sanitize_filename,
    sanitize_segment,
)
from .planner import PROTECTED_PRIORITY
from .tags import ORIGIN_RANK, _build_content_index
from .tags_rules import TagRule, _contains_token_sequence, default_rules_path, tokenize

ORGANIZE_PLAN_FIELDS: tuple[str, ...] = (
    "action",
    "file_id",
    "store",
    "src_path",
    "dst_path",
    "rule",
    "reason",
)

ACTION_KEEP = "keep"
ACTION_MOVE = "move"
ACTION_REVIEW = "review"
ACTION_SKIP = "skip"

REVIEW_FOLDER = "_Review"
EXCLUDED_TOP_DIRS: frozenset[str] = frozenset({".keepone", ".keepone-quarantine"})
MASTER_PRIORITY = PROTECTED_PRIORITY


@dataclass(frozen=True)
class OrganizeRow:
    action: str
    file_id: int
    store: str
    src_path: str
    dst_path: str
    rule: str
    reason: str

    def as_dict(self) -> dict[str, str | int]:
        return {
            "action": self.action,
            "file_id": self.file_id,
            "store": self.store,
            "src_path": self.src_path,
            "dst_path": self.dst_path,
            "rule": self.rule,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class OrganizePlan:
    store: StoreRecord
    rows: tuple[OrganizeRow, ...]
    has_tags: bool
    rules_path: Path | None = None

    def summary(self) -> dict[str, int]:
        counts = {
            "total": len(self.rows),
            ACTION_KEEP: 0,
            ACTION_MOVE: 0,
            ACTION_REVIEW: 0,
            ACTION_SKIP: 0,
        }
        for row in self.rows:
            if row.action in counts:
                counts[row.action] += 1
        return counts


def resolve_target_store(catalog: Catalog, store_name: str | None = None) -> StoreRecord:
    """Return the named Store, or the highest-priority Master (priority >= 100)."""
    stores = catalog.stores()
    if store_name is not None:
        for s in stores:
            if s.name == store_name:
                return s
        raise ValueError(f"unknown store {store_name!r}")

    for s in stores:
        if s.priority >= MASTER_PRIORITY:
            return s
    raise ValueError(
        f"no Master store found (priority >= {MASTER_PRIORITY}); specify a store explicitly"
    )


def _normalize_rel(rel_path: str) -> str:
    return rel_path.replace("\\", "/").strip("/")


def _is_excluded(rel_path: str) -> bool:
    norm = _normalize_rel(rel_path)
    if not norm:
        return True
    first = norm.split("/", 1)[0]
    return first in EXCLUDED_TOP_DIRS


def _strip_review_prefix(rel_path: str) -> str:
    parts = [p for p in _normalize_rel(rel_path).split("/") if p]
    while parts and parts[0] == REVIEW_FOLDER:
        parts.pop(0)
    return "/".join(parts) if parts else _normalize_rel(rel_path)


def _load_active_tags_by_key(
    catalog: Catalog, alias_to_canonical: dict[str, str]
) -> tuple[dict[str, dict[str, list[tuple[str, str, str]]]], bool]:
    """Read active tags into ``canonical_key -> facet -> [(value, value_norm, origin)]``."""
    by_key: dict[str, dict[str, list[tuple[str, str, str]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    has_tags = False
    rows = catalog.db.execute(
        "SELECT content_key, facet, value, value_norm, origin FROM tags WHERE status = 'active'"
    )
    for row in rows:
        has_tags = True
        canonical = alias_to_canonical.get(row["content_key"], row["content_key"])
        by_key[canonical][row["facet"]].append(
            (row["value"], row["value_norm"], row["origin"])
        )
    return by_key, has_tags


def _resolve_facets(
    raw_by_facet: dict[str, list[tuple[str, str, str]]],
) -> dict[str, tuple[str, ...]]:
    """Resolve active tags per facet using ``manual > rule > auto`` precedence."""
    resolved: dict[str, tuple[str, ...]] = {}
    for facet, entries in raw_by_facet.items():
        manual_entries = [e for e in entries if e[2] == "manual"]
        pool = manual_entries if manual_entries else entries

        # Deduplicate by value_norm, keeping highest origin rank's display casing.
        best_by_norm: dict[str, tuple[str, int]] = {}
        for value, value_norm, origin in pool:
            rank = ORIGIN_RANK.get(origin, 0)
            prev = best_by_norm.get(value_norm)
            if prev is None or rank > prev[1]:
                best_by_norm[value_norm] = (value, rank)

        resolved[facet] = tuple(
            val for _norm, (val, _rank) in sorted(best_by_norm.items())
        )
    return resolved


def _match_anchor_trim_index(
    dir_segments: Sequence[str],
    rules: Sequence[TagRule],
    anchor_facet: str,
    anchor_value_norm: str,
) -> int | None:
    """Return the index after the matched anchor segment, or ``None`` if unmatched."""
    if not dir_segments or not rules:
        return None
    seg_tokens = [tokenize(seg) for seg in dir_segments]
    n = len(seg_tokens)
    best_end: int | None = None

    for rule in rules:
        if rule.facet != anchor_facet or rule.value_norm != anchor_value_norm:
            continue
        for compiled in rule._compiled:
            m = len(compiled)
            if m == 0 or m > n:
                continue
            for i in range(n - m + 1):
                if all(
                    _contains_token_sequence(seg_tokens[i + j], compiled[j])
                    for j in range(m)
                ):
                    end = i + m
                    if best_end is None or end < best_end:
                        best_end = end
                    break
    return best_end


def _compute_subpath(
    effective_path: str,
    config: OrganizeConfig,
    known_store_names: set[str],
    anchor_facet: str | None,
    anchor_value: str | None,
) -> str:
    parent = PurePosixPath(effective_path).parent
    dir_segments = [p for p in parent.parts if p not in ("", ".", "/")]
    if not dir_segments:
        return ""

    trimmed: list[str]
    if anchor_facet is not None and anchor_value is not None:
        trim_idx = _match_anchor_trim_index(
            dir_segments,
            config.tag_rules.rules,
            anchor_facet,
            anchor_value.casefold(),
        )
    else:
        trim_idx = None

    if trim_idx is not None:
        trimmed = dir_segments[trim_idx:]
    elif dir_segments[0] in known_store_names:
        trimmed = dir_segments[1:]
    else:
        trimmed = dir_segments

    sanitized = [seg for raw in trimmed if (seg := sanitize_segment(raw))]
    return "/".join(sanitized)


def _review_row(
    file_id: int, store_name: str, src_path: str, effective_path: str, rule: str, reason: str
) -> OrganizeRow:
    target = f"{REVIEW_FOLDER}/{effective_path}"
    if target == src_path:
        return OrganizeRow(
            action=ACTION_KEEP,
            file_id=file_id,
            store=store_name,
            src_path=src_path,
            dst_path=src_path,
            rule=rule,
            reason=reason,
        )
    return OrganizeRow(
        action=ACTION_REVIEW,
        file_id=file_id,
        store=store_name,
        src_path=src_path,
        dst_path=target,
        rule=rule,
        reason=reason,
    )


def _select_rule(
    resolved: dict[str, tuple[str, ...]],
    config: OrganizeConfig,
) -> tuple[str | None, CompiledTemplate | None, str | None, str | None, str]:
    """Return ``(rule_key, template, anchor_facet, anchor_value, error_reason)``."""
    kind_vals = resolved.get("kind")
    if not kind_vals:
        return None, None, None, None, "missing tag: kind"
    if len(kind_vals) > 1:
        return (
            None,
            None,
            None,
            None,
            f"ambiguous tag: kind ({', '.join(kind_vals)})",
        )

    kind_val = kind_vals[0]
    kind_norm = kind_val.casefold()
    anchor_facet: str | None = None
    anchor_value: str | None = None

    if kind_norm == "document":
        present = [cat for cat in DOCUMENT_CATEGORIES if cat in resolved]
        if len(present) > 1:
            return (
                None,
                None,
                None,
                None,
                f"competing document categories: {', '.join(present)}",
            )
        if not present:
            return (
                None,
                None,
                None,
                None,
                "missing document category (school, job, or topic)",
            )
        cat = present[0]
        cat_vals = resolved[cat]
        if len(cat_vals) > 1:
            return (
                None,
                None,
                None,
                None,
                f"ambiguous tag: {cat} ({', '.join(cat_vals)})",
            )
        rule_key = f"document.{cat}"
        anchor_facet = cat
        anchor_value = cat_vals[0]
    else:
        rule_key = kind_norm

    template = config.templates.get(rule_key)
    if template is None:
        return None, None, None, None, f"no layout template for kind: {kind_val}"

    return rule_key, template, anchor_facet, anchor_value, ""


def _plan_single_file(
    *,
    file_id: int,
    store_name: str,
    src_path: str,
    size: int,
    content_key: str | None,
    has_conflict: bool,
    active_tags_by_key: dict[str, dict[str, list[tuple[str, str, str]]]],
    config: OrganizeConfig,
    known_store_names: set[str],
) -> OrganizeRow:
    if size == -1:
        return OrganizeRow(
            action=ACTION_SKIP,
            file_id=file_id,
            store=store_name,
            src_path=src_path,
            dst_path="",
            rule="",
            reason="cloud-native doc",
        )

    effective_path = _strip_review_prefix(src_path)

    if has_conflict:
        return _review_row(
            file_id, store_name, src_path, effective_path, "", "hash conflict"
        )

    if content_key is None:
        return _review_row(
            file_id, store_name, src_path, effective_path, "", "unhashed"
        )

    resolved = _resolve_facets(active_tags_by_key.get(content_key, {}))
    rule_key, template, anchor_facet, anchor_value, err = _select_rule(resolved, config)
    if template is None or rule_key is None:
        return _review_row(file_id, store_name, src_path, effective_path, "", err)

    subpath = _compute_subpath(
        effective_path, config, known_store_names, anchor_facet, anchor_value
    )

    values: dict[str, str | None] = {}
    referenced = (*template.required_placeholders, *template.optional_placeholders)
    for name in referenced:
        if name == "subpath":
            values[name] = subpath
            continue
        vals = resolved.get(name)
        if vals and len(vals) > 1:
            return _review_row(
                file_id,
                store_name,
                src_path,
                effective_path,
                rule_key,
                f"ambiguous tag: {name} ({', '.join(vals)})",
            )
        values[name] = vals[0] if vals else None

    rendered_dir, missing = template.render(values)
    if rendered_dir is None:
        return _review_row(
            file_id,
            store_name,
            src_path,
            effective_path,
            rule_key,
            f"missing required tag(s): {', '.join(missing)}",
        )

    filename = sanitize_filename(PurePosixPath(effective_path).name)
    target = f"{rendered_dir}/{filename}" if rendered_dir else filename

    if target == src_path:
        return OrganizeRow(
            action=ACTION_KEEP,
            file_id=file_id,
            store=store_name,
            src_path=src_path,
            dst_path=src_path,
            rule=rule_key,
            reason="already organized",
        )
    return OrganizeRow(
        action=ACTION_MOVE,
        file_id=file_id,
        store=store_name,
        src_path=src_path,
        dst_path=target,
        rule=rule_key,
        reason=f"layout {rule_key}",
    )


def _split_for_collision(dst_path: str) -> tuple[str, str, str]:
    p = PurePosixPath(dst_path)
    parent = "" if str(p.parent) == "." else p.parent.as_posix()
    return parent, p.stem, p.suffix


def _resolve_collisions(rows: Sequence[OrganizeRow]) -> tuple[OrganizeRow, ...]:
    """Deterministically resolve target path collisions (case-insensitive)."""
    claimed: set[str] = set()
    by_order = sorted(rows, key=lambda r: (r.src_path, r.file_id))
    updated: dict[int, OrganizeRow] = {}

    # Reserve keep paths first so moving/reviewing files never overwrite kept files.
    for row in by_order:
        if row.action == ACTION_KEEP:
            claimed.add(row.dst_path.casefold())
            updated[row.file_id] = row

    for row in by_order:
        if row.action in (ACTION_KEEP, ACTION_SKIP):
            updated.setdefault(row.file_id, row)
            continue

        candidate = row.dst_path
        if candidate.casefold() in claimed:
            parent, stem, suffix = _split_for_collision(candidate)
            n = 2
            while True:
                name = f"{stem} ({n}){suffix}"
                cand = f"{parent}/{name}" if parent else name
                if cand.casefold() not in claimed:
                    candidate = cand
                    break
                n += 1
            reason = f"{row.reason}; collision resolved" if row.reason else "collision resolved"
            row = OrganizeRow(
                action=row.action,
                file_id=row.file_id,
                store=row.store,
                src_path=row.src_path,
                dst_path=candidate,
                rule=row.rule,
                reason=reason,
            )

        claimed.add(candidate.casefold())
        updated[row.file_id] = row

    return tuple(updated[r.file_id] for r in by_order)


def _fallback_content_key(row: sqlite3.Row) -> str | None:
    for col in HASH_COLUMNS:
        digest = row[col]
        if digest:
            return f"{col}:{digest}"
    return None


def build_organize_plan(
    catalog: Catalog,
    *,
    store_name: str | None = None,
    rules_path: Path | str | None = None,
) -> OrganizePlan:
    """Build a read-only Library organisation plan for the target Store."""
    target_store = resolve_target_store(catalog, store_name=store_name)
    if rules_path is not None:
        config = load_organize_rules(rules_path, required=True)
        resolved_rules_path: Path | None = Path(rules_path)
    else:
        default_path = default_rules_path(catalog.path)
        config = load_organize_rules(default_path, required=False)
        resolved_rules_path = default_path if default_path.exists() else None

    idx = _build_content_index(catalog)
    active_tags_by_key, has_tags = _load_active_tags_by_key(catalog, idx.alias_to_canonical)
    known_store_names = {s.name for s in catalog.stores()}

    raw_rows: list[OrganizeRow] = []
    for file_row in catalog.files(target_store.id, present_only=True):
        src_path = file_row["rel_path"]
        if _is_excluded(src_path):
            continue

        path_key = (target_store.id, src_path)
        has_conflict = path_key in idx.conflict_group_by_path
        content_key = idx.path_to_canonical.get(path_key)
        if content_key is None and not has_conflict:
            content_key = _fallback_content_key(file_row)

        raw_rows.append(
            _plan_single_file(
                file_id=file_row["id"],
                store_name=target_store.name,
                src_path=src_path,
                size=file_row["size"],
                content_key=content_key,
                has_conflict=has_conflict,
                active_tags_by_key=active_tags_by_key,
                config=config,
                known_store_names=known_store_names,
            )
        )

    rows = _resolve_collisions(raw_rows)
    return OrganizePlan(
        store=target_store,
        rows=rows,
        has_tags=has_tags,
        rules_path=resolved_rules_path,
    )


def write_organize_plan(
    plan: OrganizePlan | Sequence[OrganizeRow], out: str | Path
) -> None:
    """Write ``organize.csv`` with the standard schema."""
    rows = plan.rows if isinstance(plan, OrganizePlan) else plan
    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=ORGANIZE_PLAN_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row.as_dict())


def read_organize_plan(path: str | Path) -> list[dict[str, str]]:
    """Read an ``organize.csv`` plan and validate its required columns."""
    with Path(path).open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if rows:
        missing = set(ORGANIZE_PLAN_FIELDS) - set(rows[0].keys())
        if missing:
            raise ValueError(f"organize plan file is missing columns: {sorted(missing)}")
    return rows
