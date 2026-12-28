"""Shared detection of Atomic Folders and Sidecar pairs across KeepOne.

Pure standard-library helpers (plus ``.catalog`` and ``.stores.base``) used by
both the organiser and cleanup (``plan``, ``apply``, ``export_cloud_deletes``)
so every file belongs to at most one unit (Atomic Folder > Sidecar pairing).
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from .catalog import Catalog
from .stores.base import REVIEW_FOLDER, is_protected_path

PHOTO_EXTS: tuple[str, ...] = (
    ".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp",
    ".tif", ".tiff", ".bmp", ".raw", ".cr2", ".cr3", ".nef",
    ".arw", ".dng", ".orf", ".rw2", ".svg", ".avif",
)
VIDEO_EXTS: tuple[str, ...] = (
    ".mp4", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".webm",
    ".m4v", ".3gp", ".mts", ".m2ts", ".mpg", ".mpeg",
)
PRIMARY_SIDECAR_EXTS: frozenset[str] = frozenset((*PHOTO_EXTS, *VIDEO_EXTS))

BUNDLE_MARKER = ".keepone-bundle"
CODE_EXACT_MARKERS: frozenset[str] = frozenset(
    {
        ".git",
        "pyproject.toml",
        "setup.py",
        "package.json",
        "Cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "Makefile",
        "CMakeLists.txt",
    }
)
CODE_SUFFIX_MARKERS: tuple[str, ...] = (".sln", ".xcodeproj")
CODE_DIR_EXACT_MARKERS: frozenset[str] = frozenset({".git"})
CODE_DIR_SUFFIX_MARKERS: tuple[str, ...] = (".xcodeproj",)

_REASON_ATOMIC_PREFIX = "Atomic Folder ("
_REASON_SIDECAR = "Sidecar: stays with its photo or video"
_REASON_SIDECAR_PRIMARY = "Sidecar primary: has bound Sidecar"

_RANK_ATOMIC = 3
_RANK_SIDECAR = 2
_RANK_SIDECAR_PRIMARY = 1


@dataclass(frozen=True)
class AtomicFolder:
    folder_rel: str
    kind: str  # "code" or "bundle"
    marker: str
    marker_rel_path: str


def normalize_rel(rel_path: str) -> str:
    return rel_path.replace("\\", "/").strip("/")


def _is_excluded(rel_path: str) -> bool:
    norm = normalize_rel(rel_path)
    return not norm or is_protected_path(norm)


def detect_atomic_folders(
    rel_paths: Sequence[str], store_names: Collection[str] = ()
) -> dict[str, AtomicFolder]:
    """Detect Atomic Folders from Store-relative file paths using outermost-marker-wins.

    ``_Review/`` and the consolidated ``<store>/`` folders hold unrelated files: a stray
    ``Makefile`` directly inside them does not turn everything into one project.
    Explicit ``.keepone-bundle`` markers are always honored.
    """
    containers = {*store_names, *(f"{REVIEW_FOLDER}/{name}" for name in store_names)}
    candidates: dict[str, AtomicFolder] = {}

    def record(folder_rel: str, kind: str, marker: str, marker_rel_path: str) -> None:
        if folder_rel == REVIEW_FOLDER:
            return
        existing = candidates.get(folder_rel)
        if existing is None:
            candidates[folder_rel] = AtomicFolder(
                folder_rel=folder_rel,
                kind=kind,
                marker=marker,
                marker_rel_path=marker_rel_path,
            )
            return
        # Explicit .keepone-bundle beats code markers for the same directory.
        if (kind == "bundle" and existing.kind != "bundle") or (
            kind == existing.kind and marker < existing.marker
        ):
            candidates[folder_rel] = AtomicFolder(
                folder_rel=folder_rel,
                kind=kind,
                marker=marker,
                marker_rel_path=marker_rel_path,
            )

    for raw in rel_paths:
        norm = normalize_rel(raw)
        if not norm or _is_excluded(norm):
            continue
        parts = norm.split("/")
        if len(parts) < 2:
            # Files directly at Store root cannot mark a non-empty Atomic Folder.
            continue

        # Check ancestor directory segments (.git/, *.xcodeproj/) with a non-empty parent.
        for i in range(1, len(parts) - 1):
            seg = parts[i]
            if seg in CODE_DIR_EXACT_MARKERS or any(
                seg.endswith(suf) for suf in CODE_DIR_SUFFIX_MARKERS
            ):
                folder_rel = "/".join(parts[:i])
                marker_rel = "/".join(parts[: i + 1])
                record(folder_rel, "code", seg, marker_rel)

        # Check file basename marker.
        name = parts[-1]
        parent = "/".join(parts[:-1])
        if name == BUNDLE_MARKER:
            record(parent, "bundle", BUNDLE_MARKER, norm)
        elif name in CODE_EXACT_MARKERS or any(
            name.endswith(suf) for suf in CODE_SUFFIX_MARKERS
        ):
            if parent in containers:
                continue
            record(parent, "code", name, norm)

    if not candidates:
        return {}

    # Outermost-marker-wins: absorb nested Atomic Folders into their outermost ancestor.
    accepted: dict[str, AtomicFolder] = {}
    for folder_rel in sorted(candidates, key=lambda p: (p.count("/"), p)):
        parts = folder_rel.split("/")
        absorbed = False
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in accepted:
                absorbed = True
                break
        if not absorbed:
            accepted[folder_rel] = candidates[folder_rel]
    return accepted


def find_owning_atomic_folder(
    rel_path: str, atomic_folders: Mapping[str, AtomicFolder]
) -> AtomicFolder | None:
    if not atomic_folders:
        return None
    norm = normalize_rel(rel_path)
    parts = norm.split("/")
    for i in range(1, len(parts)):
        prefix = "/".join(parts[:i])
        folder = atomic_folders.get(prefix)
        if folder is not None:
            return folder
    return None


def bind_sidecars(
    file_rows: Sequence[sqlite3.Row],
    atomic_folders: Mapping[str, AtomicFolder],
) -> dict[int, sqlite3.Row]:
    """Map bound ``.xmp`` Sidecar ``file_id`` to its sibling primary photo/video row."""
    by_dir: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in file_rows:
        if row["size"] == -1:
            continue
        src_path = row["rel_path"]
        if find_owning_atomic_folder(src_path, atomic_folders) is not None:
            continue
        parent = PurePosixPath(normalize_rel(src_path)).parent
        dir_key = "" if str(parent) == "." else parent.as_posix()
        by_dir[dir_key].append(row)

    bindings: dict[int, sqlite3.Row] = {}
    for dir_rows in by_dir.values():
        ordered = sorted(dir_rows, key=lambda r: (r["rel_path"], r["id"]))
        by_full_name: dict[str, sqlite3.Row] = {}
        by_stem: dict[str, sqlite3.Row] = {}

        for row in ordered:
            name = PurePosixPath(row["rel_path"]).name
            p = PurePosixPath(name)
            if p.suffix.casefold() in PRIMARY_SIDECAR_EXTS:
                by_full_name.setdefault(name.casefold(), row)
                by_stem.setdefault(p.stem.casefold(), row)

        if not by_full_name:
            continue

        for row in ordered:
            name = PurePosixPath(row["rel_path"]).name
            suffix = PurePosixPath(name).suffix
            if suffix.casefold() != ".xmp":
                continue
            base = name[: -len(suffix)]
            parent_row = by_full_name.get(base.casefold())
            if parent_row is None:
                parent_row = by_stem.get(base.casefold())
            if parent_row is not None:
                bindings[row["id"]] = parent_row

    return bindings


def _reason_rank(reason: str) -> int:
    if reason.startswith(_REASON_ATOMIC_PREFIX):
        return _RANK_ATOMIC
    if reason == _REASON_SIDECAR:
        return _RANK_SIDECAR
    if reason == _REASON_SIDECAR_PRIMARY:
        return _RANK_SIDECAR_PRIMARY
    return 0


def _pick_best(reasons: Sequence[str | None]) -> str | None:
    best: str | None = None
    best_rank = 0
    for reason in reasons:
        if reason is None:
            continue
        rank = _reason_rank(reason)
        if best is None or rank > best_rank:
            best = reason
            best_rank = rank
    return best


@dataclass(frozen=True)
class UnitProtection:
    """Whole-unit keep/skip reasons indexed by file id, normalized path, and inode."""

    by_file_id: dict[int, str]
    by_path: dict[tuple[int, str], str]
    by_inode: dict[tuple[int, int, int], str]

    def reason_for_member(
        self,
        store_id: int,
        file_id: int,
        rel_path: str,
        aliases: Sequence[str] = (),
    ) -> str | None:
        candidates: list[str | None] = [
            self.by_file_id.get(file_id),
            self.by_path.get((store_id, normalize_rel(rel_path))),
        ]
        for alias in aliases:
            candidates.append(self.by_path.get((store_id, normalize_rel(alias))))
        return _pick_best(candidates)

    def reason_for_row(self, row: sqlite3.Row, *, is_local: bool) -> str | None:
        candidates: list[str | None] = [
            self.by_file_id.get(row["id"]),
            self.by_path.get((row["store_id"], normalize_rel(row["rel_path"]))),
        ]
        if is_local and row["device"] is not None and row["inode"] is not None:
            candidates.append(self.by_inode.get((row["store_id"], row["device"], row["inode"])))
        return _pick_best(candidates)


def build_unit_protection(catalog: Catalog) -> UnitProtection:
    """Index all files belonging to an Atomic Folder or Sidecar pair across every Store."""
    stores = catalog.stores()
    store_names = {s.name for s in stores}
    by_file_id: dict[int, str] = {}
    by_path: dict[tuple[int, str], str] = {}
    by_inode: dict[tuple[int, int, int], str] = {}
    by_inode_rank: dict[tuple[int, int, int], int] = {}

    for store in stores:
        rows = [
            row
            for row in catalog.files(store.id)
            if not _is_excluded(row["rel_path"])
        ]
        atomic_folders = detect_atomic_folders(
            [row["rel_path"] for row in rows], store_names=store_names
        )
        sidecar_bindings = bind_sidecars(rows, atomic_folders)
        primary_ids = {parent["id"] for parent in sidecar_bindings.values()}

        for row in rows:
            file_id = row["id"]
            rel_path = row["rel_path"]
            norm = normalize_rel(rel_path)

            owner = find_owning_atomic_folder(rel_path, atomic_folders)
            if owner is not None:
                rank = _RANK_ATOMIC
                reason = f"Atomic Folder ({owner.folder_rel}, {owner.kind}: {owner.marker})"
            elif file_id in sidecar_bindings:
                rank = _RANK_SIDECAR
                reason = _REASON_SIDECAR
            elif file_id in primary_ids:
                rank = _RANK_SIDECAR_PRIMARY
                reason = _REASON_SIDECAR_PRIMARY
            else:
                continue

            by_file_id[file_id] = reason
            by_path[(store.id, norm)] = reason
            if store.is_local and row["device"] is not None and row["inode"] is not None:
                inode_key = (store.id, row["device"], row["inode"])
                if rank > by_inode_rank.get(inode_key, 0):
                    by_inode_rank[inode_key] = rank
                    by_inode[inode_key] = reason

    return UnitProtection(by_file_id=by_file_id, by_path=by_path, by_inode=by_inode)
