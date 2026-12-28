"""Execute and undo reviewed Library organisation plans.

Every move — including files inside Atomic Folders — is performed individually
through ``Store.move()``, immediately updated in ``files.rel_path``, and
journaled with ``action = 'move'`` and ``dest_path`` so runs are resumable and
fully undoable in reverse order (ADR-0005).
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .catalog import Catalog
from .organize import ACTION_MOVE, ACTION_REVIEW, EXCLUDED_TOP_DIRS
from .stores.base import Store, UnsupportedOperation
from .stores.cloud import RcloneCloudStore
from .stores.local import LocalDiskStore

ACTIONABLE_ACTIONS: frozenset[str] = frozenset({ACTION_MOVE, ACTION_REVIEW})


@dataclass
class OrganizeApplyResult:
    run_id: str | None
    store_name: str | None = None
    moved: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    pruned_dirs: int = 0
    dry_run: bool = False


@dataclass
class OrganizeUndoResult:
    run_id: str
    restored: list[tuple[str, str]] = field(default_factory=list)
    conflicts: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    pruned_dirs: int = 0


@dataclass(frozen=True)
class _PlannedMove:
    file_id: int
    store_id: int
    store_name: str
    src: str
    dst: str


@dataclass(frozen=True)
class _MoveStep:
    file_id: int
    src: str
    dst: str
    is_temp: bool = False


def _validate_rel_path(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not raw or not raw.strip() or "\x00" in raw:
        raise ValueError(f"invalid {label}: {raw!r}")
    if raw.startswith(("/", "\\")):
        raise ValueError(f"{label} must be relative: {raw!r}")
    if len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":":
        raise ValueError(f"{label} must be relative: {raw!r}")
    parts = raw.replace("\\", "/").split("/")
    if any(seg in {".", ".."} for seg in parts):
        raise ValueError(f"{label} must not contain '.' or '..': {raw!r}")
    norm = posixpath.normpath(raw.replace("\\", "/")).strip("/")
    if not norm or norm in {".", ".."}:
        raise ValueError(f"invalid {label}: {raw!r}")
    top = norm.split("/", 1)[0]
    if top in EXCLUDED_TOP_DIRS:
        raise ValueError(f"{label} targets protected directory {top!r}: {raw!r}")
    return norm


def _parse_file_id(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _store_exists(store: Store, rel_path: str) -> bool:
    if isinstance(store, LocalDiskStore):
        raw_dst, dst_path, _ = store._resolve_within_root(rel_path)
        return raw_dst.is_symlink() or dst_path.exists()
    if isinstance(store, RcloneCloudStore):
        return store._entry_exists(store._validate_rel_path(rel_path))
    return any(entry.rel_path == rel_path for entry in store.list_entries())


def _make_temp_sibling(src: str, run_token: str, counter: int, occupied: set[str]) -> str:
    n = counter
    while True:
        candidate = f"{src}.__keepone_tmp_{run_token}_{n}"
        if candidate not in occupied:
            return candidate
        n += 1


def _order_moves(moves: Sequence[_PlannedMove], run_token: str) -> list[_MoveStep]:
    """Topologically order moves so chains execute tail-first, breaking cycles
    with a temporary sibling rename."""
    remaining: dict[str, _PlannedMove] = {m.src: m for m in moves}
    steps: list[_MoveStep] = []
    tmp_counter = 0

    while remaining:
        ready = sorted(
            (m for m in remaining.values() if m.dst not in remaining),
            key=lambda m: m.src,
        )
        if ready:
            for m in ready:
                if m.src in remaining and m.dst not in remaining:
                    steps.append(_MoveStep(file_id=m.file_id, src=m.src, dst=m.dst))
                    del remaining[m.src]
            continue

        pivot_src = min(remaining)
        pivot = remaining.pop(pivot_src)
        tmp_counter += 1
        occupied = set(remaining) | {m.dst for m in remaining.values()}
        tmp_path = _make_temp_sibling(pivot.src, run_token, tmp_counter, occupied)
        steps.append(
            _MoveStep(file_id=pivot.file_id, src=pivot.src, dst=tmp_path, is_temp=True)
        )
        remaining[tmp_path] = _PlannedMove(
            file_id=pivot.file_id,
            store_id=pivot.store_id,
            store_name=pivot.store_name,
            src=tmp_path,
            dst=pivot.dst,
        )

    return steps


def _resolve_store_names(
    catalog: Catalog, actionable: Sequence[Mapping[str, Any]]
) -> dict[str, int]:
    """Validate that every store referenced by actionable rows exists in catalog."""
    store_ids: dict[str, int] = {}
    for row in actionable:
        name = str(row.get("store") or "").strip()
        if not name:
            raise ValueError("plan row is missing store name")
        if name not in store_ids:
            try:
                store_ids[name] = catalog.store(name).id
            except KeyError as exc:
                raise ValueError(f"unknown store {name!r}") from exc
    return store_ids


def _validate_rows(
    catalog: Catalog,
    actionable: Sequence[Mapping[str, Any]],
    store_ids: Mapping[str, int],
) -> tuple[dict[int, list[_PlannedMove]], list[tuple[str, str]]]:
    """Validate rows and group executable moves by store_id."""
    by_store: dict[int, list[_PlannedMove]] = defaultdict(list)
    skipped: list[tuple[str, str]] = []
    seen_file_ids: set[int] = set()
    claimed_dst: set[tuple[int, str]] = set()

    for row in actionable:
        row_store = str(row.get("store") or "").strip()
        raw_src = str(row.get("src_path") or "")
        raw_dst = row.get("dst_path")
        label = raw_src or f"{row_store}:<unknown>"

        file_id = _parse_file_id(row.get("file_id"))
        if file_id is None:
            skipped.append((label, "missing or invalid file_id"))
            continue
        if file_id in seen_file_ids:
            skipped.append((label, "duplicate file_id in plan"))
            continue

        file_row = catalog.file(file_id)
        if file_row is None:
            skipped.append((label, "file not found in catalog"))
            continue
        if not file_row["present"]:
            skipped.append((label, "file marked missing in catalog"))
            continue

        expected_store_id = store_ids[row_store]
        if file_row["store_id"] != expected_store_id:
            skipped.append((label, "file store does not match catalog"))
            continue

        try:
            src_path = _validate_rel_path(raw_src, "src_path")
        except ValueError as exc:
            skipped.append((label, str(exc)))
            continue

        if file_row["rel_path"] != src_path:
            skipped.append((src_path, "src_path does not match catalog rel_path"))
            continue

        try:
            dst_path = _validate_rel_path(raw_dst, "dst_path")
        except ValueError as exc:
            skipped.append((src_path, str(exc)))
            continue

        if src_path == dst_path:
            skipped.append((src_path, "source and destination are identical"))
            continue

        dst_key = (expected_store_id, dst_path)
        if dst_key in claimed_dst:
            skipped.append((src_path, "duplicate destination in plan"))
            continue

        seen_file_ids.add(file_id)
        claimed_dst.add(dst_key)
        by_store[expected_store_id].append(
            _PlannedMove(
                file_id=file_id,
                store_id=expected_store_id,
                store_name=row_store,
                src=src_path,
                dst=dst_path,
            )
        )

    return by_store, skipped


def apply_organize_plan(
    catalog: Catalog,
    rows: Sequence[Mapping[str, Any]],
    *,
    dry_run: bool = False,
    prune: bool = True,
) -> OrganizeApplyResult:
    """Apply ``move`` and ``review`` rows from an organise plan.

    In ``dry_run`` mode, performs full validation, topological/cycle ordering,
    and live destination collision checks without creating a run or mutating
    the store or catalog.
    """
    actionable = [
        r
        for r in rows
        if str(r.get("action") or "").strip().lower() in ACTIONABLE_ACTIONS
    ]
    store_ids = _resolve_store_names(catalog, actionable)
    single_store_name = next(iter(store_ids)) if len(store_ids) == 1 else None

    by_store, initial_skipped = _validate_rows(catalog, actionable, store_ids)
    result = OrganizeApplyResult(
        run_id=None,
        store_name=single_store_name,
        skipped=list(initial_skipped),
        dry_run=dry_run,
    )

    stores_by_id: dict[int, Store] = {}
    for store_id in sorted(by_store):
        store = catalog.open_store_by_id(store_id)
        if not dry_run and isinstance(store, LocalDiskStore):
            store.require_writable("move")
        stores_by_id[store_id] = store

    if dry_run:
        for store_id in sorted(by_store):
            store = stores_by_id[store_id]
            moves = by_store[store_id]
            initial_src = {m.file_id: m.src for m in moves}
            steps = _order_moves(moves, "dryrun")
            vacated: set[str] = set()
            for step in steps:
                if not step.is_temp and step.dst not in vacated and _store_exists(store, step.dst):
                    result.skipped.append((initial_src[step.file_id], "destination already exists"))
                    continue
                vacated.add(step.src)
                if not step.is_temp:
                    result.moved.append((initial_src[step.file_id], step.dst))
        return result

    total_planned = sum(len(ms) for ms in by_store.values())
    run_id = catalog.new_run("organize", note=f"{total_planned} planned")
    result.run_id = run_id

    for src, reason in initial_skipped:
        catalog.journal(run_id, "move", src, "skipped", detail=reason)

    for store_id in sorted(by_store):
        store = stores_by_id[store_id]
        moves = by_store[store_id]
        initial_src = {m.file_id: m.src for m in moves}
        steps = _order_moves(moves, run_id)

        for step in steps:
            try:
                if _store_exists(store, step.dst):
                    reason = "destination already exists"
                    result.skipped.append((step.src, reason))
                    catalog.journal(
                        run_id,
                        "move",
                        step.src,
                        "skipped",
                        file_id=step.file_id,
                        dest_path=step.dst,
                        detail=reason,
                    )
                    continue
                dst_norm = store.move(step.src, step.dst)
            except FileExistsError as exc:
                if _store_exists(store, step.dst):
                    reason = "destination already exists"
                    result.skipped.append((step.src, reason))
                    catalog.journal(
                        run_id,
                        "move",
                        step.src,
                        "skipped",
                        file_id=step.file_id,
                        dest_path=step.dst,
                        detail=reason,
                    )
                else:
                    reason = str(exc)
                    result.failed.append((step.src, reason))
                    catalog.journal(
                        run_id,
                        "move",
                        step.src,
                        "failed",
                        file_id=step.file_id,
                        dest_path=step.dst,
                        detail=reason,
                    )
                continue
            except FileNotFoundError:
                reason = "source file not found"
                result.skipped.append((step.src, reason))
                catalog.journal(
                    run_id,
                    "move",
                    step.src,
                    "skipped",
                    file_id=step.file_id,
                    dest_path=step.dst,
                    detail=reason,
                )
                continue
            except (OSError, UnsupportedOperation, RuntimeError, ValueError) as exc:
                reason = str(exc)
                result.failed.append((step.src, reason))
                catalog.journal(
                    run_id,
                    "move",
                    step.src,
                    "failed",
                    file_id=step.file_id,
                    dest_path=step.dst,
                    detail=reason,
                )
                continue

            catalog.update_file_path(step.file_id, dst_norm)
            catalog.journal(
                run_id,
                "move",
                step.src,
                "done",
                file_id=step.file_id,
                dest_path=dst_norm,
            )
            if not step.is_temp:
                result.moved.append((initial_src[step.file_id], dst_norm))

    if prune and stores_by_id:
        for store_id in sorted(stores_by_id):
            result.pruned_dirs += stores_by_id[store_id].prune_empty_dirs()

    return result


def undo_organize_run(
    catalog: Catalog,
    run_id: str,
    *,
    prune: bool = True,
) -> OrganizeUndoResult:
    """Undo all completed ``move`` journal entries of ``run_id`` in reverse order."""
    run_row = catalog.run(run_id)
    if run_row is None:
        raise ValueError(f"unknown run {run_id!r}")

    entries = catalog.journal_entries(run_id, "move", status="done", reverse=True)
    result = OrganizeUndoResult(run_id=run_id)
    stores_by_id: dict[int, Store] = {}
    touched_store_ids: set[int] = set()

    for entry in entries:
        original_path: str = entry["original_path"]
        dest_path: str | None = entry["dest_path"]
        file_id: int | None = entry["file_id"]

        if file_id is None or dest_path is None:
            result.conflicts.append(
                (original_path, "journal entry is missing file_id or dest_path")
            )
            continue

        file_row = catalog.file(file_id)
        if file_row is None:
            result.conflicts.append((original_path, "file no longer exists in catalog"))
            continue

        store_id: int = file_row["store_id"]
        store = stores_by_id.get(store_id)
        if store is None:
            store = catalog.open_store_by_id(store_id)
            stores_by_id[store_id] = store

        try:
            if not _store_exists(store, dest_path):
                result.conflicts.append((dest_path, f"moved file not found at {dest_path}"))
                continue
            if _store_exists(store, original_path):
                result.conflicts.append(
                    (original_path, "something already exists at original path")
                )
                continue
            store.move(dest_path, original_path)
        except FileNotFoundError:
            result.conflicts.append((dest_path, f"moved file not found at {dest_path}"))
            continue
        except FileExistsError:
            result.conflicts.append(
                (original_path, "something already exists at original path")
            )
            continue
        except (OSError, UnsupportedOperation, RuntimeError, ValueError) as exc:
            result.failed.append((dest_path, str(exc)))
            continue

        catalog.update_file_path(file_id, original_path)
        catalog.db.execute(
            "UPDATE journal SET status = 'restored' WHERE id = ?", (entry["id"],)
        )
        catalog.commit()
        result.restored.append((dest_path, original_path))
        touched_store_ids.add(store_id)

    if prune and touched_store_ids:
        for store_id in sorted(touched_store_ids):
            result.pruned_dirs += stores_by_id[store_id].prune_empty_dirs()

    return result
