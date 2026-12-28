"""Cloud stores via rclone (https://rclone.org).

We never talk to Google/Microsoft APIs ourselves. ``rclone lsjson -R --hash``
lists every file with the hashes the provider already stores — MD5 (and SHA-1 /
SHA-256) for Google Drive, QuickXorHash for OneDrive — without downloading any
file contents.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from .catalog import Catalog, StoreRecord, under_prefix
from .quickxor import normalize_quickxor

# rclone hash names -> catalog columns
RCLONE_HASHES = {"sha256": "sha256", "md5": "md5", "sha1": "sha1", "quickxor": "quickxor"}


@dataclass
class ImportStats:
    files: int = 0
    bytes: int = 0
    unhashable: int = 0  # e.g. Google Docs/Sheets (size -1, no hash)
    missing: int = 0
    errors: list[str] = field(default_factory=list)


def iter_lsjson(stream: IO[str]) -> Iterator[dict]:
    """Stream-parse rclone lsjson output (one JSON object per line) without
    loading the whole listing into memory. Multi-line JSON is also accepted."""
    buffered: list[str] = []
    seen_open = False
    for line in stream:
        s = line.strip()
        if not seen_open:
            if not s:
                continue
            if not s.startswith("["):
                raise ValueError("not rclone lsjson output (expected a JSON array)")
            seen_open = True
            s = s[1:].strip()
            line = s
        if not buffered:
            obj = s.rstrip(",").rstrip("]").rstrip().rstrip(",")
            if not obj:
                continue
            if obj.startswith("{") and obj.endswith("}"):
                try:
                    yield json.loads(obj)
                    continue
                except json.JSONDecodeError:
                    pass
        buffered.append(line)
    if buffered:  # pretty-printed output: parse the remainder in one go
        yield from json.loads("[" + "".join(buffered).strip().rstrip("]").rstrip().rstrip(",") + "]")


def parse_lsjson_stat(text: str) -> dict | None:
    """Parse ``rclone lsjson --stat`` output (a single JSON object or ``null``)."""
    stripped = text.strip()
    if not stripped or stripped == "null":
        return None
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid rclone lsjson --stat output: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("not rclone lsjson --stat output (expected a JSON object)")
    return obj


def parse_modtime(value: str | None) -> float | None:
    if not value:
        return None
    v = value.replace("Z", "+00:00")
    # rclone emits nanoseconds; Python handles at most microseconds
    if "." in v:
        head, frac = v.split(".", 1)
        n = 0
        while n < len(frac) and frac[n].isdigit():
            n += 1
        digits, tz = frac[:n], frac[n:]
        v = f"{head}.{digits[:6]}{tz}"
    try:
        return datetime.fromisoformat(v).timestamp()
    except ValueError:
        return None


def duplicate_path_message(rel_path: str) -> str:
    return (
        f"duplicate cloud filename {rel_path!r} (multiple objects share this path); "
        "run 'rclone dedupe' before trusting or modifying it"
    )


def path_key(rel_path: str, *, case_sensitive: bool = True) -> str:
    """Canonical comparison key for a normalized cloud relative path."""
    if case_sensitive:
        return rel_path
    return unicodedata.normalize("NFC", rel_path).casefold()


def normalize_lsjson_entry(
    entry: Mapping[str, Any], *, case_sensitive: bool = True
) -> tuple[str, str, bool] | None:
    """Return ``(rel_norm, key, is_dir)`` for an ``rclone lsjson`` entry, or ``None``."""
    rel = str(entry.get("Path") or entry.get("Name") or "").strip("/")
    if not rel:
        return None
    return rel, path_key(rel, case_sensitive=case_sensitive), bool(entry.get("IsDir"))


def extract_rclone_hashes(raw_hashes: Mapping[str, Any] | None) -> dict[str, str]:
    """Normalize ``rclone lsjson`` hashes into KeepOne catalog columns."""
    hashes: dict[str, str] = {}
    for name, value in (raw_hashes or {}).items():
        col = RCLONE_HASHES.get(name.lower())
        if col and value:
            hashes[col] = normalize_quickxor(value) if col == "quickxor" else str(value).lower()
    return hashes


def import_entries(
    catalog: Catalog,
    store: StoreRecord,
    entries: Iterable[dict],
    *,
    started: float | None = None,
    mark_missing: bool = True,
) -> ImportStats:
    started = started or time.time()
    stats = ImportStats()
    nested = catalog.nested_prefixes(store)
    case_sensitive = store.provider != "onedrive"
    seen_paths: set[str] = set()
    dup_paths: set[str] = set()
    for e in entries:
        parsed = normalize_lsjson_entry(e, case_sensitive=case_sensitive)
        if parsed is None:
            continue
        rel, key, is_dir = parsed
        if is_dir or under_prefix(rel, nested):
            continue
        if key in seen_paths:
            if key not in dup_paths:
                dup_paths.add(key)
                stats.errors.append(duplicate_path_message(rel))
            continue
        seen_paths.add(key)
        size = int(e.get("Size", -1))
        hashes = extract_rclone_hashes(e.get("Hashes"))
        if size < 0 or not hashes:
            stats.unhashable += 1
        catalog.upsert_file(
            store.id, rel, size, parse_modtime(e.get("ModTime")), hashes=hashes, seen_at=started
        )
        stats.files += 1
        stats.bytes += max(size, 0)
        if stats.files % 5000 == 0:
            catalog.commit()
    if mark_missing and not dup_paths:
        stats.missing = catalog.mark_missing(store.id, started)
    catalog.commit()
    return stats


def rclone_available() -> bool:
    return shutil.which("rclone") is not None


def has_line_break(path: str) -> bool:
    return "\n" in path or "\r" in path


def write_files_from(paths: Iterable[str], out: Path) -> int:
    """Write a list usable with ``rclone ... --files-from-raw`` (one path per line)."""
    paths = sorted(set(paths))
    for p in paths:
        if has_line_break(p):
            raise ValueError(f"file name contains a line break and cannot be listed: {p!r}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(p + "\n" for p in paths), encoding="utf-8")
    return len(paths)


def run_rclone(args: list[str], *, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    """Run rclone. Progress/errors go straight to the terminal unless ``capture``."""
    if not rclone_available():
        raise RuntimeError("rclone is not installed — see https://rclone.org/install/")
    proc = subprocess.run(
        ["rclone", *args],
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
        encoding="utf-8",
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or "").strip()[-2000:] if capture else "see messages above"
        raise RuntimeError(f"rclone {args[0]} failed ({proc.returncode}): {detail}")
    return proc


def run_rclone_bytes(
    args: list[str], *, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    """Run rclone capturing raw stdout/stderr bytes."""
    if not rclone_available():
        raise RuntimeError("rclone is not installed — see https://rclone.org/install/")
    proc = subprocess.run(
        ["rclone", *args],
        capture_output=True,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-2000:]
        raise RuntimeError(f"rclone {args[0]} failed ({proc.returncode}): {detail}")
    return proc


def remote_free_bytes(root: str) -> int | None:
    """Free space reported by ``rclone about`` (None if the backend cannot say)."""
    proc = run_rclone(["about", root, "--json"], capture=True, check=False)
    if proc.returncode != 0:
        return None
    try:
        free = json.loads(proc.stdout).get("free")
    except json.JSONDecodeError:
        return None
    return int(free) if free is not None else None
