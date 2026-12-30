"""Local filesystem store implementations (SSD, HDD, and generic local disks)."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ..hashing import FileHashes, hash_file
from .base import (
    QUARANTINE_DIR as QUARANTINE_DIR,
)
from .base import (
    Store,
    StoreCapabilities,
    StoreEntry,
    UnsupportedOperation,
    VerifyResult,
    is_protected_path,
    prune_candidates,
)
from .volume import VolumeInfo, VolumeInspector, default_volume_inspector

if TYPE_CHECKING:
    from ..catalog import Catalog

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
_SKIP_DIRS_FOLDED = frozenset(d.casefold() for d in SKIP_DIRS)


def _on_disk_path(path: Path) -> str | None:
    """The path as spelled on disk (macOS only), or ``None`` when unavailable."""
    if sys.platform != "darwin":
        return None
    import fcntl

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0"))
    except OSError:
        return None
    finally:
        os.close(fd)


#: Unfinished copies. An interrupted run can leave one behind; it is never a real file.
PARTIAL_SUFFIX = ".keepone-partial"


def should_skip_file(name: str) -> bool:
    return name in SKIP_NAMES or name.startswith("._") or name.endswith(PARTIAL_SUFFIX)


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
        self._known_writable = False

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
            supports_empty_dirs=True,
            supports_unhashable_docs=False,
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
        if self._known_writable:  # asking macOS costs a subprocess: do it once
            return
        info = self.volume_info()
        self._known_writable = info is None or info.writable is not False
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
                if d.casefold() not in _SKIP_DIRS_FOLDED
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

    def exists(self, rel_path: str) -> bool:
        self._require_available()
        raw, _, _ = self._resolve_within_root(rel_path)
        # Not Path.exists(): from Python 3.14 it also says "no" when it was not allowed to look.
        try:
            os.lstat(raw)
        except (FileNotFoundError, NotADirectoryError):
            return False
        return True

    def holds(self, rel_path: str, sha256: str) -> bool:
        try:
            path = self.contained_path(rel_path)
            return stat.S_ISREG(os.lstat(path).st_mode) and hash_file(path).sha256 == sha256
        except (OSError, ValueError):
            return False

    def contained_path(self, rel_path: str) -> Path:
        """Absolute path for ``rel_path``, refusing ``..`` and any symlinked component.

        For writes and deletes: a folder on a foreign drive may be a symlink that
        leads outside the Store.
        """
        if not rel_path or "\x00" in rel_path or rel_path.startswith("/"):
            raise ValueError(f"invalid relative path: {rel_path!r}")
        if ".." in rel_path.split("/"):
            raise ValueError(f"path escapes store root: {rel_path!r}")
        path = Path(os.path.normpath(self.root_path / rel_path))
        if path == self.root_path:
            raise ValueError(f"path must refer to an entry inside store root: {rel_path!r}")
        if self._has_symlink_component(self.root_path, path):
            raise ValueError(f"path goes through a symbolic link: {rel_path!r}")
        return path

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
        return self._rel_on_disk(dst_path, dst_norm)

    def _rel_on_disk(self, path: Path, rel: str) -> str:
        """``rel`` with the letter case the volume really uses, so the catalog agrees
        with the next scan when moving into ``photos/`` via ``Photos/``."""
        actual, root = _on_disk_path(path), _on_disk_path(self.root_path)
        if actual is None or root is None or not actual.startswith(root.rstrip("/") + "/"):
            return rel
        found = actual[len(root.rstrip("/")) + 1 :]
        return found if found.casefold() == rel.casefold() else rel

    def quarantine_path(self, rel_path: str, run_id: str) -> Path:
        """Where ``quarantine`` puts ``rel_path``; refuses to leave the Store."""
        if (
            not run_id
            or run_id in {".", ".."}
            or "/" in run_id
            or "\\" in run_id
            or "\x00" in run_id
        ):
            raise ValueError(f"invalid run_id: {run_id!r}")
        _, _, rel_norm = self._resolve_within_root(rel_path)
        return self.contained_path(f"{QUARANTINE_DIR}/{run_id}/{rel_norm}")

    def quarantine(self, rel_path: str, run_id: str) -> Path:
        self.require_writable("quarantine")
        dest = self.quarantine_path(rel_path, run_id)
        raw_src, src_path, _ = self._resolve_within_root(rel_path)
        if raw_src.is_symlink() or not src_path.is_file():
            raise FileNotFoundError(f"source file not found: {rel_path}")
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

    def read_bytes(
        self, rel_path: str, *, max_bytes: int = 262144, from_end: bool = False
    ) -> bytes:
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
                return b""
            if from_end:
                offset = max(0, st.st_size - max_bytes)
                os.lseek(fd, offset, os.SEEK_SET)
            chunks: list[bytes] = []
            remaining = max_bytes
            while remaining > 0:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
        finally:
            os.close(fd)

    def _empty_dirs(self, src_dir: str) -> list[str]:
        import posixpath

        from .base import ancestors

        src = self.contained_path(src_dir) if src_dir else self._require_available()
        all_dirs: set[str] = set()
        file_ancestors: set[str] = set()

        def _onerror(err: OSError) -> None:
            raise err

        for dirpath, dirnames, filenames in os.walk(src, onerror=_onerror, followlinks=False):
            dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
            rel_dir = Path(dirpath).relative_to(src).as_posix()
            if rel_dir == ".":
                rel_dir = ""
            if rel_dir:
                all_dirs.add(rel_dir)
                if filenames:
                    file_ancestors.update(ancestors(rel_dir))
        empty = all_dirs - file_ancestors
        return sorted(empty - {posixpath.dirname(d) for d in empty if "/" in d})

    def _ensure_dirs(self, dst_dir: str, rel_dirs: Sequence[str]) -> None:
        if dst_dir:
            self.contained_path(dst_dir)
        for rel in rel_dirs:
            target_rel = f"{dst_dir}/{rel}" if dst_dir else rel
            target = self.contained_path(target_rel)
            target.mkdir(parents=True, exist_ok=True)

    def _remove_empty_tree(self, rel_dir: str) -> int:
        """Remove ``rel_dir`` when it holds nothing but directories."""
        try:
            top = self.contained_path(rel_dir)
        except ValueError:
            return 0
        found: list[str] = []
        for dirpath, dirnames, filenames in os.walk(top, topdown=False, followlinks=False):
            if filenames or any((Path(dirpath) / d).is_symlink() for d in dirnames):
                return 0
            found.append(dirpath)
        removed = 0
        for dirpath in found:
            try:
                os.rmdir(dirpath)
            except OSError:
                break
            removed += 1
        return removed

    def prune_empty_dirs(
        self, vacated: Iterable[str], *, moved_trees: Iterable[str] = ()
    ) -> int:
        self.require_writable("prune empty directories")
        trees = [t for t in moved_trees if not is_protected_path(t)]
        removed = sum(self._remove_empty_tree(t) for t in trees)
        for rel in prune_candidates([*vacated, *trees]):
            try:
                os.rmdir(self.contained_path(rel))  # refuses non-empty directories
            except (OSError, ValueError):
                continue
            removed += 1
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
            except OSError as e:
                res.unreadable.append(f"{p}: {e.strerror or e}")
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
