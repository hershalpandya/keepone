"""Execute and undo reviewed Library organisation plans.

Every move — including files inside Atomic Folders — is performed individually
through ``Store.move()`` (ADR-0005) and journaled with ``action = 'move'``:

1. a ``pending`` entry with both paths is committed;
2. the file is moved;
3. ``files.rel_path`` and the entry's ``done`` status are committed together.

A run that stops between those steps leaves a ``pending`` (or, for undo,
``undoing``) entry, which the next apply or undo settles by looking at the Store.
"""

from __future__ import annotations

import posixpath
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any

from .catalog import Catalog
from .cloud import duplicate_path_message
from .organize import (
    ACTION_MOVE,
    ACTION_REVIEW,
    SIDECAR_REASON_PREFIX,
    SIDECAR_RULE,
    TEMP_MARKER,
    derive_sidecar_dst,
)
from .stores.base import DuplicateCloudPathError, Store, UnsupportedOperation, is_protected_path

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
    warnings: list[str] = field(default_factory=list)


@dataclass
class OrganizeUndoResult:
    run_id: str
    restored: list[tuple[str, str]] = field(default_factory=list)
    conflicts: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    pruned_dirs: int = 0
    warnings: list[str] = field(default_factory=list)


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
    if is_protected_path(norm):
        raise ValueError(f"{label} targets a protected directory: {raw!r}")
    return norm


def _parse_file_id(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _make_temp_sibling(src: str, run_token: str, counter: int, occupied: set[str]) -> str:
    n = counter
    while True:
        candidate = f"{src}{TEMP_MARKER}{run_token}_{n}"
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
    # On case-insensitive volumes ``A.txt`` and ``a.txt`` are one file. Compare that way
    # unless this very plan holds both, which proves the Store tells them apart.
    folded = len({m.src.casefold() for m in moves}) == len(moves)

    def key(path: str) -> str:
        return path.casefold() if folded else path

    remaining: dict[str, _PlannedMove] = {key(m.src): m for m in moves}
    parked: set[int] = set()
    steps: list[_MoveStep] = []

    def is_free(m: _PlannedMove) -> bool:
        return key(m.dst) not in remaining

    while remaining:
        waiting_ids = {m.file_id for m in remaining.values()}
        ready = sorted(
            (
                m
                for m in remaining.values()
                if is_free(m) and (m.parent_file_id is None or m.parent_file_id not in waiting_ids)
            ),
            # Sidecars first, right behind their photo: if one cannot follow, the photo's old
            # place is then still free to move it back to.
            key=lambda m: (m.parent_file_id is None, m.src),
        )
        if not ready and all(m.file_id in parked for m in remaining.values()):
            # Only an edited plan gets here (a photo sent to its own Sidecar's path).
            # Every file is parked, so any whose destination is free can go.
            ready = sorted((m for m in remaining.values() if is_free(m)), key=lambda m: m.src)
        if ready:
            for m in ready:
                if key(m.src) in remaining and is_free(m):
                    steps.append(
                        _MoveStep(
                            file_id=m.file_id,
                            src=m.src,
                            dst=m.dst,
                            parent_file_id=m.parent_file_id,
                        )
                    )
                    del remaining[key(m.src)]
            continue

        pivot = min(
            (m for m in remaining.values() if m.file_id not in parked),
            key=lambda m: (m.parent_file_id is not None, m.src),
        )
        del remaining[key(pivot.src)]
        parked.add(pivot.file_id)
        occupied = {m.src for m in remaining.values()} | {m.dst for m in remaining.values()}
        tmp_path = _make_temp_sibling(pivot.src, run_token, len(parked), occupied)
        steps.append(
            _MoveStep(
                file_id=pivot.file_id,
                src=pivot.src,
                dst=tmp_path,
                is_temp=True,
                parent_file_id=pivot.parent_file_id,
            )
        )
        remaining[key(tmp_path)] = replace(pivot, src=tmp_path)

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

        dst_key = (expected_store_id, dst_path.casefold())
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


_MOVE_ERRORS = (OSError, UnsupportedOperation, RuntimeError, ValueError)
_PARENT_UNMOVED = "parent move was not executed"
_SOURCE_GONE = "source file not found"
_WAITS_FOR_UNKNOWN = (
    "another file may be at this path: an earlier move there has not been settled yet"
)


def _move_failure(store: Store, dst: str, exc: Exception) -> tuple[str, str]:
    """Classify a failed ``Store.move()`` as ``(journal status, reason)``."""
    if isinstance(exc, FileNotFoundError):
        return "skipped", _SOURCE_GONE
    if isinstance(exc, FileExistsError):
        try:
            occupied = store.exists(dst)
        except _MOVE_ERRORS:
            occupied = False
        if occupied:
            return "skipped", "destination already exists"
    return "failed", str(exc)


def _git_trees(moves: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Map each moved git repository root (source -> destination)."""
    trees: dict[str, str] = {}
    for src, dst in moves:
        s, d = src.split("/"), dst.split("/")
        if ".git" not in s[:-1] or ".git" not in d[:-1]:
            continue
        i, j = s.index(".git"), d.index(".git")
        if s[i:] == d[j:] and i > 0 and j > 0:
            trees.setdefault("/".join(s[:i]), "/".join(d[:j]))
    return trees


class _GitTrees:
    """Takes the empty folders of moved git repositories along, once per repository."""

    def __init__(self, store: Store, warnings: list[str]) -> None:
        self._store = store
        self._warnings = warnings
        self._carried: dict[str, bool] = {}

    def follow(self, src: str, dst: str) -> None:
        for src_root, dst_root in _git_trees([(src, dst)]).items():
            if src_root in self._carried:
                continue
            try:
                self._store.carry_empty_dirs(src_root, dst_root)
                self._carried[src_root] = True
            except _MOVE_ERRORS as exc:
                self._carried[src_root] = False
                self._warnings.append(f"could not copy empty folders of {src_root}: {exc}")

    def emptied(self) -> list[str]:
        """Old repository folders that hold nothing git still needs."""
        return [root for root, ok in self._carried.items() if ok]


def _prune(
    store: Store, moved: Sequence[tuple[str, str]], trees: _GitTrees, warnings: list[str]
) -> int:
    """Remove the folders these moves emptied. Never fails a run that already moved files."""
    vacated = {posixpath.dirname(src) for src, _ in moved}
    try:
        return store.prune_empty_dirs(vacated, moved_trees=trees.emptied())
    except _MOVE_ERRORS as exc:
        warnings.append(f"could not remove empty folders: {exc}")
        return 0


def _locate(store: Store, src: str, dst: str) -> str | None:
    """Which of the two paths holds the file after a failed move; ``None`` if unknown.

    A provider or network drive can report an error after the move went through.
    """
    try:
        if store.exists_live(src):
            return src
        return dst if store.exists_live(dst) else None
    except _MOVE_ERRORS:
        return None


class _OutcomeUnknown(RuntimeError):
    """The Store cannot say where the file is. Its journal entry stays open."""


def _move_back(
    catalog: Catalog, store: Store, entry: Any, *, redo: bool = False
) -> None:
    """Undo one journaled move (or, with ``redo``, repeat it), keeping the journal truthful
    whatever happens in between."""
    old, new = entry["original_path"], entry["dest_path"]
    src, dst = (old, new) if redo else (new, old)
    before, during, after = (
        ("restored", "pending", "done") if redo else ("done", "undoing", "restored")
    )
    catalog.set_journal_status(entry["id"], during)
    try:
        store.move(src, dst)
    except (FileNotFoundError, FileExistsError, DuplicateCloudPathError):
        catalog.set_journal_status(entry["id"], before)
        raise
    except _MOVE_ERRORS as exc:
        found = _locate(store, src, dst)
        if found is None:
            raise _OutcomeUnknown(
                f"{exc}; not known whether {src} moved, the next apply or undo will check"
            ) from exc
        if found == src:
            catalog.set_journal_status(entry["id"], before)
            raise
    catalog.settle_move(entry["id"], after, entry["file_id"], dst)


def settle_interrupted_moves(catalog: Catalog) -> list[str]:
    """Close journal entries left open by a run that stopped halfway, and move files back
    that it left under a temporary name. Returns warnings.

    What cannot be settled now (a Store that is not connected, a path that cannot be
    read) stays open for the next run and never blocks work on other files.
    """
    open_entries = list(
        catalog.db.execute(
            "SELECT j.*, f.store_id FROM journal j JOIN files f ON f.id = j.file_id"
            " WHERE j.action = 'move' AND (j.status IN ('pending', 'undoing')"
            " OR (j.status = 'done' AND f.present = 1 AND f.rel_path = j.dest_path AND instr(j.dest_path, ?) > 0))"
            # Newest first: only a file's last step says where it is now.
            " ORDER BY j.id DESC",
            (TEMP_MARKER,),
        )
    )
    warnings: list[str] = []
    stores: dict[int, Store | None] = {}
    unknown: set[int] = set()  # files whose newest step stays open: leave older steps alone
    for e in open_entries:
        if e["file_id"] in unknown:
            continue
        try:
            store_id = e["store_id"]
            if store_id not in stores:
                candidate = catalog.open_store_by_id(store_id)
                stores[store_id] = candidate if candidate.is_available() else None
            store = stores[store_id]
            if store is None:
                raise RuntimeError("the Store is not connected")
            _settle_entry(catalog, store, e)
        except _MOVE_ERRORS as exc:
            unknown.add(e["file_id"])
            warnings.append(
                f"run {e['run_id']} stopped at {e['original_path']} and could not be settled: {exc}"
            )
    return warnings


def _open_paths(catalog: Catalog) -> dict[int, set[str]]:
    """Per Store, both paths of every move whose outcome is still unknown.

    No other file may move to or from them: the file could be at either one, and once
    another file takes one of the places, nobody can tell the two apart.
    """
    found: dict[int, set[str]] = defaultdict(set)
    for e in catalog.db.execute(
        "SELECT j.original_path, j.dest_path, f.store_id FROM journal j"
        " JOIN files f ON f.id = j.file_id"
        " WHERE j.action = 'move' AND j.status IN ('pending', 'undoing')"
    ):
        found[e["store_id"]] |= {e["original_path"].casefold(), e["dest_path"].casefold()}
    return found


def _settle_entry(catalog: Catalog, store: Store, e: Any) -> None:
    status = e["status"]
    file_row = catalog.file(e["file_id"])
    if file_row["rel_path"] != (e["original_path"] if status == "pending" else e["dest_path"]):
        # A newer step already settled where this file is.
        if status != "done":
            catalog.set_journal_status(e["id"], "failed" if status == "pending" else "done")
        return
    if status != "done":
        at_src, at_dst = store.exists(e["original_path"]), store.exists(e["dest_path"])
        if not at_src and not at_dst and file_row["present"]:
            raise RuntimeError("the file is at neither place; scan the Store if you removed it")
        if status == "undoing":
            if at_src and not at_dst:
                catalog.settle_move(e["id"], "restored", e["file_id"], e["original_path"])
                return
            catalog.set_journal_status(e["id"], "done")
        elif at_dst and not at_src:
            catalog.settle_move(e["id"], "done", e["file_id"], e["dest_path"])
        else:
            catalog.set_journal_status(e["id"], "failed", "interrupted before the move")
            return
    if TEMP_MARKER in e["dest_path"]:
        if _place_used_since(catalog, e, file_row["store_id"]):
            raise RuntimeError(
                "its old place has been used since; undo the newest organise run first"
            )
        _move_back(catalog, store, e)


def _place_used_since(catalog: Catalog, entry: Any, store_id: int) -> bool:
    """Whether a later move that still stands put another file where this one came from.

    Even if that place is free again, undoing the later moves needs it to stay free.
    """
    old_place = entry["original_path"].casefold()
    return any(
        row["dest_path"].casefold() == old_place
        for row in catalog.db.execute(
            "SELECT j.dest_path FROM journal j JOIN files f ON f.id = j.file_id"
            " WHERE j.action = 'move' AND j.status = 'done' AND j.id > ?"
            " AND j.file_id != ? AND f.store_id = ?",
            (entry["id"], entry["file_id"], store_id),
        )
    )


def _blocked_sidecar(
    store: Store,
    step: _MoveStep,
    sidecars: Mapping[int, Sequence[_PlannedMove]],
    still_occupied: Callable[[str], bool],
) -> str | None:
    """Destination of a Sidecar of ``step`` that is taken, so neither should move."""
    for sc in sidecars.get(step.file_id, ()):
        if still_occupied(sc.dst) and store.exists(sc.dst):
            return sc.dst
    return None


def _sidecars_by_parent(moves: Sequence[_PlannedMove]) -> dict[int, list[_PlannedMove]]:
    found: dict[int, list[_PlannedMove]] = defaultdict(list)
    for m in moves:
        if m.parent_file_id is not None:
            found[m.parent_file_id].append(m)
    return found


def _dry_run_store(
    store: Store, moves: Sequence[_PlannedMove], result: OrganizeApplyResult
) -> None:
    initial_src = {m.file_id: m.src for m in moves}
    sidecars = _sidecars_by_parent(moves)
    planned_src = {m.src.casefold() for m in moves}
    vacated: set[str] = set()
    unmoved: set[int] = set()
    for step in _order_moves(moves, "dryrun"):
        src = initial_src[step.file_id]
        if step.file_id in unmoved:
            continue
        reason: str | None = None
        try:
            if step.parent_file_id in unmoved:
                reason = _PARENT_UNMOVED
            elif (
                not step.is_temp
                and step.dst.casefold() not in vacated
                and store.exists(step.dst)
            ):
                reason = "destination already exists"
            elif taken := _blocked_sidecar(
                store, step, sidecars, lambda dst: dst.casefold() not in planned_src
            ):
                reason = f"Sidecar destination already exists: {taken}"
        except _MOVE_ERRORS as exc:
            result.failed.append((src, str(exc)))
            unmoved.add(step.file_id)
            continue
        if reason is not None:
            result.skipped.append((src, reason))
            unmoved.add(step.file_id)
            continue
        vacated.add(step.src.casefold())
        if not step.is_temp:
            result.moved.append((src, step.dst))


class _StoreApply:
    """Moves the files of one Store. A photo and its Sidecars move together, or go back."""

    def __init__(
        self,
        catalog: Catalog,
        store: Store,
        moves: Sequence[_PlannedMove],
        run_id: str,
        result: OrganizeApplyResult,
        open_paths: set[str] | None = None,
    ) -> None:
        self.open_paths = set() if open_paths is None else open_paths
        self.catalog = catalog
        self.store = store
        self.moves = moves
        self.run_id = run_id
        self.result = result
        self.initial_src = {m.file_id: m.src for m in moves}
        self.trees = _GitTrees(store, result.warnings)
        self.unmoved: set[int] = set()
        self.moved: dict[int, tuple[str, str]] = {}
        #: every ``(from, to)`` that really happened, including moves back
        self.vacated: list[tuple[str, str]] = []
        self._steps_done: dict[int, list[dict[str, Any]]] = defaultdict(list)
        self._recorded_sources: set[int] = set()

    def run(self) -> None:
        sidecars = _sidecars_by_parent(self.moves)
        planned_src = {m.src.casefold() for m in self.moves}
        for step in _order_moves(self.moves, self.run_id):
            if step.file_id in self.unmoved:
                continue
            if step.parent_file_id in self.unmoved:
                self._refuse(step, "skipped", _PARENT_UNMOVED)
                continue
            if not self.open_paths.isdisjoint((step.src.casefold(), step.dst.casefold())):
                self._refuse(step, "failed", _WAITS_FOR_UNKNOWN)
                continue
            try:
                taken = _blocked_sidecar(
                    self.store, step, sidecars, lambda dst: dst.casefold() not in planned_src
                )
            except _MOVE_ERRORS as exc:
                self._refuse(step, "failed", str(exc))
                continue
            if taken:
                self._refuse(step, "skipped", f"Sidecar destination already exists: {taken}")
                continue
            self._move(step)
        self.result.moved.extend(self.moved.values())

    def _move(self, step: _MoveStep) -> None:
        if step.file_id not in self._recorded_sources:
            self.catalog.record_file_known_path(
                step.file_id, self.initial_src[step.file_id]
            )
            self._recorded_sources.add(step.file_id)
        link = None if step.parent_file_id is None else f"{_SIDECAR_LINK}{step.parent_file_id}"
        entry_id = self.catalog.journal(
            self.run_id, "move", step.src, "pending",
            file_id=step.file_id, dest_path=step.dst, detail=link,
        )
        try:
            dst = self.store.move(step.src, step.dst)
        except DuplicateCloudPathError as exc:
            self._refuse(step, "failed", str(exc), entry_id)
            return
        except (FileNotFoundError, FileExistsError) as exc:
            status, reason = _move_failure(self.store, step.dst, exc)
            self._refuse(step, status, reason, entry_id)
            return
        except _MOVE_ERRORS as exc:
            found = _locate(self.store, step.src, step.dst)
            if found is None:
                # Leave the entry pending: only a later look at the Store can settle it.
                self.unmoved.add(step.file_id)
                self.open_paths |= {step.src.casefold(), step.dst.casefold()}
                group = step.parent_file_id or step.file_id
                self._steps_done[group] = [
                    done for done in self._steps_done[group] if done["file_id"] != step.file_id
                ]
                self.result.failed.append(
                    (
                        self.initial_src[step.file_id],
                        f"{exc}; not known whether it moved, the next apply or undo will check",
                    )
                )
                return
            if found == step.src:
                self._refuse(step, "failed", str(exc), entry_id)
                return
            dst = step.dst
        self.catalog.settle_move(entry_id, "done", step.file_id, dst)
        self._steps_done[step.parent_file_id or step.file_id].append(
            {
                "id": entry_id,
                "file_id": step.file_id,
                "original_path": step.src,
                "dest_path": dst,
            }
        )
        if step.is_temp:
            return
        self.moved[step.file_id] = (self.initial_src[step.file_id], dst)
        self.vacated.append((step.src, dst))
        self.trees.follow(self.initial_src[step.file_id], dst)

    def _refuse(
        self, step: _MoveStep, status: str, reason: str, entry_id: int | None = None
    ) -> None:
        """Record that a file does not move, and move back what already did of its group."""
        self.unmoved.add(step.file_id)
        if entry_id is None:
            self.catalog.journal(
                self.run_id, "move", step.src, status,
                file_id=step.file_id, dest_path=step.dst, detail=reason,
            )
        else:
            self.catalog.set_journal_status(entry_id, status, reason)
        src = self.initial_src[step.file_id]
        # A Sidecar that no longer exists does not hold its photo back.
        gone = step.parent_file_id is not None and reason == _SOURCE_GONE
        done = [] if gone else self._steps_done.pop(step.parent_file_id or step.file_id, [])
        stuck: set[int] = set()
        for entry in reversed(done):
            file_id = entry["file_id"]
            if file_id in stuck:
                continue
            try:
                if entry["original_path"].casefold() in self.open_paths:
                    raise RuntimeError(_WAITS_FOR_UNKNOWN)
                _move_back(self.catalog, self.store, entry)
            except _MOVE_ERRORS as exc:
                stuck.add(file_id)
                if isinstance(exc, _OutcomeUnknown):
                    self.moved.pop(file_id, None)
                    self.open_paths |= {
                        entry["original_path"].casefold(), entry["dest_path"].casefold()
                    }
                problem = f"now at {entry['dest_path']} (could not move it back: {exc})"
                if file_id == step.file_id:
                    status, reason = "failed", f"{reason}; {problem}"
                else:
                    self.unmoved.add(file_id)
                    self.result.warnings.append(
                        f"{self.initial_src[file_id]} is separated from {src}: {problem}"
                    )
                continue
            self.vacated.append((entry["dest_path"], entry["original_path"]))
            if self.moved.pop(file_id, None) or file_id != step.file_id:
                self.unmoved.add(file_id)
                if entry["original_path"] == self.initial_src[file_id]:
                    self.result.skipped.append(
                        (self.initial_src[file_id], f"moved back, because {src} could not move")
                    )
        target = self.result.skipped if status == "skipped" else self.result.failed
        target.append((src, reason))


_SIDECAR_LINK = "sidecar of file "


def apply_organize_plan(
    catalog: Catalog,
    rows: Sequence[Mapping[str, Any]],
    *,
    dry_run: bool = False,
    prune: bool = True,
    on_run: Callable[[str], None] | None = None,
) -> OrganizeApplyResult:
    """Apply ``move`` and ``review`` rows from an organise plan.

    In ``dry_run`` mode, performs full validation, topological/cycle ordering,
    and live destination collision checks without creating a run or mutating
    the store or catalog. ``on_run`` receives the run id before anything moves.
    """
    settled = [] if dry_run else settle_interrupted_moves(catalog)
    open_paths = _open_paths(catalog)
    actionable, sidecar_parents, sidecar_skipped = _prepare_sidecar_lockstep(rows)
    store_ids = _resolve_store_names(catalog, actionable)
    by_store, validation_skipped = _validate_rows(
        catalog, actionable, store_ids, sidecar_parents
    )
    initial_skipped = [*sidecar_skipped, *validation_skipped]
    result = OrganizeApplyResult(
        run_id=None,
        store_name=next(iter(store_ids)) if len(store_ids) == 1 else None,
        skipped=list(initial_skipped),
        dry_run=dry_run,
        warnings=settled,
    )
    stores = {store_id: catalog.open_store_by_id(store_id) for store_id in sorted(by_store)}

    if dry_run:
        for store_id, store in stores.items():
            _dry_run_store(store, by_store[store_id], result)
        return result

    for store in stores.values():
        store.require_writable("move")

    works: dict[int, _StoreApply] = {}
    with ExitStack() as stack:
        for store in stores.values():
            stack.enter_context(store.batch_listing())

        total_planned = sum(len(ms) for ms in by_store.values())
        run_id = catalog.new_run("organize", note=f"{total_planned} planned")
        result.run_id = run_id
        if on_run is not None:
            on_run(run_id)
        for src, reason in initial_skipped:
            catalog.journal(run_id, "move", src, "skipped", detail=reason)

        for store_id, store in stores.items():
            work = _StoreApply(
                catalog, store, by_store[store_id], run_id, result, open_paths[store_id]
            )
            works[store_id] = work
            work.run()

    if prune:
        for store_id, store in stores.items():
            work = works[store_id]
            if work.vacated:
                result.pruned_dirs += _prune(store, work.vacated, work.trees, result.warnings)
    return result


class _UndoCheck:
    """Decides up front which groups (a file, or a photo with its Sidecars) can go back.

    A place may be occupied by a file that this undo itself moves away first. When that
    file turns out to be stuck, so is everything that waits for its place.
    """

    def __init__(
        self,
        catalog: Catalog,
        stores: Mapping[int, Store],
        groups: Mapping[int, Sequence[Any]],
        open_paths: Mapping[int, set[str]],
        store_errors: Mapping[int, Exception] | None = None,
    ) -> None:
        self.open_paths = open_paths
        self.store_errors = store_errors or {}
        self.catalog = catalog
        self.stores = stores
        self.groups = groups
        self.blocked: set[int] = set()
        self.conflicts: list[tuple[str, str]] = []
        self.failed: list[tuple[str, str]] = []
        self._freed = Counter(
            self._key(e["file_id"], e["dest_path"]) for es in groups.values() for e in es
        )
        self._waiting: dict[tuple[int, str], list[tuple[int, str]]] = defaultdict(list)
        for group_id in groups:
            try:
                self._check(group_id)
            except _MOVE_ERRORS as exc:
                self.failed.append((groups[group_id][0]["dest_path"], str(exc)))
                self._block(group_id)

    def _key(self, file_id: int, path: str) -> tuple[int, str]:
        return self.catalog.file(file_id)["store_id"], path.casefold()

    def _check(self, group_id: int) -> None:
        by_file: dict[int, list[Any]] = defaultdict(list)
        for e in self.groups[group_id]:  # newest first
            by_file[e["file_id"]].append(e)
        for file_id, entries in by_file.items():
            now_at, origin = entries[0]["dest_path"], entries[-1]["original_path"]
            file_row = self.catalog.file(file_id)
            store_id = file_row["store_id"]
            store = self.stores[store_id]
            problem: tuple[str, str] | None = None
            if file_row["rel_path"] != now_at:
                problem = (
                    origin,
                    "file was moved again since this run; undo the later run first",
                )
            elif store_id in self.store_errors:
                exc = self.store_errors[store_id]
                if isinstance(exc, FileNotFoundError):
                    problem = (origin, f"{store.name} is not connected")
                else:
                    self.failed.append((self.groups[group_id][0]["dest_path"], str(exc)))
                    self._block(group_id)
                    return
            elif not store.is_available():
                problem = (origin, f"{store.name} is not connected")
            elif any(
                p.casefold() in self.open_paths.get(file_row["store_id"], ())
                for e in entries
                for p in (e["original_path"], e["dest_path"])
            ):
                problem = (origin, _WAITS_FOR_UNKNOWN)
            elif store.is_duplicate(now_at):
                problem = (now_at, duplicate_path_message(now_at))
            elif not store.exists(now_at):
                problem = (now_at, f"moved file not found at {now_at}")
            elif store.is_duplicate(origin):
                problem = (origin, duplicate_path_message(origin))
            elif store.exists(origin):
                key = self._key(file_id, origin)
                if self._freed[key] <= 0:
                    problem = (origin, _ORIGIN_TAKEN)
                else:
                    self._waiting[key].append((group_id, origin))
            if problem is not None:
                self.conflicts.append(problem)
                self._block(group_id)
                return

    def _block(self, group_id: int) -> None:
        todo = [group_id]
        while todo:
            current = todo.pop()
            if current in self.blocked:
                continue
            self.blocked.add(current)
            for e in self.groups[current]:
                key = self._key(e["file_id"], e["dest_path"])
                self._freed[key] -= 1
                if self._freed[key] > 0:
                    continue
                for waiting_id, origin in self._waiting.pop(key, ()):
                    if waiting_id not in self.blocked:
                        self.conflicts.append((origin, _ORIGIN_TAKEN))
                        todo.append(waiting_id)


_ORIGIN_TAKEN = "something already exists at original path"


def undo_organize_run(
    catalog: Catalog,
    run_id: str,
    *,
    prune: bool = True,
) -> OrganizeUndoResult:
    """Undo all completed ``move`` journal entries of ``run_id`` in reverse order.

    A file and its Sidecars are restored together or not at all.
    """
    run_row = catalog.run(run_id)
    if run_row is None:
        raise ValueError(f"unknown run {run_id!r}")
    if run_row["kind"] != "organize":
        raise ValueError(f"run {run_id!r} is not an organize run (use: keepone undo)")

    result = OrganizeUndoResult(run_id=run_id, warnings=settle_interrupted_moves(catalog))
    entries = []
    for e in catalog.journal_entries(run_id, "move", status="done", reverse=True):
        if e["file_id"] is None or e["dest_path"] is None:
            result.conflicts.append(
                (e["original_path"], "journal entry is missing file_id or dest_path")
            )
        elif catalog.file(e["file_id"]) is None:
            result.conflicts.append((e["original_path"], "file no longer exists in catalog"))
        else:
            entries.append(e)

    def group_of(e: Any) -> int:
        detail = e["detail"] or ""
        if detail.startswith(_SIDECAR_LINK):
            return int(detail[len(_SIDECAR_LINK) :])
        return e["file_id"]

    groups: dict[int, list[Any]] = defaultdict(list)
    stores: dict[int, Store] = {}
    for e in entries:
        groups[group_of(e)].append(e)
        store_id = catalog.file(e["file_id"])["store_id"]
        if store_id not in stores:
            stores[store_id] = catalog.open_store_by_id(store_id)
    open_paths = _open_paths(catalog)
    store_errors: dict[int, Exception] = {}
    trees = {sid: _GitTrees(store, result.warnings) for sid, store in stores.items()}
    vacated: dict[int, list[tuple[str, str]]] = defaultdict(list)
    restored: dict[int, tuple[str, str]] = {}  # journal id -> (from, to)
    group_done: dict[int, list[Any]] = defaultdict(list)

    with ExitStack() as stack:
        for store_id, store in stores.items():
            try:
                stack.enter_context(store.batch_listing())
            except _MOVE_ERRORS as exc:
                store_errors[store_id] = exc

        check = _UndoCheck(catalog, stores, groups, open_paths, store_errors)
        result.conflicts.extend(check.conflicts)
        result.failed.extend(check.failed)
        blocked = set(check.blocked)

        for entry in entries:
            group_id = group_of(entry)
            if group_id in blocked:
                continue
            original_path, dest_path = entry["original_path"], entry["dest_path"]
            store_id = catalog.file(entry["file_id"])["store_id"]
            store = stores[store_id]
            try:
                if original_path.casefold() in open_paths[store_id]:
                    raise RuntimeError(_WAITS_FOR_UNKNOWN)
                _move_back(catalog, store, entry)
            except _MOVE_ERRORS as exc:
                blocked.add(group_id)
                if isinstance(exc, FileNotFoundError):
                    result.conflicts.append((dest_path, f"moved file not found at {dest_path}"))
                elif isinstance(exc, FileExistsError):
                    result.conflicts.append((original_path, _ORIGIN_TAKEN))
                else:
                    result.failed.append((dest_path, str(exc)))
                if isinstance(exc, _OutcomeUnknown):
                    open_paths[store_id] |= {original_path.casefold(), dest_path.casefold()}
                    continue
                for done in reversed(group_done[group_id]):  # keep the group together
                    try:
                        if done["dest_path"].casefold() in open_paths[store_id]:
                            raise RuntimeError(_WAITS_FOR_UNKNOWN)
                        _move_back(catalog, store, done, redo=True)
                    except _MOVE_ERRORS as err:
                        if isinstance(err, _OutcomeUnknown):
                            restored.pop(done["id"])
                            open_paths[store_id] |= {
                                done["original_path"].casefold(), done["dest_path"].casefold()
                            }
                        result.warnings.append(
                            f"{done['original_path']} is separated from {dest_path}: {err}"
                        )
                        break
                    restored.pop(done["id"])
                    vacated[store_id].append((done["original_path"], done["dest_path"]))
                continue
            group_done[group_id].append(entry)
            restored[entry["id"]] = (dest_path, original_path)
            vacated[store_id].append((dest_path, original_path))
            trees[store_id].follow(dest_path, original_path)

    result.restored.extend(restored.values())
    if prune:
        for store_id, moved in vacated.items():
            result.pruned_dirs += _prune(stores[store_id], moved, trees[store_id], result.warnings)
    return result
