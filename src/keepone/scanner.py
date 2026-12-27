"""Walk local sources (read-only) and hash files.

Scanning records path, size, mtime and inode. Hashing is a separate step so that
by default only files whose size collides with another file are read at all.
Both steps are resumable: unchanged, already-hashed files are skipped.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .catalog import Catalog, Source, under_prefix
from .hashing import hash_file

QUARANTINE_DIR = ".keepone-quarantine"

# OS / tool junk that is never worth cataloguing.
SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", ".localized", "Icon\r"}
SKIP_DIRS = {
    QUARANTINE_DIR,
    ".Spotlight-V100",
    ".fseventsd",
    ".Trashes",
    ".TemporaryItems",
    ".DocumentRevisions-V100",
    "System Volume Information",
    "$RECYCLE.BIN",
}


def should_skip_file(name: str) -> bool:
    return name in SKIP_NAMES or name.startswith("._")  # AppleDouble resource forks


@dataclass
class ScanStats:
    files: int = 0
    bytes: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    missing: int = 0


def scan_source(catalog: Catalog, source: Source, progress: Callable[[int], None] | None = None) -> ScanStats:
    if not source.is_local:
        raise ValueError("use import-rclone for cloud sources")
    root = Path(source.root)
    if not root.is_dir():
        raise FileNotFoundError(f"{root} is not available — is the drive plugged in?")
    started = time.time()
    stats = ScanStats()
    nested = catalog.nested_prefixes(source)

    def onerror(err: OSError) -> None:
        stats.errors.append(f"{err.filename}: {err.strerror}")

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS
            and not under_prefix(d if rel_dir == "." else f"{rel_dir}/{d}".replace(os.sep, "/"), nested)
        )
        for name in sorted(filenames):
            if should_skip_file(name):
                stats.skipped += 1
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError as e:
                stats.errors.append(f"{full}: {e.strerror}")
                continue
            if not _is_regular(st.st_mode):  # symlinks, sockets, devices
                stats.skipped += 1
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            catalog.upsert_file(
                source.id, rel, st.st_size, st.st_mtime, device=st.st_dev, inode=st.st_ino, seen_at=started
            )
            stats.files += 1
            stats.bytes += st.st_size
            if stats.files % 1000 == 0:
                catalog.commit()
                if progress:
                    progress(stats.files)
    # only mark files missing if the walk succeeded on the root itself
    stats.missing = catalog.mark_missing(source.id, started)
    catalog.commit()
    return stats


def _is_regular(mode: int) -> bool:
    import stat

    return stat.S_ISREG(mode)


@dataclass
class HashStats:
    hashed: int = 0
    bytes: int = 0
    already: int = 0
    errors: list[str] = field(default_factory=list)


def files_needing_hash(catalog: Catalog, source: Source, *, all_files: bool = False) -> list:
    """Unhashed files on ``source``. Unless ``all_files``, only sizes that collide
    with another file in the whole catalog (a unique size cannot be a duplicate)."""
    q = """
        SELECT f.* FROM files f
        WHERE f.source_id = ? AND f.present = 1 AND f.sha256 IS NULL AND f.size >= 0
    """
    if not all_files:
        q += """
        AND f.size IN (
            SELECT size FROM files WHERE present = 1 AND size >= 0
            GROUP BY size HAVING COUNT(*) > 1
        )"""
    return list(catalog.db.execute(q + " ORDER BY f.size DESC", (source.id,)))


def hash_source(
    catalog: Catalog,
    source: Source,
    *,
    all_files: bool = False,
    progress: Callable[[int, int, int, int], None] | None = None,
) -> HashStats:
    """``progress(files_done, files_total, bytes_done, bytes_total)`` is called
    about every 2 seconds."""
    stats = HashStats()
    todo = files_needing_hash(catalog, source, all_files=all_files)
    total_bytes = sum(r["size"] for r in todo)
    done_bytes, last = 0, time.time()
    for i, row in enumerate(todo, 1):
        done_bytes += row["size"]
        path = source.abspath(row["rel_path"])
        try:
            st = os.stat(path)
            if st.st_size != row["size"] or st.st_mtime != row["mtime"]:
                stats.errors.append(f"{path}: changed since scan, rescan this source")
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
