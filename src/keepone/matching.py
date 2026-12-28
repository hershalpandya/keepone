"""Group files with identical content across every store.

Two files are linked when they have the same size AND share any hash value
(sha256, md5, sha1 or quickxor). Linking is transitive (union-find), which is
how a Google Drive file (md5 only) and a OneDrive file (quickxor only) end up
in one group: a local copy carries both hashes and bridges them.

Hard links (same device+inode on the same store) are one physical file; they
are collapsed into a single member so they are never offered for deletion.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations

from .catalog import HASH_COLUMNS, Catalog, StoreRecord


@dataclass
class Member:
    file_id: int
    store: StoreRecord
    rel_path: str
    size: int
    mtime: float | None
    sha256: str | None
    md5: str | None
    sha1: str | None
    quickxor: str | None
    aliases: list[str] = field(default_factory=list)  # hard links to the same inode

    @property
    def display(self) -> str:
        return self.store.display_path(self.rel_path)


@dataclass
class Group:
    id: int
    size: int
    members: list[Member]
    conflict: bool = False  # members disagree on some hash: never act on this group

    @property
    def wasted_bytes(self) -> int:
        return self.size * (len(self.members) - 1)

    @property
    def has_local(self) -> bool:
        return any(m.store.is_local for m in self.members)

    def hash(self, column: str) -> str | None:
        for m in self.members:
            if getattr(m, column):
                return getattr(m, column)
        return None


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, x: int) -> int:
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _same_content(m: Member, row: sqlite3.Row) -> bool:
    return m.size == row["size"] and all(
        getattr(m, c) == row[c] for c in HASH_COLUMNS if getattr(m, c) and row[c]
    )


def _load_members(catalog: Catalog, min_size: int) -> dict[int, Member]:
    stores = {s.id: s for s in catalog.stores()}
    q = f"""
        SELECT * FROM files
        WHERE present = 1 AND size >= ?
          AND ({' OR '.join(f'{c} IS NOT NULL' for c in HASH_COLUMNS)})
    """
    members: dict[int, Member] = {}
    by_inode: dict[tuple, Member] = {}
    for r in catalog.db.execute(q, (min_size,)):
        st = stores[r["store_id"]]
        if st.is_local and r["inode"] is not None:
            key = (st.id, r["device"], r["inode"])
            # Some filesystems reuse inode numbers: different content is a different file.
            if key in by_inode and _same_content(by_inode[key], r):
                by_inode[key].aliases.append(r["rel_path"])
                continue
        m = Member(
            r["id"], st, r["rel_path"], r["size"], r["mtime"], r["sha256"], r["md5"], r["sha1"], r["quickxor"]
        )
        members[m.file_id] = m
        if st.is_local and r["inode"] is not None:
            by_inode.setdefault((st.id, r["device"], r["inode"]), m)
    return members


def _link(members: dict[int, Member]) -> _UnionFind:
    uf = _UnionFind()
    first_with: dict[tuple, int] = {}
    for m in members.values():
        uf.find(m.file_id)
        for col in HASH_COLUMNS:
            v = getattr(m, col)
            if v:
                key = (col, m.size, v)
                if key in first_with:
                    uf.union(first_with[key], m.file_id)
                else:
                    first_with[key] = m.file_id
    return uf


def link_all(catalog: Catalog, *, min_size: int = 0) -> tuple[dict[int, Member], _UnionFind]:
    """All hashed members and the union-find linking identical content.
    ``uf.find(file_id)`` gives a content id shared by every identical file."""
    members = _load_members(catalog, min_size)
    return members, _link(members)


def find_groups(catalog: Catalog, *, min_size: int = 1) -> list[Group]:
    """Duplicate groups (2+ members), largest wasted space first.

    ``min_size=1`` ignores empty files: they are all "identical" but waste nothing.
    """
    members = _load_members(catalog, min_size)
    uf = _link(members)
    buckets: dict[int, list[Member]] = defaultdict(list)
    for m in members.values():
        buckets[uf.find(m.file_id)].append(m)
    groups = [ms for ms in buckets.values() if len(ms) > 1]
    groups.sort(key=lambda ms: (-ms[0].size * (len(ms) - 1), ms[0].file_id))
    return [
        Group(i, ms[0].size, sorted(ms, key=lambda m: (m.store.name, m.rel_path)), conflict=not _consistent(ms))
        for i, ms in enumerate(groups, 1)
    ]


def _consistent(ms: list[Member]) -> bool:
    """Guard against a (practically impossible) MD5/SHA-1 collision bridging two
    different files: no two members of a group may disagree on any hash."""
    return all(len({getattr(m, col) for m in ms if getattr(m, col)}) <= 1 for col in HASH_COLUMNS)


def unresolved_candidates(catalog: Catalog, *, min_size: int = 1) -> list[tuple[Member, Member]]:
    """Pairs of same-size files that share no hash type, so they cannot be
    compared without downloading one of them (typically Google vs OneDrive)."""
    members = _load_members(catalog, min_size)
    uf = _link(members)
    by_size: dict[int, list[Member]] = defaultdict(list)
    for m in members.values():
        by_size[m.size].append(m)
    pairs = []
    for ms in by_size.values():
        if len(ms) < 2 or len(ms) > 200:  # very common sizes: skip to stay fast
            continue
        for a, b in combinations(ms, 2):
            if uf.find(a.file_id) == uf.find(b.file_id):
                continue  # already proven identical through another copy
            if not any(getattr(a, c) and getattr(b, c) for c in HASH_COLUMNS):
                pairs.append((a, b))
    return pairs
