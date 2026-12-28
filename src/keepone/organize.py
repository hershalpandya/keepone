"""Read-only organiser planner for the KeepOne Library.

Turns content-keyed Tags and ``[layout]`` templates from ``rules.toml`` into a
reviewable ``organize.csv`` plan without mutating files on disk or ``catalog.db``.
"""

from __future__ import annotations

import sqlite3
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from .catalog import Catalog, KnownPath, StoreRecord, content_key_for_hashes
from .csv_plan import read_rows, write_rows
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
from .stores.base import (
    PROTECTED_TOP_DIRS,
    REVIEW_FOLDER,
    TEMP_MARKER,
    UnsupportedOperation,
    is_protected_path,
)
from .stores.registry import create_store
from .tags import ORIGIN_RANK, _build_content_index, _ContentIndex, known_paths_by_key
from .tags_auto import _EXT_TO_KIND
from .tags_query import _load_active_tags_by_key as _load_active_records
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

EXCLUDED_TOP_DIRS = PROTECTED_TOP_DIRS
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


def resolve_organize_store(catalog: Catalog, store_name: str | None = None) -> StoreRecord:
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
    return not norm or is_protected_path(norm)


def _path_key(rel_path: str) -> str:
    """Key under which two paths collide on macOS, Windows and exFAT volumes."""
    return unicodedata.normalize("NFC", rel_path).casefold()


def _detect_atomic_folders(
    rel_paths: Sequence[str], store_names: Collection[str] = ()
) -> dict[str, _AtomicFolder]:
    """Detect Atomic Folders from Store-relative file paths using outermost-marker-wins.

    ``_Review/`` and the consolidated ``<store>/`` folders hold unrelated files: a stray
    ``Makefile`` directly inside them does not turn everything into one project.
    """
    containers = {*store_names, *(f"{REVIEW_FOLDER}/{name}" for name in store_names)}
    candidates: dict[str, _AtomicFolder] = {}

    def record(folder_rel: str, kind: str, marker: str, marker_rel_path: str) -> None:
        if folder_rel == REVIEW_FOLDER:
            return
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
            if parent in containers:
                continue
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
        if not cleaned and part.casefold() in EXCLUDED_TOP_DIRS:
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
    if is_protected_path("/".join(cleaned)):
        raise ValueError(
            f"invalid .keepone-bundle destination in {marker_rel_path!r}: "
            f"cannot target excluded directory {cleaned[0]!r}"
        )
    return "/".join(cleaned)


def _read_bundle_destination(store_record: StoreRecord, marker_rel_path: str) -> str | None:
    """Destination line of a ``.keepone-bundle``, or ``None`` when the marker is empty.

    Raises ``ValueError`` for a destination outside the Library, and ``OSError`` or
    ``RuntimeError`` when the marker cannot be read.
    """
    store = create_store(store_record)
    try:
        text = store.read_text(marker_rel_path, max_bytes=4096)
    except (FileNotFoundError, UnsupportedOperation):
        return None
    for line in text.removeprefix("\ufeff").splitlines():
        stripped = line.strip()
        if stripped:
            return _validate_bundle_destination(stripped, marker_rel_path)
    return None


def _parent_dir_prefixes(rel_path: str) -> tuple[str, ...]:
    """Return parent directory prefixes from deepest to shallowest (e.g. a/b/c -> a/b, a)."""
    parts = [p for p in _normalize_rel(rel_path).split("/") if p]
    if len(parts) < 2:
        return ()
    return tuple("/".join(parts[:i]) for i in range(len(parts) - 1, 0, -1))


def _resolve_atomic_folders(
    atomic_folders: Mapping[str, _AtomicFolder],
    config: OrganizeConfig,
    store_record: StoreRecord,
    bundle_known_prefixes: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, _ResolvedAtomicFolder]:
    if not atomic_folders:
        return {}

    initial: list[_ResolvedAtomicFolder] = []

    def to_review(folder: _AtomicFolder, rule: str, reason: str) -> _ResolvedAtomicFolder:
        return _ResolvedAtomicFolder(
            folder=folder,
            target_root=f"{REVIEW_FOLDER}/{_strip_review_prefix(folder.folder_rel)}",
            rule=rule,
            reason=reason,
            is_review=True,
        )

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
                initial.append(to_review(folder, "atomic.code", "no layout template for kind: code"))
                continue
            rendered_dir, missing = template.render(values)
            if rendered_dir is None:
                initial.append(to_review(folder, "atomic.code", f"missing required tag(s): {', '.join(missing)}"))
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
        try:
            explicit_dst = _read_bundle_destination(store_record, folder.marker_rel_path)
        except (OSError, RuntimeError) as exc:
            # Its destination is unknown, so do not place the folder by a guess.
            reason = f"cannot read {folder.marker_rel_path!r}: {exc}"
            initial.append(to_review(folder, "atomic.bundle", reason))
            continue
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

        # Empty .keepone-bundle: check path-based [[override]] in rules.toml order
        # (matching _match_override precedence across current folder and Known Paths).
        matched_override: OverrideRule | None = None
        path_overrides = [ov for ov in config.overrides if not ov.requires_tags]
        stripped_folder = _strip_review_prefix(folder_rel)
        prefixes = bundle_known_prefixes.get(folder_rel, ()) if bundle_known_prefixes else ()
        for ov in path_overrides:
            if ov.matches_path(stripped_folder) or any(
                ov.matches_path(prefix) for prefix in prefixes
            ):
                matched_override = ov
                break

        if matched_override is not None:
            rendered_dir, missing = matched_override.template.render(values)
            if rendered_dir is None:
                initial.append(
                    to_review(
                        folder,
                        f"atomic.bundle ({matched_override.label})",
                        f"missing required tag(s): {', '.join(missing)}",
                    )
                )
                continue
            else:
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
            initial.append(to_review(folder, "atomic.bundle", "no layout template for kind: bundle"))
            continue
        rendered_dir, missing = template.render(values)
        if rendered_dir is None:
            initial.append(to_review(folder, "atomic.bundle", f"missing required tag(s): {', '.join(missing)}"))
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
            claimed_roots.add(_path_key(entry.target_root))
            allocated[entry.folder.folder_rel] = entry

    for entry in initial:
        if entry.folder.folder_rel in allocated:
            continue
        candidate = entry.target_root
        reason = entry.reason
        key = _path_key(candidate)
        nested = next(
            (c for c in claimed_roots if key.startswith(f"{c}/") or c.startswith(f"{key}/")), None
        )
        if nested is not None:
            allocated[entry.folder.folder_rel] = to_review(
                entry.folder,
                entry.rule,
                f"destination {candidate!r} overlaps another Atomic Folder ({nested!r})",
            )
            continue
        if key in claimed_roots:
            p = PurePosixPath(candidate)
            parent = "" if str(p.parent) == "." else p.parent.as_posix()
            base = p.name
            n = 2
            while True:
                cand_name = f"{base} ({n})"
                cand = f"{parent}/{cand_name}" if parent else cand_name
                if _path_key(cand) not in claimed_roots:
                    candidate = cand
                    break
                n += 1
            reason = f"{reason}; folder collision resolved"
        claimed_roots.add(_path_key(candidate))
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
    catalog: Catalog, idx: _ContentIndex
) -> dict[str, dict[str, list[tuple[str, str, str]]]]:
    """Read active tags into ``canonical_key -> facet -> [(value, value_norm, origin)]``.

    Uses the same merge as ``find``, so a tag you removed stays removed when two
    copies turn out to be the same content.
    """
    by_key: dict[str, dict[str, list[tuple[str, str, str]]]] = {}
    for key, records in _load_active_records(catalog, idx, reconcile=False).items():
        facets: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for rec in records:
            facets[rec.facet].append((rec.value, rec.value_norm, rec.origin))
        by_key[key] = facets
    return by_key


def _resolve_facets(
    raw_by_facet: dict[str, list[tuple[str, str, str]]],
) -> dict[str, tuple[str, ...]]:
    """Resolve active tags per facet with ``manual`` beating ``rule`` and ``auto``."""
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


def _compute_anchored_subpath(
    effective_path: str,
    known_store_names: set[str],
    known_paths: Sequence[str],
    trim_fn: Callable[[Sequence[str]], int | None] | None,
) -> str:
    parent = PurePosixPath(effective_path).parent
    dir_segments = [p for p in parent.parts if p not in ("", ".", "/")]

    trimmed: list[str] | None = None
    if trim_fn is not None:
        if dir_segments:
            trim_idx = trim_fn(dir_segments)
            if trim_idx is not None:
                trimmed = dir_segments[trim_idx:]
        if trimmed is None and known_paths:
            for kp_path in known_paths:
                kp_parent = PurePosixPath(kp_path).parent
                kp_segments = [p for p in kp_parent.parts if p not in ("", ".", "/")]
                if not kp_segments:
                    continue
                kp_trim = trim_fn(kp_segments)
                if kp_trim is not None:
                    trimmed = kp_segments[kp_trim:]
                    break

    if trimmed is None:
        if not dir_segments:
            return ""
        trimmed = dir_segments[1:] if dir_segments[0] in known_store_names else dir_segments

    sanitized = [seg for raw in trimmed if (seg := sanitize_segment(raw))]
    return "/".join(sanitized)


def _compute_subpath(
    effective_path: str,
    config: OrganizeConfig,
    known_store_names: set[str],
    anchor_facet: str | None,
    anchor_value: str | None,
    known_paths: Sequence[str] = (),
) -> str:
    trim_fn: Callable[[Sequence[str]], int | None] | None = None
    if anchor_facet is not None and anchor_value is not None:
        anchor_norm = anchor_value.casefold()

        def _trim(segs: Sequence[str]) -> int | None:
            return _match_anchor_trim_index(segs, config.tag_rules.rules, anchor_facet, anchor_norm)

        trim_fn = _trim
    return _compute_anchored_subpath(effective_path, known_store_names, known_paths, trim_fn)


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
    known_paths: Sequence[str] = (),
) -> OverrideRule | None:
    """Return the first ``[[override]]`` matching ``effective_path`` or Known Paths and tags."""
    for rule in overrides:
        if rule.matches(effective_path, resolved_facets):
            return rule
        if known_paths and any(
            rule.matches(kp_path, resolved_facets) for kp_path in known_paths
        ):
            return rule
    return None


def _compute_override_subpath(
    effective_path: str,
    override: OverrideRule,
    known_store_names: set[str],
    known_paths: Sequence[str] = (),
) -> str:
    return _compute_anchored_subpath(
        effective_path, known_store_names, known_paths, override.match_anchor_trim_index
    )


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

    if "subpath" in values:
        # Already under this template's own folder: what follows it is the subpath.
        # Without this, every re-run would nest the file one level deeper.
        base, _missing = template.render({**values, "subpath": None})
        folders = PurePosixPath(effective_path).parent.parts
        base_parts = tuple(p for p in (base or "").split("/") if p)
        if base_parts and _path_key("/".join(folders[: len(base_parts)])) == _path_key(
            "/".join(base_parts)
        ):
            rest = (sanitize_segment(p) for p in folders[len(base_parts) :])
            values["subpath"] = "/".join(p for p in rest if p)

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
    known_paths: Sequence[str] = (),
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
    override = _match_override(config.overrides, effective_path, resolved, known_paths)
    if override is not None:
        subpath = _compute_override_subpath(
            effective_path, override, known_store_names, known_paths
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
        effective_path,
        config,
        known_store_names,
        anchor_facet,
        anchor_value,
        known_paths,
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


def _numbered(dst_path: str, n: int) -> str:
    """``dst_path`` itself for ``n == 1``, else its ``stem (n).ext`` variant."""
    if n == 1:
        return dst_path
    parent, stem, suffix = _split_for_collision(dst_path)
    name = f"{stem} ({n}){suffix}"
    return f"{parent}/{name}" if parent else name


def _is_stem_sidecar(sidecar_src: str, parent_src: str) -> bool:
    """``IMG_1.xmp`` (named after the stem) rather than ``IMG_1.jpg.xmp``."""
    base = PurePosixPath(sidecar_src).stem
    return base.casefold() != PurePosixPath(parent_src).name.casefold()


class _Destinations:
    """Allocates collision-free destinations for files together with their Sidecars."""

    def __init__(self) -> None:
        self.claimed: set[str] = set()
        # First number worth trying per destination, so many equal names stay fast.
        self._next: dict[str, int] = {}
        # ``folder/stem`` -> source folders of the photos/videos (and of the stem-named
        # Sidecars) that use it: ``IMG_1.xmp`` must not sit next to a stranger's IMG_1.*
        self._primary_stems: dict[str, set[str]] = defaultdict(set)
        self._sidecar_stems: dict[str, set[str]] = defaultdict(set)

    @staticmethod
    def _stem_key(path: str) -> str:
        return _path_key(str(PurePosixPath(path).with_suffix("")))

    def reserve(self, dst: str, src: str, sidecar_srcs: Sequence[str] = ()) -> None:
        self.claimed.add(_path_key(dst))
        folder = str(PurePosixPath(src).parent)
        if PurePosixPath(src).suffix.casefold() in PRIMARY_SIDECAR_EXTS:
            self._primary_stems[self._stem_key(dst)].add(folder)
        if any(_is_stem_sidecar(s, src) for s in sidecar_srcs):
            self._sidecar_stems[self._stem_key(dst)].add(folder)

    def claim_file(self, dst: str) -> tuple[str, bool]:
        key = _path_key(dst)
        n = self._next.get(key, 1)
        while _path_key(_numbered(dst, n)) in self.claimed:
            n += 1
        self._next[key] = n + 1
        found = _numbered(dst, n)
        self.claimed.add(_path_key(found))
        return found, n > 1

    def _fits(self, dst: str, src: str, sidecar_srcs: Sequence[str]) -> bool:
        wanted = [dst, *(derive_sidecar_dst(dst, s, src) for s in sidecar_srcs)]
        if any(_path_key(w) in self.claimed for w in wanted):
            return False
        if PurePosixPath(src).suffix.casefold() not in PRIMARY_SIDECAR_EXTS:
            return True
        own = {str(PurePosixPath(src).parent)}
        stem = self._stem_key(dst)
        if self._sidecar_stems.get(stem, own) != own:
            return False
        has_stem_sidecar = any(_is_stem_sidecar(s, src) for s in sidecar_srcs)
        return not has_stem_sidecar or self._primary_stems.get(stem, own) == own

    def claim_group(self, dst: str, src: str, sidecar_srcs: Sequence[str]) -> tuple[str, bool]:
        """First ``dst`` variant where the file and all its Sidecars fit."""
        key = _path_key(dst)
        n = self._next.get(key, 1)
        while not self._fits(_numbered(dst, n), src, sidecar_srcs):
            n += 1
        self._next[key] = n + 1
        found = _numbered(dst, n)
        self.reserve(found, src, sidecar_srcs)
        return found, n > 1


def _resolve_collisions(
    rows: Sequence[OrganizeRow], sidecars: Mapping[int, Sequence[sqlite3.Row]]
) -> list[OrganizeRow]:
    """Give every row its final destination and add the rows of the bound Sidecars."""
    dests = _Destinations()
    ordered = sorted(rows, key=lambda r: (r.src_path, r.file_id))
    out: list[OrganizeRow] = []

    def srcs(row: OrganizeRow) -> list[str]:
        return [s["rel_path"] for s in sidecars.get(row.file_id, ())]

    # Files that stay where they are come first, so nothing is planned on top of them.
    for row in ordered:
        if row.action == ACTION_SKIP:
            dests.claimed.add(_path_key(row.src_path))
        elif row.action == ACTION_KEEP:
            dests.reserve(row.dst_path, row.src_path, srcs(row))
            for s in srcs(row):
                if _path_key(derive_sidecar_dst(row.dst_path, s, row.src_path)) == _path_key(s):
                    dests.claimed.add(_path_key(s))

    for row in ordered:
        if row.action in (ACTION_MOVE, ACTION_REVIEW):
            dst, collided = dests.claim_group(row.dst_path, row.src_path, srcs(row))
            if collided:
                reason = f"{row.reason}; collision resolved" if row.reason else "collision resolved"
                row = replace(row, dst_path=dst, reason=reason)
        out.append(row)
        for sidecar in sidecars.get(row.file_id, ()):
            out.append(_plan_sidecar(sidecar, row, dests))
    return out


def _plan_sidecar(
    sidecar: sqlite3.Row, parent: OrganizeRow, dests: _Destinations
) -> OrganizeRow:
    src = sidecar["rel_path"]
    row = OrganizeRow(
        action=parent.action,
        file_id=sidecar["id"],
        store=parent.store,
        src_path=src,
        dst_path=src,
        rule=SIDECAR_RULE,
        reason=f"{SIDECAR_REASON_PREFIX}{parent.src_path}",
    )
    if parent.action == ACTION_SKIP:
        return replace(row, dst_path="", reason=f"{row.reason} (parent skipped)")
    candidate = derive_sidecar_dst(parent.dst_path, src, parent.src_path)
    if candidate == src or (
        parent.action == ACTION_KEEP and _path_key(candidate) == _path_key(src)
    ):
        dests.claimed.add(_path_key(src))
        return replace(row, action=ACTION_KEEP)
    dst, collided = dests.claim_file(candidate)
    return replace(
        row,
        action=ACTION_REVIEW if parent.action == ACTION_REVIEW else ACTION_MOVE,
        dst_path=dst,
        reason=f"{row.reason}; collision resolved" if collided else row.reason,
    )


def find_sidecar_ids(catalog: Catalog) -> set[int]:
    """Ids of all Sidecars bound to a primary file, on every Store."""
    found: set[int] = set()
    for store in catalog.stores():
        found |= _bind_sidecars(list(catalog.files(store.id)), {}).keys()
    return found


def _collect_bundle_known_prefixes(
    file_rows: Sequence[sqlite3.Row],
    atomic_folders: Mapping[str, _AtomicFolder],
    organize_store_id: int,
    idx: _ContentIndex,
    known_paths_ordered: Mapping[str, tuple[KnownPath, ...]],
    kp_order_key: Callable[[KnownPath], tuple[bool, str, str]],
) -> dict[str, tuple[str, ...]]:
    """Collect deduplicated Known Path parent prefixes for each empty ``.keepone-bundle``."""
    bundle_known_paths: dict[str, list[KnownPath]] = defaultdict(list)
    for file_row in file_rows:
        if file_row["size"] <= 0:
            continue
        owner = _find_owning_atomic_folder(file_row["rel_path"], atomic_folders)
        if owner is None or owner.kind != "bundle":
            continue
        path_key = (organize_store_id, file_row["rel_path"])
        if path_key in idx.conflict_group_by_path:
            continue
        content_key = idx.path_to_canonical.get(path_key) or content_key_for_hashes(file_row)
        if content_key is not None:
            bundle_known_paths[owner.folder_rel].extend(known_paths_ordered.get(content_key, ()))
    bundle_known_prefixes: dict[str, tuple[str, ...]] = {}
    for folder_rel, kps in bundle_known_paths.items():
        seen_prefixes: set[str] = set()
        deduped: list[str] = []
        for kp in sorted(kps, key=kp_order_key):
            for prefix in _parent_dir_prefixes(kp.rel_path):
                if prefix not in seen_prefixes:
                    seen_prefixes.add(prefix)
                    deduped.append(prefix)
        bundle_known_prefixes[folder_rel] = tuple(deduped)
    return bundle_known_prefixes


def build_organize_plan(
    catalog: Catalog,
    *,
    store_name: str | None = None,
    rules_path: Path | str | None = None,
) -> OrganizePlan:
    """Build a read-only Library organisation plan for one Store."""
    organize_store = resolve_organize_store(catalog, store_name=store_name)
    if rules_path is not None:
        config = load_organize_rules(rules_path, required=True)
        resolved_rules_path: Path | None = Path(rules_path)
    else:
        default_path = default_rules_path(catalog.path)
        config = load_organize_rules(default_path, required=False)
        resolved_rules_path = default_path if default_path.exists() else None

    idx = _build_content_index(catalog)
    active_tags_by_key = _load_active_tags_by_key(catalog, idx)

    def _kp_order_key(kp: KnownPath) -> tuple[bool, str, str]:
        return (kp.store_name != organize_store.name, kp.store_name, kp.rel_path)

    raw_known_paths = known_paths_by_key(catalog, _index=idx)
    known_paths_ordered: dict[str, tuple[KnownPath, ...]] = {
        key: tuple(sorted(paths, key=_kp_order_key))
        for key, paths in raw_known_paths.items()
    }
    known_store_names = {s.name for s in catalog.stores()}

    file_rows = [
        file_row
        for file_row in catalog.files(organize_store.id, present_only=True)
        if not _is_excluded(file_row["rel_path"])
    ]
    atomic_folders = _detect_atomic_folders(
        [r["rel_path"] for r in file_rows], known_store_names
    )
    bundle_known_prefixes = _collect_bundle_known_prefixes(
        file_rows,
        atomic_folders,
        organize_store.id,
        idx,
        known_paths_ordered,
        _kp_order_key,
    )
    resolved_atomic = _resolve_atomic_folders(
        atomic_folders, config, organize_store, bundle_known_prefixes
    )
    sidecar_bindings = _bind_sidecars(file_rows, atomic_folders)
    sidecars: dict[int, list[sqlite3.Row]] = defaultdict(list)

    raw_rows: list[OrganizeRow] = []
    for file_row in file_rows:
        file_id = file_row["id"]
        if file_id in sidecar_bindings:
            sidecars[sidecar_bindings[file_id]["id"]].append(file_row)
            continue

        src_path = file_row["rel_path"]
        owner = _find_owning_atomic_folder(src_path, atomic_folders)
        if owner is not None:
            raw_rows.append(
                _plan_atomic_file(
                    file_id=file_id,
                    store_name=organize_store.name,
                    src_path=src_path,
                    size=file_row["size"],
                    resolved_folder=resolved_atomic[owner.folder_rel],
                )
            )
            continue

        path_key = (organize_store.id, src_path)
        has_conflict = path_key in idx.conflict_group_by_path
        content_key = idx.path_to_canonical.get(path_key)
        if content_key is None and not has_conflict:
            content_key = content_key_for_hashes(file_row)

        file_known_paths: tuple[str, ...] = ()
        if content_key is not None and file_row["size"] > 0 and not has_conflict:
            file_known_paths = tuple(
                kp.rel_path for kp in known_paths_ordered.get(content_key, ())
            )

        raw_rows.append(
            _plan_single_file(
                file_id=file_id,
                store_name=organize_store.name,
                src_path=src_path,
                size=file_row["size"],
                content_key=content_key,
                has_conflict=has_conflict,
                active_tags_by_key=active_tags_by_key,
                config=config,
                known_store_names=known_store_names,
                known_paths=file_known_paths,
            )
        )

    raw_rows = [
        replace(
            r,
            action=ACTION_SKIP,
            dst_path="",
            rule="",
            reason="left under a temporary name by an interrupted run: keepone organize undo "
            + r.src_path.rsplit(TEMP_MARKER, 1)[1].rsplit("_", 1)[0],
        )
        if TEMP_MARKER in r.src_path
        else r
        for r in raw_rows
    ]
    if organize_store.is_local:
        # Local volumes usually ignore letter case, so such a "move" would do nothing.
        raw_rows = [
            replace(
                r,
                action=ACTION_KEEP,
                dst_path=r.src_path,
                reason="already organized (differs only in letter case)",
            )
            if r.action in (ACTION_MOVE, ACTION_REVIEW)
            and _path_key(r.dst_path) == _path_key(r.src_path)
            else r
            for r in raw_rows
        ]

    rows = tuple(
        sorted(
            _resolve_collisions(raw_rows, sidecars),
            key=lambda r: (r.src_path, r.file_id),
        )
    )
    return OrganizePlan(
        store=organize_store,
        rows=rows,
        has_tags=bool(active_tags_by_key),
        rules_path=resolved_rules_path,
    )


def write_organize_plan(
    plan: OrganizePlan | Sequence[OrganizeRow], out: str | Path
) -> None:
    """Write ``organize.csv`` with the standard schema."""
    rows = plan.rows if isinstance(plan, OrganizePlan) else plan
    write_rows(out, ORGANIZE_PLAN_FIELDS, (row.as_dict() for row in rows))


def read_organize_plan(path: str | Path) -> list[dict[str, str]]:
    """Read an ``organize.csv`` plan and validate its required columns."""
    return read_rows(path, ORGANIZE_PLAN_FIELDS, what="organize plan")
