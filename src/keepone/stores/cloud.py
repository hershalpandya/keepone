"""Cloud store implementations backed by rclone."""

from __future__ import annotations

import os
import posixpath
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ..catalog import HASH_COLUMNS, remote_join, under_prefix
from ..cloud import (
    RCLONE_HASHES,
    duplicate_path_message,
    iter_lsjson,
    parse_lsjson_stat,
    parse_modtime,
    rclone_available,
    remote_free_bytes,
    run_rclone,
    run_rclone_bytes,
)
from ..quickxor import normalize_quickxor
from .base import (
    Store,
    StoreCapabilities,
    StoreEntry,
    VerifyResult,
    ancestors,
    is_protected_path,
    prune_candidates,
)

if TYPE_CHECKING:
    from ..catalog import Catalog

GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES = 750 * 1024**3


#: rclone exit codes: 3 = directory not found, 4 = file not found.
_NOT_FOUND = (3, 4)


class EmptyDirError(RuntimeError):
    """Raised when ``rclone mkdir`` fails in ``carry_empty_dirs()``."""


def _is_missing_error(returncode: int, stderr: str | None) -> bool:
    """Return True when rclone reports a missing file or directory."""
    if returncode in _NOT_FOUND:
        return True
    lower = (stderr or "").lower()
    return "not found" in lower or "doesn't exist" in lower or "no such file" in lower


class RcloneCloudStore(Store):
    HASH_ALGORITHMS: tuple[str, ...] = ()
    DAILY_UPLOAD_LIMIT_BYTES: int | None = None
    SUPPORTS_EMPTY_DIRS: bool = True
    SUPPORTS_UNHASHABLE_DOCS: bool = False

    def __init__(
        self,
        *,
        id: int,
        name: str,
        provider: str,
        root: str,
        priority: int = 0,
    ) -> None:
        super().__init__(id=id, name=name, provider=provider, root=root, priority=priority)
        self._duplicate_paths: frozenset[str] = frozenset()

    @property
    def duplicate_paths(self) -> frozenset[str]:
        return self._duplicate_paths

    @property
    def capabilities(self) -> StoreCapabilities:
        return StoreCapabilities(
            can_read=True,
            can_write=True,
            hash_algorithms=self.HASH_ALGORITHMS,
            supports_local_hash=False,
            supports_server_side_move=True,
            supports_quarantine=False,
            supports_free_space=True,
            supports_empty_dirs=self.SUPPORTS_EMPTY_DIRS,
            supports_unhashable_docs=self.SUPPORTS_UNHASHABLE_DOCS,
            rclone_spec=self.root,
            daily_upload_limit_bytes=self.DAILY_UPLOAD_LIMIT_BYTES,
        )

    def is_available(self) -> bool:
        if not rclone_available():
            return False
        proc = run_rclone(
            ["lsjson", "--max-depth", "1", "--no-mimetype", self.root],
            capture=True,
            check=False,
        )
        return proc.returncode == 0

    def _require_available(self) -> None:
        if not rclone_available():
            raise RuntimeError("rclone is not installed — see https://rclone.org/install/")
        if not self.is_available():
            raise FileNotFoundError(f"{self.root} is not available")

    @staticmethod
    def _validate_rel_path(rel_path: str) -> str:
        if not rel_path or "\x00" in rel_path:
            raise ValueError(f"invalid relative path: {rel_path!r}")
        if rel_path.startswith(("/", "\\")):
            raise ValueError(f"path must be relative: {rel_path!r}")
        if len(rel_path) >= 2 and rel_path[0].isalpha() and rel_path[1] == ":":
            raise ValueError(f"path must be relative: {rel_path!r}")
        raw_parts = rel_path.replace("\\", "/").split("/")
        if any(seg in {".", ".."} for seg in raw_parts):
            raise ValueError(f"path escapes store root: {rel_path!r}")
        norm = posixpath.normpath(rel_path.replace("\\", "/")).strip("/")
        if not norm or norm in {".", ".."}:
            raise ValueError(f"invalid relative path: {rel_path!r}")
        return norm

    def list_entries(
        self,
        *,
        exclude_prefixes: Sequence[str] = (),
        on_skip: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        json_file: str | Path | None = None,
    ) -> Iterator[StoreEntry]:
        prefixes = list(exclude_prefixes)
        if json_file is not None:
            return self._iter_json_file(
                Path(json_file), prefixes=prefixes, on_skip=on_skip, on_error=on_error
            )
        self._require_available()
        return self._iter_remote(prefixes=prefixes, on_skip=on_skip, on_error=on_error)

    def _iter_raw_entries(
        self,
        raw_entries: Iterable[dict],
        *,
        prefixes: list[str],
        on_skip: Callable[[], None] | None,
        on_error: Callable[[str], None] | None = None,
        dup_paths: set[str] | None = None,
    ) -> Iterator[StoreEntry]:
        seen_paths: set[str] = set()
        dups = dup_paths if dup_paths is not None else set()
        for e in raw_entries:
            if e.get("IsDir"):
                if on_skip is not None:
                    on_skip()
                continue
            rel = e.get("Path") or e.get("Name")
            if not rel or under_prefix(rel, prefixes):
                continue
            if rel in seen_paths:
                if rel not in dups:
                    dups.add(rel)
                    if on_error is not None:
                        on_error(duplicate_path_message(rel))
                continue
            seen_paths.add(rel)
            size = int(e.get("Size", -1))
            hashes: dict[str, str] = {}
            for name, value in (e.get("Hashes") or {}).items():
                col = RCLONE_HASHES.get(name.lower())
                if col and value:
                    hashes[col] = (
                        normalize_quickxor(value) if col == "quickxor" else value.lower()
                    )
            yield StoreEntry(
                rel_path=rel,
                size=size,
                mtime=parse_modtime(e.get("ModTime")),
                hashes=hashes,
            )

    def _iter_json_file(
        self,
        path: Path,
        *,
        prefixes: list[str],
        on_skip: Callable[[], None] | None,
        on_error: Callable[[str], None] | None = None,
    ) -> Iterator[StoreEntry]:
        dups: set[str] = set()
        with open(path, encoding="utf-8") as fh:
            yield from self._iter_raw_entries(
                iter_lsjson(fh),
                prefixes=prefixes,
                on_skip=on_skip,
                on_error=on_error,
                dup_paths=dups,
            )
        self._duplicate_paths = frozenset(dups)

    def _iter_remote(
        self,
        *,
        prefixes: list[str],
        on_skip: Callable[[], None] | None,
        on_error: Callable[[str], None] | None = None,
    ) -> Iterator[StoreEntry]:
        cmd = ["rclone", "lsjson", "-R", "--files-only", "--hash", "--no-mimetype", self.root]
        dups: set[str] = set()
        with tempfile.TemporaryFile("w+", encoding="utf-8") as errf:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=errf, text=True, encoding="utf-8"
            )
            assert proc.stdout is not None
            try:
                yield from self._iter_raw_entries(
                    iter_lsjson(proc.stdout),
                    prefixes=prefixes,
                    on_skip=on_skip,
                    on_error=on_error,
                    dup_paths=dups,
                )
            finally:
                proc.stdout.close()
                proc.wait()
            if proc.returncode != 0:
                errf.seek(0)
                raise RuntimeError(
                    f"rclone failed ({proc.returncode}): {errf.read().strip()[-2000:]}"
                )
        self._duplicate_paths = frozenset(dups)

    def free_bytes(self) -> int | None:
        self._require_available()
        return remote_free_bytes(self.root)

    def _entry_exists(self, rel_norm: str) -> bool:
        return self._stat_path(rel_norm) is not None

    def holds(self, rel_path: str, sha256: str) -> bool:
        """Asks the provider again; ``False`` when it reports no SHA-256 or cannot be reached."""
        try:
            rel_norm = self._validate_rel_path(rel_path)
            if rel_norm in self._duplicate_paths:
                return False
            entry = self._stat_path(rel_norm, "--hash")
        except (OSError, RuntimeError, ValueError):
            return False
        if entry is None or entry.get("IsDir"):
            return False
        hashes = entry.get("Hashes") or {}
        return any(
            name.lower().replace("-", "") == "sha256" and str(value).lower() == sha256
            for name, value in hashes.items()
        )

    def _stat_path(self, rel_norm: str, *flags: str) -> dict | None:
        proc = run_rclone(
            [
                "lsjson",
                "--stat",
                "--no-mimetype",
                "--no-modtime",
                *flags,
                remote_join(self.root, rel_norm),
            ],
            capture=True,
            check=False,
        )
        if proc.returncode in _NOT_FOUND:
            return None
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()[-2000:]
            raise RuntimeError(f"rclone lsjson failed ({proc.returncode}): {detail}")
        return parse_lsjson_stat(proc.stdout)

    def exists(self, rel_path: str) -> bool:
        return self._entry_exists(self._validate_rel_path(rel_path))

    def move(self, src_rel: str, dst_rel: str) -> str:
        # No separate availability check: it would cost one more rclone call per file,
        # and the source check below already fails when the remote is unreachable.
        src_norm = self._validate_rel_path(src_rel)
        dst_norm = self._validate_rel_path(dst_rel)
        src_entry = self._stat_path(src_norm)
        if src_entry is None or src_entry.get("IsDir"):
            raise FileNotFoundError(f"source file not found: {src_rel}")
        if self._stat_path(dst_norm) is not None:
            raise FileExistsError(f"destination already exists: {dst_rel}")
        try:
            run_rclone(
                ["moveto", remote_join(self.root, src_norm), remote_join(self.root, dst_norm)],
                capture=True,
            )
        except RuntimeError:
            # rclone can report an error after the provider has already moved the file.
            if (
                self._stat_path(src_norm) is not None
                or (dst_entry := self._stat_path(dst_norm)) is None
                or dst_entry.get("IsDir")
            ):
                raise
        return dst_norm

    def read_text(self, rel_path: str, max_bytes: int = 4096) -> str:
        if max_bytes < 0:
            raise ValueError(f"max_bytes must be non-negative: {max_bytes!r}")
        self._require_available()
        rel_norm = self._validate_rel_path(rel_path)
        entry = self._stat_path(rel_norm)
        if entry is None or entry.get("IsDir"):
            raise FileNotFoundError(f"file not found: {rel_path}")
        if max_bytes == 0:
            return ""
        proc = run_rclone_bytes(
            ["cat", "--head", str(max_bytes), remote_join(self.root, rel_norm)],
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-2000:]
            if _is_missing_error(proc.returncode, detail):
                raise FileNotFoundError(f"file not found: {rel_path}")
            raise RuntimeError(f"rclone cat failed ({proc.returncode}): {detail}")
        return proc.stdout[:max_bytes].decode("utf-8", errors="replace")

    def _scan_remote_tree(
        self, rel_norm: str, *, allow_missing: bool = False
    ) -> tuple[set[str], set[str], bool] | None:
        """List ``rel_norm`` recursively without MIME types or modtimes.

        Returns ``(all_dirs, file_ancestors, has_files)``, or ``None`` when
        ``allow_missing`` is true and the directory does not exist.
        """
        src_spec = remote_join(self.root, rel_norm) if rel_norm else self.root
        cmd = ["rclone", "lsjson", "-R", "--no-mimetype", "--no-modtime", src_spec]
        all_dirs: set[str] = set()
        file_ancestors: set[str] = set()
        has_files = False
        with tempfile.TemporaryFile("w+", encoding="utf-8") as errf:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=errf, text=True, encoding="utf-8"
            )
            assert proc.stdout is not None
            try:
                for e in iter_lsjson(proc.stdout):
                    rel = (e.get("Path") or e.get("Name") or "").strip("/")
                    if not rel:
                        continue
                    if e.get("IsDir"):
                        all_dirs.add(rel)
                    else:
                        has_files = True
                        if "/" in rel:
                            file_ancestors.update(ancestors(posixpath.dirname(rel)))
            finally:
                proc.stdout.close()
                proc.wait()
            if proc.returncode != 0:
                errf.seek(0)
                detail = errf.read().strip()[-2000:]
                if allow_missing and _is_missing_error(proc.returncode, detail):
                    return None
                raise RuntimeError(f"rclone lsjson failed ({proc.returncode}): {detail}")
        return all_dirs, file_ancestors, has_files

    def carry_empty_dirs(
        self, src_dir: str, dst_dir: str, *, src_store: Store | None = None
    ) -> None:
        from .local import LocalDiskStore

        self.require_writable("write")
        origin = self if src_store is None else src_store
        dst_norm = self._validate_rel_path(dst_dir) if dst_dir else ""

        all_dirs: set[str] = set()
        file_ancestors: set[str] = set()

        if isinstance(origin, LocalDiskStore):
            src_root = origin.contained_path(src_dir) if src_dir else origin._require_available()

            def _onerror(err: OSError) -> None:
                raise err

            for dirpath, dirnames, filenames in os.walk(
                src_root, onerror=_onerror, followlinks=False
            ):
                dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
                rel_dir = Path(dirpath).relative_to(src_root).as_posix()
                if rel_dir == ".":
                    rel_dir = ""
                if rel_dir:
                    all_dirs.add(rel_dir)
                    if filenames:
                        file_ancestors.update(ancestors(rel_dir))
        elif isinstance(origin, RcloneCloudStore):
            src_norm = origin._validate_rel_path(src_dir) if src_dir else ""
            origin._require_available()
            scanned = origin._scan_remote_tree(src_norm)
            assert scanned is not None
            all_dirs, file_ancestors, _ = scanned
        else:
            return

        empty = all_dirs - file_ancestors
        leaves = sorted(empty - {posixpath.dirname(d) for d in empty if "/" in d})
        if not leaves:
            return

        self._require_available()
        for rel in leaves:
            target_rel = f"{dst_norm}/{rel}" if dst_norm else rel
            target_norm = self._validate_rel_path(target_rel)
            mkdir_proc = run_rclone(
                ["mkdir", remote_join(self.root, target_norm)],
                capture=True,
                check=False,
            )
            if mkdir_proc.returncode != 0:
                detail = (mkdir_proc.stderr or "").strip()[-2000:]
                raise EmptyDirError(
                    f"rclone mkdir {target_norm} failed ({mkdir_proc.returncode}): {detail}"
                )

    def _remove_empty_tree(self, rel_dir: str) -> int:
        """Remove ``rel_dir`` when it holds nothing but directories."""
        try:
            rel_norm = self._validate_rel_path(rel_dir)
        except ValueError:
            return 0
        scanned = self._scan_remote_tree(rel_norm, allow_missing=True)
        if scanned is None:
            return 0
        all_dirs, _file_ancestors, has_files = scanned
        if has_files:
            return 0
        targets = sorted(
            (self._validate_rel_path(f"{rel_norm}/{d}") for d in all_dirs),
            key=lambda d: (-d.count("/"), d),
        )
        targets.append(rel_norm)
        removed = 0
        for target in targets:
            proc = run_rclone(
                ["rmdir", "--retries", "1", remote_join(self.root, target)],
                capture=True,
                check=False,
            )
            if proc.returncode == 0:
                removed += 1
            elif _is_missing_error(proc.returncode, proc.stderr):
                continue
            else:
                break
        return removed

    def prune_empty_dirs(
        self, vacated: Iterable[str], *, moved_trees: Iterable[str] = ()
    ) -> int:
        """Remove vacated directories one by one: ``rclone rmdir`` refuses non-empty ones."""
        self._require_available()
        trees = [t for t in moved_trees if not is_protected_path(t)]
        removed = sum(self._remove_empty_tree(t) for t in trees)
        occupied: set[str] = set()
        for rel in prune_candidates([*vacated, *trees]):
            if rel in occupied:
                continue
            proc = run_rclone(
                ["rmdir", "--retries", "1", remote_join(self.root, rel)],
                capture=True,
                check=False,
            )
            if proc.returncode == 0:
                removed += 1
            elif not _is_missing_error(proc.returncode, proc.stderr):
                occupied.update(ancestors(posixpath.dirname(rel)))
        return removed

    def verify(self, catalog: Catalog) -> VerifyResult:
        dup_errors: list[str] = []
        live = {e.rel_path: e for e in self.list_entries(on_error=dup_errors.append)}
        dups = self._duplicate_paths
        cat_rows = list(catalog.files(self.id))
        res = VerifyResult(
            new=len(set(live) - {r["rel_path"] for r in cat_rows}),
            warnings=dup_errors,
        )
        for row in cat_rows:
            rel = row["rel_path"]
            if rel in dups:
                res.unreadable.append(rel)
                continue
            cur = live.get(rel)
            if cur is None:
                res.missing.append(rel)
                continue
            if cur.size != row["size"]:
                res.corrupted.append(rel)
                continue
            common = [c for c in HASH_COLUMNS if row[c] and cur.hashes.get(c)]
            if common:
                if all(row[c] == cur.hashes[c] for c in common):
                    res.ok += 1
                else:
                    res.corrupted.append(rel)
            elif row["size"] == 0 and not cur.hashes:
                res.ok += 1
            else:
                res.not_hashed += 1
        return res


class GoogleDriveStore(RcloneCloudStore):
    HASH_ALGORITHMS = ("md5", "sha1", "sha256")
    DAILY_UPLOAD_LIMIT_BYTES = GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES
    SUPPORTS_UNHASHABLE_DOCS = True


class OneDriveStore(RcloneCloudStore):
    HASH_ALGORITHMS = ("quickxor",)


class GenericRcloneStore(RcloneCloudStore):
    HASH_ALGORITHMS = ()
    SUPPORTS_EMPTY_DIRS = False
