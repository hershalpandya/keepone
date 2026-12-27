"""Carry out a reviewed plan, safely.

For every ``quarantine`` row, at the moment of action:
1. the file and its keeper must both still exist on a plugged-in local drive;
2. they must not be the same physical file (hard link);
3. both are read in lockstep: byte-for-byte equal AND SHA-256 equal to what the
   catalog recorded — otherwise the row is skipped;
4. the file is *renamed* into ``<store root>/.keepone-quarantine/<run-id>/``
   (same drive: instant, no extra space). It is never deleted here.

Everything is journaled so ``undo`` can put files back, and ``purge`` (a separate,
deliberate step) is the only code path that deletes anything.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from .catalog import Catalog
from .cloud import write_files_from
from .hashing import CHUNK_SIZE
from .planner import CLOUD_DELETE, QUARANTINE
from .stores import UnsupportedOperation, create_store
from .stores.local import QUARANTINE_DIR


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
    result = ApplyResult(run_id=None if dry_run else catalog.new_run("apply", note=f"{len(todo)} planned"))
    quarantined: set[int] = set()
    for row in todo:
        label = f"{row['store']}:{row['path']}"
        try:
            cand_path, keep_path, size, sha = _check_row(catalog, row, quarantined)
            if dry_run:
                result.done.append(str(cand_path))
                result.bytes += size
                continue
            assert result.run_id is not None
            store_rec = catalog.store(row["store"])
            store_obj = create_store(store_rec)
            try:
                dest = store_obj.quarantine(row["path"], result.run_id)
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
            catalog.db.execute("UPDATE files SET present = 0 WHERE id = ?", (int(row["file_id"]),))
            catalog.journal(
                result.run_id, "quarantine", str(cand_path), "done",
                file_id=int(row["file_id"]), quarantine_path=str(dest), keeper_path=str(keep_path), sha256=sha,
            )
            quarantined.add(int(row["file_id"]))
            result.done.append(str(cand_path))
            result.bytes += size
        except Skip as e:
            result.skipped.append((label, str(e)))
            if result.run_id:
                catalog.journal(result.run_id, "quarantine", label, "skipped", file_id=_int(row.get("file_id")), detail=str(e))
    catalog.commit()
    return result


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _check_row(catalog: Catalog, row: dict, quarantined: set[int]) -> tuple[Path, Path, int, str]:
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
    if QUARANTINE_DIR in Path(k["rel_path"]).parts:
        raise Skip("keeper is inside a quarantine folder")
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


def undo_run(catalog: Catalog, run_id: str) -> UndoResult:
    res = UndoResult()
    for e in catalog.journal_entries(run_id, "quarantine"):
        if e["status"] != "done":
            continue
        orig, q = Path(e["original_path"]), Path(e["quarantine_path"])
        if orig.exists():
            res.problems.append((str(orig), "something already exists at the original path"))
            continue
        if not q.exists():
            res.problems.append((str(orig), f"quarantined copy not found at {q}"))
            continue
        orig.parent.mkdir(parents=True, exist_ok=True)
        os.rename(q, orig)
        catalog.db.execute("UPDATE journal SET status = 'restored' WHERE id = ?", (e["id"],))
        if e["file_id"] is not None:
            catalog.db.execute("UPDATE files SET present = 1 WHERE id = ?", (e["file_id"],))
        res.restored.append(str(orig))
    catalog.commit()
    return res


@dataclass
class PurgeResult:
    deleted: list[str] = field(default_factory=list)
    bytes: int = 0
    problems: list[tuple[str, str]] = field(default_factory=list)


def purge_run(catalog: Catalog, run_id: str) -> PurgeResult:
    """Permanently delete the quarantined files of one run. Only ever touches
    paths inside a ``.keepone-quarantine/<run_id>/`` folder."""
    res = PurgeResult()
    roots: set[Path] = set()
    for e in catalog.journal_entries(run_id, "quarantine"):
        if e["status"] != "done":
            continue
        q = Path(e["quarantine_path"])
        parts = q.parts
        if QUARANTINE_DIR not in parts or parts[parts.index(QUARANTINE_DIR) + 1] != run_id:
            res.problems.append((str(q), "not inside this run's quarantine folder; refusing"))
            continue
        try:
            size = q.stat().st_size
            q.unlink()
        except FileNotFoundError:
            res.problems.append((str(q), "already gone"))
            continue
        catalog.db.execute("UPDATE journal SET status = 'purged' WHERE id = ?", (e["id"],))
        res.deleted.append(str(q))
        res.bytes += size
        roots.add(Path(*parts[: parts.index(QUARANTINE_DIR) + 2]))
    for root in roots:  # remove now-empty folders of this run
        for dirpath, _dirs, _files in sorted(os.walk(root, topdown=False), key=lambda t: -len(t[0])):
            with contextlib.suppress(OSError):
                os.rmdir(dirpath)
    catalog.commit()
    return res


def export_cloud_deletes(catalog: Catalog, rows: list[dict], out_dir: str | Path) -> list[tuple[str, Path, int, str]]:
    """Write one ``--files-from`` list per cloud store; returns
    (store, list file, count, suggested rclone command). Nothing is deleted."""
    out_dir = Path(out_dir)
    by_store: dict[str, list[str]] = {}
    for r in rows:
        if r["action"].strip().lower() == CLOUD_DELETE:
            by_store.setdefault(r["store"], []).append(r["path"])
    out = []
    for name, paths in sorted(by_store.items()):
        store = catalog.store(name)
        if store.is_local:
            continue
        f = out_dir / f"cloud-delete-{name}.txt"
        n = write_files_from(paths, f)
        cmd = f'rclone delete "{store.root}" --files-from "{f}" --dry-run   # remove --dry-run when happy'
        out.append((name, f, n, cmd))
    return out
