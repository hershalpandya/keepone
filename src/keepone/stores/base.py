"""Abstract store interface and value types shared by all KeepOne store implementations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..catalog import Catalog
    from ..hashing import FileHashes


class UnsupportedOperation(Exception):
    """Raised when a store implementation does not support a requested operation."""


@dataclass(frozen=True)
class StoreCapabilities:
    can_read: bool = True
    can_write: bool = True
    hash_algorithms: tuple[str, ...] = ()
    supports_local_hash: bool = False
    supports_server_side_move: bool = False
    supports_quarantine: bool = False
    supports_free_space: bool = False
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
    not_hashed: int = 0
    new: int = 0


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

    def move(self, src_rel: str, dst_rel: str) -> str:
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support in-store move"
        )

    def quarantine(self, rel_path: str, run_id: str) -> Path:
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support quarantine"
        )

    def read_text(self, rel_path: str, max_bytes: int = 4096) -> str:
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support reading text"
        )

    def prune_empty_dirs(self) -> int:
        """Remove empty directories under the store root; returns count (or 0 if unreported)."""
        raise UnsupportedOperation(
            f"store {self.name!r} ({self.provider}) does not support pruning empty directories"
        )

    @abstractmethod
    def verify(self, catalog: Catalog) -> VerifyResult: ...
