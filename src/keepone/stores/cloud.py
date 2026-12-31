"""Cloud store implementations backed by rclone."""

from __future__ import annotations

import hashlib
import os
import posixpath
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..catalog import HASH_COLUMNS, remote_join, under_prefix
from ..cloud import (
    duplicate_path_message,
    extract_rclone_hashes,
    iter_lsjson,
    normalize_lsjson_entry,
    parse_lsjson_stat,
    parse_modtime,
    path_key,
    rclone_available,
    remote_free_bytes,
    run_rclone,
    run_rclone_bytes,
)
from ..quickxor import QuickXorHash
from .base import (
    DuplicateCloudPathError,
    EmptyDirError,
    Store,
    StoreCapabilities,
    StoreEntry,
    UnsupportedOperation,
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

_EMPTY_HASHES: dict[str, str] = {
    "md5": hashlib.md5(b"").hexdigest(),
    "sha1": hashlib.sha1(b"").hexdigest(),
    "sha256": hashlib.sha256(b"").hexdigest(),
    "quickxor": QuickXorHash(b"").hexdigest(),
}


def _is_missing_error(returncode: int, stderr: str | None) -> bool:
    """Return True when rclone reports a missing file or directory."""
    if returncode in _NOT_FOUND:
        return True
    lower = (stderr or "").lower()
    return "not found" in lower or "doesn't exist" in lower or "no such file" in lower


class _BatchSnapshot:
    """Run-scoped recursive listing snapshot for a cloud Store."""

    def __init__(self, *, case_sensitive: bool = True) -> None:
        self._case_sensitive = case_sensitive
        self._files: set[str] = set()
        self._dirs: set[str] = set()
        self._duplicates: set[str] = set()
        self._uncertain: set[str] = set()

    def _key(self, rel: str) -> str:
        return path_key(rel, case_sensitive=self._case_sensitive)

    def _add_dir_and_ancestors(self, rel_dir: str) -> None:
        for ancestor in ancestors(rel_dir):
            self._dirs.add(self._key(ancestor))

    def add_entry(self, entry: dict) -> None:
        parsed = normalize_lsjson_entry(entry, case_sensitive=self._case_sensitive)
        if parsed is None:
            return
        rel, key, is_dir = parsed
        if is_dir:
            self._add_dir_and_ancestors(rel)
            return
        if key in self._duplicates:
            return
        if key in self._files:
            self._files.discard(key)
            self._duplicates.add(key)
        else:
            self._files.add(key)
        if "/" in rel:
            self._add_dir_and_ancestors(posixpath.dirname(rel))

    def is_uncertain(self, rel: str) -> bool:
        return self._key(rel) in self._uncertain

    def is_duplicate(self, rel: str) -> bool:
        return self._key(rel) in self._duplicates

    def has_file(self, rel: str) -> bool:
        return self._key(rel) in self._files

    def has_dir(self, rel: str) -> bool:
        return self._key(rel) in self._dirs

    def has_file_ancestor(self, rel: str) -> bool:
        if "/" not in rel:
            return False
        return any(self._key(a) in self._files for a in ancestors(posixpath.dirname(rel)))

    def has_duplicate_ancestor(self, rel: str) -> bool:
        if "/" not in rel:
            return False
        return any(self._key(a) in self._duplicates for a in ancestors(posixpath.dirname(rel)))

    def uncertain_ancestors(self, rel: str) -> list[str]:
        if "/" not in rel:
            return []
        return [a for a in ancestors(posixpath.dirname(rel)) if self._key(a) in self._uncertain]

    def exists(self, rel: str) -> bool:
        key = self._key(rel)
        return key in self._files or key in self._dirs or key in self._duplicates

    def remove_file(self, rel: str) -> None:
        self._files.discard(self._key(rel))

    def record_move(self, src_norm: str, dst_norm: str) -> None:
        src_key = self._key(src_norm)
        dst_key = self._key(dst_norm)
        self._uncertain.discard(src_key)
        self._uncertain.discard(dst_key)
        self._files.discard(src_key)
        self._files.add(dst_key)
        if "/" in dst_norm:
            self._add_dir_and_ancestors(posixpath.dirname(dst_norm))

    def mark_uncertain(self, *paths: str) -> None:
        for p in paths:
            self._uncertain.add(self._key(p))


class RcloneCloudStore(Store):
    HASH_ALGORITHMS: tuple[str, ...] = ()
    DAILY_UPLOAD_LIMIT_BYTES: int | None = None
    SUPPORTS_EMPTY_DIRS: bool = True
    SUPPORTS_UNHASHABLE_DOCS: bool = False
    CASE_SENSITIVE: bool = True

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
        self._duplicate_keys: frozenset[str] = frozenset()
        self._snapshot: _BatchSnapshot | None = None
        #: Files found by an open ``listed_for_reading()``, by path key.
        self._listed: dict[str, StoreEntry] | None = None

    def _key(self, rel: str) -> str:
        return path_key(rel, case_sensitive=self.CASE_SENSITIVE)

    @property
    def duplicate_paths(self) -> frozenset[str]:
        return self._duplicate_paths

    def is_duplicate(self, rel_path: str) -> bool:
        try:
            rel_norm = self._validate_rel_path(rel_path)
        except ValueError:
            return False
        if self._key(rel_norm) in self._duplicate_keys:
            return True
        return self._snapshot is not None and self._snapshot.is_duplicate(rel_norm)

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
        if self._snapshot is not None:
            return True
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
        seen_keys: set[str] = set()
        dup_keys: set[str] = set()
        dups = dup_paths if dup_paths is not None else set()
        for e in raw_entries:
            parsed = normalize_lsjson_entry(e, case_sensitive=self.CASE_SENSITIVE)
            if parsed is None:
                continue
            rel, key, is_dir = parsed
            if is_dir:
                if on_skip is not None:
                    on_skip()
                continue
            if under_prefix(rel, prefixes):
                continue
            if key in seen_keys:
                if key not in dup_keys:
                    dup_keys.add(key)
                    dups.add(rel)
                    if on_error is not None:
                        on_error(duplicate_path_message(rel))
                continue
            seen_keys.add(key)
            size = int(e.get("Size", -1))
            yield StoreEntry(
                rel_path=rel,
                size=size,
                mtime=parse_modtime(e.get("ModTime")),
                hashes=extract_rclone_hashes(e.get("Hashes")),
            )

    def _set_duplicates(self, dups: set[str]) -> None:
        self._duplicate_paths = frozenset(dups)
        self._duplicate_keys = frozenset(self._key(p) for p in dups)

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
        self._set_duplicates(dups)

    def _iter_remote(
        self,
        *,
        prefixes: list[str],
        on_skip: Callable[[], None] | None,
        on_error: Callable[[str], None] | None = None,
    ) -> Iterator[StoreEntry]:
        cmd = ["rclone", "lsjson", "-R", "--files-only", "--hash", "--no-mimetype", self.root]
        dups: set[str] = set()
        with self._open_lsjson(cmd) as (entries, finish):
            yield from self._iter_raw_entries(
                entries,
                prefixes=prefixes,
                on_skip=on_skip,
                on_error=on_error,
                dup_paths=dups,
            )
        returncode, detail = finish()
        if returncode != 0:
            raise RuntimeError(f"rclone failed ({returncode}): {detail}")
        self._set_duplicates(dups)

    def free_bytes(self) -> int | None:
        self._require_available()
        return remote_free_bytes(self.root)

    def _entry_exists(self, rel_norm: str) -> bool:
        return self._stat_path(rel_norm) is not None

    def holds(self, rel_path: str, sha256: str) -> bool:
        """Ask the provider again for ``sha256`` at ``rel_path``.

        Returns ``False`` when it reports no SHA-256, cannot be reached, or when
        ``rel_path`` is known to be a duplicate from an earlier ``list_entries()`` or
        active ``batch_listing()`` on this Store instance.
        """
        try:
            rel_norm = self._validate_rel_path(rel_path)
            if self._key(rel_norm) in self._duplicate_keys or (
                self._snapshot is not None and self._snapshot.is_duplicate(rel_norm)
            ):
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
        entry = parse_lsjson_stat(proc.stdout)
        if entry is None:
            raise RuntimeError(f"rclone lsjson --stat returned no entry for {rel_norm!r}")
        return entry

    @contextmanager
    def batch_listing(self) -> Iterator[None]:
        if self._snapshot is not None:
            yield
            return
        snapshot = self._load_batch_snapshot()
        self._snapshot = snapshot
        try:
            yield
        finally:
            self._snapshot = None

    def _load_batch_snapshot(self) -> _BatchSnapshot:
        if not rclone_available():
            raise RuntimeError("rclone is not installed — see https://rclone.org/install/")
        cmd = ["rclone", "lsjson", "-R", "--no-mimetype", "--no-modtime", self.root]
        snapshot = _BatchSnapshot(case_sensitive=self.CASE_SENSITIVE)
        self._walk_lsjson(
            cmd,
            snapshot.add_entry,
            not_found_error=f"{self.root} is not available",
        )
        return snapshot

    @contextmanager
    def listed_for_reading(
        self, rel_paths: Iterable[str]
    ) -> Iterator[Mapping[str, StoreEntry]]:
        """List the Store once so that ``read_bytes()`` of these files only runs ``cat``.

        Yields the entries of the requested paths that are files, keyed as requested.
        Invalid and duplicate paths are left out. Cannot be nested.
        """
        if self._listed is not None:
            raise RuntimeError("listed_for_reading() cannot be nested")
        if not rclone_available():
            raise RuntimeError("rclone is not installed — see https://rclone.org/install/")
        wanted: dict[str, list[str]] = {}
        for rel_path in rel_paths:
            try:
                key = self._key(self._validate_rel_path(rel_path))
            except ValueError:
                continue  # read_bytes() raises for it
            wanted.setdefault(key, []).append(rel_path)
        listed: dict[str, StoreEntry] = {}
        for entry in self._iter_remote(prefixes=[], on_skip=None):
            key = self._key(entry.rel_path)
            if key in wanted:
                listed[key] = entry
        # A second copy can come late in the listing, so drop duplicates only now.
        for key in self._duplicate_keys:
            listed.pop(key, None)
        self._listed = listed
        try:
            yield {rel: entry for key, entry in listed.items() for rel in wanted[key]}
        finally:
            self._listed = None

    def exists_live(self, rel_path: str) -> bool:
        return self._entry_exists(self._validate_rel_path(rel_path))

    def exists(self, rel_path: str) -> bool:
        rel_norm = self._validate_rel_path(rel_path)
        if self._snapshot is not None and not self._snapshot.is_uncertain(rel_norm):
            return self._snapshot.exists(rel_norm)
        return self._entry_exists(rel_norm)

    def _move_with_snapshot(
        self,
        snap: _BatchSnapshot,
        src_rel: str,
        dst_rel: str,
        src_norm: str,
        dst_norm: str,
    ) -> str:
        if snap.is_duplicate(src_norm):
            raise DuplicateCloudPathError(duplicate_path_message(src_norm))
        src_entry_id: Any = None
        if snap.is_uncertain(src_norm):
            src_entry = self._stat_path(src_norm)
            if src_entry is None or src_entry.get("IsDir"):
                raise FileNotFoundError(f"source file not found: {src_rel}")
            src_entry_id = src_entry.get("ID")
        elif not snap.has_file(src_norm) or snap.has_dir(src_norm):
            raise FileNotFoundError(f"source file not found: {src_rel}")

        is_case_only_rename = (
            not self.CASE_SENSITIVE
            and src_norm != dst_norm
            and path_key(src_norm, case_sensitive=False)
            == path_key(dst_norm, case_sensitive=False)
        )
        if snap.is_duplicate(dst_norm) or snap.has_duplicate_ancestor(dst_norm):
            raise DuplicateCloudPathError(duplicate_path_message(dst_norm))
        for anc in snap.uncertain_ancestors(dst_norm):
            anc_entry = self._stat_path(anc)
            if anc_entry is not None and not anc_entry.get("IsDir"):
                raise FileExistsError(f"destination already exists: {dst_rel}")
        if snap.is_uncertain(dst_norm):
            dst_entry = self._stat_path(dst_norm)
            if dst_entry is not None and not (
                is_case_only_rename
                and not dst_entry.get("IsDir")
                and (
                    not src_entry_id
                    or not dst_entry.get("ID")
                    or src_entry_id == dst_entry.get("ID")
                )
            ):
                raise FileExistsError(f"destination already exists: {dst_rel}")
        elif (
            snap.has_dir(dst_norm)
            or snap.has_file_ancestor(dst_norm)
            or (snap.has_file(dst_norm) and not is_case_only_rename)
        ):
            raise FileExistsError(f"destination already exists: {dst_rel}")

        try:
            proc = run_rclone(
                ["moveto", remote_join(self.root, src_norm), remote_join(self.root, dst_norm)],
                capture=True,
                check=False,
            )
        except (RuntimeError, OSError):
            snap.mark_uncertain(src_norm, dst_norm)
            raise
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()[-2000:]
            if proc.returncode in _NOT_FOUND:
                snap.remove_file(src_norm)
                raise FileNotFoundError(f"source file not found: {src_rel}")
            if _is_missing_error(proc.returncode, detail):
                try:
                    src_live = self._stat_path(src_norm)
                    dst_live = self._stat_path(dst_norm)
                except (RuntimeError, OSError):
                    snap.mark_uncertain(src_norm, dst_norm)
                    raise RuntimeError(
                        f"rclone moveto failed ({proc.returncode}): {detail}"
                    ) from None
                if src_live is None and dst_live is None:
                    snap.remove_file(src_norm)
                    raise FileNotFoundError(f"source file not found: {src_rel}")
            snap.mark_uncertain(src_norm, dst_norm)
            raise RuntimeError(f"rclone moveto failed ({proc.returncode}): {detail}")
        snap.record_move(src_norm, dst_norm)
        return dst_norm

    def move(self, src_rel: str, dst_rel: str) -> str:
        # No separate availability check: it would cost one more rclone call per file,
        # and the source check below already fails when the remote is unreachable.
        src_norm = self._validate_rel_path(src_rel)
        dst_norm = self._validate_rel_path(dst_rel)
        snap = self._snapshot
        if snap is not None:
            return self._move_with_snapshot(snap, src_rel, dst_rel, src_norm, dst_norm)

        src_entry = self._stat_path(src_norm)
        if src_entry is None or src_entry.get("IsDir"):
            raise FileNotFoundError(f"source file not found: {src_rel}")
        dst_entry = self._stat_path(dst_norm)
        if dst_entry is not None:
            is_case_only_rename = (
                not self.CASE_SENSITIVE
                and src_norm != dst_norm
                and path_key(src_norm, case_sensitive=False)
                == path_key(dst_norm, case_sensitive=False)
                and not dst_entry.get("IsDir")
                and (
                    not src_entry.get("ID")
                    or not dst_entry.get("ID")
                    or src_entry["ID"] == dst_entry["ID"]
                )
            )
            if not is_case_only_rename:
                raise FileExistsError(f"destination already exists: {dst_rel}")
        try:
            run_rclone(
                ["moveto", remote_join(self.root, src_norm), remote_join(self.root, dst_norm)],
                capture=True,
            )
        except (RuntimeError, OSError):
            # rclone can report an error after the provider has already moved the file.
            if (
                self._stat_path(src_norm) is not None
                or (post_dst := self._stat_path(dst_norm)) is None
                or post_dst.get("IsDir")
            ):
                raise
        return dst_norm

    def _listed_entry(self, rel_path: str) -> StoreEntry | None:
        if self._listed is None:
            return None
        try:
            return self._listed.get(self._key(self._validate_rel_path(rel_path)))
        except ValueError:
            return None

    def read_bytes(
        self, rel_path: str, *, max_bytes: int = 262144, from_end: bool = False
    ) -> bytes:
        if max_bytes < 0:
            raise ValueError(f"max_bytes must be non-negative: {max_bytes!r}")
        listed = self._listed_entry(rel_path)
        if listed is None:
            self._require_available()
            rel_norm = self._validate_rel_path(rel_path)
        else:
            rel_norm = listed.rel_path
        if self.is_duplicate(rel_norm):
            raise DuplicateCloudPathError(duplicate_path_message(rel_norm))
        if listed is None:
            entry = self._stat_path(rel_norm)
            if entry is None or entry.get("IsDir"):
                raise FileNotFoundError(f"file not found: {rel_path}")
            size = int(entry.get("Size", -1))
        else:
            size = listed.size
        if max_bytes == 0:
            return b""
        # rclone 1.76.1 sends no byte range for the tail of such a file and downloads all of it.
        if from_end and size < 0:
            raise UnsupportedOperation(
                f"cannot read the end of {rel_path!r}: its size is unknown, "
                "so rclone would download the whole file"
            )
        flag = "--tail" if from_end else "--head"
        proc = run_rclone_bytes(
            ["cat", flag, str(max_bytes), remote_join(self.root, rel_norm)],
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-2000:]
            if proc.returncode in _NOT_FOUND or (
                _is_missing_error(proc.returncode, detail)
                and self._stat_path(rel_norm) is None
            ):
                raise FileNotFoundError(f"file not found: {rel_path}")
            raise RuntimeError(f"rclone cat failed ({proc.returncode}): {detail}")
        return proc.stdout[-max_bytes:] if from_end else proc.stdout[:max_bytes]

    @contextmanager
    def _open_lsjson(
        self, cmd: list[str]
    ) -> Iterator[tuple[Iterator[dict], Callable[[], tuple[int, str]]]]:
        rc = 0
        detail = ""

        def finish() -> tuple[int, str]:
            return rc, detail

        with tempfile.TemporaryFile("w+", encoding="utf-8") as errf:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=errf, text=True, encoding="utf-8"
            )
            assert proc.stdout is not None
            try:
                yield iter_lsjson(proc.stdout), finish
            finally:
                try:
                    proc.stdout.close()
                finally:
                    proc.wait()
                    rc = proc.returncode
                    if proc.returncode != 0:
                        errf.seek(0)
                        detail = errf.read().strip()[-2000:]

    def _walk_lsjson(
        self,
        cmd: list[str],
        on_entry: Callable[[dict], None],
        *,
        allow_missing: bool = False,
        not_found_error: str | None = None,
    ) -> bool:
        with self._open_lsjson(cmd) as (entries, finish):
            for entry in entries:
                on_entry(entry)
        returncode, detail = finish()
        if returncode != 0:
            if returncode in _NOT_FOUND:
                if allow_missing:
                    return False
                if not_found_error is not None:
                    raise FileNotFoundError(not_found_error)
            raise RuntimeError(f"rclone lsjson failed ({returncode}): {detail}")
        return True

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

        def _collect(e: dict) -> None:
            nonlocal has_files
            rel = (e.get("Path") or e.get("Name") or "").strip("/")
            if not rel:
                return
            if e.get("IsDir"):
                all_dirs.add(rel)
            else:
                has_files = True
                if "/" in rel:
                    file_ancestors.update(ancestors(posixpath.dirname(rel)))

        if not self._walk_lsjson(cmd, _collect, allow_missing=allow_missing):
            return None
        return all_dirs, file_ancestors, has_files

    def _empty_dirs(self, src_dir: str) -> list[str]:
        src_norm = self._validate_rel_path(src_dir) if src_dir else ""
        self._require_available()
        scanned = self._scan_remote_tree(src_norm)
        assert scanned is not None
        all_dirs, file_ancestors, _ = scanned
        empty = all_dirs - file_ancestors
        return sorted(empty - {posixpath.dirname(d) for d in empty if "/" in d})

    def _ensure_dirs(self, dst_dir: str, rel_dirs: Sequence[str]) -> None:
        dst_norm = self._validate_rel_path(dst_dir) if dst_dir else ""
        self._require_available()
        errors: list[str] = []
        for rel in rel_dirs:
            if os.name != "nt" and "\\" in rel:
                errors.append(
                    f"directory name contains backslash and cannot be carried safely: {rel!r}"
                )
                continue
            target_rel = f"{dst_norm}/{rel}" if dst_norm else rel
            target_norm = self._validate_rel_path(target_rel)
            mkdir_proc = run_rclone(
                ["mkdir", remote_join(self.root, target_norm)],
                capture=True,
                check=False,
            )
            if mkdir_proc.returncode != 0:
                detail = (mkdir_proc.stderr or "").strip()[-2000:]
                errors.append(
                    f"rclone mkdir {target_norm} failed ({mkdir_proc.returncode}): {detail}"
                )
            elif self._snapshot is not None:
                self._snapshot._add_dir_and_ancestors(target_norm)
        if errors:
            raise EmptyDirError("; ".join(errors))

    def _remove_empty_tree(self, rel_dir: str) -> int:
        """Remove ``rel_dir`` when it holds nothing but directories."""
        if os.name != "nt" and "\\" in rel_dir:
            return 0
        try:
            rel_norm = self._validate_rel_path(rel_dir)
        except ValueError:
            return 0
        if is_protected_path(rel_norm):
            return 0
        scanned = self._scan_remote_tree(rel_norm, allow_missing=True)
        if scanned is None:
            return 0
        all_dirs, _file_ancestors, has_files = scanned
        if has_files or (os.name != "nt" and any("\\" in d for d in all_dirs)):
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
            if os.name != "nt" and "\\" in rel:
                continue
            try:
                rel_norm = self._validate_rel_path(rel)
            except ValueError:
                continue
            if is_protected_path(rel_norm) or rel_norm in occupied:
                continue
            proc = run_rclone(
                ["rmdir", "--retries", "1", remote_join(self.root, rel_norm)],
                capture=True,
                check=False,
            )
            if proc.returncode == 0:
                removed += 1
            elif not _is_missing_error(proc.returncode, proc.stderr):
                occupied.update(ancestors(posixpath.dirname(rel_norm)))
        return removed

    def verify(self, catalog: Catalog) -> VerifyResult:
        dup_errors: list[str] = []
        live = {e.rel_path: e for e in self.list_entries(on_error=dup_errors.append)}
        cat_rows = list(catalog.files(self.id))
        res = VerifyResult(
            new=len(set(live) - {r["rel_path"] for r in cat_rows}),
            warnings=dup_errors,
        )
        for row in cat_rows:
            rel = row["rel_path"]
            if self._key(rel) in self._duplicate_keys:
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
            elif row["size"] == 0:
                cat_ok = all(
                    row[c] == _EMPTY_HASHES[c]
                    for c in HASH_COLUMNS
                    if row[c] and c in _EMPTY_HASHES
                )
                cur_ok = all(
                    val == _EMPTY_HASHES[col]
                    for col, val in cur.hashes.items()
                    if col in _EMPTY_HASHES
                )
                if cat_ok and cur_ok:
                    res.ok += 1
                else:
                    res.corrupted.append(rel)
            else:
                res.not_hashed += 1
        return res


class GoogleDriveStore(RcloneCloudStore):
    HASH_ALGORITHMS = ("md5", "sha1", "sha256")
    DAILY_UPLOAD_LIMIT_BYTES = GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES
    SUPPORTS_UNHASHABLE_DOCS = True


class OneDriveStore(RcloneCloudStore):
    HASH_ALGORITHMS = ("quickxor",)
    CASE_SENSITIVE = False


class GenericRcloneStore(RcloneCloudStore):
    HASH_ALGORITHMS = ()
    SUPPORTS_EMPTY_DIRS = False
