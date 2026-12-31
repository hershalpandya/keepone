"""SQLite catalog: everything KeepOne knows about every file on every store.

The catalog is the only thing that needs to live on the laptop. Drives can be
plugged in one at a time; cloud accounts are listed through rclone.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .stores.base import REVIEW_FOLDER, TEMP_MARKER, is_protected_path
from .stores.registry import KNOWN_PROVIDERS, LOCAL_PROVIDERS, create_store

if TYPE_CHECKING:
    from .stores.base import Store

SCHEMA_VERSION = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS stores (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL UNIQUE,
    provider  TEXT NOT NULL CHECK (provider IN ('ssd', 'hdd', 'gdrive', 'onedrive', 'rclone')),
    root      TEXT NOT NULL,
    priority  INTEGER NOT NULL DEFAULT 0,
    added_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id         INTEGER PRIMARY KEY,
    store_id   INTEGER NOT NULL REFERENCES stores(id),
    rel_path   TEXT NOT NULL,
    size       INTEGER NOT NULL,      -- -1 = unknown (e.g. Google Docs)
    mtime      REAL,
    device     INTEGER,
    inode      INTEGER,
    sha256     TEXT,
    md5        TEXT,
    sha1       TEXT,
    quickxor   TEXT,
    hashed_at  REAL,
    seen_at    REAL NOT NULL,
    present    INTEGER NOT NULL DEFAULT 1,
    UNIQUE (store_id, rel_path)
);
CREATE INDEX IF NOT EXISTS ix_files_size     ON files(size);
CREATE INDEX IF NOT EXISTS ix_files_sha256   ON files(sha256);
CREATE INDEX IF NOT EXISTS ix_files_md5      ON files(md5);
CREATE INDEX IF NOT EXISTS ix_files_sha1     ON files(sha1);
CREATE INDEX IF NOT EXISTS ix_files_quickxor ON files(quickxor);

CREATE TABLE IF NOT EXISTS runs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    created_at  REAL NOT NULL,
    note        TEXT
);

CREATE TABLE IF NOT EXISTS journal (
    id               INTEGER PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES runs(id),
    file_id          INTEGER REFERENCES files(id),
    action           TEXT NOT NULL,   -- quarantine | restore | purge | copy | move | skip
    original_path    TEXT NOT NULL,
    quarantine_path  TEXT,
    keeper_path      TEXT,
    dest_path        TEXT,
    sha256           TEXT,
    status           TEXT NOT NULL,   -- pending | done | skipped | failed | undoing | restored | purged
    detail           TEXT,
    at               REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_journal_run ON journal(run_id);

CREATE TABLE IF NOT EXISTS tags (
    content_key TEXT NOT NULL,
    facet       TEXT NOT NULL,
    value       TEXT NOT NULL,
    value_norm  TEXT NOT NULL,
    origin      TEXT NOT NULL CHECK (origin IN ('auto', 'rule', 'manual')),
    status      TEXT NOT NULL CHECK (status IN ('active', 'removed')),
    updated_at  REAL NOT NULL,
    PRIMARY KEY (content_key, facet, value_norm)
);
CREATE INDEX IF NOT EXISTS ix_tags_facet_value ON tags(facet, value_norm);

CREATE TABLE IF NOT EXISTS known_paths (
    content_key   TEXT NOT NULL,
    store_name    TEXT NOT NULL,
    rel_path      TEXT NOT NULL,
    mtime         REAL,
    first_seen_at REAL NOT NULL,
    PRIMARY KEY (content_key, store_name, rel_path)
);
CREATE INDEX IF NOT EXISTS ix_known_paths_store_path ON known_paths(store_name, rel_path);

CREATE TABLE IF NOT EXISTS media_metadata (
    content_key   TEXT PRIMARY KEY,
    taken_year    INTEGER,
    taken_month   INTEGER,
    taken_at      TEXT,             -- 'YYYY-MM-DDTHH:MM:SS', wall clock as written, no zone
    camera        TEXT,
    gps_lat       REAL,
    gps_lon       REAL,
    location      TEXT,
    artist        TEXT,
    album_artist  TEXT,
    album         TEXT,
    music_year    INTEGER,
    track         INTEGER,
    video_type    TEXT,
    title         TEXT,
    show          TEXT,
    season        INTEGER,
    episode       INTEGER,
    release_year  INTEGER,
    exif_checked  INTEGER NOT NULL DEFAULT 0,   -- extractor version; 0 = never
    audio_checked INTEGER NOT NULL DEFAULT 0,
    video_checked INTEGER NOT NULL DEFAULT 0,
    geo_checked   INTEGER NOT NULL DEFAULT 0,
    updated_at    REAL NOT NULL
);
"""

HASH_COLUMNS = ("sha256", "md5", "sha1", "quickxor")


def content_key_for_hashes(hashes: Mapping[str, str | None] | sqlite3.Row) -> str | None:
    """Return the strongest ``<algo>:<digest>`` Content Key from ``hashes``, or ``None``."""
    for col in HASH_COLUMNS:
        value = hashes[col] if isinstance(hashes, sqlite3.Row) else hashes.get(col)
        if value:
            return f"{col}:{value}"
    return None


_UNSAFE_KNOWN_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_WIN_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


def normalize_known_path(rel_path: str) -> str | None:
    """Validate and normalise a relative path for ``known_paths``.

    Returns ``None`` for empty/whitespace paths, absolute or drive-prefixed paths,
    paths containing control characters or ``.``/``..`` traversal segments,
    protected/internal KeepOne paths, temporary swap names, and paths that become
    empty after stripping repeated leading ``_Review/`` prefixes.
    """
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None
    if _UNSAFE_KNOWN_PATH_CHARS.search(rel_path):
        return None
    if rel_path.startswith(("/", "\\")) or _WIN_DRIVE_PREFIX.match(rel_path):
        return None
    raw = rel_path.replace("\\", "/")
    raw_parts = [p for p in raw.split("/") if p]
    if not raw_parts or any(seg in (".", "..") for seg in raw_parts):
        return None
    if is_protected_path(raw) or any(TEMP_MARKER in seg for seg in raw_parts):
        return None
    parts = list(raw_parts)
    review_cf = REVIEW_FOLDER.casefold()
    while parts and parts[0].casefold() == review_cf:
        parts.pop(0)
    if not parts:
        return None
    norm = "/".join(parts)
    if is_protected_path(norm):
        return None
    return norm


def _conflicting_file_ids(db: sqlite3.Connection) -> set[int]:
    """Return ``files.id`` values in hash-conflict groups across all rows (present or not)."""
    rows = list(
        db.execute(
            "SELECT id, size, sha256, md5, sha1, quickxor FROM files"
            f" WHERE size > 0 AND ({' OR '.join(f'{c} IS NOT NULL' for c in HASH_COLUMNS)})"
        )
    )
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    first_with: dict[tuple[str, int, str], int] = {}
    by_id: dict[int, sqlite3.Row] = {}
    for r in rows:
        fid = int(r["id"])
        by_id[fid] = r
        find(fid)
        for col in HASH_COLUMNS:
            val = r[col]
            if val:
                key = (col, int(r["size"]), str(val))
                if key in first_with:
                    union(first_with[key], fid)
                else:
                    first_with[key] = fid

    groups: dict[int, list[sqlite3.Row]] = {}
    for fid, r in by_id.items():
        groups.setdefault(find(fid), []).append(r)

    conflicts: set[int] = set()
    for ms in groups.values():
        if any(len({m[col] for m in ms if m[col]}) > 1 for col in HASH_COLUMNS):
            conflicts.update(int(m["id"]) for m in ms)
    return conflicts


@dataclass(frozen=True)
class KnownPath:
    content_key: str
    store_name: str
    rel_path: str
    mtime: float | None
    first_seen_at: float


def default_catalog_path() -> Path:
    env = os.environ.get("KEEPONE_CATALOG")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".keepone" / "catalog.db"


@dataclass(frozen=True)
class StoreRecord:
    id: int
    name: str
    provider: str
    root: str
    priority: int

    @property
    def is_local(self) -> bool:
        return self.provider in LOCAL_PROVIDERS

    def abspath(self, rel_path: str) -> Path:
        if not self.is_local:
            raise ValueError(f"store {self.name!r} is not a local store")
        return Path(self.root) / rel_path

    def display_path(self, rel_path: str) -> str:
        if self.is_local:
            return str(Path(self.root) / rel_path)
        return remote_join(self.root, rel_path)


class Catalog:
    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        # The catalog lists every file name you own: keep new ones private to this user.
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.path.exists():
            self.path.touch(mode=0o600)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript(SCHEMA)
        self._migrate_schema()
        self.db.commit()

    def _migrate_schema(self) -> None:
        journal_cols = {r[1] for r in self.db.execute("PRAGMA table_info(journal)")}
        if "dest_path" not in journal_cols:
            self.db.execute("ALTER TABLE journal ADD COLUMN dest_path TEXT")
        row = self.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None:
            self.db.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
            return
        prev_version = int(row["value"])
        if prev_version < 5:
            self._backfill_known_paths()
        if prev_version < SCHEMA_VERSION:
            self.db.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),)
            )

    def _backfill_known_paths(self) -> None:
        conflict_ids = _conflicting_file_ids(self.db)
        hash_filter = " OR ".join(f"f.{c} IS NOT NULL" for c in HASH_COLUMNS)
        for r in self.db.execute(
            f"""
            SELECT f.id, s.name AS store_name, f.rel_path, f.mtime, f.seen_at,
                   f.sha256, f.md5, f.sha1, f.quickxor
            FROM files f
            JOIN stores s ON s.id = f.store_id
            WHERE f.size > 0 AND ({hash_filter})
            """
        ):
            if int(r["id"]) in conflict_ids:
                continue
            key = content_key_for_hashes(r)
            if key is not None:
                self.record_known_path(
                    key, r["store_name"], r["rel_path"], r["mtime"], first_seen_at=r["seen_at"]
                )

        for r in self.db.execute(
            f"""
            SELECT f.id, s.name AS store_name, j.original_path, f.mtime, f.seen_at, j.at,
                   f.sha256, f.md5, f.sha1, f.quickxor
            FROM journal j
            JOIN files f ON f.id = j.file_id
            JOIN stores s ON s.id = f.store_id
            WHERE j.action IN ('move', 'quarantine') AND f.size > 0 AND ({hash_filter})
            """
        ):
            if int(r["id"]) in conflict_ids:
                continue
            key = content_key_for_hashes(r)
            if key is None:
                continue
            times = [t for t in (r["at"], r["seen_at"]) if t is not None]
            first_seen = min(times) if times else None
            self.record_known_path(
                key, r["store_name"], r["original_path"], r["mtime"], first_seen_at=first_seen
            )

    def _has_hash_conflict(
        self, size: int, hashes: Mapping[str, str | None] | sqlite3.Row
    ) -> bool:
        if size <= 0:
            return False
        seen: dict[str, set[str]] = {c: set() for c in HASH_COLUMNS}
        pending: list[tuple[str, str]] = []
        for col in HASH_COLUMNS:
            val = hashes[col] if isinstance(hashes, sqlite3.Row) else hashes.get(col)
            if val:
                sval = str(val)
                seen[col].add(sval)
                pending.append((col, sval))
        if not pending:
            return False
        while pending:
            clauses = " OR ".join(f"{col} = ?" for col, _ in pending)
            params: list[object] = [size, *(val for _, val in pending)]
            pending = []
            for r in self.db.execute(
                f"SELECT sha256, md5, sha1, quickxor FROM files WHERE size = ? AND ({clauses})",
                params,
            ):
                for col in HASH_COLUMNS:
                    val = r[col]
                    if not val:
                        continue
                    sval = str(val)
                    if sval not in seen[col]:
                        seen[col].add(sval)
                        if len(seen[col]) > 1:
                            return True
                        pending.append((col, sval))
        return False

    def record_known_path(
        self,
        content_key: str,
        store_name: str,
        rel_path: str,
        mtime: float | None,
        first_seen_at: float | None = None,
    ) -> bool:
        """Upsert a Known Path, preserving oldest non-null ``mtime`` and earliest ``first_seen_at``.

        Returns ``False`` if ``content_key`` is empty or ``rel_path`` is excluded.
        Does not auto-commit.
        """
        if not content_key or not isinstance(store_name, str):
            return False
        clean_store = store_name.strip()
        if not clean_store or _UNSAFE_KNOWN_PATH_CHARS.search(clean_store):
            return False
        norm = normalize_known_path(rel_path)
        if norm is None:
            return False
        if mtime is not None and not math.isfinite(mtime):
            mtime = None
        seen_ts = (
            time.time()
            if (first_seen_at is None or not math.isfinite(first_seen_at))
            else first_seen_at
        )
        self.db.execute(
            """
            INSERT INTO known_paths(content_key, store_name, rel_path, mtime, first_seen_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(content_key, store_name, rel_path) DO UPDATE SET
                mtime = CASE
                    WHEN known_paths.mtime IS NULL THEN excluded.mtime
                    WHEN excluded.mtime IS NULL THEN known_paths.mtime
                    ELSE MIN(known_paths.mtime, excluded.mtime)
                END,
                first_seen_at = MIN(known_paths.first_seen_at, excluded.first_seen_at)
            """,
            (content_key, clean_store, norm, mtime, seen_ts),
        )
        return True

    def record_file_known_path(
        self,
        file_id: int,
        rel_path: str | None = None,
        *,
        first_seen_at: float | None = None,
    ) -> bool:
        """Record a Known Path for ``file_id`` if hashed, non-empty, and non-conflicting."""
        row = self.db.execute(
            "SELECT f.store_id, s.name AS store_name, f.rel_path, f.size, f.mtime, f.seen_at,"
            " f.sha256, f.md5, f.sha1, f.quickxor"
            " FROM files f JOIN stores s ON s.id = f.store_id WHERE f.id = ?",
            (file_id,),
        ).fetchone()
        if row is None or int(row["size"]) <= 0:
            return False
        key = content_key_for_hashes(row)
        if key is None or self._has_hash_conflict(int(row["size"]), row):
            return False
        target_path = row["rel_path"] if rel_path is None else rel_path
        seen_ts = row["seen_at"] if first_seen_at is None else first_seen_at
        return self.record_known_path(key, row["store_name"], target_path, row["mtime"], seen_ts)

    def get_known_paths(self, content_key: str | None = None) -> list[KnownPath]:
        """Return Known Paths ordered by ``(content_key, store_name, rel_path)``."""
        if content_key is not None:
            rows = self.db.execute(
                "SELECT content_key, store_name, rel_path, mtime, first_seen_at"
                " FROM known_paths WHERE content_key = ?"
                " ORDER BY content_key, store_name, rel_path",
                (content_key,),
            )
        else:
            rows = self.db.execute(
                "SELECT content_key, store_name, rel_path, mtime, first_seen_at"
                " FROM known_paths ORDER BY content_key, store_name, rel_path"
            )
        return [
            KnownPath(
                content_key=r["content_key"],
                store_name=r["store_name"],
                rel_path=r["rel_path"],
                mtime=r["mtime"],
                first_seen_at=r["first_seen_at"],
            )
            for r in rows
        ]

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Catalog:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- stores ------------------------------------------------------------
    def add_store(self, name: str, root: str, provider: str = "ssd", priority: int = 0) -> StoreRecord:
        if provider not in KNOWN_PROVIDERS:
            raise ValueError(f"unknown provider {provider!r} (expected one of {sorted(KNOWN_PROVIDERS)})")
        if provider in LOCAL_PROVIDERS:
            root = str(Path(root).expanduser().resolve())
        self.db.execute(
            "INSERT INTO stores(name, provider, root, priority, added_at) VALUES (?, ?, ?, ?, ?)",
            (name, provider, root, priority, time.time()),
        )
        self.db.commit()
        return self.store(name)

    def store(self, name: str) -> StoreRecord:
        row = self.db.execute("SELECT * FROM stores WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise KeyError(f"unknown store {name!r}")
        return _store(row)

    def store_by_id(self, store_id: int) -> StoreRecord:
        return _store(self.db.execute("SELECT * FROM stores WHERE id = ?", (store_id,)).fetchone())

    def stores(self) -> list[StoreRecord]:
        return [_store(r) for r in self.db.execute("SELECT * FROM stores ORDER BY priority DESC, name")]

    def open_store(self, name: str) -> Store:
        return create_store(self.store(name))

    def open_store_by_id(self, store_id: int) -> Store:
        return create_store(self.store_by_id(store_id))

    def nested_prefixes(self, store: StoreRecord) -> list[str]:
        """Relative paths inside ``store`` that belong to *other* stores (e.g. a
        cloud Master folder ``gdrive:KeepOne Library`` inside ``gdrive:``). They
        are skipped when scanning/importing ``store`` so nothing is counted twice."""
        out = []
        for other in self.stores():
            if other.id == store.id or other.is_local != store.is_local:
                continue
            if store.is_local:
                try:
                    rel = Path(other.root).relative_to(Path(store.root))
                except ValueError:
                    continue
                if str(rel) != ".":
                    out.append(rel.as_posix())
            else:
                prefix = remote_join(store.root, "")
                if other.root.startswith(prefix) and other.root != store.root:
                    rel_str = other.root[len(prefix):].strip("/")
                    if rel_str:
                        out.append(rel_str)
        return out

    # ---- files ------------------------------------------------------------
    def upsert_file(
        self,
        store_id: int,
        rel_path: str,
        size: int,
        mtime: float | None,
        *,
        device: int | None = None,
        inode: int | None = None,
        hashes: Mapping[str, str | None] | None = None,
        seen_at: float | None = None,
    ) -> None:
        """Insert or update a file. If size/mtime changed, stale hashes are cleared."""
        seen_at = seen_at or time.time()
        hashes = {k: v for k, v in (hashes or {}).items() if k in HASH_COLUMNS}
        row = self.db.execute(
            f"SELECT id, size, mtime, {', '.join(HASH_COLUMNS)} FROM files WHERE store_id = ? AND rel_path = ?",
            (store_id, rel_path),
        ).fetchone()
        if row is None:
            cols = ["store_id", "rel_path", "size", "mtime", "device", "inode", "seen_at", "present"]
            vals = [store_id, rel_path, size, mtime, device, inode, seen_at, 1]
            for k, v in hashes.items():
                cols.append(k)
                vals.append(v)
            if hashes:
                cols.append("hashed_at")
                vals.append(seen_at)
            cur = self.db.execute(
                f"INSERT INTO files({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals
            )
            if size > 0 and any(hashes.values()) and cur.lastrowid is not None:
                self.record_file_known_path(cur.lastrowid, rel_path, first_seen_at=seen_at)
            return
        changed = row["size"] != size or (mtime is not None and row["mtime"] != mtime)
        sets: dict[str, object] = {
            "size": size, "mtime": mtime, "device": device, "inode": inode, "seen_at": seen_at, "present": 1
        }
        if changed:
            sets.update({k: None for k in HASH_COLUMNS})
            sets["hashed_at"] = None
        if hashes:
            sets.update(hashes)
            sets["hashed_at"] = seen_at
        assignments = ", ".join(f"{k} = ?" for k in sets)
        self.db.execute(f"UPDATE files SET {assignments} WHERE id = ?", [*sets.values(), row["id"]])
        has_hash = any(hashes.values()) or (
            not changed and any(row[k] for k in HASH_COLUMNS)
        )
        if size > 0 and has_hash:
            self.record_file_known_path(int(row["id"]), rel_path, first_seen_at=seen_at)

    def set_hashes(self, file_id: int, **hashes: str) -> None:
        hashes = {k: v for k, v in hashes.items() if k in HASH_COLUMNS}
        assignments = ", ".join(f"{k} = ?" for k in hashes)
        self.db.execute(
            f"UPDATE files SET {assignments}, hashed_at = ? WHERE id = ?", [*hashes.values(), time.time(), file_id]
        )
        if any(hashes.values()):
            self.record_file_known_path(file_id)

    def mark_missing(self, store_id: int, seen_before: float) -> int:
        cur = self.db.execute(
            "UPDATE files SET present = 0 WHERE store_id = ? AND seen_at < ? AND present = 1",
            (store_id, seen_before),
        )
        return cur.rowcount

    def relocate_file(self, file_id: int, rel_path: str) -> None:
        """Record that ``file_id`` is on disk at ``rel_path``.

        A different row may still hold that path (a file deleted earlier, or a rescan
        that ran before the move was recorded). The journal may refer to that row, so
        it is renamed out of the way and marked missing, never deleted.
        """
        self.db.execute(
            "UPDATE files SET present = 0, rel_path = '.keepone/replaced/' || id || '/' || rel_path"
            " WHERE rel_path = ? AND id != ? AND store_id = (SELECT store_id FROM files WHERE id = ?)",
            (rel_path, file_id, file_id),
        )
        self.db.execute(
            "UPDATE files SET rel_path = ?, present = 1 WHERE id = ?", (rel_path, file_id)
        )

    def file(self, file_id: int) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()

    def files(self, store_id: int | None = None, *, present_only: bool = True) -> Iterator[sqlite3.Row]:
        q = "SELECT * FROM files WHERE 1=1"
        args: list = []
        if store_id is not None:
            q += " AND store_id = ?"
            args.append(store_id)
        if present_only:
            q += " AND present = 1"
        yield from self.db.execute(q + " ORDER BY id", args)

    def commit(self) -> None:
        self.db.commit()

    # ---- runs / journal ----------------------------------------------------
    def new_run(self, kind: str, note: str | None = None) -> str:
        run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{kind}"
        base, n = run_id, 1
        while self.db.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone():
            n += 1
            run_id = f"{base}-{n}"
        self.db.execute("INSERT INTO runs(id, kind, created_at, note) VALUES (?, ?, ?, ?)", (run_id, kind, time.time(), note))
        self.db.commit()
        return run_id

    def run(self, run_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

    def journal(
        self,
        run_id: str,
        action: str,
        original_path: str,
        status: str,
        *,
        dest_path: str | None = None,
        **kw,
    ) -> int:
        """Append and commit one journal entry; returns its id."""
        cur = self.db.execute(
            "INSERT INTO journal(run_id, file_id, action, original_path, quarantine_path, keeper_path, dest_path, sha256, status, detail, at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                kw.get("file_id"),
                action,
                original_path,
                kw.get("quarantine_path"),
                kw.get("keeper_path"),
                dest_path,
                kw.get("sha256"),
                status,
                kw.get("detail"),
                time.time(),
            ),
        )
        self.db.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    def set_journal_status(self, entry_id: int, status: str, detail: str | None = None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE journal SET status = ?, detail = COALESCE(?, detail) WHERE id = ?",
                (status, detail, entry_id),
            )

    def settle_move(self, entry_id: int, status: str, file_id: int, rel_path: str) -> None:
        """Atomically record where a moved file now is and close its journal entry."""
        with self.db:
            self.relocate_file(file_id, rel_path)
            self.db.execute("UPDATE journal SET status = ? WHERE id = ?", (status, entry_id))
            if status == "done":
                self.db.execute(
                    "UPDATE journal SET dest_path = ? WHERE id = ?", (rel_path, entry_id)
                )

    def settle_quarantine(self, entry_id: int, status: str, file_id: int, rel_path: str) -> None:
        """Atomically close a quarantine entry; ``restored`` puts the file back in the catalog."""
        with self.db:
            if status == "restored":
                self.relocate_file(file_id, rel_path)
            else:
                self.db.execute("UPDATE files SET present = 0 WHERE id = ?", (file_id,))
            self.db.execute("UPDATE journal SET status = ? WHERE id = ?", (status, entry_id))

    def journal_entries(
        self,
        run_id: str,
        action: str | None = None,
        *,
        status: str | None = None,
        reverse: bool = False,
    ) -> list[sqlite3.Row]:
        q, args = "SELECT * FROM journal WHERE run_id = ?", [run_id]
        if action:
            q += " AND action = ?"
            args.append(action)
        if status:
            q += " AND status = ?"
            args.append(status)
        order = "DESC" if reverse else "ASC"
        return list(self.db.execute(f"{q} ORDER BY id {order}", args))


def remote_join(root: str, rel: str) -> str:
    """Join an rclone remote root and a relative path: ``gdrive:`` + ``a/b`` ->
    ``gdrive:a/b``; ``gdrive:Lib`` + ``a`` -> ``gdrive:Lib/a``. Plain folders work too."""
    rel = rel.strip("/")
    if root.endswith((":", "/")):
        return root + rel
    return f"{root}/{rel}" if rel else root + "/"


def under_prefix(rel_path: str, prefixes: list[str]) -> bool:
    return any(rel_path == p or rel_path.startswith(p + "/") for p in prefixes)


def _store(row: sqlite3.Row) -> StoreRecord:
    return StoreRecord(row["id"], row["name"], row["provider"], row["root"], row["priority"])
