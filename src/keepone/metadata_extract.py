"""``keepone metadata``: choose the photos and videos to inspect, read them, cache the result.

:func:`plan_metadata` only looks; ``--dry-run`` and the real run share its plan.
:func:`read_local` and :func:`geocode` do the work. A cloud Store is never asked
for anything: that would run rclone.
"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .catalog import Catalog, StoreRecord
from .metadata import MediaMetadata, get_metadata, metadata_by_key, save_metadata
from .metadata_exiftool import (
    EXIF_VERSION,
    ExifFields,
    ExifTool,
    ExifToolError,
    NoAnswerError,
    parse_exif,
)
from .metadata_geo import GEO_VERSION, locate
from .stores import LocalDiskStore, create_store
from .tags import _build_content_index, known_paths_by_key
from .tags_auto import classify_content_kind, classify_kind

_MEDIA_KINDS = frozenset({"photo", "video"})
_SAVE_EVERY_FILES = 25
_SAVE_EVERY_SECONDS = 2.0
_MAX_FAILURES_IN_A_ROW = 3


@dataclass(frozen=True)
class Copy:
    """A copy on a mounted local Store, as the last scan saw it."""

    store: StoreRecord
    rel_path: str
    size: int
    mtime: float | None


@dataclass(frozen=True)
class LocalRead:
    content_key: str
    copies: tuple[Copy, ...]


@dataclass
class MetadataPlan:
    keys: list[str] = field(default_factory=list)  # every selected Content Key
    alias_to_canonical: dict[str, str] = field(default_factory=dict)
    conflict_keys: set[str] = field(default_factory=set)
    local: list[LocalRead] = field(default_factory=list)
    cloud: int = 0
    inspected: int = 0
    cloud_left_out: int = 0  # --local-only
    unplugged: int = 0
    empty: int = 0
    unhashed: dict[str, int] = field(default_factory=dict)  # local Store name -> files
    unhashed_cloud: int = 0
    conflicts: int = 0


@dataclass
class ReadStats:
    read: int = 0
    errors: list[str] = field(default_factory=list)


def _is_media(path: str) -> bool:
    return classify_kind(PurePosixPath(path).name) in _MEDIA_KINDS


def plan_metadata(
    catalog: Catalog,
    store_name: str | None = None,
    *,
    refresh: bool = False,
    local_only: bool = False,
) -> MetadataPlan:
    """Decide what a run would do, without writing anything.

    ``store_name`` limits the selection to content with a copy on that Store;
    another mounted Store's copy may still be the one that is read.
    """
    only = catalog.store(store_name).id if store_name is not None else None
    idx = _build_content_index(catalog)
    known = known_paths_by_key(catalog, _index=idx)
    cached = metadata_by_key(catalog, idx.alias_to_canonical, idx.conflict_keys)
    mounted: dict[int, bool] = {}

    def is_mounted(store: StoreRecord) -> bool:
        if not store.is_local:
            return False  # asking a cloud Store would run rclone
        if store.id not in mounted:
            local = create_store(store)
            assert isinstance(local, LocalDiskStore)
            mounted[store.id] = local.is_available()
        return mounted[store.id]

    plan = MetadataPlan(alias_to_canonical=idx.alias_to_canonical, conflict_keys=idx.conflict_keys)
    for key, members in idx.group_members.items():
        if members[0].size <= 0 or (only is not None and all(m.store.id != only for m in members)):
            continue
        paths = [p for m in members for p in (m.rel_path, *m.aliases)]
        paths += [kp.rel_path for kp in known.get(key, ())]
        if classify_content_kind(paths) not in _MEDIA_KINDS:
            continue
        plan.keys.append(key)
        row = cached.get(key)
        if row is not None and row.exif_checked >= EXIF_VERSION and not refresh:
            plan.inspected += 1
            continue
        copies = tuple(
            Copy(m.store, rel, m.size, m.mtime)
            for m in members
            if is_mounted(m.store)
            for rel in (m.rel_path, *m.aliases)
        )
        if copies:
            plan.local.append(LocalRead(key, copies))
        elif all(m.store.is_local for m in members):
            plan.unplugged += 1
        elif local_only:
            plan.cloud_left_out += 1
        else:
            plan.cloud += 1

    stores = {s.id: s for s in catalog.stores()}
    conflicts: set[int] = set()
    for (store_id, rel), group in idx.conflict_group_by_path.items():
        if (only is None or store_id == only) and _is_media(rel):
            conflicts.add(group)
    plan.conflicts = len(conflicts)
    for f in catalog.files(only):
        where = (f["store_id"], f["rel_path"])
        if not _is_media(f["rel_path"]):
            continue
        if f["size"] == 0:
            plan.empty += 1
        elif (
            f["size"] > 0
            and where not in idx.path_to_canonical
            and where not in idx.conflict_group_by_path
        ):
            store = stores[f["store_id"]]
            if store.is_local:
                plan.unhashed[store.name] = plan.unhashed.get(store.name, 0) + 1
            else:
                plan.unhashed_cloud += 1
    return plan


class _Skip(Exception):
    """This copy could not be read; another may do."""


def _verified_stat(path: Path, copy: Copy) -> os.stat_result:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise _Skip(exc.strerror or str(exc)) from exc
    if not stat.S_ISREG(st.st_mode) or st.st_size != copy.size or st.st_mtime != copy.mtime:
        raise _Skip("changed since scan, rescan this store")
    return st


def _read_copy(tool: ExifTool, copy: Copy) -> dict[str, object]:
    """Read one copy, but only while it is still the file that was scanned."""
    store = create_store(copy.store)
    assert isinstance(store, LocalDiskStore)
    try:
        path = store.contained_path(copy.rel_path)
        before = _verified_stat(path, copy)
        with path.open("rb") as handle:  # a file that cannot be read has not been inspected
            handle.read(1)
    except ValueError as exc:
        raise _Skip(str(exc)) from exc
    except OSError as exc:
        raise _Skip(exc.strerror or str(exc)) from exc
    try:
        raw = tool.read(path)
    except ValueError as exc:  # a line break in the name cannot be passed to ExifTool
        raise _Skip("file name contains a line break") from exc
    after = _verified_stat(path, copy)
    if (before.st_ino, before.st_mtime_ns) != (after.st_ino, after.st_mtime_ns):
        raise _Skip("changed while being read")
    return raw


def _save(catalog: Catalog, pending: list[tuple[str, ExifFields, float]]) -> None:
    for key, found, read_at in pending:
        old = get_metadata(catalog, key) or MediaMetadata(key)
        row = replace(
            old,
            taken_year=found.taken_year,
            taken_month=found.taken_month,
            taken_at=found.taken_at,
            camera=found.camera,
            gps_lat=found.gps_lat,
            gps_lon=found.gps_lon,
            exif_checked=EXIF_VERSION,
            updated_at=read_at,
        )
        if (old.gps_lat, old.gps_lon) != (found.gps_lat, found.gps_lon):
            row = replace(row, location=None, geo_checked=0)
        save_metadata(catalog, row)
    catalog.commit()
    pending.clear()


def _still_answers(tool: ExifTool, executable: str) -> bool:
    """Whether ExifTool itself works. It is asked about its own program file, which exists."""
    try:
        tool.read(Path(executable))
    except ExifToolError:
        return False
    except NoAnswerError:
        pass
    return True


def read_local(
    catalog: Catalog,
    plan: MetadataPlan,
    executable: str,
    stats: ReadStats,
    progress: Callable[[int, int], None] | None = None,
) -> None:
    """Read the planned local files with ExifTool and cache what it reports.

    ``stats`` is filled as the run goes, so it is usable even when this raises.
    Finished reads are saved however the run ends.
    """
    max_year = datetime.now(tz=UTC).year + 1
    pending: list[tuple[str, ExifFields, float]] = []
    saved_at = time.monotonic()
    failures = 0
    with ExifTool(executable) as tool:
        try:
            for done, item in enumerate(plan.local, 1):
                for copy in item.copies:
                    name = str(copy.store.abspath(copy.rel_path))
                    try:
                        try:
                            raw = _read_copy(tool, copy)
                        except ExifToolError:
                            raw = _read_copy(tool, copy)  # once more, in a fresh process
                    except _Skip as exc:
                        stats.errors.append(f"{name}: {exc}")
                    except NoAnswerError as exc:
                        stats.errors.append(f"{name}: {exc}")
                        failures = 0
                    except ExifToolError as exc:
                        stats.errors.append(f"{name}: {exc}")
                        failures += 1
                        if failures >= _MAX_FAILURES_IN_A_ROW:
                            # Bad files side by side must not stop every later run here.
                            if not _still_answers(tool, executable):
                                raise RuntimeError(
                                    f"exiftool failed on {failures} files in a row and no longer"
                                    " answers; stopping. Finished files are saved."
                                ) from exc
                            failures = 0
                    else:
                        failures = 0
                        found = parse_exif(raw, max_year=max_year)
                        pending.append((item.content_key, found, time.time()))
                        stats.read += 1
                        break
                if (
                    len(pending) >= _SAVE_EVERY_FILES
                    or time.monotonic() - saved_at >= _SAVE_EVERY_SECONDS
                ):
                    _save(catalog, pending)
                    saved_at = time.monotonic()
                    if progress:
                        progress(done, len(plan.local))
        finally:
            _save(catalog, pending)


def rows_to_geocode(
    catalog: Catalog, plan: MetadataPlan, *, refresh: bool = False
) -> list[MediaMetadata]:
    """Selected content with cached coordinates that still need a place name. Writes nothing."""
    cached = metadata_by_key(catalog, plan.alias_to_canonical, plan.conflict_keys)
    return [
        row
        for key in plan.keys
        if (row := cached.get(key)) is not None
        and row.gps_lat is not None
        and row.gps_lon is not None
        and (refresh or row.geo_checked < GEO_VERSION)
    ]


def geocode(catalog: Catalog, rows: list[MediaMetadata]) -> int:
    """Look up and save the place of each row. Raises GeocoderError and saves nothing."""
    if not rows:
        return 0
    coords = [(r.gps_lat, r.gps_lon) for r in rows if r.gps_lat is not None and r.gps_lon is not None]
    for row, place in zip(rows, locate(coords), strict=True):
        save_metadata(catalog, replace(row, location=place, geo_checked=GEO_VERSION))
    catalog.commit()
    return len(rows)
