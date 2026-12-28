"""Carry out a reviewed plan, safely.

For every ``quarantine`` row, at the moment of action:
1. the file and its keeper must both still exist on a plugged-in local drive;
2. they must not be the same physical file (hard link);
3. both are read in lockstep: byte-for-byte equal AND SHA-256 equal to what the
   catalog recorded — otherwise the row is skipped;
4. the file is *renamed* into ``<store root>/.keepone-quarantine/<run-id>/``
   (same drive: instant, no extra space). It is never deleted here.

The journal entry is committed as ``pending`` *before* the rename, so a crash at any
point leaves a record that ``undo`` can settle by looking at the disk.

Everything is journaled so ``undo`` can put files back, and ``purge`` (a separate,
deliberate step) is the only code path that deletes anything.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import shlex
import stat
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .catalog import Catalog
from .cloud import has_line_break, write_files_from
from .hashing import CHUNK_SIZE, hash_file
from .planner import CLOUD_DELETE, PROTECTED_PRIORITY, QUARANTINE, STRONG_HASHES
from .stores import UnsupportedOperation, create_store
from .stores.base import Store, is_protected_path
from .stores.local import QUARANTINE_DIR, LocalDiskStore
from .units import UnitProtection, build_unit_protection


@dataclass
class ApplyResult:
    run_id: str | None
    done: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)
    bytes: int = 0


def verify_pair(a: str | Path, b: str | Path, chunk_size: int = CHUNK_SIZE) -> tuple[bool, str, str]:
    """Read both files once, in lockstep. Returns (identical, sha256_a, sha256_b)."""
    ha, hb = hashlib.sha256(), hashlib.sha256()
    identical = os.path.getsize(a) == os.path.getsize(b)
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            ca, cb = fa.read(chunk_size), fb.read(chunk_size)
            if not ca and not cb:
                break
            if ca != cb:
                identical = False
            ha.update(ca)
            hb.update(cb)
    return identical, ha.hexdigest(), hb.hexdigest()


class Skip(Exception):
    pass


def apply_plan(catalog: Catalog, rows: list[dict], *, dry_run: bool = False) -> ApplyResult:
    todo = [r for r in rows if r["action"].strip().lower() == QUARANTINE]
    protection = build_unit_protection(catalog) if todo else None
    result = ApplyResult(run_id=None if dry_run else catalog.new_run("apply", note=f"{len(todo)} planned"))
    quarantined: set[int] = set()
    for row in todo:
        label = f"{row['store']}:{row['path']}"
        entry_id: int | None = None
        try:
            try:
                cand_path, keep_path, size, sha = _check_row(
                    catalog, row, quarantined, protection=protection
                )
            except OSError as e:
                raise Skip(f"could not read: {e.strerror or e}") from e
            if dry_run:
                quarantined.add(int(row["file_id"]))
                result.done.append(str(cand_path))
                result.bytes += size
                continue
            assert result.run_id is not None
            file_id = int(row["file_id"])
            store_obj = _local_store(catalog, file_id)
            try:
                dest = store_obj.quarantine_path(row["path"], result.run_id)
                entry_id = catalog.journal(
                    result.run_id, "quarantine", str(cand_path), "pending",
                    file_id=file_id, quarantine_path=str(dest), keeper_path=str(keep_path), sha256=sha,
                )
                store_obj.quarantine(row["path"], result.run_id)
            except FileExistsError as e:
                raise Skip("quarantine destination already exists") from e
            except FileNotFoundError as e:
                raise Skip("file not found on disk") from e
            except OSError as e:
                if e.errno == errno.EXDEV:
                    raise Skip("quarantine folder is on a different drive; not copying") from e
                raise Skip(f"could not move: {e.strerror}") from e
            except (UnsupportedOperation, ValueError) as e:
                raise Skip(str(e)) from e
            catalog.settle_quarantine(entry_id, "done", file_id, row["path"])
            quarantined.add(file_id)
            result.done.append(str(cand_path))
            result.bytes += size
        except Skip as e:
            result.skipped.append((label, str(e)))
            if entry_id is not None:
                catalog.set_journal_status(entry_id, "skipped", str(e))
            elif result.run_id:
                catalog.journal(result.run_id, "quarantine", label, "skipped", file_id=_int(row.get("file_id")), detail=str(e))
    return result


def _local_store(catalog: Catalog, file_id: int) -> LocalDiskStore:
    row = catalog.file(file_id)
    if row is None:
        raise Skip("file no longer in catalog")
    store = create_store(catalog.store_by_id(row["store_id"]))
    if not isinstance(store, LocalDiskStore):
        raise Skip("not on a local drive")
    return store


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _check_row(
    catalog: Catalog,
    row: dict,
    quarantined: set[int],
    *,
    protection: UnitProtection | None = None,
) -> tuple[Path, Path, int, str]:
    file_id, keeper_id = _int(row.get("file_id")), _int(row.get("keeper_file_id"))
    if file_id is None or keeper_id is None:
        raise Skip("plan row has no file id / keeper id")
    if file_id == keeper_id:
        raise Skip("file is its own keeper")
    if keeper_id in quarantined:
        raise Skip("keeper was quarantined earlier in this run (edited plan?)")
    f, k = catalog.file(file_id), catalog.file(keeper_id)
    if f is None or k is None:
        raise Skip("file or keeper no longer in catalog")
    if not f["present"] or not k["present"]:
        raise Skip("file or keeper marked missing in catalog")
    src, ksrc = catalog.store_by_id(f["store_id"]), catalog.store_by_id(k["store_id"])
    if src.name != row["store"] or f["rel_path"] != row["path"]:
        raise Skip("plan row does not match catalog (edited plan?)")
    if not src.is_local or not ksrc.is_local:
        raise Skip("file and keeper must both be on local drives")
    if not f["sha256"] or f["sha256"] != k["sha256"]:
        raise Skip("catalog has no matching SHA-256 for file and keeper")
    if row.get("sha256") and row["sha256"] != f["sha256"]:
        raise Skip("plan SHA-256 differs from catalog")
    cand, keep = src.abspath(f["rel_path"]), ksrc.abspath(k["rel_path"])
    if is_protected_path(k["rel_path"]):
        raise Skip("keeper is inside a quarantine folder")
    if src.priority >= PROTECTED_PRIORITY:
        raise Skip("file is on a protected Master (edited plan?)")
    if protection is not None and (
        unit_reason := protection.reason_for_row(f, is_local=src.is_local)
    ) is not None:
        raise Skip(f"protected {unit_reason} (stale or edited plan?)")
    for p, what in ((cand, "file"), (keep, "keeper")):
        if not Path(src.root if what == "file" else ksrc.root).is_dir():
            raise Skip(f"drive for {what} is not plugged in")
        if not p.is_file() or p.is_symlink():
            raise Skip(f"{what} not found on disk")
    sc, sk = os.stat(cand), os.stat(keep)
    if (sc.st_dev, sc.st_ino) == (sk.st_dev, sk.st_ino):
        raise Skip("file and keeper are the same physical file (hard link)")
    if sc.st_size != f["size"] or sk.st_size != f["size"]:
        raise Skip("size changed since cataloguing")
    identical, sha_c, sha_k = verify_pair(cand, keep)
    if not identical:
        raise Skip("byte-by-byte comparison FAILED")
    if sha_c != f["sha256"] or sha_k != f["sha256"]:
        raise Skip("SHA-256 changed since cataloguing")
    return cand, keep, f["size"], sha_c


@dataclass
class UndoResult:
    restored: list[str] = field(default_factory=list)
    problems: list[tuple[str, str]] = field(default_factory=list)


def _require_run(catalog: Catalog, run_id: str) -> None:
    run = catalog.run(run_id)
    if run is None:
        raise ValueError(f"unknown run {run_id!r}")
    if run["kind"] != "apply":
        hint = " (use: keepone organize undo)" if run["kind"] == "organize" else ""
        raise ValueError(f"run {run_id!r} is not a clean-up run{hint}")


def _rel_to_store(store: LocalDiskStore, path: str) -> str:
    """``path`` relative to the Store, verified to reach it without symlinks."""
    try:
        rel = Path(path).relative_to(store.root_path).as_posix()
    except ValueError:
        raise Skip("outside its Store; refusing") from None
    try:
        store.contained_path(rel)
    except (OSError, ValueError) as e:
        raise Skip(f"{e}; refusing") from e
    return rel


def undo_run(catalog: Catalog, run_id: str) -> UndoResult:
    _require_run(catalog, run_id)
    res = UndoResult()
    for e in catalog.journal_entries(run_id, "quarantine"):
        # "pending" / "undoing": an earlier run stopped halfway; the disk decides below.
        if e["status"] not in ("done", "pending", "undoing"):
            continue
        orig, q = Path(e["original_path"]), Path(e["quarantine_path"])
        try:
            store = _local_store(catalog, e["file_id"])
            if not store.is_available():
                raise Skip("drive is not plugged in")
            rel = _rel_to_store(store, e["original_path"])
            _rel_to_store(store, e["quarantine_path"])
            in_quarantine, at_origin = os.path.lexists(q), os.path.lexists(orig)
            if e["status"] != "done" and at_origin and not in_quarantine:
                # Stopped before the quarantine rename, or after the restoring one.
                catalog.settle_quarantine(e["id"], "restored", e["file_id"], rel)
                if e["status"] == "undoing":
                    res.restored.append(str(orig))
                continue
            if at_origin:
                raise Skip("something already exists at the original path")
            if not in_quarantine:
                raise Skip(f"quarantined copy not found at {q}")
            catalog.set_journal_status(e["id"], "undoing")
            try:
                orig.parent.mkdir(parents=True, exist_ok=True)
                os.rename(q, orig)
            except OSError as err:
                catalog.set_journal_status(e["id"], "done")
                raise Skip(f"could not restore: {err.strerror or err}") from err
            catalog.settle_quarantine(e["id"], "restored", e["file_id"], rel)
        except Skip as err:
            res.problems.append((str(orig), str(err)))
            continue
        res.restored.append(str(orig))
    return res


@dataclass
class PurgeResult:
    deleted: list[str] = field(default_factory=list)
    bytes: int = 0
    problems: list[tuple[str, str]] = field(default_factory=list)


def _other_copy_exists(
    catalog: Catalog,
    entry,
    *,
    cloud_stores: dict[int, Store] | None = None,
    cloud_failed: set[int] | None = None,
    stack: contextlib.ExitStack | None = None,
) -> bool:
    """Is the content of a quarantined file really held somewhere outside a Quarantine?

    The catalog only says where to look: a kept copy may since be gone or damaged, so a
    local copy is read again and a cloud copy is listed again. Cloud Stores enter
    ``batch_listing()`` once per purge run so duplicate Drive filenames are refused by
    ``holds()`` instead of falling back to single-object ``lsjson --stat``.
    """
    with contextlib.ExitStack() as local_stack:
        active_stack = local_stack if stack is None else stack
        cached = {} if cloud_stores is None else cloud_stores
        failed = set() if cloud_failed is None else cloud_failed
        for r in catalog.db.execute(
            "SELECT f.* FROM files f JOIN stores s ON s.id = f.store_id"
            " WHERE f.sha256 = ? AND f.present = 1 AND f.id != ?"
            " ORDER BY s.provider NOT IN ('ssd', 'hdd'), f.id",
            (entry["sha256"], entry["file_id"]),
        ):
            if is_protected_path(r["rel_path"]):
                continue
            store_id = int(r["store_id"])
            if store_id in failed:
                continue
            store = cached.get(store_id)
            if store is None:
                store = create_store(catalog.store_by_id(store_id))
                if not isinstance(store, LocalDiskStore):
                    try:
                        active_stack.enter_context(store.batch_listing())
                    except (OSError, RuntimeError, ValueError):
                        failed.add(store_id)
                        continue
                    cached[store_id] = store
            if isinstance(store, LocalDiskStore):
                # A Quarantine folder may itself have been added as a Store.
                where = store.abspath(r["rel_path"]).resolve()
                if QUARANTINE_DIR in (part.casefold() for part in where.parts):
                    continue
            if store.holds(r["rel_path"], entry["sha256"]):
                return True
    return False


def purge_run(catalog: Catalog, run_id: str) -> PurgeResult:
    """Permanently delete the quarantined files of one run.

    Only ever deletes regular files that are really (not through a symbolic link)
    inside this run's ``.keepone-quarantine/<run_id>/`` folder on their own Store,
    and only after finding the same content in another copy, by reading it (local) or
    asking the provider for its SHA-256 (cloud).
    """
    _require_run(catalog, run_id)
    res = PurgeResult()
    stores: dict[int, LocalDiskStore] = {}
    cloud_stores: dict[int, Store] = {}
    cloud_failed: set[int] = set()
    confirmed: set[str] = set()  # content already found elsewhere during this purge
    with contextlib.ExitStack() as stack:
        for e in catalog.journal_entries(run_id, "quarantine"):
            if e["status"] in ("pending", "undoing"):
                why = "this run stopped halfway here; undo it, or apply a new plan"
                res.problems.append((str(e["original_path"]), why))
            if e["status"] != "done":
                continue
            q = Path(e["quarantine_path"])
            try:
                store = _local_store(catalog, e["file_id"])
                rel = _rel_to_store(store, e["quarantine_path"])
                if not rel.startswith(f"{QUARANTINE_DIR}/{run_id}/"):
                    raise Skip("not inside this run's quarantine folder; refusing")
                try:
                    st = os.lstat(q)
                except FileNotFoundError:
                    raise Skip("already gone (or the drive is not plugged in)") from None
                if not stat.S_ISREG(st.st_mode):
                    raise Skip("not a regular file; refusing")
                if e["sha256"] not in confirmed:
                    if not _other_copy_exists(
                        catalog,
                        e,
                        cloud_stores=cloud_stores,
                        cloud_failed=cloud_failed,
                        stack=stack,
                    ):
                        raise Skip("no other copy found on a connected Store; keeping this one")
                    confirmed.add(e["sha256"])
                try:
                    q.unlink()
                except OSError as err:
                    raise Skip(f"could not delete: {err.strerror or err}") from err
            except Skip as err:
                res.problems.append((str(q), str(err)))
                continue
            catalog.set_journal_status(e["id"], "purged")
            res.deleted.append(str(q))
            res.bytes += st.st_size
            stores[store.id] = store
    for store in stores.values():  # remove now-empty folders of this run
        root = store.contained_path(f"{QUARANTINE_DIR}/{run_id}")
        for dirpath, _dirs, _files in os.walk(root, topdown=False, followlinks=False):
            with contextlib.suppress(OSError):
                os.rmdir(dirpath)
    return res


def _check_cloud_row(
    catalog: Catalog,
    row: dict,
    *,
    protection: UnitProtection | None = None,
) -> None:
    """A cloud deletion is run by hand later, so re-check it against catalog and disk now."""
    file_id, keeper_id = _int(row.get("file_id")), _int(row.get("keeper_file_id"))
    f = catalog.file(file_id) if file_id is not None else None
    k = catalog.file(keeper_id) if keeper_id is not None else None
    if f is None or k is None or not f["present"] or not k["present"] or f["id"] == k["id"]:
        raise Skip("file or keeper is not in the catalog")
    store, keeper_store = catalog.store_by_id(f["store_id"]), catalog.store_by_id(k["store_id"])
    if store.name != row["store"] or f["rel_path"] != row["path"]:
        raise Skip("plan row does not match catalog (edited plan?)")
    if store.priority >= PROTECTED_PRIORITY:
        raise Skip("file is on a protected Master (edited plan?)")
    if protection is not None and (
        unit_reason := protection.reason_for_row(f, is_local=store.is_local)
    ) is not None:
        raise Skip(f"protected {unit_reason} (stale or edited plan?)")
    if has_line_break(f["rel_path"]):
        raise Skip("file name contains a line break; delete it by hand")
    if f["size"] != k["size"] or any(f[c] and k[c] and f[c] != k[c] for c in (*STRONG_HASHES, "quickxor")):
        raise Skip("file and keeper differ")
    shared = [c for c in STRONG_HASHES if f[c] and f[c] == k[c]]
    if not shared:
        raise Skip("only QuickXorHash matches: not proof enough to delete")
    if keeper_store.is_local:
        try:
            live = hash_file(keeper_store.abspath(k["rel_path"]))
        except OSError as e:
            raise Skip(f"keeper cannot be read: {e.strerror or e}") from e
        if live.size != k["size"] or any(getattr(live, c) != k[c] for c in shared):
            raise Skip("keeper changed since cataloguing")


def export_cloud_deletes(
    catalog: Catalog, rows: list[dict], out_dir: str | Path
) -> tuple[list[tuple[str, Path, int, str]], list[tuple[str, str]]]:
    """Write one ``--files-from-raw`` list per cloud store. Nothing is deleted.

    Returns ``(lists, skipped)``: ``(store, list file, count, suggested rclone command)``
    and ``(row, reason)`` for rows that failed the checks.
    """
    out_dir = Path(out_dir)
    by_store: dict[str, list[str]] = defaultdict(list)
    listed = {_int(r.get("file_id")) for r in rows if r["action"].strip().lower() == CLOUD_DELETE}
    protection = build_unit_protection(catalog) if listed else None
    skipped: list[tuple[str, str]] = []
    for r in rows:
        if r["action"].strip().lower() != CLOUD_DELETE:
            continue
        try:
            if _int(r.get("keeper_file_id")) in listed:
                raise Skip("keeper is itself listed for deletion (edited plan?)")
            _check_cloud_row(catalog, r, protection=protection)
        except Skip as e:
            skipped.append((f"{r['store']}:{r['path']}", str(e)))
            continue
        by_store[r["store"]].append(r["path"])
    out = []
    for name, paths in sorted(by_store.items()):
        store = catalog.store(name)
        if store.is_local:
            continue
        f = out_dir / f"cloud-delete-{name}.txt"
        n = write_files_from(paths, f)
        cmd = (
            f"rclone delete {shlex.quote(store.root)} --files-from-raw {shlex.quote(str(f))} --dry-run"
            "   # remove --dry-run when happy"
        )
        out.append((name, f, n, cmd))
    return out, skipped
