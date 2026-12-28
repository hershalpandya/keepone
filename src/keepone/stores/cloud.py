"""Cloud store implementations backed by rclone."""

from __future__ import annotations

import io
import posixpath
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ..catalog import HASH_COLUMNS, remote_join, under_prefix
from ..cloud import (
    RCLONE_HASHES,
    iter_lsjson,
    parse_modtime,
    rclone_available,
    remote_free_bytes,
    run_rclone,
    run_rclone_bytes,
)
from ..quickxor import normalize_quickxor
from .base import Store, StoreCapabilities, StoreEntry, VerifyResult

if TYPE_CHECKING:
    from ..catalog import Catalog

GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES = 750 * 1024**3


class RcloneCloudStore(Store):
    HASH_ALGORITHMS: tuple[str, ...] = ()
    DAILY_UPLOAD_LIMIT_BYTES: int | None = None
    SUPPORTS_UNHASHABLE_DOCS: bool = False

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
        del on_error
        prefixes = list(exclude_prefixes)
        if json_file is not None:
            return self._iter_json_file(Path(json_file), prefixes=prefixes, on_skip=on_skip)
        self._require_available()
        return self._iter_remote(prefixes=prefixes, on_skip=on_skip)

    def _iter_raw_entries(
        self,
        raw_entries: Iterable[dict],
        *,
        prefixes: list[str],
        on_skip: Callable[[], None] | None,
    ) -> Iterator[StoreEntry]:
        for e in raw_entries:
            if e.get("IsDir"):
                if on_skip is not None:
                    on_skip()
                continue
            rel = e.get("Path") or e.get("Name")
            if not rel or under_prefix(rel, prefixes):
                continue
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
    ) -> Iterator[StoreEntry]:
        with open(path, encoding="utf-8") as fh:
            yield from self._iter_raw_entries(
                iter_lsjson(fh), prefixes=prefixes, on_skip=on_skip
            )

    def _iter_remote(
        self,
        *,
        prefixes: list[str],
        on_skip: Callable[[], None] | None,
    ) -> Iterator[StoreEntry]:
        cmd = ["rclone", "lsjson", "-R", "--files-only", "--hash", "--no-mimetype", self.root]
        with tempfile.TemporaryFile("w+", encoding="utf-8") as errf:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=errf, text=True, encoding="utf-8"
            )
            assert proc.stdout is not None
            try:
                yield from self._iter_raw_entries(
                    iter_lsjson(proc.stdout), prefixes=prefixes, on_skip=on_skip
                )
            finally:
                proc.stdout.close()
                proc.wait()
            if proc.returncode != 0:
                errf.seek(0)
                raise RuntimeError(
                    f"rclone failed ({proc.returncode}): {errf.read().strip()[-2000:]}"
                )

    def free_bytes(self) -> int | None:
        self._require_available()
        return remote_free_bytes(self.root)

    def _entry_exists(self, rel_norm: str) -> bool:
        proc = run_rclone(
            [
                "lsjson",
                "--files-only",
                "--no-mimetype",
                "--no-modtime",
                remote_join(self.root, rel_norm),
            ],
            capture=True,
            check=False,
        )
        if proc.returncode == 3:
            return False
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()[-2000:]
            raise RuntimeError(f"rclone lsjson failed ({proc.returncode}): {detail}")
        return bool(list(iter_lsjson(io.StringIO(proc.stdout))))

    def move(self, src_rel: str, dst_rel: str) -> str:
        self._require_available()
        src_norm = self._validate_rel_path(src_rel)
        dst_norm = self._validate_rel_path(dst_rel)
        if not self._entry_exists(src_norm):
            raise FileNotFoundError(f"source file not found: {src_rel}")
        if self._entry_exists(dst_norm):
            raise FileExistsError(f"destination already exists: {dst_rel}")
        run_rclone(
            ["moveto", remote_join(self.root, src_norm), remote_join(self.root, dst_norm)],
            capture=True,
        )
        return dst_norm

    def read_text(self, rel_path: str, max_bytes: int = 4096) -> str:
        if max_bytes < 0:
            raise ValueError(f"max_bytes must be non-negative: {max_bytes!r}")
        self._require_available()
        rel_norm = self._validate_rel_path(rel_path)
        if max_bytes == 0:
            if not self._entry_exists(rel_norm):
                raise FileNotFoundError(f"file not found: {rel_path}")
            return ""
        proc = run_rclone_bytes(
            ["cat", "--head", str(max_bytes), remote_join(self.root, rel_norm)],
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-2000:]
            lower = detail.lower()
            if (
                proc.returncode == 3
                or "not found" in lower
                or "doesn't exist" in lower
                or "no such file" in lower
            ):
                raise FileNotFoundError(f"file not found: {rel_path}")
            raise RuntimeError(f"rclone cat failed ({proc.returncode}): {detail}")
        return proc.stdout[:max_bytes].decode("utf-8", errors="replace")

    def prune_empty_dirs(self) -> int:
        """Remove empty directories on the remote, leaving root and protected dirs intact.

        Returns 0 because ``rclone rmdirs`` does not report a structured count of
        removed directories.
        """
        self._require_available()
        run_rclone(
            [
                "rmdirs",
                "--leave-root",
                "--exclude",
                "/.keepone/**",
                "--exclude",
                "/.keepone-quarantine/**",
                self.root,
            ],
            capture=True,
        )
        return 0

    def verify(self, catalog: Catalog) -> VerifyResult:
        live = {e.rel_path: e for e in self.list_entries()}
        cat_rows = list(catalog.files(self.id))
        res = VerifyResult(new=len(set(live) - {r["rel_path"] for r in cat_rows}))
        for row in cat_rows:
            rel = row["rel_path"]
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
