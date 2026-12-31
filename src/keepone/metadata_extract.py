"""``keepone metadata``: choose the media to inspect, read it, cache the result.

:func:`plan_metadata` only looks; ``--dry-run`` and the real run share its plan.
:func:`read_local` (photos and videos), :func:`read_music`, :func:`classify_names`
(videos, from their names alone) and :func:`geocode` do the work on mounted drives.
Content that is only in the cloud is read by :mod:`keepone.metadata_cloud`; planning
never runs rclone.
"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import BinaryIO, TypeVar

from .catalog import Catalog, KnownPath, StoreRecord
from .matching import Member
from .metadata import (
    MediaMetadata,
    get_metadata,
    keep_unfound,
    metadata_by_key,
    save_metadata,
)
from .metadata_audio import AUDIO_VERSION, AudioFields, read_audio
from .metadata_exiftool import (
    EXIF_VERSION,
    ExifFields,
    ExifTool,
    ExifToolError,
    NoAnswerError,
    parse_exif,
)
from .metadata_geo import GEO_VERSION, locate
from .metadata_video import VIDEO_VERSION, VideoFields, classify_video
from .stores import LocalDiskStore, create_store
from .tags import _build_content_index, known_paths_by_key
from .tags_auto import classify_content_kind, classify_kind

_MEDIA_KINDS = frozenset({"photo", "video", "music"})
_SAVE_EVERY_FILES = 25
_SAVE_EVERY_SECONDS = 2.0
_MAX_FAILURES_IN_A_ROW = 3


@dataclass(frozen=True)
class Copy:
    """A copy on a mounted local Store or on a cloud Store, as the last scan saw it."""

    store: StoreRecord
    rel_path: str
    size: int
    mtime: float | None


@dataclass(frozen=True)
class PlannedRead:
    """One content to read and the copies it can be read from, best first."""

    content_key: str
    copies: tuple[Copy, ...]


@dataclass
class MetadataPlan:
    keys: list[str] = field(default_factory=list)  # every selected Content Key
    alias_to_canonical: dict[str, str] = field(default_factory=dict)
    conflict_keys: set[str] = field(default_factory=set)
    local: list[PlannedRead] = field(default_factory=list)  # photos and videos, for ExifTool
    music: list[PlannedRead] = field(default_factory=list)
    # The same two for content with no mounted copy: these hold its cloud copies.
    cloud: list[PlannedRead] = field(default_factory=list)
    cloud_music: list[PlannedRead] = field(default_factory=list)
    # Videos to classify: (Content Key, its paths in preference order).
    names: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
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
    downloaded: int = 0  # bytes received from cloud Stores
    unfit: int = 0  # cloud files that may hold metadata outside the part that is read


def _is_media(path: str) -> bool:
    return classify_kind(PurePosixPath(path).name) in _MEDIA_KINDS


def _name_order(members: Sequence[Member], known: Sequence[KnownPath]) -> tuple[str, ...]:
    """Present paths before Known Paths, each sorted by Store name, then path."""
    present = sorted((m.store.name, p) for m in members for p in (m.rel_path, *m.aliases))
    return tuple(p for _, p in present + sorted((k.store_name, k.rel_path) for k in known))


def _copies(members: Sequence[Member]) -> tuple[Copy, ...]:
    return tuple(
        Copy(m.store, rel, m.size, m.mtime) for m in members for rel in (m.rel_path, *m.aliases)
    )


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
        kind = classify_content_kind(paths)
        if kind not in _MEDIA_KINDS:
            continue
        plan.keys.append(key)
        row = cached.get(key) or MediaMetadata(key)
        need_exif = kind != "music" and (refresh or row.exif_checked < EXIF_VERSION)
        need_audio = kind == "music" and (refresh or row.audio_checked < AUDIO_VERSION)
        need_names = kind == "video" and (refresh or row.video_checked < VIDEO_VERSION)
        if not (need_exif or need_audio or need_names):
            plan.inspected += 1
            continue
        copies = _copies([m for m in members if is_mounted(m.store)])
        in_cloud = () if copies else _copies([m for m in members if not m.store.is_local])
        cloud_only = bool(in_cloud)
        if cloud_only and local_only:
            plan.cloud_left_out += 1
            continue
        if need_names:
            plan.names.append((key, _name_order(members, known.get(key, ()))))
        if not (need_exif or need_audio):
            continue  # names are classified without opening a file
        if copies:
            (plan.music if need_audio else plan.local).append(PlannedRead(key, copies))
        elif cloud_only:
            (plan.cloud_music if need_audio else plan.cloud).append(PlannedRead(key, in_cloud))
        else:
            plan.unplugged += 1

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


_T = TypeVar("_T")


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


def _read_copy(copy: Copy, read: Callable[[Path, BinaryIO], _T]) -> _T:
    """Run ``read`` on one copy, but only while it is still the file that was scanned.

    The file is open read-only. An OSError at any moment makes it a failed copy.
    """
    store = create_store(copy.store)
    assert isinstance(store, LocalDiskStore)
    try:
        path = store.contained_path(copy.rel_path)
        before = _verified_stat(path, copy)
        with path.open("rb") as handle:
            result = read(path, handle)
    except ValueError as exc:
        raise _Skip(str(exc)) from exc
    except OSError as exc:
        raise _Skip(exc.strerror or str(exc)) from exc
    after = _verified_stat(path, copy)
    if (before.st_ino, before.st_mtime_ns) != (after.st_ino, after.st_mtime_ns):
        raise _Skip("changed while being read")
    return result


def _exif_reader(tool: ExifTool) -> Callable[[Path, BinaryIO], dict[str, object]]:
    def read(path: Path, handle: BinaryIO) -> dict[str, object]:
        handle.read(1)  # a file that cannot be read has not been inspected
        try:
            return tool.read(path)
        except ValueError as exc:  # a line break in the name cannot be passed to ExifTool
            raise _Skip("file name contains a line break") from exc

    return read


class _Batch:
    """Finished inspections, saved every few files or seconds and however the run ends."""

    def __init__(self, catalog: Catalog) -> None:
        self._catalog = catalog
        self._pending: list[tuple[str, dict[str, object], float, bool]] = []
        self._saved_at = time.monotonic()

    def __enter__(self) -> _Batch:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.save()

    def add(
        self,
        key: str,
        found: ExifFields | AudioFields | VideoFields,
        checked: str,
        version: int,
        *,
        partial: bool = False,
    ) -> None:
        """Queue one extractor's fields; ``checked`` is its version column.

        ``partial`` says that only part of the file was read.
        """
        self._pending.append((key, {**asdict(found), checked: version}, time.time(), partial))

    def save_if_due(self) -> bool:
        due = (
            len(self._pending) >= _SAVE_EVERY_FILES
            or time.monotonic() - self._saved_at >= _SAVE_EVERY_SECONDS
        )
        if due:
            self.save()
        return due

    def save(self) -> None:
        """Replace the queued fields and keep everything else in each row.

        A partial read replaces only what it found.
        """
        for key, changes, read_at, partial in self._pending:
            old = get_metadata(self._catalog, key) or MediaMetadata(key)
            if partial:
                changes = keep_unfound(old, changes)
            row = replace(old, **changes, updated_at=read_at)  # type: ignore[arg-type]
            if (old.gps_lat, old.gps_lon) != (row.gps_lat, row.gps_lon):
                row = replace(row, location=None, geo_checked=0)
            save_metadata(self._catalog, row)
        self._catalog.commit()
        self._pending.clear()
        self._saved_at = time.monotonic()


def _still_answers(tool: ExifTool, executable: str) -> bool:
    """Whether ExifTool itself works. It is asked about its own program file, which exists."""
    try:
        tool.read(Path(executable))
    except ExifToolError:
        return False
    except NoAnswerError:
        pass
    return True


def _stop_unless_answering(tool: ExifTool, executable: str, failures: int) -> None:
    """Called after failures in a row: bad files side by side must not stop every later run."""
    if not _still_answers(tool, executable):
        raise RuntimeError(
            f"exiftool failed on {failures} files in a row and no longer"
            " answers; stopping. Finished files are saved."
        )


def read_local(
    catalog: Catalog,
    plan: MetadataPlan,
    executable: str,
    stats: ReadStats,
    progress: Callable[[int, int], None] | None = None,
) -> None:
    """Read the planned photos and videos with ExifTool and cache what it reports.

    ``stats`` is filled as the run goes, so it is usable even when this raises.
    Finished reads are saved however the run ends.
    """
    max_year = datetime.now(tz=UTC).year + 1
    failures = 0
    with ExifTool(executable) as tool, _Batch(catalog) as batch:
        read = _exif_reader(tool)
        for done, item in enumerate(plan.local, 1):
            for copy in item.copies:
                name = str(copy.store.abspath(copy.rel_path))
                try:
                    try:
                        raw = _read_copy(copy, read)
                    except ExifToolError:
                        raw = _read_copy(copy, read)  # once more, in a fresh process
                except _Skip as exc:
                    stats.errors.append(f"{name}: {exc}")
                except NoAnswerError as exc:
                    stats.errors.append(f"{name}: {exc}")
                    failures = 0
                except ExifToolError as exc:
                    stats.errors.append(f"{name}: {exc}")
                    failures += 1
                    if failures >= _MAX_FAILURES_IN_A_ROW:
                        _stop_unless_answering(tool, executable, failures)
                        failures = 0
                else:
                    failures = 0
                    found = parse_exif(raw, max_year=max_year)
                    batch.add(item.content_key, found, "exif_checked", EXIF_VERSION)
                    stats.read += 1
                    break
            if batch.save_if_due() and progress:
                progress(done, len(plan.local))


def read_music(
    catalog: Catalog,
    plan: MetadataPlan,
    stats: ReadStats,
    progress: Callable[[int, int], None] | None = None,
) -> None:
    """Read the tags of the planned music files and cache them.

    Raises AudioLibraryError; the files finished before it are saved.
    """
    max_year = datetime.now(tz=UTC).year + 1

    def read(_path: Path, handle: BinaryIO) -> AudioFields:
        return read_audio(handle, max_year=max_year)

    with _Batch(catalog) as batch:
        for done, item in enumerate(plan.music, 1):
            for copy in item.copies:
                try:
                    found = _read_copy(copy, read)
                except _Skip as exc:
                    stats.errors.append(f"{copy.store.abspath(copy.rel_path)}: {exc}")
                else:
                    batch.add(item.content_key, found, "audio_checked", AUDIO_VERSION)
                    stats.read += 1
                    break
            if batch.save_if_due() and progress:
                progress(done, len(plan.music))


def classify_names(catalog: Catalog, plan: MetadataPlan, stats: ReadStats) -> None:
    """Classify the planned videos by their names and cache the result.

    Run it after :func:`read_local`: a camera found there makes a home video.
    Raises VideoLibraryError; the videos finished before it are saved.
    """
    max_year = datetime.now(tz=UTC).year + 1
    with _Batch(catalog) as batch:
        for key, paths in plan.names:
            row = get_metadata(catalog, key)
            if row is not None and row.camera:
                found = VideoFields()
            else:
                found = classify_video(paths, max_year=max_year)
            batch.add(key, found, "video_checked", VIDEO_VERSION)
            stats.read += 1
            batch.save_if_due()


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
