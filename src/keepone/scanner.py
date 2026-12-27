"""Walk local stores (read-only) and hash files.

Scanning records path, size, mtime and inode. Hashing is a separate step so that
by default only files whose size collides with another file are read at all.
Both steps are resumable: unchanged, already-hashed files are skipped.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .catalog import Catalog, StoreRecord
from .hashing import hash_file
from .stores.base import Store
from .stores.local import (
    QUARANTINE_DIR as QUARANTINE_DIR,
)
from .stores.local import (
    SKIP_DIRS as SKIP_DIRS,
)
from .stores.local import (
    SKIP_NAMES as SKIP_NAMES,
)
from .stores.local import (
    LocalDiskStore,
)
from .stores.local import (
    should_skip_file as should_skip_file,
)
from .stores.registry import create_store


@dataclass
class ScanStats:
    files: int = 0
    bytes: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    missing: int = 0


def _as_local_store(store: Store | StoreRecord) -> LocalDiskStore:
    s: Store = create_store(store) if isinstance(store, StoreRecord) else store
    if not isinstance(s, LocalDiskStore):
        raise ValueError("use import-rclone for cloud stores")
    return s


def scan_store(
    catalog: Catalog, store: Store | StoreRecord, progress: Callable[[int], None] | None = None
) -> ScanStats:
    s = _as_local_store(store)
    started = time.time()
    stats = ScanStats()
    record = store if isinstance(store, StoreRecord) else catalog.store_by_id(store.id)
    nested = catalog.nested_prefixes(record)

    def on_skip() -> None:
        stats.skipped += 1

    def on_error(err: str) -> None:
        stats.errors.append(err)

    for entry in s.list_entries(exclude_prefixes=nested, on_skip=on_skip, on_error=on_error):
        catalog.upsert_file(
            s.id,
            entry.rel_path,
            entry.size,
            entry.mtime,
            device=entry.device,
            inode=entry.inode,
            seen_at=started,
        )
        stats.files += 1
        stats.bytes += entry.size
        if stats.files % 1000 == 0:
            catalog.commit()
            if progress:
                progress(stats.files)
    # only mark files missing if the walk succeeded on the root itself
    stats.missing = catalog.mark_missing(s.id, started)
    catalog.commit()
    return stats


@dataclass
class HashStats:
    hashed: int = 0
    bytes: int = 0
    already: int = 0
    errors: list[str] = field(default_factory=list)


def files_needing_hash(catalog: Catalog, store: Store | StoreRecord, *, all_files: bool = False) -> list:
    """Unhashed files on ``store``. Unless ``all_files``, only sizes that collide
    with another file in the whole catalog (a unique size cannot be a duplicate)."""
    q = """
        SELECT f.* FROM files f
        WHERE f.store_id = ? AND f.present = 1 AND f.sha256 IS NULL AND f.size >= 0
    """
    if not all_files:
        q += """
        AND f.size IN (
            SELECT size FROM files WHERE present = 1 AND size >= 0
            GROUP BY size HAVING COUNT(*) > 1
        )"""
    return list(catalog.db.execute(q + " ORDER BY f.size DESC", (store.id,)))


def hash_store(
    catalog: Catalog,
    store: Store | StoreRecord,
    *,
    all_files: bool = False,
    progress: Callable[[int, int, int, int], None] | None = None,
) -> HashStats:
    """``progress(files_done, files_total, bytes_done, bytes_total)`` is called
    about every 2 seconds."""
    s = _as_local_store(store)
    if not s.is_available():
        raise FileNotFoundError(f"{s.root} is not available — is the drive plugged in?")
    stats = HashStats()
    todo = files_needing_hash(catalog, s, all_files=all_files)
    total_bytes = sum(r["size"] for r in todo)
    done_bytes, last = 0, time.time()
    for i, row in enumerate(todo, 1):
        done_bytes += row["size"]
        path = s.abspath(row["rel_path"])
        try:
            st = os.stat(path)
            if st.st_size != row["size"] or st.st_mtime != row["mtime"]:
                stats.errors.append(f"{path}: changed since scan, rescan this store")
                continue
            h = hash_file(path)
        except OSError as e:
            stats.errors.append(f"{path}: {e.strerror}")
            continue
        catalog.set_hashes(row["id"], sha256=h.sha256, md5=h.md5, sha1=h.sha1, quickxor=h.quickxor)
        stats.hashed += 1
        stats.bytes += h.size
        if i % 100 == 0:
            catalog.commit()
        if progress and time.time() - last >= 2:
            last = time.time()
            progress(i, len(todo), done_bytes, total_bytes)
    catalog.commit()
    return stats
