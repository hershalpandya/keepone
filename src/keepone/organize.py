"""Read-only organiser planner for the KeepOne Library.

Turns content-keyed Tags and ``[layout]`` templates from ``rules.toml`` into a
reviewable ``organize.csv`` plan without mutating files on disk or ``catalog.db``.
"""

from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .catalog import HASH_COLUMNS, Catalog, StoreRecord
from .organize_rules import (
    DOCUMENT_CATEGORIES,
    CompiledTemplate,
    OrganizeConfig,
    OverrideRule,
    load_organize_rules,
    sanitize_filename,
    sanitize_segment,
)
from .planner import PROTECTED_PRIORITY
from .stores.base import UnsupportedOperation
from .stores.registry import create_store
from .tags import ORIGIN_RANK, _build_content_index
from .tags_auto import _EXT_TO_KIND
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

PRIMARY_SIDECAR_EXTS: frozenset[str] = frozenset(
    ext for ext, kind in _EXT_TO_KIND.items() if kind in {"photo", "video"}
)
SIDECAR_RULE = "sidecar"
SIDECAR_REASON_PREFIX = "sidecar of "

BUNDLE_MARKER = ".keepone-bundle"
CODE_EXACT_MARKERS: frozenset[str] = frozenset(
    {
        ".git",
        "pyproject.toml",
        "setup.py",
        "package.json",
        "Cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "Makefile",
        "CMakeLists.txt",
    }
)
CODE_SUFFIX_MARKERS: tuple[str, ...] = (".sln", ".xcodeproj")
CODE_DIR_EXACT_MARKERS: frozenset[str] = frozenset({".git"})
CODE_DIR_SUFFIX_MARKERS: tuple[str, ...] = (".xcodeproj",)


@dataclass(frozen=True)
class _AtomicFolder:
    folder_rel: str
    kind: str  # "code" or "bundle"
    marker: str
    marker_rel_path: str


@dataclass(frozen=True)
class _ResolvedAtomicFolder:
    folder: _AtomicFolder
    target_root: str
    rule: str
    reason: str
    is_review: bool = False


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


def _detect_atomic_folders(rel_paths: Sequence[str]) -> dict[str, _AtomicFolder]:
    """Detect Atomic Folders from Store-relative file paths using outermost-marker-wins."""
    candidates: dict[str, _AtomicFolder] = {}

    def record(folder_rel: str, kind: str, marker: str, marker_rel_path: str) -> None:
        existing = candidates.get(folder_rel)
        if existing is None:
            candidates[folder_rel] = _AtomicFolder(
                folder_rel=folder_rel,
                kind=kind,
                marker=marker,
                marker_rel_path=marker_rel_path,
            )
            return
        # Explicit .keepone-bundle beats code markers for the same directory.
        if (kind == "bundle" and existing.kind != "bundle") or (
            kind == existing.kind and marker < existing.marker
        ):
            candidates[folder_rel] = _AtomicFolder(
                folder_rel=folder_rel,
                kind=kind,
                marker=marker,
                marker_rel_path=marker_rel_path,
            )

    for raw in rel_paths:
        norm = _normalize_rel(raw)
        if not norm or _is_excluded(norm):
            continue
        parts = norm.split("/")
        if len(parts) < 2:
            # Files directly at Store root cannot mark a non-empty Atomic Folder.
            continue

        # Check ancestor directory segments (.git/, *.xcodeproj/) with a non-empty parent.
        for i in range(1, len(parts) - 1):
            seg = parts[i]
            if seg in CODE_DIR_EXACT_MARKERS or any(
                seg.endswith(suf) for suf in CODE_DIR_SUFFIX_MARKERS
            ):
                folder_rel = "/".join(parts[:i])
                marker_rel = "/".join(parts[: i + 1])
                record(folder_rel, "code", seg, marker_rel)

        # Check file basename marker.
        name = parts[-1]
        parent = "/".join(parts[:-1])
        if name == BUNDLE_MARKER:
            record(parent, "bundle", BUNDLE_MARKER, norm)
        elif name in CODE_EXACT_MARKERS or any(
            name.endswith(suf) for suf in CODE_SUFFIX_MARKERS
        ):
            record(parent, "code", name, norm)

    if not candidates:
        return {}

    # Outermost-marker-wins: absorb nested Atomic Folders into their outermost ancestor.
    accepted: dict[str, _AtomicFolder] = {}
    for folder_rel in sorted(candidates, key=lambda p: (p.count("/"), p)):
        parts = folder_rel.split("/")
        absorbed = False
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in accepted:
                absorbed = True
                break
        if not absorbed:
            accepted[folder_rel] = candidates[folder_rel]
    return accepted


def _find_owning_atomic_folder(
    rel_path: str, atomic_folders: Mapping[str, _AtomicFolder]
) -> _AtomicFolder | None:
    if not atomic_folders:
        return None
    norm = _normalize_rel(rel_path)
    parts = norm.split("/")
    for i in range(1, len(parts)):
        prefix = "/".join(parts[:i])
        folder = atomic_folders.get(prefix)
        if folder is not None:
            return folder
    return None


def _validate_bundle_destination(raw_line: str, marker_rel_path: str) -> str:
    if "\x00" in raw_line:
        raise ValueError(
            f"invalid .keepone-bundle destination in {marker_rel_path!r}: contains NUL byte"
        )
    norm = raw_line.replace("\\", "/")
    if norm.startswith("/"):
        raise ValueError(
            f"invalid .keepone-bundle destination in {marker_rel_path!r}: "
            f"path must be relative: {raw_line!r}"
        )
    if len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":":
        raise ValueError(
            f"invalid .keepone-bundle destination in {marker_rel_path!r}: "
            f"drive letter not allowed: {raw_line!r}"
        )
    cleaned: list[str] = []
    for part in norm.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(
                f"invalid .keepone-bundle destination in {marker_rel_path!r}: "
                f"path traversal not allowed: {raw_line!r}"
            )
        if not cleaned and part in EXCLUDED_TOP_DIRS:
            raise ValueError(
                f"invalid .keepone-bundle destination in {marker_rel_path!r}: "
                f"cannot target excluded directory {part!r}"
            )
        seg = sanitize_segment(part)
        if not seg:
            raise ValueError(
                f"invalid .keepone-bundle destination in {marker_rel_path!r}: "
                f"invalid path segment {part!r}"
            )
        cleaned.append(seg)
    if not cleaned:
        raise ValueError(
            f"invalid .keepone-bundle destination in {marker_rel_path!r}: "
            f"destination cannot be empty: {raw_line!r}"
        )
    if cleaned[0] in EXCLUDED_TOP_DIRS:
        raise ValueError(
            f"invalid .keepone-bundle destination in {marker_rel_path!r}: "
            f"cannot target excluded directory {cleaned[0]!r}"
        )
    return "/".join(cleaned)


def _read_bundle_destination(store_record: StoreRecord, marker_rel_path: str) -> str | None:
    store = create_store(store_record)
    try:
        text = store.read_text(marker_rel_path, max_bytes=4096)
    except (FileNotFoundError, UnsupportedOperation, OSError):
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return _validate_bundle_destination(stripped, marker_rel_path)
    return None


def _resolve_atomic_folders(
    atomic_folders: Mapping[str, _AtomicFolder],
    config: OrganizeConfig,
    store_record: StoreRecord,
) -> dict[str, _ResolvedAtomicFolder]:
    if not atomic_folders:
        return {}

    initial: list[_ResolvedAtomicFolder] = []
    for folder_rel in sorted(atomic_folders):
        folder = atomic_folders[folder_rel]
        atomic_name = sanitize_segment(PurePosixPath(folder_rel).name) or "_"
        values: dict[str, str | None] = {
            "atomic_name": atomic_name,
            "project": atomic_name,
            "name": atomic_name,
            "subpath": "",
        }

        if folder.kind == "code":
            template = config.templates.get("code")
            if template is None:
                initial.append(
                    _ResolvedAtomicFolder(
                        folder=folder,
                        target_root=f"{REVIEW_FOLDER}/{folder_rel}",
                        rule="atomic.code",
                        reason="no layout template for kind: code",
                        is_review=True,
                    )
                )
                continue
            rendered_dir, missing = template.render(values)
            if rendered_dir is None:
                initial.append(
                    _ResolvedAtomicFolder(
                        folder=folder,
                        target_root=f"{REVIEW_FOLDER}/{folder_rel}",
                        rule="atomic.code",
                        reason=f"missing required tag(s): {', '.join(missing)}",
                        is_review=True,
                    )
                )
                continue
            initial.append(
                _ResolvedAtomicFolder(
                    folder=folder,
                    target_root=rendered_dir,
                    rule="atomic.code",
                    reason=f"atomic folder (code: {folder.marker})",
                )
            )
            continue

        # Bundle Atomic Folder (.keepone-bundle)
        explicit_dst = _read_bundle_destination(store_record, folder.marker_rel_path)
        if explicit_dst is not None:
            initial.append(
                _ResolvedAtomicFolder(
                    folder=folder,
                    target_root=explicit_dst,
                    rule="atomic.bundle",
                    reason=f"atomic folder (.keepone-bundle -> {explicit_dst})",
                )
            )
            continue

        # Empty .keepone-bundle: check path-based [[override]] first.
        matched_override: OverrideRule | None = None
        for ov in config.overrides:
            if not ov.requires_tags and ov.matches_path(folder_rel):
                matched_override = ov
                break

        if matched_override is not None:
            rendered_dir, missing = matched_override.template.render(values)
            if rendered_dir is not None:
                refs = set(matched_override.template.required_placeholders) | set(
                    matched_override.template.optional_placeholders
                )
                if refs & {"atomic_name", "project", "name"}:
                    target_root = rendered_dir
                else:
                    target_root = f"{rendered_dir}/{atomic_name}" if rendered_dir else atomic_name
                initial.append(
                    _ResolvedAtomicFolder(
                        folder=folder,
                        target_root=target_root,
                        rule=f"atomic.bundle ({matched_override.label})",
                        reason=(
                            f"atomic folder (empty .keepone-bundle; "
                            f"{_override_reason(matched_override)})"
                        ),
                    )
                )
                continue

        template = config.templates.get("bundle")
        if template is None:
            initial.append(
                _ResolvedAtomicFolder(
                    folder=folder,
                    target_root=f"{REVIEW_FOLDER}/{folder_rel}",
                    rule="atomic.bundle",
                    reason="no layout template for kind: bundle",
                    is_review=True,
                )
            )
            continue
        rendered_dir, missing = template.render(values)
        if rendered_dir is None:
            initial.append(
                _ResolvedAtomicFolder(
                    folder=folder,
                    target_root=f"{REVIEW_FOLDER}/{folder_rel}",
                    rule="atomic.bundle",
                    reason=f"missing required tag(s): {', '.join(missing)}",
                    is_review=True,
                )
            )
            continue
        initial.append(
            _ResolvedAtomicFolder(
                folder=folder,
                target_root=rendered_dir,
                rule="atomic.bundle",
                reason="atomic folder (empty .keepone-bundle)",
            )
        )

    # Non-merging root allocation: already-in-place folders reserve their root first.
    claimed_roots: set[str] = set()
    allocated: dict[str, _ResolvedAtomicFolder] = {}
    for entry in initial:
        if entry.is_review:
            allocated[entry.folder.folder_rel] = entry
            continue
        if entry.target_root == entry.folder.folder_rel:
            claimed_roots.add(entry.target_root.casefold())
            allocated[entry.folder.folder_rel] = entry

    for entry in initial:
        if entry.folder.folder_rel in allocated:
            continue
        candidate = entry.target_root
        reason = entry.reason
        if candidate.casefold() in claimed_roots:
            p = PurePosixPath(candidate)
            parent = "" if str(p.parent) == "." else p.parent.as_posix()
            base = p.name
            n = 2
            while True:
                cand_name = f"{base} ({n})"
                cand = f"{parent}/{cand_name}" if parent else cand_name
                if cand.casefold() not in claimed_roots:
                    candidate = cand
                    break
                n += 1
            reason = f"{reason}; folder collision resolved"
        claimed_roots.add(candidate.casefold())
        allocated[entry.folder.folder_rel] = _ResolvedAtomicFolder(
            folder=entry.folder,
            target_root=candidate,
            rule=entry.rule,
            reason=reason,
            is_review=entry.is_review,
        )

    return allocated


def _plan_atomic_file(
    *,
    file_id: int,
    store_name: str,
    src_path: str,
    size: int,
    resolved_folder: _ResolvedAtomicFolder,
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

    norm_src = _normalize_rel(src_path)
    folder_rel = resolved_folder.folder.folder_rel
    internal_rel = norm_src[len(folder_rel) + 1 :]
    dst_path = f"{resolved_folder.target_root}/{internal_rel}"

    if dst_path == src_path:
        return OrganizeRow(
            action=ACTION_KEEP,
            file_id=file_id,
            store=store_name,
            src_path=src_path,
            dst_path=src_path,
            rule=resolved_folder.rule,
            reason="already organized",
        )
    return OrganizeRow(
        action=ACTION_REVIEW if resolved_folder.is_review else ACTION_MOVE,
        file_id=file_id,
        store=store_name,
        src_path=src_path,
        dst_path=dst_path,
        rule=resolved_folder.rule,
        reason=resolved_folder.reason,
    )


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


def _match_override(
    overrides: Sequence[OverrideRule],
    effective_path: str,
    resolved_facets: Mapping[str, Sequence[str]] | None,
) -> OverrideRule | None:
    """Return the first ``[[override]]`` matching ``effective_path`` and tags."""
    for rule in overrides:
        if rule.matches(effective_path, resolved_facets):
            return rule
    return None


def _compute_override_subpath(
    effective_path: str,
    override: OverrideRule,
    known_store_names: set[str],
) -> str:
    parent = PurePosixPath(effective_path).parent
    dir_segments = [p for p in parent.parts if p not in ("", ".", "/")]
    if not dir_segments:
        return ""

    trim_idx = override.match_anchor_trim_index(dir_segments)
    if trim_idx is not None:
        trimmed = dir_segments[trim_idx:]
    elif dir_segments[0] in known_store_names:
        trimmed = dir_segments[1:]
    else:
        trimmed = dir_segments

    sanitized = [seg for raw in trimmed if (seg := sanitize_segment(raw))]
    return "/".join(sanitized)


def _override_reason(override: OverrideRule) -> str:
    parts: list[str] = []
    if override.match:
        parts.append(f"match {', '.join(override.match)}")
    if override.tags:
        tag_desc = ", ".join(f"{f}={v}" for f, v, _ in override.tags)
        parts.append(f"tags {tag_desc}")
    return f"{override.label}: {'; '.join(parts)}"


def _render_target_row(
    *,
    file_id: int,
    store_name: str,
    src_path: str,
    effective_path: str,
    rule_label: str,
    move_reason: str,
    template: CompiledTemplate,
    resolved: Mapping[str, tuple[str, ...]],
    subpath: str,
) -> OrganizeRow:
    values: dict[str, str | None] = {}
    referenced = (*template.required_placeholders, *template.optional_placeholders)
    for name in referenced:
        if name == "subpath":
            values[name] = subpath
            continue
        vals = resolved.get(name)
        if not vals and name == "atomic_name":
            if rule_label == "code":
                vals = resolved.get("project")
            elif rule_label == "bundle":
                vals = resolved.get("name")
        if vals and len(vals) > 1:
            return _review_row(
                file_id,
                store_name,
                src_path,
                effective_path,
                rule_label,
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
            rule_label,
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
            rule=rule_label,
            reason="already organized",
        )
    return OrganizeRow(
        action=ACTION_MOVE,
        file_id=file_id,
        store=store_name,
        src_path=src_path,
        dst_path=target,
        rule=rule_label,
        reason=move_reason,
    )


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
        override = _match_override(config.overrides, effective_path, None)
        if override is not None:
            subpath = _compute_override_subpath(
                effective_path, override, known_store_names
            )
            return _render_target_row(
                file_id=file_id,
                store_name=store_name,
                src_path=src_path,
                effective_path=effective_path,
                rule_label=override.label,
                move_reason=_override_reason(override),
                template=override.template,
                resolved={},
                subpath=subpath,
            )
        return _review_row(
            file_id, store_name, src_path, effective_path, "", "unhashed"
        )

    resolved = _resolve_facets(active_tags_by_key.get(content_key, {}))
    override = _match_override(config.overrides, effective_path, resolved)
    if override is not None:
        subpath = _compute_override_subpath(
            effective_path, override, known_store_names
        )
        return _render_target_row(
            file_id=file_id,
            store_name=store_name,
            src_path=src_path,
            effective_path=effective_path,
            rule_label=override.label,
            move_reason=_override_reason(override),
            template=override.template,
            resolved=resolved,
            subpath=subpath,
        )

    rule_key, template, anchor_facet, anchor_value, err = _select_rule(resolved, config)
    if template is None or rule_key is None:
        return _review_row(file_id, store_name, src_path, effective_path, "", err)

    subpath = _compute_subpath(
        effective_path, config, known_store_names, anchor_facet, anchor_value
    )
    return _render_target_row(
        file_id=file_id,
        store_name=store_name,
        src_path=src_path,
        effective_path=effective_path,
        rule_label=rule_key,
        move_reason=f"layout {rule_key}",
        template=template,
        resolved=resolved,
        subpath=subpath,
    )


def derive_sidecar_dst(parent_dst: str, sidecar_src: str, parent_src: str) -> str:
    """Compute a Sidecar's destination path from its parent's source and destination."""
    sidecar_name = PurePosixPath(sidecar_src).name
    xmp_suffix = PurePosixPath(sidecar_src).suffix
    parent_src_name = PurePosixPath(parent_src).name
    parent_dst_path = PurePosixPath(parent_dst)

    base = sidecar_name[: -len(xmp_suffix)] if xmp_suffix else sidecar_name
    if base.casefold() == parent_src_name.casefold():
        dst_name = f"{parent_dst_path.name}{xmp_suffix}"
    else:
        dst_name = f"{parent_dst_path.stem}{xmp_suffix}"

    parent_dir = "" if str(parent_dst_path.parent) == "." else parent_dst_path.parent.as_posix()
    return f"{parent_dir}/{dst_name}" if parent_dir else dst_name


def _bind_sidecars(
    file_rows: Sequence[sqlite3.Row],
    atomic_folders: Mapping[str, _AtomicFolder],
) -> dict[int, sqlite3.Row]:
    """Map bound ``.xmp`` Sidecar ``file_id`` to its sibling primary photo/video row."""
    by_dir: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in file_rows:
        if row["size"] == -1:
            continue
        src_path = row["rel_path"]
        if _find_owning_atomic_folder(src_path, atomic_folders) is not None:
            continue
        parent = PurePosixPath(_normalize_rel(src_path)).parent
        dir_key = "" if str(parent) == "." else parent.as_posix()
        by_dir[dir_key].append(row)

    bindings: dict[int, sqlite3.Row] = {}
    for dir_rows in by_dir.values():
        ordered = sorted(dir_rows, key=lambda r: (r["rel_path"], r["id"]))
        by_full_name: dict[str, sqlite3.Row] = {}
        by_stem: dict[str, sqlite3.Row] = {}

        for row in ordered:
            name = PurePosixPath(row["rel_path"]).name
            p = PurePosixPath(name)
            if p.suffix.casefold() in PRIMARY_SIDECAR_EXTS:
                by_full_name.setdefault(name.casefold(), row)
                by_stem.setdefault(p.stem.casefold(), row)

        if not by_full_name:
            continue

        for row in ordered:
            name = PurePosixPath(row["rel_path"]).name
            suffix = PurePosixPath(name).suffix
            if suffix.casefold() != ".xmp":
                continue
            base = name[: -len(suffix)]
            parent_row = by_full_name.get(base.casefold())
            if parent_row is None:
                parent_row = by_stem.get(base.casefold())
            if parent_row is not None:
                bindings[row["id"]] = parent_row

    return bindings


def _split_for_collision(dst_path: str) -> tuple[str, str, str]:
    p = PurePosixPath(dst_path)
    parent = "" if str(p.parent) == "." else p.parent.as_posix()
    return parent, p.stem, p.suffix


def _claim_unique_dst(candidate: str, claimed: set[str]) -> tuple[str, bool]:
    """Claim ``candidate`` or the next free ``stem (n).ext`` variant in ``claimed``."""
    collided = False
    if candidate.casefold() in claimed:
        collided = True
        parent, stem, suffix = _split_for_collision(candidate)
        n = 2
        while True:
            name = f"{stem} ({n}){suffix}"
            cand = f"{parent}/{name}" if parent else name
            if cand.casefold() not in claimed:
                candidate = cand
                break
            n += 1
    claimed.add(candidate.casefold())
    return candidate, collided


def _resolve_collisions_tracking(
    rows: Sequence[OrganizeRow],
    extra_reserved: AbstractSet[str] = frozenset(),
) -> tuple[tuple[OrganizeRow, ...], set[str]]:
    """Deterministically resolve target path collisions and return claimed keys."""
    claimed: set[str] = set(extra_reserved)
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

        candidate, collided = _claim_unique_dst(row.dst_path, claimed)
        if collided:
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

        updated[row.file_id] = row

    return tuple(updated[r.file_id] for r in by_order), claimed


def _resolve_collisions(rows: Sequence[OrganizeRow]) -> tuple[OrganizeRow, ...]:
    """Deterministically resolve target path collisions (case-insensitive)."""
    resolved, _ = _resolve_collisions_tracking(rows)
    return resolved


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

    file_rows = [
        file_row
        for file_row in catalog.files(target_store.id, present_only=True)
        if not _is_excluded(file_row["rel_path"])
    ]
    atomic_folders = _detect_atomic_folders([r["rel_path"] for r in file_rows])
    resolved_atomic = _resolve_atomic_folders(atomic_folders, config, target_store)
    sidecar_bindings = _bind_sidecars(file_rows, atomic_folders)
    sidecar_rows_by_id: dict[int, sqlite3.Row] = {}

    raw_rows: list[OrganizeRow] = []
    for file_row in file_rows:
        file_id = file_row["id"]
        if file_id in sidecar_bindings:
            sidecar_rows_by_id[file_id] = file_row
            continue

        src_path = file_row["rel_path"]
        owner = _find_owning_atomic_folder(src_path, atomic_folders)
        if owner is not None:
            raw_rows.append(
                _plan_atomic_file(
                    file_id=file_id,
                    store_name=target_store.name,
                    src_path=src_path,
                    size=file_row["size"],
                    resolved_folder=resolved_atomic[owner.folder_rel],
                )
            )
            continue

        path_key = (target_store.id, src_path)
        has_conflict = path_key in idx.conflict_group_by_path
        content_key = idx.path_to_canonical.get(path_key)
        if content_key is None and not has_conflict:
            content_key = _fallback_content_key(file_row)

        raw_rows.append(
            _plan_single_file(
                file_id=file_id,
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

    raw_by_id = {r.file_id: r for r in raw_rows}
    extra_reserved: set[str] = set()
    for sidecar_id, parent_file_row in sidecar_bindings.items():
        parent_raw = raw_by_id.get(parent_file_row["id"])
        if parent_raw is not None and parent_raw.action == ACTION_KEEP:
            sidecar_src = sidecar_rows_by_id[sidecar_id]["rel_path"]
            candidate = derive_sidecar_dst(
                parent_raw.dst_path,
                sidecar_src,
                parent_raw.src_path,
            )
            if candidate == sidecar_src:
                extra_reserved.add(candidate.casefold())

    non_sidecar_rows, claimed = _resolve_collisions_tracking(
        raw_rows, extra_reserved=extra_reserved
    )
    parent_by_id = {r.file_id: r for r in non_sidecar_rows}

    sidecar_plan_rows: list[OrganizeRow] = []
    ordered_sidecars = sorted(
        sidecar_rows_by_id.values(),
        key=lambda r: (r["rel_path"], r["id"]),
    )
    for sidecar_file_row in ordered_sidecars:
        sidecar_id = sidecar_file_row["id"]
        sidecar_src = sidecar_file_row["rel_path"]
        parent_row = parent_by_id[sidecar_bindings[sidecar_id]["id"]]

        if parent_row.action == ACTION_SKIP:
            sidecar_plan_rows.append(
                OrganizeRow(
                    action=ACTION_SKIP,
                    file_id=sidecar_id,
                    store=target_store.name,
                    src_path=sidecar_src,
                    dst_path="",
                    rule=SIDECAR_RULE,
                    reason=f"{SIDECAR_REASON_PREFIX}{parent_row.src_path} (parent skipped)",
                )
            )
            continue

        candidate = derive_sidecar_dst(
            parent_row.dst_path, sidecar_src, parent_row.src_path
        )
        base_reason = f"{SIDECAR_REASON_PREFIX}{parent_row.src_path}"
        if candidate == sidecar_src:
            claimed.add(candidate.casefold())
            sidecar_plan_rows.append(
                OrganizeRow(
                    action=ACTION_KEEP,
                    file_id=sidecar_id,
                    store=target_store.name,
                    src_path=sidecar_src,
                    dst_path=sidecar_src,
                    rule=SIDECAR_RULE,
                    reason=base_reason,
                )
            )
            continue

        candidate, collided = _claim_unique_dst(candidate, claimed)
        reason = f"{base_reason}; collision resolved" if collided else base_reason
        sidecar_plan_rows.append(
            OrganizeRow(
                action=ACTION_REVIEW if parent_row.action == ACTION_REVIEW else ACTION_MOVE,
                file_id=sidecar_id,
                store=target_store.name,
                src_path=sidecar_src,
                dst_path=candidate,
                rule=SIDECAR_RULE,
                reason=reason,
            )
        )

    rows = tuple(
        sorted(
            (*non_sidecar_rows, *sidecar_plan_rows),
            key=lambda r: (r.src_path, r.file_id),
        )
    )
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
