"""Local filesystem store implementations (SSD, HDD, and generic local disks)."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ..hashing import FileHashes, hash_file
from .base import Store, StoreCapabilities, StoreEntry, UnsupportedOperation, VerifyResult
from .volume import VolumeInfo, VolumeInspector, default_volume_inspector

if TYPE_CHECKING:
    from ..catalog import Catalog

QUARANTINE_DIR = ".keepone-quarantine"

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
    return name in SKIP_NAMES or name.startswith("._")


class LocalDiskStore(Store):
    MEDIA_TYPE: str = "local"

    def __init__(
        self,
        *,
        id: int,
        name: str,
        provider: str,
        root: str,
        priority: int = 0,
        volume_inspector: VolumeInspector | None = None,
    ) -> None:
        super().__init__(
            id=id,
            name=name,
            provider=provider,
            root=root,
            priority=priority,
        )
        self._volume_inspector = volume_inspector or default_volume_inspector()

    @property
    def is_local(self) -> bool:
        return True

    @property
    def root_path(self) -> Path:
        return Path(self.root)

    def volume_info(self) -> VolumeInfo | None:
        if not self.is_available():
            return None
        return self._volume_inspector.inspect(self.root_path)

    def abspath(self, rel_path: str) -> Path:
        return self.root_path / rel_path

    def display_path(self, rel_path: str) -> str:
        return str(self.root_path / rel_path)

    def _resolve_within_root(self, rel_path: str) -> tuple[Path, Path, str]:
        if not rel_path or "\x00" in rel_path:
            raise ValueError(f"invalid relative path: {rel_path!r}")
        if Path(rel_path).is_absolute():
            raise ValueError(f"path must be relative: {rel_path!r}")
        root = self.root_path.resolve()
        raw = root / rel_path
        norm_raw = Path(os.path.normpath(raw))
        try:
            norm_raw.relative_to(root)
        except ValueError as err:
            raise ValueError(f"path escapes store root: {rel_path!r}") from err
        resolved = raw.resolve()
        try:
            rel_norm = resolved.relative_to(root).as_posix()
        except ValueError as err:
            raise ValueError(f"path escapes store root: {rel_path!r}") from err
        if not rel_norm or rel_norm == ".":
            raise ValueError(f"path must refer to an entry inside store root: {rel_path!r}")
        return norm_raw, resolved, rel_norm

    @property
    def capabilities(self) -> StoreCapabilities:
        info = self.volume_info()
        writable = not (info is not None and info.writable is False)
        return StoreCapabilities(
            can_read=True,
            can_write=writable,
            hash_algorithms=("sha256", "md5", "sha1", "quickxor"),
            supports_local_hash=True,
            supports_server_side_move=False,
            supports_quarantine=writable,
            supports_free_space=True,
            rclone_spec=self.root,
        )

    def is_available(self) -> bool:
        return self.root_path.is_dir()

    def _require_available(self) -> Path:
        if not self.is_available():
            raise FileNotFoundError(f"{self.root} is not available — is the drive plugged in?")
        return self.root_path

    def require_writable(self, operation: str = "write") -> None:
        self._require_available()
        info = self.volume_info()
        if info is not None and info.writable is False:
            if info.filesystem:
                raise UnsupportedOperation(
                    f"cannot {operation} on read-only store "
                    f"{self.name!r} ({self.root}, {info.filesystem})"
                )
            raise UnsupportedOperation(
                f"cannot {operation} on read-only store {self.name!r} ({self.root})"
            )

    def list_entries(
        self,
        *,
        exclude_prefixes: Sequence[str] = (),
        on_skip: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> Iterator[StoreEntry]:
        root = self._require_available()
        return self._walk_entries(
            root,
            exclude_prefixes=exclude_prefixes,
            on_skip=on_skip,
            on_error=on_error,
        )

    def _walk_entries(
        self,
        root: Path,
        *,
        exclude_prefixes: Sequence[str],
        on_skip: Callable[[], None] | None,
        on_error: Callable[[str], None] | None,
    ) -> Iterator[StoreEntry]:
        from ..catalog import under_prefix

        prefixes = list(exclude_prefixes)

        def onerror(err: OSError) -> None:
            if on_error is not None:
                on_error(f"{err.filename}: {err.strerror}")

        for dirpath, dirnames, filenames in os.walk(root, onerror=onerror, followlinks=False):
            rel_dir = os.path.relpath(dirpath, root)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in SKIP_DIRS
                and not under_prefix(
                    d if rel_dir == "." else f"{rel_dir}/{d}".replace(os.sep, "/"),
                    prefixes,
                )
            )
            for name in sorted(filenames):
                if should_skip_file(name):
                    if on_skip is not None:
                        on_skip()
                    continue
                full = os.path.join(dirpath, name)
                try:
                    st = os.lstat(full)
                except OSError as e:
                    if on_error is not None:
                        on_error(f"{full}: {e.strerror}")
                    continue
                if not stat.S_ISREG(st.st_mode):
                    if on_skip is not None:
                        on_skip()
                    continue
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                yield StoreEntry(
                    rel_path=rel,
                    size=st.st_size,
                    mtime=st.st_mtime,
                    device=st.st_dev,
                    inode=st.st_ino,
                )

    def hash_entries(
        self,
        rel_paths: Iterable[str],
        *,
        on_error: Callable[[str, Exception], None] | None = None,
    ) -> Iterator[tuple[str, FileHashes]]:
        self._require_available()
        return self._hash_iter(rel_paths, on_error=on_error)

    def _hash_iter(
        self,
        rel_paths: Iterable[str],
        *,
        on_error: Callable[[str, Exception], None] | None,
    ) -> Iterator[tuple[str, FileHashes]]:
        for rel_path in rel_paths:
            try:
                hashes = hash_file(self.abspath(rel_path))
            except OSError as err:
                if on_error is not None:
                    on_error(rel_path, err)
                    continue
                raise
            yield (rel_path, hashes)

    def free_bytes(self) -> int | None:
        root = self._require_available()
        return shutil.disk_usage(root).free

    def move(self, src_rel: str, dst_rel: str) -> str:
        self.require_writable("move")
        raw_src, src_path, _ = self._resolve_within_root(src_rel)
        raw_dst, dst_path, dst_norm = self._resolve_within_root(dst_rel)
        if raw_src.is_symlink() or not src_path.is_file():
            raise FileNotFoundError(f"source file not found: {src_rel}")
        if raw_dst.is_symlink() or dst_path.exists():
            raise FileExistsError(f"destination already exists: {dst_rel}")
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src_path, dst_path)
        return dst_norm

    def quarantine(self, rel_path: str, run_id: str) -> Path:
        self.require_writable("quarantine")
        if (
            not run_id
            or run_id in {".", ".."}
            or "/" in run_id
            or "\\" in run_id
            or "\x00" in run_id
        ):
            raise ValueError(f"invalid run_id: {run_id!r}")
        raw_src, src_path, rel_norm = self._resolve_within_root(rel_path)
        if raw_src.is_symlink() or not src_path.is_file():
            raise FileNotFoundError(f"source file not found: {rel_path}")
        dest = self.root_path / QUARANTINE_DIR / run_id / rel_norm
        if dest.exists() or dest.is_symlink():
            raise FileExistsError(f"quarantine destination already exists: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src_path, dest)
        return dest

    @staticmethod
    def _has_symlink_component(root: Path, norm_raw: Path) -> bool:
        cur = root
        for part in norm_raw.relative_to(root).parts:
            cur = cur / part
            if cur.is_symlink():
                return True
        return False

    def read_text(self, rel_path: str, max_bytes: int = 4096) -> str:
        if max_bytes < 0:
            raise ValueError(f"max_bytes must be non-negative: {max_bytes!r}")
        self._require_available()
        raw_path, resolved_path, _ = self._resolve_within_root(rel_path)
        root = self.root_path.resolve()
        if self._has_symlink_component(root, raw_path):
            raise FileNotFoundError(f"file not found: {rel_path}")
        if not resolved_path.is_file():
            raise FileNotFoundError(f"file not found: {rel_path}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(raw_path, flags)
        except OSError as err:
            raise FileNotFoundError(f"file not found: {rel_path}") from err
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError(f"file not found: {rel_path}")
            if max_bytes == 0:
                return ""
            chunks: list[bytes] = []
            remaining = max_bytes
            while remaining > 0:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks).decode("utf-8", errors="replace")
        finally:
            os.close(fd)

    def prune_empty_dirs(self) -> int:
        self.require_writable("prune empty directories")
        root = self.root_path
        removed = 0
        protected = {".keepone", QUARANTINE_DIR}
        for dirpath, _dirnames, _filenames in os.walk(root, topdown=False, followlinks=False):
            rel = os.path.relpath(dirpath, root)
            if rel == ".":
                continue
            top = rel.split(os.sep, 1)[0]
            if top in protected:
                continue
            p = Path(dirpath)
            if p.is_symlink():
                continue
            try:
                if not os.listdir(p):
                    os.rmdir(p)
                    removed += 1
            except OSError:
                continue
        return removed

    def verify(self, catalog: Catalog) -> VerifyResult:
        self._require_available()
        res = VerifyResult()
        for row in catalog.files(self.id):
            if not row["sha256"]:
                res.not_hashed += 1
                continue
            p = self.abspath(row["rel_path"])
            try:
                h = hash_file(p)
            except FileNotFoundError:
                res.missing.append(str(p))
                continue
            if h.sha256 == row["sha256"]:
                res.ok += 1
            else:
                res.corrupted.append(str(p))
        return res


class SSDStore(LocalDiskStore):
    MEDIA_TYPE: str = "ssd"


class HDDStore(LocalDiskStore):
    MEDIA_TYPE: str = "hdd"
