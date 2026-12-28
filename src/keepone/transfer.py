"""Unified transfer coordinator for KeepOne (ADR-0002).

A single ``Transfer`` coordinator powers both ``consolidate`` and ``restore``
across any pair of ``Store`` instances:

* ``local -> local`` uses a buffered local copy with temp-file-and-rename and
  inline SHA-256 verification.
* Any transfer involving a cloud store uses ``rclone`` streaming, never staging
  cloud files on disk, then re-scans and verifies hashes (falling back to
  ``rclone check --download`` when source and destination share no hash type).
"""

from __future__ import annotations

import contextlib
import os
import posixpath
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .catalog import HASH_COLUMNS, Catalog, StoreRecord, remote_join
from .cloud import (
    duplicate_path_message,
    has_line_break,
    path_key,
    run_rclone,
    write_files_from,
)
from .hashing import hash_file
from .matching import Member, link_all
from .scanner import hash_store, scan_store
from .stores.base import EmptyDirError, Store, UnsupportedOperation
from .stores.cloud import RcloneCloudStore
from .stores.local import PARTIAL_SUFFIX, LocalDiskStore
from .stores.registry import create_store
from .units import (
    AtomicFolder,
    bind_sidecars,
    detect_atomic_folders,
    find_owning_atomic_folder,
    is_excluded,
)

STATS = ["--stats", "1m", "--stats-one-line"]

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:([kmgtp])(?:i?b)?|b)?\s*$", re.IGNORECASE)
_SIZE_MULT = {
    "": 1,
    "k": 1024,
    "m": 1024**2,
    "g": 1024**3,
    "t": 1024**4,
    "p": 1024**5,
}


def parse_byte_size(spec: str) -> int:
    """Parse a human byte size string (binary 1024-based, matching rclone).

    Accepts forms like ``"100"``, ``"10K"``, ``"50M"``, ``"700G"``, ``"1T"``,
    with optional ``B`` or ``iB`` suffix (case-insensitive). Raises ``ValueError``
    on invalid or negative input.
    """
    m = _SIZE_RE.match(spec)
    if not m:
        raise ValueError(f"invalid byte size: {spec!r}")
    value = Decimal(m.group(1))
    unit = (m.group(2) or "").lower()
    return int(value * _SIZE_MULT[unit])


def _copy_to_temp(src: Path, dest: Path) -> Path:
    """Copy ``src`` next to ``dest`` under a fresh random name and return that path.

    ``mkstemp`` creates the file exclusively, so nothing already on the drive (a file or
    a symbolic link with a predictable name) can be overwritten.
    """
    fd, name = tempfile.mkstemp(prefix=".", suffix=PARTIAL_SUFFIX, dir=dest.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
        shutil.copystat(src, tmp)
        if hasattr(os, "chflags"):
            os.chflags(tmp, 0)  # a copied "locked" flag would block the rename
    except OSError:
        _discard(tmp)
        raise
    return tmp


def _discard(tmp: Path) -> None:
    with contextlib.suppress(OSError):
        if hasattr(os, "chflags"):
            os.chflags(tmp, 0)
        tmp.unlink(missing_ok=True)


def _require_contained(dst: LocalDiskStore, rels: Iterable[str]) -> None:
    """rclone follows symbolic links on the destination drive, so check before it runs."""
    folders = {posixpath.dirname(rel) for rel in rels} - {""}
    for folder in sorted(folders):
        dst.contained_path(folder)


def _get_hash(obj: Mapping[str, object] | sqlite3.Row, col: str) -> object:
    if isinstance(obj, sqlite3.Row):
        return obj[col]
    return obj.get(col)


def compare_hashes(
    a: Mapping[str, object] | sqlite3.Row,
    b: Mapping[str, object] | sqlite3.Row,
) -> bool | None:
    """Return True/False if ``a`` and ``b`` share at least one hash column, else None."""
    common = [c for c in HASH_COLUMNS if _get_hash(a, c) and _get_hash(b, c)]
    if not common:
        return None
    return all(_get_hash(a, c) == _get_hash(b, c) for c in common)


def _default_dest(base: str, rel: str) -> str:
    return posixpath.join(base, rel) if base else rel


def _is_taken(
    cand: str,
    taken: set[str],
    *,
    dst_local: LocalDiskStore | None = None,
    taken_ci: set[str] | None = None,
) -> bool:
    if cand in taken:
        return True
    if taken_ci is not None and _fold_path(cand) in taken_ci:
        return True
    if dst_local is not None:
        # A folder that cannot be read answers "no"; copying that one file then fails.
        return os.path.lexists(dst_local.abspath(cand))
    return False


def _free_rel(
    rel: str,
    taken: set[str],
    *,
    dst_local: LocalDiskStore | None = None,
    taken_ci: set[str] | None = None,
) -> str:
    if not _is_taken(rel, taken, dst_local=dst_local, taken_ci=taken_ci):
        return rel
    head, name = posixpath.split(rel)
    stem, ext = posixpath.splitext(name)
    n = 2
    while True:
        cand = posixpath.join(head, f"{stem} ({n}){ext}")
        if not _is_taken(cand, taken, dst_local=dst_local, taken_ci=taken_ci):
            return cand
        n += 1


def _resolve_store(store: Store | StoreRecord) -> Store:
    return create_store(store) if isinstance(store, StoreRecord) else store


def _require_available(store: Store) -> None:
    if isinstance(store, LocalDiskStore | RcloneCloudStore):
        store._require_available()
    elif not store.is_available():
        raise FileNotFoundError(f"{store.root} is not available")


def _limit_warning(max_bytes: int, verb: str) -> str:
    return f"reached --max-transfer limit ({max_bytes:,} bytes); rerun to {verb} remaining files"


def _record_duplicate_warnings(
    warnings: list[str],
    store: Store,
    dups: Iterable[str],
    *,
    suffix: str = "it does not count as copied",
) -> None:
    for dup in sorted(dups):
        msg = f"{duplicate_path_message(dup)} on {store.name!r}; {suffix}"
        if msg not in warnings:
            warnings.append(msg)


def _rclone_transfer_warning(
    cmd: str,
    returncode: int,
    *,
    max_bytes: int | None,
    verb: str,
    path: str | None = None,
) -> str:
    if returncode == 8:
        if max_bytes is not None:
            return _limit_warning(max_bytes, verb)
        return (
            f"rclone {cmd} stopped at transfer limit (exit code 8); "
            f"rerun to {verb} remaining files"
        )
    if path is not None:
        return f"rclone {cmd} {path} exited with {returncode}"
    return f"rclone {cmd} exited with {returncode}; verification shows what is missing"


def _store_spec(store: Store, rel: str = "") -> str:
    if isinstance(store, LocalDiskStore):
        return str(store.abspath(rel)) if rel else store.root
    base = store.capabilities.rclone_spec or store.root
    return remote_join(base, rel) if rel else base


@dataclass
class ConsolidateResult:
    planned: list[tuple[str, str]] = field(default_factory=list)  # (src_rel, dst_rel)
    bytes: int = 0
    already_present: int = 0
    not_hashed: int = 0
    source_unread: int = 0  # places on the source that could not be listed
    no_content: int = 0
    verified: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Everything on the source is on the destination, as far as KeepOne can tell."""
        return (
            not self.failed
            and not self.not_hashed
            and not self.source_unread
            and len(self.verified) == len(self.planned)
        )


@dataclass
class RestoreResult:
    files: int = 0
    bytes: int = 0
    verified: int = 0
    unverifiable: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.failed and self.verified + len(self.unverifiable) == self.files


def _fold_path(rel_path: str) -> str:
    return unicodedata.normalize("NFC", rel_path).casefold()


def _is_case_insensitive_dir(root: Path) -> bool:
    name = root.name
    swapped = name.swapcase()
    if swapped != name:
        alt = root.parent / swapped
        try:
            return alt.exists() and os.path.samefile(root, alt)
        except OSError:
            pass
    return sys.platform in ("darwin", "win32")


def _check_unit_member(
    row: sqlite3.Row,
    dest: str,
    label: str,
    dst_by_path: Mapping[str, sqlite3.Row],
    dst_dirs: set[str],
    seen: set[int],
    dst_local: LocalDiskStore | None,
    *,
    dst_case_insensitive: bool,
    taken_ci: set[str],
    dst_is_duplicate: Callable[[str], bool] | None = None,
) -> str:
    """Return ``'verified'``, ``'todo'``, or a collision reason for one whole-unit member."""
    if dest in dst_dirs:
        return f"{label} skipped: destination path {dest!r} is a directory on destination"
    parts = dest.split("/")
    for i in range(1, len(parts)):
        anc = "/".join(parts[:i])
        if anc in dst_by_path:
            return f"{label} skipped: ancestor path {anc!r} is a file on destination"
    if dst_is_duplicate is not None and dst_is_duplicate(dest):
        return f"{label} skipped: {duplicate_path_message(dest)}"

    target: Path | None = None
    if dst_local is not None:
        try:
            target = dst_local.contained_path(dest)
        except ValueError as err:
            return f"{label} skipped: invalid destination path {dest!r} ({err})"
        for i in range(1, len(parts)):
            anc = "/".join(parts[:i])
            anc_path = dst_local.root_path / anc
            try:
                st = os.lstat(anc_path)
            except FileNotFoundError:
                break
            except OSError as err:
                return f"{label} skipped: cannot inspect ancestor {anc!r} ({err})"
            if not stat.S_ISDIR(st.st_mode):
                return f"{label} skipped: ancestor path {anc!r} is not a directory on destination"

    size = row["size"]
    dst_row = dst_by_path.get(dest)
    if dst_row is not None and dst_row["id"] in seen:
        if size == 0:
            if dst_row["size"] == 0:
                return "verified"
            return (
                f"{label} skipped: content mismatch "
                f"at {dest!r} (empty file vs non-empty destination)"
            )
        if dst_row["size"] != size:
            return (
                f"{label} skipped: content mismatch "
                f"at {dest!r} (size {size} vs {dst_row['size']})"
            )
        same = compare_hashes(row, dst_row)
        if same is True:
            return "verified"
        if same is False:
            return f"{label} skipped: content mismatch at {dest!r} (hash differs)"
        return f"{label} skipped: unverifiable hash at {dest!r} (no shared hash type)"
    if dst_row is not None:
        return f"{label} skipped: unverified destination entry at {dest!r}"
    if target is not None and os.path.lexists(target):
        return f"{label} skipped: untracked local file at {dest!r}"
    if dst_case_insensitive and _fold_path(dest) in taken_ci:
        return f"{label} skipped: case-insensitive collision at {dest!r}"
    return "todo"


class Transfer:
    """Coordinate deduplicating consolidations and verified restores across stores."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog

    def _plan_consolidate(
        self,
        src: Store | StoreRecord,
        dst: Store | StoreRecord,
        base: str,
        *,
        seen_since: float | None = None,
    ) -> tuple[ConsolidateResult, list[tuple[sqlite3.Row, str]], list[tuple[AtomicFolder, bool]]]:
        """Two-pass consolidate planner: whole units first, then loose files."""
        src_store = _resolve_store(src)
        dst_store = _resolve_store(dst)
        dst_local = (
            dst_store
            if isinstance(dst_store, LocalDiskStore) and dst_store.is_available()
            else None
        )
        dst_case_insensitive = (
            _is_case_insensitive_dir(dst_local.root_path) if dst_local is not None else False
        )
        res = ConsolidateResult()
        members, uf = link_all(self.catalog)
        src_rows = list(self.catalog.files(src_store.id))
        dst_rows = list(self.catalog.files(dst_store.id))
        dst_by_path = {r["rel_path"]: r for r in dst_rows}
        dst_dirs: set[str] = set()
        for p in dst_by_path:
            parts = p.split("/")
            for i in range(1, len(parts)):
                dst_dirs.add("/".join(parts[:i]))
        taken = set(dst_by_path)
        taken_ci = {_fold_path(p) for p in taken} if dst_case_insensitive else set()
        seen = {
            r["id"]
            for r in dst_rows
            if not dst_store.is_duplicate(r["rel_path"])
            and (seen_since is None or r["seen_at"] >= seen_since)
        }
        seen_paths = {r["rel_path"] for r in dst_rows if r["id"] in seen}
        seen_paths_ci = (
            {_fold_path(p) for p in seen_paths} if dst_case_insensitive else None
        )
        dst_content = {uf.find(fid) for fid in members if fid in seen}

        # Map local source (store_id, device, inode) -> canonical Member(s) so hard-link
        # aliases absent from `members` still resolve to their union-find content group.
        src_members_by_inode: dict[tuple[int, int, int], list[Member]] = {}
        if src_store.is_local:
            src_by_id = {m.file_id: m for m in members.values() if m.store.id == src_store.id}
            for r in src_rows:
                m = src_by_id.get(r["id"])
                if m is not None and r["device"] is not None and r["inode"] is not None:
                    src_members_by_inode.setdefault(
                        (src_store.id, r["device"], r["inode"]), []
                    ).append(m)

        def content_group_id(row: sqlite3.Row) -> int | None:
            if row["id"] in members:
                return uf.find(row["id"])
            if src_store.is_local and row["device"] is not None and row["inode"] is not None:
                key = (src_store.id, row["device"], row["inode"])
                for m in src_members_by_inode.get(key, ()):
                    if m.size == row["size"] and all(
                        getattr(m, c) == row[c]
                        for c in HASH_COLUMNS
                        if getattr(m, c) and row[c]
                    ):
                        return uf.find(m.file_id)
            return None

        store_names = {s.name for s in self.catalog.stores()}
        unit_src_rows = [r for r in src_rows if not is_excluded(r["rel_path"])]
        atomic_folders = detect_atomic_folders(
            [r["rel_path"] for r in unit_src_rows], store_names=store_names
        )
        sidecar_bindings = bind_sidecars(unit_src_rows, atomic_folders)
        sidecar_unit_rows: dict[int, list[sqlite3.Row]] = {}
        sidecar_member_ids: set[int] = set()
        for row in unit_src_rows:
            parent_row = sidecar_bindings.get(row["id"])
            if parent_row is not None:
                pid = parent_row["id"]
                if pid not in sidecar_unit_rows:
                    sidecar_unit_rows[pid] = [parent_row]
                    sidecar_member_ids.add(pid)
                sidecar_unit_rows[pid].append(row)
                sidecar_member_ids.add(row["id"])

        folder_rows: dict[str, list[sqlite3.Row]] = {}
        loose_rows: list[sqlite3.Row] = []
        for row in src_rows:
            owner = find_owning_atomic_folder(row["rel_path"], atomic_folders)
            if owner is not None:
                folder_rows.setdefault(owner.folder_rel, []).append(row)
            elif row["id"] not in sidecar_member_ids:
                loose_rows.append(row)

        todo: list[tuple[sqlite3.Row, str]] = []
        carry_folders: list[tuple[AtomicFolder, bool]] = []

        def plan_whole_unit(label: str, rows: list[sqlite3.Row]) -> tuple[bool, bool]:
            """Plan an Atomic Folder or Sidecar pair whole.

            Returns ``(active, has_verified)`` where ``active`` is True when the unit had
            no collisions and at least one verified or planned member, and ``has_verified``
            is True when at least one member is already verified on ``dst``.
            """
            unit_todo: list[tuple[sqlite3.Row, str]] = []
            unit_verified: list[sqlite3.Row] = []
            unit_dests: list[str] = []
            collisions: list[tuple[str, str]] = []
            unit_ci_dests: dict[str, str] = {}
            unit_ci_dirs: dict[str, str] = {}

            for row in sorted(rows, key=lambda r: r["rel_path"]):
                rel, size = row["rel_path"], row["size"]
                if size < 0:
                    res.no_content += 1
                    continue
                dest = _default_dest(base, rel)
                if src_store.is_duplicate(rel):
                    unit_dests.append(dest)
                    collisions.append(
                        (
                            dest,
                            f"{label} skipped: ambiguous duplicate path on source "
                            f"{src_store.name!r}; run 'rclone dedupe'",
                        )
                    )
                    continue
                if size > 0 and not any(row[c] for c in HASH_COLUMNS):
                    res.not_hashed += 1
                    continue
                unit_dests.append(dest)
                if dst_case_insensitive:
                    folded = _fold_path(dest)
                    other = unit_ci_dests.get(folded) or unit_ci_dirs.get(folded)
                    if other is None:
                        folded_parts = folded.split("/")
                        for i in range(1, len(folded_parts)):
                            anc_folded = "/".join(folded_parts[:i])
                            if anc_folded in unit_ci_dests:
                                other = unit_ci_dests[anc_folded]
                                break
                    if other is not None:
                        collisions.append(
                            (
                                dest,
                                f"{label} skipped: case-insensitive collision "
                                f"at {dest!r} (conflicts with {other!r})",
                            )
                        )
                        continue
                    unit_ci_dests[folded] = dest
                    folded_parts = folded.split("/")
                    for i in range(1, len(folded_parts)):
                        unit_ci_dirs.setdefault("/".join(folded_parts[:i]), dest)
                outcome = _check_unit_member(
                    row,
                    dest,
                    label,
                    dst_by_path,
                    dst_dirs,
                    seen,
                    dst_local,
                    dst_case_insensitive=dst_case_insensitive,
                    taken_ci=taken_ci,
                    dst_is_duplicate=dst_store.is_duplicate,
                )
                if outcome == "verified":
                    unit_verified.append(row)
                elif outcome == "todo":
                    unit_todo.append((row, dest))
                else:
                    collisions.append((dest, outcome))

            res.already_present += len(unit_verified)
            if collisions:
                # Reserve colliding unit member paths in `taken` so Pass 2 loose files
                # cannot rename onto a skipped member's path (e.g. next to a stale Sidecar).
                taken.update(unit_dests)
                if dst_case_insensitive:
                    taken_ci.update(_fold_path(d) for d in unit_dests)
                res.failed.extend(collisions)
                return False, False

            for row, dest in unit_todo:
                taken.add(dest)
                if dst_case_insensitive:
                    taken_ci.add(_fold_path(dest))
                todo.append((row, dest))
                res.planned.append((row["rel_path"], dest))
                res.bytes += row["size"]
            for row in (*(r for r, _ in unit_todo), *unit_verified):
                if row["size"] > 0:
                    cg = content_group_id(row)
                    if cg is not None:
                        dst_content.add(cg)
            return bool(unit_todo or unit_verified), bool(unit_verified)

        # Pass 1: Whole units (Atomic Folders, then Sidecar pairs) in deterministic order.
        for folder_rel in sorted(folder_rows):
            active, has_verified = plan_whole_unit(
                f"Atomic Folder {folder_rel!r}", folder_rows[folder_rel]
            )
            if active:
                carry_folders.append((atomic_folders[folder_rel], has_verified))

        for primary_id in sorted(
            sidecar_unit_rows, key=lambda pid: sidecar_unit_rows[pid][0]["rel_path"]
        ):
            primary_rel = sidecar_unit_rows[primary_id][0]["rel_path"]
            plan_whole_unit(f"Sidecar pair {primary_rel!r}", sidecar_unit_rows[primary_id])

        # Pass 2: Loose files (deduplicated against destination + non-colliding whole units).
        pass2_taken_ci = taken_ci if dst_case_insensitive else None
        for row in loose_rows:
            rel, size = row["rel_path"], row["size"]
            if size < 0:
                res.no_content += 1
                continue
            if src_store.is_duplicate(rel):
                res.failed.append(
                    (
                        _default_dest(base, rel),
                        f"ambiguous duplicate path on source {src_store.name!r}; "
                        "run 'rclone dedupe'",
                    )
                )
                continue
            if size == 0:
                default_dest = _default_dest(base, rel)
                if _is_taken(
                    default_dest, seen_paths, dst_local=dst_local, taken_ci=seen_paths_ci
                ):
                    res.already_present += 1
                    continue
                dest = _free_rel(
                    default_dest, taken, dst_local=dst_local, taken_ci=pass2_taken_ci
                )
            elif not any(row[c] for c in HASH_COLUMNS):
                res.not_hashed += 1
                continue
            else:
                content = content_group_id(row)
                if content is None:
                    res.already_present += 1
                    continue
                if content in dst_content:
                    res.already_present += 1
                    continue
                dst_content.add(content)
                dest = _free_rel(
                    _default_dest(base, rel), taken, dst_local=dst_local, taken_ci=pass2_taken_ci
                )
            taken.add(dest)
            if dst_case_insensitive:
                taken_ci.add(_fold_path(dest))
            todo.append((row, dest))
            res.planned.append((rel, dest))
            res.bytes += size
        return res, todo, carry_folders

    def plan_consolidate(
        self,
        src: Store | StoreRecord,
        dst: Store | StoreRecord,
        base: str,
        *,
        seen_since: float | None = None,
    ) -> tuple[ConsolidateResult, list[tuple[sqlite3.Row, str]]]:
        """Decide which files of ``src`` must be transferred to ``dst``, and where.

        With ``seen_since``, only files of ``dst`` seen by a scan since then count as there.
        """
        res, todo, _carry_folders = self._plan_consolidate(
            src, dst, base, seen_since=seen_since
        )
        return res, todo

    def consolidate(
        self,
        src: Store | StoreRecord,
        dst: Store | StoreRecord,
        *,
        subdir: str | None = None,
        dry_run: bool = False,
        refresh: bool = True,
        force: bool = False,
        max_transfer: str | None = None,
    ) -> ConsolidateResult:
        """Transfer every piece of content from ``src`` not yet on ``dst`` and verify."""
        src_store = _resolve_store(src)
        dst_store = _resolve_store(dst)
        if src_store.id == dst_store.id:
            raise ValueError("source and destination stores are the same")
        _require_available(src_store)
        _require_available(dst_store)
        if isinstance(dst_store, LocalDiskStore):
            dst_store.require_writable("consolidate")
        elif not dst_store.capabilities.can_write:
            raise UnsupportedOperation(f"cannot consolidate to read-only store {dst_store.name!r}")
        max_bytes = parse_byte_size(max_transfer) if max_transfer is not None else None

        warnings: list[str] = []
        source_unread = 0
        started: float | None = None
        if refresh:
            # "Already there" must be true now, not when the Store was last scanned:
            # the owner may wipe the source on the strength of it.
            started = time.time()
            unread = scan_store(self.catalog, dst_store).errors
            if dst_store.is_local:
                hash_store(self.catalog, dst_store)
            dst_dups = (
                dst_store.duplicate_paths
                if isinstance(dst_store, RcloneCloudStore)
                else frozenset()
            )
            _record_duplicate_warnings(warnings, dst_store, dst_dups)
            dup_msgs = {duplicate_path_message(dup) for dup in dst_dups}
            other_unread = [e for e in unread if e not in dup_msgs]
            if other_unread:
                warnings.append(
                    f"could not read {len(other_unread):,} place(s) on {dst_store.name!r}; "
                    f"files there do not count as copied: {other_unread[0]}"
                )
            if src_store.is_local:
                # Files added since the last scan must at least be reported as not copied.
                unread = scan_store(self.catalog, src_store).errors
                source_unread = len(unread)
                if unread:
                    warnings.append(
                        f"could not read {len(unread):,} place(s) on {src_store.name!r}; "
                        f"files there may be missing from this copy: {unread[0]}"
                    )
        base = src_store.name if subdir is None else subdir.strip("/")
        res, todo, carry_folders = self._plan_consolidate(
            src_store, dst_store, base, seen_since=started
        )
        res.warnings.extend(warnings)
        res.source_unread = source_unread
        if isinstance(dst_store, RcloneCloudStore) and dst_store.duplicate_paths:
            _record_duplicate_warnings(res.warnings, dst_store, dst_store.duplicate_paths)
        if isinstance(src_store, RcloneCloudStore) and src_store.duplicate_paths:
            _record_duplicate_warnings(
                res.warnings,
                src_store,
                src_store.duplicate_paths,
                suffix="it will not be copied",
            )
        if dry_run:
            return res

        if not todo:
            self._carry_empty_dirs(src_store, dst_store, base, carry_folders, res)
            return res

        if not force:
            free = dst_store.free_bytes()
            if free is not None and res.bytes > free:
                raise RuntimeError(
                    f"{dst_store.name!r} has {free:,} bytes free but {res.bytes:,} are needed "
                    "(use --force to try anyway)"
                )

        if isinstance(src_store, LocalDiskStore) and isinstance(dst_store, LocalDiskStore):
            self._consolidate_local(src_store, dst_store, todo, res, max_bytes=max_bytes)
            self._carry_empty_dirs(src_store, dst_store, base, carry_folders, res)
            return res

        if not src_store.capabilities.rclone_spec or not dst_store.capabilities.rclone_spec:
            raise UnsupportedOperation(
                f"cannot transfer between {src_store.name!r} and {dst_store.name!r} without rclone"
            )
        self._consolidate_rclone(
            src_store,
            dst_store,
            base,
            todo,
            res,
            max_transfer=max_transfer,
            max_bytes=max_bytes,
        )
        self._carry_empty_dirs(src_store, dst_store, base, carry_folders, res)
        return res

    def _carry_empty_dirs(
        self,
        src_store: Store,
        dst_store: Store,
        base: str,
        folders: list[tuple[AtomicFolder, bool]],
        res: ConsolidateResult,
    ) -> None:
        verified_set = set(res.verified)
        for folder, has_verified in folders:
            dst_folder = _default_dest(base, folder.folder_rel)
            prefix = f"{dst_folder}/"
            if not has_verified and not any(v.startswith(prefix) for v in verified_set):
                continue
            try:
                dst_store.carry_empty_dirs(folder.folder_rel, dst_folder, src_store=src_store)
            except EmptyDirError as e:
                why = str(e)
                if dst_store.capabilities.supports_empty_dirs:
                    res.failed.append((dst_folder, f"failed to carry empty directories: {why}"))
                else:
                    res.warnings.append(
                        f"could not carry empty directories for {dst_folder}: {why}"
                    )
            except (OSError, RuntimeError, ValueError) as e:
                why = getattr(e, "strerror", None) or str(e)
                res.failed.append((dst_folder, f"failed to carry empty directories: {why}"))

    def _consolidate_local(
        self,
        src_store: LocalDiskStore,
        dst_store: LocalDiskStore,
        todo: list[tuple[sqlite3.Row, str]],
        res: ConsolidateResult,
        *,
        max_bytes: int | None,
    ) -> None:
        transferred_bytes = 0
        limit_hit = False
        for row, dest_rel in todo:
            if max_bytes is not None and transferred_bytes >= max_bytes:
                if not limit_hit:
                    res.warnings.append(_limit_warning(max_bytes, "transfer"))
                    limit_hit = True
                res.failed.append((dest_rel, "skipped: reached --max-transfer limit"))
                continue
            s_path = src_store.abspath(row["rel_path"])
            tmp: Path | None = None
            try:
                dest = dst_store.contained_path(dest_rel)
                if dest.exists():
                    res.failed.append((dest_rel, "destination already exists"))
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = _copy_to_temp(s_path, dest)
                h = hash_file(tmp)
                if row["size"] == 0:
                    if h.size != 0:
                        _discard(tmp)
                        res.failed.append(
                            (dest_rel, "copy verification failed (expected empty file)")
                        )
                        continue
                elif h.size != row["size"]:
                    _discard(tmp)
                    res.failed.append((dest_rel, f"size {h.size} != {row['size']}"))
                    continue
                elif row["sha256"]:
                    if h.sha256 != row["sha256"]:
                        _discard(tmp)
                        res.failed.append(
                            (
                                dest_rel,
                                "copy verification failed "
                                "(file changed during copy or bad disk?)",
                            )
                        )
                        continue
                else:
                    actual_hashes = {
                        "sha256": h.sha256,
                        "md5": h.md5,
                        "sha1": h.sha1,
                        "quickxor": h.quickxor,
                    }
                    if compare_hashes(row, actual_hashes) is False:
                        _discard(tmp)
                        res.failed.append((dest_rel, "hash mismatch after copy"))
                        continue
                if dest.exists() or dest.is_symlink():
                    _discard(tmp)
                    res.failed.append((dest_rel, "destination already exists"))
                    continue
                os.rename(tmp, dest)
            except (OSError, ValueError) as e:
                if tmp is not None:
                    _discard(tmp)
                res.failed.append((dest_rel, getattr(e, "strerror", None) or str(e)))
                continue
            st = os.stat(dest)
            with self.catalog.db:
                self.catalog.upsert_file(
                    dst_store.id,
                    dest_rel,
                    st.st_size,
                    st.st_mtime,
                    device=st.st_dev,
                    inode=st.st_ino,
                    hashes={
                        "sha256": h.sha256,
                        "md5": h.md5,
                        "sha1": h.sha1,
                        "quickxor": h.quickxor,
                    },
                )
            res.verified.append(dest_rel)
            transferred_bytes += h.size

    def _consolidate_rclone(
        self,
        src_store: Store,
        dst_store: Store,
        base: str,
        todo: list[tuple[sqlite3.Row, str]],
        res: ConsolidateResult,
        *,
        max_transfer: str | None,
        max_bytes: int | None,
    ) -> None:
        if isinstance(dst_store, LocalDiskStore):
            _require_contained(dst_store, (dest for _, dest in todo))

        def in_list(row: sqlite3.Row, dest: str) -> bool:
            """Can go in one bulk copy: keeps its path, and the path fits on one line."""
            rel = row["rel_path"]
            return dest == _default_dest(base, rel) and not has_line_break(rel)

        straight = [(row, dest) for row, dest in todo if in_list(row, dest)]
        renamed = [(row, dest) for row, dest in todo if not in_list(row, dest)]
        extra = ["--max-transfer", max_transfer, "--cutoff-mode", "soft"] if max_transfer else []
        gdocs = (
            ["--drive-skip-gdocs"] if src_store.capabilities.supports_unhashable_docs else []
        )
        dest_base = _store_spec(dst_store, base) if base else _store_spec(dst_store)
        limit_hit = False

        with tempfile.TemporaryDirectory(prefix="keepone-") as tmp:
            listfile = Path(tmp) / "transfer.txt"
            if straight:
                write_files_from((row["rel_path"] for row, _ in straight), listfile)
                p = run_rclone(
                    [
                        "copy",
                        _store_spec(src_store),
                        dest_base,
                        "--files-from-raw",
                        str(listfile),
                        "--no-traverse",
                        "--ignore-existing",
                        *gdocs,
                        *STATS,
                        *extra,
                    ],
                    check=False,
                )
                if p.returncode != 0:
                    res.warnings.append(
                        _rclone_transfer_warning(
                            "copy", p.returncode, max_bytes=max_bytes, verb="transfer"
                        )
                    )
                    if p.returncode == 8:
                        limit_hit = True
            if not limit_hit:
                for row, dest in renamed:
                    p = run_rclone(
                        [
                            "copyto",
                            _store_spec(src_store, row["rel_path"]),
                            _store_spec(dst_store, dest),
                            "--ignore-existing",
                            *gdocs,
                            *STATS,
                            *extra,
                        ],
                        check=False,
                    )
                    if p.returncode != 0:
                        res.warnings.append(
                            _rclone_transfer_warning(
                                "copyto",
                                p.returncode,
                                max_bytes=max_bytes,
                                verb="transfer",
                                path=row["rel_path"],
                            )
                        )
                        if p.returncode == 8:
                            limit_hit = True
                            break

            scan_store(self.catalog, dst_store)
            if isinstance(dst_store, LocalDiskStore):
                hash_store(self.catalog, dst_store, all_files=True)
            dst_dups = (
                dst_store.duplicate_paths
                if isinstance(dst_store, RcloneCloudStore)
                else frozenset()
            )
            _record_duplicate_warnings(res.warnings, dst_store, dst_dups)

            need_download_check: list[tuple[sqlite3.Row, str, sqlite3.Row]] = []
            for row, dest in todo:
                if dst_store.is_duplicate(dest):
                    res.failed.append(
                        (
                            dest,
                            f"ambiguous duplicate path on destination {dst_store.name!r}; "
                            "run 'rclone dedupe'",
                        )
                    )
                    continue
                m = self.catalog.db.execute(
                    "SELECT * FROM files WHERE store_id = ? AND rel_path = ? AND present = 1",
                    (dst_store.id, dest),
                ).fetchone()
                if m is None:
                    res.failed.append((dest, "not found in destination after transfer"))
                elif m["size"] != row["size"]:
                    res.failed.append((dest, f"size {m['size']} != {row['size']}"))
                else:
                    same = compare_hashes(row, m)
                    if same is True:
                        res.verified.append(dest)
                    elif same is False:
                        res.failed.append((dest, "hash mismatch after transfer"))
                    else:
                        need_download_check.append((row, dest, m))
            if need_download_check:
                self._download_check(
                    src_store, dst_store, base, need_download_check, Path(tmp), res
                )
        self.catalog.commit()

    def _download_check(
        self,
        src_store: Store,
        dst_store: Store,
        base: str,
        items: list[tuple[sqlite3.Row, str, sqlite3.Row]],
        tmp: Path,
        res: ConsolidateResult,
    ) -> None:
        """Stream both copies through ``rclone check --download`` when they share no hash."""
        def in_list(rel: str, dest: str) -> bool:
            return dest == _default_dest(base, rel) and not has_line_break(rel)

        straight = [(r, d, m) for r, d, m in items if in_list(r["rel_path"], d)]
        for r, d, _m in items:
            if not in_list(r["rel_path"], d):
                res.failed.append(
                    (d, "renamed transfer with no shared hash type: check it by hand")
                )
        if not straight:
            return
        listfile, combined = tmp / "check.txt", tmp / "combined.txt"
        write_files_from((r["rel_path"] for r, _, _ in straight), listfile)
        dest_base = _store_spec(dst_store, base) if base else _store_spec(dst_store)
        run_rclone(
            [
                "check",
                _store_spec(src_store),
                dest_base,
                "--download",
                "--one-way",
                "--files-from-raw",
                str(listfile),
                "--combined",
                str(combined),
            ],
            check=False,
        )
        status: dict[str, str] = {}
        if combined.exists():
            # Only "\n" ends a line here: str.splitlines() also splits on characters that
            # are legal in file names, which would let a name forge another file's result.
            for line in combined.read_bytes().decode("utf-8", "replace").split("\n"):
                if len(line) > 2:
                    known = status.get(line[2:])
                    status[line[2:]] = line[0] if known in (None, line[0]) else "!"
        for r, d, m in straight:
            if status.get(r["rel_path"]) == "=":
                res.verified.append(d)
                extra_hashes = {c: r[c] for c in HASH_COLUMNS if r[c] and not m[c]}
                if extra_hashes:
                    with self.catalog.db:
                        self.catalog.set_hashes(m["id"], **extra_hashes)
            else:
                res.failed.append((d, "byte comparison by rclone check failed"))

    def restore(
        self,
        src: Store | StoreRecord,
        dst: Store | StoreRecord,
        *,
        subdir: str | None = None,
        only: str | None = None,
        dry_run: bool = False,
        refresh: bool = True,
        force: bool = False,
        max_transfer: str | None = None,
    ) -> RestoreResult:
        """Copy ``src`` (or its ``only`` subtree) into local store ``dst`` and verify."""
        src_store = _resolve_store(src)
        dst_store = _resolve_store(dst)
        if src_store.id == dst_store.id:
            raise ValueError("source and destination stores are the same")
        if not isinstance(dst_store, LocalDiskStore):
            raise ValueError("restore destination must be a local store")
        _require_available(src_store)
        _require_available(dst_store)
        dst_store.require_writable("restore")
        max_bytes = parse_byte_size(max_transfer) if max_transfer is not None else None

        only_norm = (only or "").strip("/")
        src_dups: frozenset[str] = (
            src_store.duplicate_paths if isinstance(src_store, RcloneCloudStore) else frozenset()
        )
        restore_warnings: list[str] = []
        if refresh and not src_store.is_local:
            scan_res = scan_store(self.catalog, src_store)
            src_dups = scan_res.duplicate_paths
            dup_msg_set = {duplicate_path_message(d) for d in src_dups}
            for err in scan_res.errors:
                if err not in dup_msg_set and err not in restore_warnings:
                    restore_warnings.append(err)

        src_case_sensitive = (
            src_store.CASE_SENSITIVE if isinstance(src_store, RcloneCloudStore) else True
        )
        only_key = path_key(only_norm, case_sensitive=src_case_sensitive) if only_norm else ""

        def _in_only(rel: str) -> bool:
            if not only_key:
                return True
            rk = path_key(rel, case_sensitive=src_case_sensitive)
            return rk == only_key or rk.startswith(only_key + "/")

        for dup in sorted(src_dups):
            if _in_only(dup):
                msg = (
                    f"{duplicate_path_message(dup)} on {src_store.name!r}; "
                    "it will not be restored"
                )
                if msg not in restore_warnings:
                    restore_warnings.append(msg)

        all_rows = [
            r
            for r in self.catalog.files(src_store.id)
            if r["size"] >= 0 and _in_only(r["rel_path"])
        ]
        dup_rows: list[sqlite3.Row] = []
        rows: list[sqlite3.Row] = []
        for r in all_rows:
            if src_dups and src_store.is_duplicate(r["rel_path"]):
                dup_rows.append(r)
            else:
                rows.append(r)
        res = RestoreResult(
            files=len(all_rows),
            bytes=sum(r["size"] for r in rows),
            warnings=restore_warnings,
        )
        if dry_run or not all_rows:
            return res

        if rows and not force:
            free = dst_store.free_bytes()
            if free is not None and res.bytes > free:
                raise RuntimeError(
                    f"{dst_store.root} has {free:,} bytes free but {res.bytes:,} are needed; "
                    "restore part of the library with --only, use --force, or use a bigger drive"
                )

        subdir_norm = (subdir or "").strip("/")
        prefix = (subdir_norm + "/") if subdir_norm else ""
        dest_root = dst_store.contained_path(subdir_norm) if subdir_norm else dst_store.root_path

        if isinstance(src_store, LocalDiskStore):
            self._restore_local(src_store, dst_store, prefix, rows, res, max_bytes=max_bytes)
        elif rows:
            if not src_store.capabilities.rclone_spec:
                raise UnsupportedOperation(
                    f"cannot restore from {src_store.name!r} without rclone"
                )
            _require_contained(dst_store, (prefix + r["rel_path"] for r in rows))
            src_spec = _store_spec(src_store, only_norm) if only_norm else _store_spec(src_store)
            dst_path = dest_root / only_norm if only_norm else dest_root
            dst_path.mkdir(parents=True, exist_ok=True)
            extra = (
                ["--max-transfer", max_transfer, "--cutoff-mode", "soft"] if max_transfer else []
            )
            gdocs = (
                ["--drive-skip-gdocs"]
                if src_store.capabilities.supports_unhashable_docs
                else []
            )
            copy_args = [
                "copy",
                src_spec,
                str(dst_path),
                "--ignore-existing",
                *gdocs,
                *STATS,
                *extra,
            ]
            if dup_rows:
                raw_pairs = [
                    (
                        r,
                        r["rel_path"][len(only_norm) + 1 :]
                        if only_norm and r["rel_path"].startswith(only_norm + "/")
                        else r["rel_path"],
                    )
                    for r in rows
                ]
                bulk_paths = [rp for _, rp in raw_pairs if not has_line_break(rp)]
                break_pairs = [(r, rp) for r, rp in raw_pairs if has_line_break(rp)]
                limit_hit = False
                if bulk_paths:
                    with tempfile.TemporaryDirectory() as tmp:
                        listfile = Path(tmp) / "restore.txt"
                        write_files_from(bulk_paths, listfile)
                        p = run_rclone(
                            [*copy_args, "--files-from-raw", str(listfile)],
                            check=False,
                        )
                    if p.returncode != 0:
                        res.warnings.append(
                            _rclone_transfer_warning(
                                "copy", p.returncode, max_bytes=max_bytes, verb="restore"
                            )
                        )
                        if p.returncode == 8:
                            limit_hit = True
                if not limit_hit:
                    for r, rp in break_pairs:
                        p = run_rclone(
                            [
                                "copyto",
                                _store_spec(src_store, r["rel_path"]),
                                str(dst_store.contained_path(prefix + r["rel_path"])),
                                "--ignore-existing",
                                *gdocs,
                                *STATS,
                                *extra,
                            ],
                            check=False,
                        )
                        if p.returncode != 0:
                            res.warnings.append(
                                _rclone_transfer_warning(
                                    "copyto",
                                    p.returncode,
                                    max_bytes=max_bytes,
                                    verb="restore",
                                    path=rp,
                                )
                            )
                            if p.returncode == 8:
                                break
            else:
                p = run_rclone(copy_args, check=False)
                if p.returncode != 0:
                    res.warnings.append(
                        _rclone_transfer_warning(
                            "copy", p.returncode, max_bytes=max_bytes, verb="restore"
                        )
                    )

        for r in dup_rows:
            res.failed.append(
                (
                    r["rel_path"],
                    f"ambiguous duplicate path on source {src_store.name!r}; "
                    "run 'rclone dedupe'",
                )
            )
        if not rows:
            return res

        scan_store(self.catalog, dst_store)
        hash_store(self.catalog, dst_store, all_files=True)
        for r in rows:
            local = self.catalog.db.execute(
                "SELECT * FROM files WHERE store_id = ? AND rel_path = ? AND present = 1",
                (dst_store.id, prefix + r["rel_path"]),
            ).fetchone()
            if local is None:
                res.failed.append((r["rel_path"], "missing on the drive after restore"))
                continue
            if local["size"] != r["size"]:
                res.failed.append((r["rel_path"], "size differs"))
                continue
            same = compare_hashes(r, local)
            if same is True:
                res.verified += 1
            elif same is False:
                res.failed.append((r["rel_path"], "content differs from the Master"))
            else:
                res.unverifiable.append(r["rel_path"])
        return res

    def _restore_local(
        self,
        src_store: LocalDiskStore,
        dst_store: LocalDiskStore,
        prefix: str,
        rows: list[sqlite3.Row],
        res: RestoreResult,
        *,
        max_bytes: int | None,
    ) -> None:
        transferred_bytes = 0
        limit_hit = False
        for r in rows:
            if max_bytes is not None and transferred_bytes >= max_bytes:
                if not limit_hit:
                    res.warnings.append(_limit_warning(max_bytes, "restore"))
                    limit_hit = True
                break
            tmp: Path | None = None
            try:
                dest = dst_store.contained_path(prefix + r["rel_path"])
                if dest.exists():
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = _copy_to_temp(src_store.abspath(r["rel_path"]), dest)
                if dest.exists() or dest.is_symlink():
                    _discard(tmp)
                    continue
                os.rename(tmp, dest)
                transferred_bytes += r["size"]
            except (OSError, ValueError) as e:
                if tmp is not None:
                    _discard(tmp)
                why = getattr(e, "strerror", None) or str(e)
                res.warnings.append(f"failed to copy {r['rel_path']}: {why}")
