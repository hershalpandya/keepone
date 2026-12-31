"""Abstract store interface and value types shared by all KeepOne store implementations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..catalog import Catalog
    from ..hashing import FileHashes

QUARANTINE_DIR = ".keepone-quarantine"
KEEPONE_DIR = ".keepone"
PROTECTED_TOP_DIRS: frozenset[str] = frozenset({KEEPONE_DIR, QUARANTINE_DIR})
REVIEW_FOLDER = "_Review"
#: In the name of a file parked during a swap: ``<name>.__keepone_tmp_<run id>_<n>``.
TEMP_MARKER = ".__keepone_tmp_"


def is_protected_path(rel_path: str) -> bool:
    """True for paths inside KeepOne's own folders or containing ``..``.

    Compared case-insensitively: on macOS and exFAT ``.KEEPONE`` *is* ``.keepone``.
    """
    parts = [p.casefold() for p in rel_path.replace("\\", "/").split("/") if p and p != "."]
    if ".." in parts:
        return True
    return bool(parts) and (parts[0] in PROTECTED_TOP_DIRS or QUARANTINE_DIR in parts)


def ancestors(rel_dir: str) -> Iterator[str]:
    """``a/b/c`` -> ``a/b/c``, ``a/b``, ``a`` (never the Store root)."""
    parts = [p for p in rel_dir.split("/") if p]
    for i in range(len(parts), 0, -1):
        yield "/".join(parts[:i])


def prune_candidates(vacated: Iterable[str]) -> list[str]:
    """Vacated directories and their ancestors, deepest first.

    Nothing inside a ``.git`` directory is offered: git needs its empty folders.
    Protected or traversal inputs (e.g. ``a/../b``) are skipped whole so their
    prefix ancestors are never emitted.
    """
    found = {
        a
        for d in vacated
        if not is_protected_path(d)
        for a in ancestors(d)
        if not is_protected_path(a) and ".git" not in a.split("/")
    }
    return sorted(found, key=lambda d: (-d.count("/"), d))


class UnsupportedOperation(Exception):
    """Raised when a store implementation does not support a requested operation."""


class DuplicateCloudPathError(RuntimeError):
    """Raised when a cloud operation touches an ambiguous duplicate path."""


class EmptyDirError(RuntimeError):
    """Raised when recreating empty directories fails in ``carry_empty_dirs()``."""


@dataclass(frozen=True)
class StoreCapabilities:
    can_read: bool = True
    can_write: bool = True
    hash_algorithms: tuple[str, ...] = ()
    supports_local_hash: bool = False
    supports_server_side_move: bool = False
    supports_quarantine: bool = False
    supports_free_space: bool = False
    supports_empty_dirs: bool = True
    supports_unhashable_docs: bool = False
    rclone_spec: str | None = None
    daily_upload_limit_bytes: int | None = None


@dataclass(frozen=True)
class StoreEntry:
    rel_path: str
    size: int
    mtime: float | None = None
    device: int | None = None
    inode: int | None = None
    hashes: dict[str, str] = field(default_factory=dict)


@dataclass
class VerifyResult:
    ok: int = 0
    corrupted: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    not_hashed: int = 0
    new: int = 0
    warnings: list[str] = field(default_factory=list)


class Store(ABC):
    def __init__(
        self,
        *,
        id: int,
        name: str,
        provider: str,
        root: str,
        priority: int = 0,
    ) -> None:
        self.id = id
        self.name = name
        self.provider = provider
        self.root = root
        self.priority = priority

    @property
    def is_local(self) -> bool:
        return False

    def display_path(self, rel_path: str) -> str:
        from ..catalog import remote_join

        return remote_join(self.root, rel_path)

    @property
    @abstractmethod
    def capabilities(self) -> StoreCapabilities: ...

    @abstractmethod
    def is_available(self) -> bool: ...

    @abstractmethod
    def list_entries(
        self,
        *,
        exclude_prefixes: Sequence[str] = (),
        on_skip: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> Iterator[StoreEntry]: ...

    def hash_entries(
        self,
        rel_paths: Iterable[str],
        *,
        on_error: Callable[[str, Exception], None] | None = None,
    ) -> Iterator[tuple[str, FileHashes]]:
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support local hashing"
        )

    @abstractmethod
    def free_bytes(self) -> int | None: ...

    def batch_listing(self) -> AbstractContextManager[None]:
        """Optionally preload a run-scoped snapshot of entries for batch operations."""
        return nullcontext()

    def listed_for_reading(
        self, rel_paths: Iterable[str]
    ) -> AbstractContextManager[Mapping[str, StoreEntry]]:
        """List once to make the following ``read_bytes()`` calls cheaper (cloud only)."""
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support listing for reading"
        )

    def exists(self, rel_path: str) -> bool:
        """Whether a file-system entry (or cloud object) exists at ``rel_path`` right now."""
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support existence checks"
        )

    def exists_live(self, rel_path: str) -> bool:
        """Whether an entry exists at ``rel_path`` right now, bypassing any snapshot."""
        return self.exists(rel_path)

    def is_duplicate(self, rel_path: str) -> bool:
        """Whether ``rel_path`` is known to be an ambiguous duplicate cloud path."""
        del rel_path
        return False

    def holds(self, rel_path: str, sha256: str) -> bool:
        """Whether ``rel_path`` holds this content right now, read or listed afresh."""
        del rel_path, sha256
        return False

    def require_writable(self, operation: str = "write") -> None:
        """Raise ``UnsupportedOperation`` when this Store cannot be written to."""
        if not self.capabilities.can_write:
            raise UnsupportedOperation(f"cannot {operation} on read-only store {self.name!r}")

    def move(self, src_rel: str, dst_rel: str) -> str:
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support in-store move"
        )

    def quarantine(self, rel_path: str, run_id: str) -> Path:
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support quarantine"
        )

    def read_bytes(
        self, rel_path: str, *, max_bytes: int = 262144, from_end: bool = False
    ) -> bytes:
        """At most ``max_bytes`` from the start of a file, or from its end with ``from_end``.

        ``max_bytes=0`` returns ``b""``, but a missing path or a folder still raises
        ``FileNotFoundError``. A negative value raises ``ValueError``.

        A duplicate cloud path raises ``DuplicateCloudPathError`` only if this Store object
        already knows about it, from ``list_entries()``, ``batch_listing()`` or
        ``listed_for_reading()``. The end of a file of unknown size is refused with
        ``UnsupportedOperation``.
        """
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support reading bytes"
        )

    def read_text(self, rel_path: str, max_bytes: int = 4096) -> str:
        return self.read_bytes(rel_path, max_bytes=max_bytes).decode("utf-8", errors="replace")

    def _empty_dirs(self, src_dir: str) -> list[str]:
        """Return leaf empty directories relative to ``src_dir`` (none by default)."""
        del src_dir
        return []

    def _ensure_dirs(self, dst_dir: str, rel_dirs: Sequence[str]) -> None:  # noqa: B027
        """Create ``rel_dirs`` under ``dst_dir`` (no-op for Stores without directories)."""

    def carry_empty_dirs(
        self, src_dir: str, dst_dir: str, *, src_store: Store | None = None
    ) -> None:
        """Recreate the empty directories of ``src_dir`` under ``dst_dir``.

        Moves and transfers are file by file (ADR-0005, ADR-0007), so empty
        directories, which git needs, would otherwise be lost. Pass ``src_store``
        when ``src_dir`` lives on a different Store than ``self``. Stores without
        real directories do nothing.
        """
        self.require_writable("write")
        origin = self if src_store is None else src_store
        leaves = origin._empty_dirs(src_dir)
        if not leaves:
            return
        self._ensure_dirs(dst_dir, leaves)

    def prune_empty_dirs(
        self, vacated: Iterable[str], *, moved_trees: Iterable[str] = ()
    ) -> int:
        """Remove ``vacated`` directories and their ancestors where now empty.

        ``moved_trees`` are whole folders whose files were all moved; their leftover
        empty skeleton is removed too. Other empty directories are never touched.
        """
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support pruning empty directories"
        )

    @abstractmethod
    def verify(self, catalog: Catalog) -> VerifyResult: ...
