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
from pathlib import PurePosixPath
from typing import Any

from .catalog import Catalog
from .organize import (
    ACTION_MOVE,
    ACTION_REVIEW,
    EXCLUDED_TOP_DIRS,
    SIDECAR_REASON_PREFIX,
    SIDECAR_RULE,
    derive_sidecar_dst,
)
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
    parent_file_id: int | None = None


@dataclass(frozen=True)
class _MoveStep:
    file_id: int
    src: str
    dst: str
    is_temp: bool = False
    parent_file_id: int | None = None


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


_SIDECAR_REASON_SUFFIXES: tuple[str, ...] = (
    "; collision resolved",
    " (parent skipped)",
)


def _index_plan_rows(
    rows: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str], Mapping[str, Any]]:
    index: dict[tuple[str, str], Mapping[str, Any]] = {}
    for row in rows:
        store_name = str(row.get("store") or "").strip()
        raw_src = str(row.get("src_path") or "")
        if not store_name or not raw_src:
            continue
        index[(store_name, raw_src)] = row
        try:
            norm_src = _validate_rel_path(raw_src, "src_path")
        except ValueError:
            continue
        index.setdefault((store_name, norm_src), row)
    return index


def _find_sidecar_parent(
    row: Mapping[str, Any],
    rows_by_key: Mapping[tuple[str, str], Mapping[str, Any]],
) -> tuple[str, Mapping[str, Any]] | None:
    if str(row.get("rule") or "").strip() != SIDECAR_RULE:
        return None
    reason = str(row.get("reason") or "")
    if not reason.startswith(SIDECAR_REASON_PREFIX):
        return None
    store_name = str(row.get("store") or "").strip()
    candidate = reason[len(SIDECAR_REASON_PREFIX) :]
    if (store_name, candidate) in rows_by_key:
        return candidate, rows_by_key[(store_name, candidate)]
    for suffix in _SIDECAR_REASON_SUFFIXES:
        if candidate.endswith(suffix):
            stripped = candidate[: -len(suffix)]
            if (store_name, stripped) in rows_by_key:
                return stripped, rows_by_key[(store_name, stripped)]
    return None


def _is_collision_variant(current_dst: str, expected_dst: str) -> bool:
    cur = PurePosixPath(current_dst)
    exp = PurePosixPath(expected_dst)
    return (
        cur.parent == exp.parent
        and cur.suffix.casefold() == exp.suffix.casefold()
        and cur.stem.startswith(f"{exp.stem} (")
        and cur.stem.endswith(")")
    )


def _prepare_sidecar_lockstep(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[
    list[Mapping[str, Any]],
    dict[int, tuple[str, str]],
    list[tuple[str, str]],
]:
    """Filter to actionable rows and keep bound Sidecars in lockstep with parents.

    Returns ``(actionable_rows, sidecar_parent_keys_by_row_index, skipped)``.
    """
    rows_by_key = _index_plan_rows(rows)
    actionable: list[Mapping[str, Any]] = []
    sidecar_parents: dict[int, tuple[str, str]] = {}
    skipped: list[tuple[str, str]] = []

    for row in rows:
        action = str(row.get("action") or "").strip().lower()
        if action not in ACTIONABLE_ACTIONS:
            continue

        parent_info = _find_sidecar_parent(row, rows_by_key)
        if parent_info is None:
            actionable.append(row)
            continue

        parent_src, parent_row = parent_info
        parent_action = str(parent_row.get("action") or "").strip().lower()
        store_name = str(row.get("store") or "").strip()
        raw_sidecar_src = str(row.get("src_path") or "")

        if parent_action not in ACTIONABLE_ACTIONS:
            label = raw_sidecar_src or f"{store_name}:<unknown>"
            skipped.append((label, "parent skipped in plan"))
            continue

        effective_row: Mapping[str, Any] = row
        try:
            parent_dst_norm = _validate_rel_path(parent_row.get("dst_path"), "dst_path")
            parent_src_norm = _validate_rel_path(parent_src, "src_path")
            sidecar_src_norm = _validate_rel_path(raw_sidecar_src, "src_path")
        except ValueError:
            parent_src_norm = parent_src
        else:
            expected_dst = derive_sidecar_dst(
                parent_dst_norm, sidecar_src_norm, parent_src_norm
            )
            raw_cur_dst = row.get("dst_path")
            try:
                cur_dst_norm = _validate_rel_path(raw_cur_dst, "dst_path")
            except ValueError:
                cur_dst_norm = ""
            if cur_dst_norm != expected_dst and not (
                cur_dst_norm and _is_collision_variant(cur_dst_norm, expected_dst)
            ):
                updated = dict(row)
                updated["dst_path"] = expected_dst
                effective_row = updated

        sidecar_parents[len(actionable)] = (store_name, parent_src_norm)
        actionable.append(effective_row)

    return actionable, sidecar_parents, skipped


def _order_moves(moves: Sequence[_PlannedMove], run_token: str) -> list[_MoveStep]:
    """Topologically order moves so chains execute tail-first, breaking cycles
    with a temporary sibling rename."""
    remaining: dict[str, _PlannedMove] = {m.src: m for m in moves}
    steps: list[_MoveStep] = []
    tmp_counter = 0

    while remaining:
        remaining_ids = {m.file_id for m in remaining.values()}
        ready = sorted(
            (
                m
                for m in remaining.values()
                if m.dst not in remaining
                and (m.parent_file_id is None or m.parent_file_id not in remaining_ids)
            ),
            key=lambda m: (m.parent_file_id is not None, m.src),
        )
        if ready:
            for m in ready:
                if m.src in remaining and m.dst not in remaining:
                    steps.append(
                        _MoveStep(
                            file_id=m.file_id,
                            src=m.src,
                            dst=m.dst,
                            parent_file_id=m.parent_file_id,
                        )
                    )
                    del remaining[m.src]
            continue

        pivot = min(
            remaining.values(),
            key=lambda m: (m.parent_file_id is not None, m.src),
        )
        del remaining[pivot.src]
        tmp_counter += 1
        occupied = set(remaining) | {m.dst for m in remaining.values()}
        tmp_path = _make_temp_sibling(pivot.src, run_token, tmp_counter, occupied)
        steps.append(
            _MoveStep(
                file_id=pivot.file_id,
                src=pivot.src,
                dst=tmp_path,
                is_temp=True,
                parent_file_id=pivot.parent_file_id,
            )
        )
        remaining[tmp_path] = _PlannedMove(
            file_id=pivot.file_id,
            store_id=pivot.store_id,
            store_name=pivot.store_name,
            src=tmp_path,
            dst=pivot.dst,
            parent_file_id=pivot.parent_file_id,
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
    sidecar_parents: Mapping[int, tuple[str, str]] | None = None,
) -> tuple[dict[int, list[_PlannedMove]], list[tuple[str, str]]]:
    """Validate rows and group executable moves by store_id."""
    by_store: dict[int, list[_PlannedMove]] = defaultdict(list)
    skipped: list[tuple[str, str]] = []
    seen_file_ids: set[int] = set()
    claimed_dst: set[tuple[int, str]] = set()
    valid_moves_by_key: dict[tuple[str, str], _PlannedMove] = {}
    parents_map = sidecar_parents or {}

    def _validate_one(
        row: Mapping[str, Any],
        *,
        parent_file_id: int | None = None,
    ) -> _PlannedMove | None:
        row_store = str(row.get("store") or "").strip()
        raw_src = str(row.get("src_path") or "")
        raw_dst = row.get("dst_path")
        label = raw_src or f"{row_store}:<unknown>"

        file_id = _parse_file_id(row.get("file_id"))
        if file_id is None:
            skipped.append((label, "missing or invalid file_id"))
            return None
        if file_id in seen_file_ids:
            skipped.append((label, "duplicate file_id in plan"))
            return None

        file_row = catalog.file(file_id)
        if file_row is None:
            skipped.append((label, "file not found in catalog"))
            return None
        if not file_row["present"]:
            skipped.append((label, "file marked missing in catalog"))
            return None

        expected_store_id = store_ids[row_store]
        if file_row["store_id"] != expected_store_id:
            skipped.append((label, "file store does not match catalog"))
            return None

        try:
            src_path = _validate_rel_path(raw_src, "src_path")
        except ValueError as exc:
            skipped.append((label, str(exc)))
            return None

        if file_row["rel_path"] != src_path:
            skipped.append((src_path, "src_path does not match catalog rel_path"))
            return None

        try:
            dst_path = _validate_rel_path(raw_dst, "dst_path")
        except ValueError as exc:
            skipped.append((src_path, str(exc)))
            return None

        if src_path == dst_path:
            skipped.append((src_path, "source and destination are identical"))
            return None

        dst_key = (expected_store_id, dst_path)
        if dst_key in claimed_dst:
            skipped.append((src_path, "duplicate destination in plan"))
            return None

        seen_file_ids.add(file_id)
        claimed_dst.add(dst_key)
        move = _PlannedMove(
            file_id=file_id,
            store_id=expected_store_id,
            store_name=row_store,
            src=src_path,
            dst=dst_path,
            parent_file_id=parent_file_id,
        )
        by_store[expected_store_id].append(move)
        valid_moves_by_key[(row_store, src_path)] = move
        return move

    # Pass 1: validate non-Sidecar rows so parent file_ids are known.
    for idx, row in enumerate(actionable):
        if idx not in parents_map:
            _validate_one(row)

    # Pass 2: validate Sidecar rows in lockstep with their parents.
    for idx, row in enumerate(actionable):
        parent_key = parents_map.get(idx)
        if parent_key is None:
            continue
        parent_move = valid_moves_by_key.get(parent_key)
        if parent_move is None:
            row_store = str(row.get("store") or "").strip()
            raw_src = str(row.get("src_path") or "")
            label = raw_src or f"{row_store}:<unknown>"
            skipped.append((label, "parent move was not executed"))
            continue
        _validate_one(row, parent_file_id=parent_move.file_id)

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
    actionable, sidecar_parents, sidecar_skipped = _prepare_sidecar_lockstep(rows)
    store_ids = _resolve_store_names(catalog, actionable)
    single_store_name = next(iter(store_ids)) if len(store_ids) == 1 else None

    by_store, validation_skipped = _validate_rows(
        catalog, actionable, store_ids, sidecar_parents
    )
    initial_skipped = [*sidecar_skipped, *validation_skipped]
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
            unmoved_parents: set[int] = set()
            for step in steps:
                if (
                    step.parent_file_id is not None
                    and step.parent_file_id in unmoved_parents
                ):
                    result.skipped.append(
                        (initial_src[step.file_id], "parent move was not executed")
                    )
                    unmoved_parents.add(step.file_id)
                    continue
                if not step.is_temp and step.dst not in vacated and _store_exists(store, step.dst):
                    result.skipped.append((initial_src[step.file_id], "destination already exists"))
                    unmoved_parents.add(step.file_id)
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
        unmoved_parents = set()

        for step in steps:
            if (
                step.parent_file_id is not None
                and step.parent_file_id in unmoved_parents
            ):
                reason = "parent move was not executed"
                result.skipped.append((initial_src[step.file_id], reason))
                catalog.journal(
                    run_id,
                    "move",
                    step.src,
                    "skipped",
                    file_id=step.file_id,
                    dest_path=step.dst,
                    detail=reason,
                )
                unmoved_parents.add(step.file_id)
                continue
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
                    unmoved_parents.add(step.file_id)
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
                unmoved_parents.add(step.file_id)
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
                unmoved_parents.add(step.file_id)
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
                unmoved_parents.add(step.file_id)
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
