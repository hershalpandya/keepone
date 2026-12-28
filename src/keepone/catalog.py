"""SQLite catalog: everything KeepOne knows about every file on every store.

The catalog is the only thing that needs to live on the laptop. Drives can be
plugged in one at a time; cloud accounts are listed through rclone.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .stores.registry import KNOWN_PROVIDERS, LOCAL_PROVIDERS, create_store

if TYPE_CHECKING:
    from .stores.base import Store

SCHEMA_VERSION = 4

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
"""

HASH_COLUMNS = ("sha256", "md5", "sha1", "quickxor")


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
        elif int(row["value"]) < SCHEMA_VERSION:
            self.db.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),)
            )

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
            "SELECT id, size, mtime FROM files WHERE store_id = ? AND rel_path = ?", (store_id, rel_path)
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
            self.db.execute(
                f"INSERT INTO files({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals
            )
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

    def set_hashes(self, file_id: int, **hashes: str) -> None:
        hashes = {k: v for k, v in hashes.items() if k in HASH_COLUMNS}
        assignments = ", ".join(f"{k} = ?" for k in hashes)
        self.db.execute(
            f"UPDATE files SET {assignments}, hashed_at = ? WHERE id = ?", [*hashes.values(), time.time(), file_id]
        )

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
