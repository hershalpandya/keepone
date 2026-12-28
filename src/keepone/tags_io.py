"""Portable JSONL export and import for content-keyed Tags and Known Paths.

Exports both active Tags and ``removed`` tombstones along with all known hashes,
file size, and Known Paths so Tags and placement memory can move between
Catalogs without relying on identical file paths or hash algorithms.
"""

from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .catalog import HASH_COLUMNS, Catalog
from .tags import (
    ORIGIN_RANK,
    _build_content_index,
    _candidate_wins,
    known_paths_by_key,
    reconcile_keys,
)

_VALID_STATUSES = ("active", "removed")


@dataclass(frozen=True)
class ExportResult:
    path: Path
    exported_keys: int
    exported_tags: int
    reconciled_keys: int


@dataclass(frozen=True)
class ImportResult:
    path: Path
    records_read: int
    matched_local: int
    unmatched_preserved: int
    tags_added: int
    tags_updated: int
    tags_unchanged: int
    dry_run: bool


@dataclass(frozen=True)
class _ParsedTag:
    facet: str
    value: str
    value_norm: str
    origin: str
    status: str
    updated_at: float


@dataclass(frozen=True)
class _ParsedRecord:
    content_key: str
    hashes: dict[str, str]
    size: int | None
    paths: tuple[str, ...]
    tags: list[_ParsedTag]


def export_tags(catalog: Catalog, out_path: str | Path) -> ExportResult:
    """Export all tags (active and removed tombstones) to a JSONL file."""
    path = Path(out_path)
    idx = _build_content_index(catalog)
    reconciled = reconcile_keys(catalog, _index=idx)
    kp_by_key = known_paths_by_key(catalog, _index=idx)

    rows = catalog.db.execute(
        "SELECT content_key, facet, value, value_norm, origin, status, updated_at"
        " FROM tags"
        " ORDER BY content_key, facet, value_norm"
    ).fetchall()

    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        grouped[row["content_key"]].append(
            {
                "facet": row["facet"],
                "value": row["value"],
                "origin": row["origin"],
                "status": row["status"],
                "updated_at": row["updated_at"],
            }
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    exported_tags = 0
    sorted_keys = sorted(
        set(grouped) | {ck for ck in kp_by_key if ck not in idx.conflict_keys}
    )
    if os.name == "posix":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.chmod(path, 0o600)
        fh_ctx = os.fdopen(fd, "w", encoding="utf-8")
    else:
        fh_ctx = path.open("w", encoding="utf-8")
    with fh_ctx as fh:
        for ck in sorted_keys:
            hashes: dict[str, str] = {}
            algo = ""
            digest = ""
            if ":" in ck:
                algo, digest = ck.split(":", 1)
                if algo and digest:
                    hashes[algo] = digest

            ms = idx.group_members.get(ck, [])
            for m in ms:
                for col in HASH_COLUMNS:
                    val = getattr(m, col)
                    if val:
                        hashes[col] = val

            size: int | None = ms[0].size if ms else None
            # If no present copies remain (e.g. a local SSD was wiped after consolidating
            # to a cloud Store with a weaker hash), recover companion hashes and size from
            # historical files rows so tags.jsonl still links across hash algorithms on import.
            if not ms and algo in HASH_COLUMNS and digest and ck not in idx.conflict_keys:
                hist_rows = catalog.db.execute(
                    f"SELECT size, sha256, md5, sha1, quickxor FROM files"
                    f" WHERE {algo} = ? AND size > 0",
                    (digest,),
                ).fetchall()
                hist_sizes = {int(r["size"]) for r in hist_rows}
                if len(hist_sizes) == 1:
                    col_vals: dict[str, set[str]] = {c: set() for c in HASH_COLUMNS}
                    for r in hist_rows:
                        for c in HASH_COLUMNS:
                            if r[c]:
                                col_vals[c].add(r[c])
                    if all(len(v) <= 1 for v in col_vals.values()):
                        hist_size = next(iter(hist_sizes))
                        recovered = {c: next(iter(vals)) for c, vals in col_vals.items() if vals}
                        if not catalog._has_hash_conflict(hist_size, recovered):
                            size = hist_size
                            hashes.update(recovered)

            kps = kp_by_key.get(ck, [])
            paths = sorted(
                {f"{m.store.name}:{p}" for m in ms for p in (m.rel_path, *m.aliases)}
                | {f"{kp.store_name}:{kp.rel_path}" for kp in kps}
            )
            tag_dicts = grouped.get(ck, [])
            exported_tags += len(tag_dicts)

            record = {
                "content_key": ck,
                "hashes": hashes,
                "size": size,
                "paths": paths,
                "tags": tag_dicts,
            }
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    return ExportResult(
        path=path,
        exported_keys=len(sorted_keys),
        exported_tags=exported_tags,
        reconciled_keys=reconciled,
    )


def _parse_tag_entry(entry: object, line_no: int) -> _ParsedTag:
    if not isinstance(entry, dict):
        raise ValueError(f"line {line_no}: tag entry must be an object")

    facet_raw = entry.get("facet")
    if not isinstance(facet_raw, str):
        raise ValueError(f"line {line_no}: tag 'facet' must be a string")
    facet = facet_raw.strip().lower()
    if not facet or any(ch.isspace() for ch in facet):
        raise ValueError(f"line {line_no}: invalid tag facet {facet_raw!r}")

    value_raw = entry.get("value")
    if not isinstance(value_raw, str):
        raise ValueError(f"line {line_no}: tag 'value' must be a string")
    value = value_raw.strip()
    if not value:
        raise ValueError(f"line {line_no}: tag 'value' cannot be empty")

    origin = entry.get("origin")
    if not isinstance(origin, str) or origin not in ORIGIN_RANK:
        raise ValueError(f"line {line_no}: invalid tag origin {origin!r}")

    status = entry.get("status")
    if status not in _VALID_STATUSES:
        raise ValueError(f"line {line_no}: invalid tag status {status!r}")

    updated_raw = entry.get("updated_at")
    if isinstance(updated_raw, bool) or not isinstance(updated_raw, (int, float)):
        raise ValueError(f"line {line_no}: tag 'updated_at' must be a number")

    return _ParsedTag(
        facet=facet,
        value=value,
        value_norm=value.casefold(),
        origin=origin,
        status=status,
        updated_at=float(updated_raw),
    )


def _parse_record(line: str, line_no: int) -> _ParsedRecord:
    try:
        raw = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ValueError(f"line {line_no}: invalid JSON: {exc.msg}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"line {line_no}: record must be a JSON object")

    content_key = raw.get("content_key")
    if not isinstance(content_key, str) or not content_key.strip():
        raise ValueError(f"line {line_no}: 'content_key' must be a non-empty string")
    content_key = content_key.strip()

    hashes_raw = raw.get("hashes")
    hashes: dict[str, str] = {}
    if hashes_raw is not None:
        if not isinstance(hashes_raw, dict):
            raise ValueError(f"line {line_no}: 'hashes' must be an object")
        for algo, digest in hashes_raw.items():
            if not isinstance(algo, str) or not algo or not isinstance(digest, str) or not digest:
                raise ValueError(f"line {line_no}: 'hashes' entries must be non-empty strings")
            hashes[algo] = digest

    size_raw = raw.get("size")
    if size_raw is None:
        size: int | None = None
    elif isinstance(size_raw, bool) or not isinstance(size_raw, int):
        raise ValueError(f"line {line_no}: 'size' must be an integer or null")
    else:
        size = size_raw

    paths_raw = raw.get("paths")
    if paths_raw is None:
        paths: tuple[str, ...] = ()
    elif not isinstance(paths_raw, list) or not all(isinstance(p, str) for p in paths_raw):
        raise ValueError(f"line {line_no}: 'paths' must be a list of strings")
    else:
        paths = tuple(paths_raw)

    tags_raw = raw.get("tags")
    if not isinstance(tags_raw, list):
        raise ValueError(f"line {line_no}: 'tags' must be a list")
    tags = [_parse_tag_entry(entry, line_no) for entry in tags_raw]

    return _ParsedRecord(content_key=content_key, hashes=hashes, size=size, paths=paths, tags=tags)


def _candidate_keys(content_key: str, hashes: dict[str, str]) -> list[str]:
    merged = dict(hashes)
    if ":" in content_key:
        algo, digest = content_key.split(":", 1)
        if algo and digest and algo not in merged:
            merged[algo] = digest

    ordered: list[str] = []
    seen: set[str] = set()
    for col in HASH_COLUMNS:
        col_digest = merged.get(col)
        if col_digest:
            key = f"{col}:{col_digest}"
            if key not in seen:
                seen.add(key)
                ordered.append(key)

    for algo in sorted(merged):
        if algo not in HASH_COLUMNS:
            key = f"{algo}:{merged[algo]}"
            if key not in seen:
                seen.add(key)
                ordered.append(key)

    if content_key not in seen:
        ordered.append(content_key)
    return ordered


def _best_fallback_key(content_key: str, hashes: dict[str, str]) -> str:
    merged = dict(hashes)
    if ":" in content_key:
        algo, digest = content_key.split(":", 1)
        if algo and digest and algo not in merged:
            merged[algo] = digest

    for col in HASH_COLUMNS:
        col_digest = merged.get(col)
        if col_digest:
            return f"{col}:{col_digest}"
    return content_key


def import_tags(
    catalog: Catalog,
    in_path: str | Path,
    *,
    dry_run: bool = False,
) -> ImportResult:
    """Import tags from a JSONL file using deterministic merge precedence."""
    path = Path(in_path)
    records: list[_ParsedRecord] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, 1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            records.append(_parse_record(stripped, line_no))

    idx = _build_content_index(catalog)
    if not dry_run:
        reconcile_keys(catalog, _index=idx)

    state: dict[tuple[str, str, str], tuple[str, str, str, float]] = {}
    for row in catalog.db.execute(
        "SELECT content_key, facet, value, value_norm, origin, status, updated_at FROM tags"
    ):
        ck = row["content_key"]
        if dry_run:
            ck = idx.alias_to_canonical.get(ck, ck)
        key = (ck, row["facet"], row["value_norm"])
        existing = state.get(key)
        if existing is None or _candidate_wins(
            row["origin"], row["updated_at"], existing[1], existing[3]
        ):
            state[key] = (row["value"], row["origin"], row["status"], row["updated_at"])

    matched_local = 0
    unmatched_preserved = 0
    tags_added = 0
    tags_updated = 0
    tags_unchanged = 0

    for record in records:
        candidates = _candidate_keys(record.content_key, record.hashes)
        has_conflict = any(cand in idx.conflict_keys for cand in candidates)
        target_ck: str | None = None
        local_size: int | None = None
        size_mismatch = False
        for cand in candidates:
            local_ck = idx.alias_to_canonical.get(cand)
            if local_ck is None:
                continue
            local_ms = idx.group_members.get(local_ck, [])
            if record.size is not None and local_ms and local_ms[0].size != record.size:
                size_mismatch = True
                continue
            target_ck = local_ck
            local_size = local_ms[0].size if local_ms else None
            matched_local += 1
            break

        if target_ck is None:
            fallback_ck = _best_fallback_key(record.content_key, record.hashes)
            if size_mismatch and fallback_ck in idx.alias_to_canonical:
                continue
            target_ck = fallback_ck
            unmatched_preserved += 1

        allow_known_paths = (
            (record.size is None or record.size > 0)
            and (local_size is None or local_size > 0)
            and not has_conflict
            and target_ck not in idx.conflict_keys
        )
        if not dry_run and allow_known_paths:
            for entry in record.paths:
                store_name, sep, rel_path = entry.partition(":")
                if sep and store_name.strip():
                    catalog.record_known_path(target_ck, store_name.strip(), rel_path, mtime=None)

        for tag in record.tags:
            state_key = (target_ck, tag.facet, tag.value_norm)
            existing = state.get(state_key)
            if existing is None:
                tags_added += 1
                state[state_key] = (tag.value, tag.origin, tag.status, tag.updated_at)
                if not dry_run:
                    catalog.db.execute(
                        "INSERT INTO tags("
                        "content_key, facet, value, value_norm, origin, status, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            target_ck,
                            tag.facet,
                            tag.value,
                            tag.value_norm,
                            tag.origin,
                            tag.status,
                            tag.updated_at,
                        ),
                    )
            elif _candidate_wins(tag.origin, tag.updated_at, existing[1], existing[3]):
                tags_updated += 1
                state[state_key] = (tag.value, tag.origin, tag.status, tag.updated_at)
                if not dry_run:
                    catalog.db.execute(
                        "UPDATE tags SET value = ?, origin = ?, status = ?, updated_at = ?"
                        " WHERE content_key = ? AND facet = ? AND value_norm = ?",
                        (
                            tag.value,
                            tag.origin,
                            tag.status,
                            tag.updated_at,
                            target_ck,
                            tag.facet,
                            tag.value_norm,
                        ),
                    )
            else:
                tags_unchanged += 1

    if not dry_run:
        catalog.commit()

    return ImportResult(
        path=path,
        records_read=len(records),
        matched_local=matched_local,
        unmatched_preserved=unmatched_preserved,
        tags_added=tags_added,
        tags_updated=tags_updated,
        tags_unchanged=tags_unchanged,
        dry_run=dry_run,
    )
