"""Copy every file whose content is not yet on the Master drive, verify the copy,
and check the Master later for silent corruption."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .catalog import Catalog, Source
from .hashing import hash_file


@dataclass
class ConsolidateResult:
    copied: list[str] = field(default_factory=list)
    bytes: int = 0
    already_present: int = 0
    not_hashed: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


def _content_on(catalog: Catalog, source: Source) -> set[str]:
    return {
        r[0]
        for r in catalog.db.execute(
            "SELECT sha256 FROM files WHERE source_id = ? AND present = 1 AND sha256 IS NOT NULL", (source.id,)
        )
    }


def _free_name(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix, n = path.stem, path.suffix, 2
    while True:
        cand = path.with_name(f"{stem} ({n}){suffix}")
        if not cand.exists():
            return cand
        n += 1


def consolidate(
    catalog: Catalog, src: Source, master: Source, *, subdir: str | None = None, dry_run: bool = False
) -> ConsolidateResult:
    """Copy files from ``src`` into ``<master>/<subdir or src.name>/<same relative path>``
    unless identical content already exists on the master."""
    if not (src.is_local and master.is_local):
        raise ValueError("consolidate works between local sources; fetch cloud files with rclone first")
    if src.id == master.id:
        raise ValueError("source and master are the same")
    master_root = Path(master.root)
    if not master_root.is_dir():
        raise FileNotFoundError(f"{master_root} is not available — is the drive plugged in?")
    have = _content_on(catalog, master)
    res = ConsolidateResult()
    dest_base = master_root / (subdir or src.name)
    for row in list(catalog.files(src.id)):
        if row["size"] == 0:
            continue
        if not row["sha256"]:
            res.not_hashed += 1
            continue
        if row["sha256"] in have:
            res.already_present += 1
            continue
        s_path = src.abspath(row["rel_path"])
        dest = _free_name(dest_base / row["rel_path"])
        if dry_run:
            res.copied.append(str(dest))
            res.bytes += row["size"]
            have.add(row["sha256"])
            continue
        tmp = dest.with_name(dest.name + ".datasafe-partial")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s_path, tmp)
            h = hash_file(tmp)
            if h.sha256 != row["sha256"]:
                tmp.unlink(missing_ok=True)
                res.errors.append((str(s_path), "copy verification failed (source changed or bad disk?)"))
                continue
            os.rename(tmp, dest)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            res.errors.append((str(s_path), e.strerror or str(e)))
            continue
        st = os.stat(dest)
        catalog.upsert_file(
            master.id,
            os.path.relpath(dest, master_root),
            st.st_size,
            st.st_mtime,
            device=st.st_dev,
            inode=st.st_ino,
            hashes={"sha256": h.sha256, "md5": h.md5, "sha1": h.sha1, "quickxor": h.quickxor},
        )
        have.add(h.sha256)
        res.copied.append(str(dest))
        res.bytes += h.size
        if len(res.copied) % 100 == 0:
            catalog.commit()
    catalog.commit()
    return res


@dataclass
class VerifyResult:
    ok: int = 0
    corrupted: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    not_hashed: int = 0


def verify_source(catalog: Catalog, src: Source) -> VerifyResult:
    """Re-read every hashed file and compare with the recorded SHA-256."""
    res = VerifyResult()
    for row in catalog.files(src.id):
        if not row["sha256"]:
            res.not_hashed += 1
            continue
        p = src.abspath(row["rel_path"])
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
