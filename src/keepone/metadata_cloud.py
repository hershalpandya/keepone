"""Read the Media Metadata of content that is only in the cloud, from small parts of it.

A file is read from at most ``HEAD_BYTES`` of its start and, when that can help, a part of
its end, held in memory and never written to disk. Each cloud Store is listed once, when
its first read is due, and a copy is read only while the listing shows the scanned file.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from types import TracebackType

from .catalog import Catalog
from .cloud import duplicate_path_message
from .metadata_audio import AUDIO_VERSION, AudioFields, read_audio
from .metadata_exiftool import (
    EXIF_VERSION,
    ExifTool,
    ExifToolError,
    NoAnswerError,
    parse_exif,
    read_buffer,
)
from .metadata_extract import (
    _MAX_FAILURES_IN_A_ROW,
    Copy,
    PlannedRead,
    ReadStats,
    _Batch,
    _stop_unless_answering,
)
from .metadata_partial import (
    HEAD_BYTES,
    ID3V1_BYTES,
    SILENCE,
    TAIL_BYTES,
    Moov,
    drop_cut_tag,
    join_moov,
    moov_missing,
    tag_is_cut,
)
from .stores import Store, StoreEntry, UnsupportedOperation, create_store
from .tags_auto import classify_kind

_Listing = tuple[Store, Mapping[str, StoreEntry]]


def download_limit(items: Sequence[PlannedRead]) -> int:
    """The most bytes that reading ``items`` can download."""
    return sum(min(item.copies[0].size, HEAD_BYTES + TAIL_BYTES) for item in items)


@dataclass(frozen=True)
class Head:
    """The head of one cloud copy, and where it came from."""

    store: Store
    copy: Copy
    data: bytes

    @property
    def name(self) -> str:
        return self.store.display_path(self.copy.rel_path)


class CloudReader:
    """The cloud Stores of one run. Problems and downloaded bytes go to ``stats``."""

    def __init__(self, items: Sequence[PlannedRead], stats: ReadStats) -> None:
        self.stats = stats
        self._paths: dict[int, list[str]] = {}
        for item in items:
            for copy in item.copies:
                self._paths.setdefault(copy.store.id, []).append(copy.rel_path)
        self._listings: dict[int, _Listing | None] = {}  # None: not to be used
        self._failed_in_a_row: dict[int, int] = {}
        self._open = ExitStack()

    def __enter__(self) -> CloudReader:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._open.__exit__(exc_type, exc, traceback)

    def head(self, item: PlannedRead) -> Head | None:
        """The head of the first copy that is still the scanned file.

        None when there is no such copy, or when reading it failed: no other copy is then
        tried, so that one content is never downloaded twice.
        """
        for copy in item.copies:
            listing = self._listing(copy)
            if listing is None:
                continue
            problem = _changed(listing, copy, item.content_key)
            if problem is None:
                data = self._cat(listing[0], copy, min(copy.size, HEAD_BYTES), HEAD_BYTES)
                return None if data is None else Head(listing[0], copy, data)
            self._report(listing[0], copy, problem)
        return None

    def tail(self, head: Head, length: int) -> bytes | None:
        """The last ``length`` bytes of the copy the head came from. None when that failed."""
        return self._cat(head.store, head.copy, length, length, from_end=True)

    def _listing(self, copy: Copy) -> _Listing | None:
        store_id = copy.store.id
        if store_id not in self._listings:
            self._listings[store_id] = None
            try:
                store = create_store(copy.store)
                listed = self._open.enter_context(store.listed_for_reading(self._paths[store_id]))
            except (OSError, RuntimeError, ValueError, UnsupportedOperation) as exc:
                self.stats.errors.append(f"{copy.store.name}: could not be listed: {exc}")
            else:
                self._listings[store_id] = (store, listed)
        return self._listings[store_id]

    def _report(self, store: Store, copy: Copy, problem: str) -> None:
        self.stats.errors.append(f"{store.display_path(copy.rel_path)}: {problem}")

    def _cat(
        self, store: Store, copy: Copy, expected: int, max_bytes: int, *, from_end: bool = False
    ) -> bytes | None:
        """The ``expected`` number of bytes, or None with the failure reported.

        More than expected means that a file smaller than the part asked for has grown.
        """
        try:
            data = store.read_bytes(copy.rel_path, max_bytes=max_bytes, from_end=from_end)
        except (OSError, RuntimeError, ValueError, UnsupportedOperation) as exc:
            self._report(store, copy, str(exc))
        else:
            self.stats.downloaded += len(data)
            if len(data) == expected:
                self._failed_in_a_row[copy.store.id] = 0
                return data
            self._report(store, copy, f"got {len(data):,} bytes instead of {expected:,}")
        self._count_failure(store, copy)
        return None

    def _count_failure(self, store: Store, copy: Copy) -> None:
        """Stop using a Store that no longer answers, so each file does not fail in turn."""
        failures = self._failed_in_a_row.get(copy.store.id, 0) + 1
        self._failed_in_a_row[copy.store.id] = failures % _MAX_FAILURES_IN_A_ROW
        if failures < _MAX_FAILURES_IN_A_ROW or _is_available(store):
            return
        self._listings[copy.store.id] = None
        self.stats.errors.append(
            f"{copy.store.name}: stopped answering; nothing more is read from it in this run"
        )


def _is_available(store: Store) -> bool:
    try:
        return store.is_available()
    except (OSError, RuntimeError):
        return False


def _changed(listing: _Listing, copy: Copy, content_key: str) -> str | None:
    """Why the listed file cannot stand for the scanned one. None when it can."""
    store, listed = listing
    if store.is_duplicate(copy.rel_path):
        return duplicate_path_message(copy.rel_path)
    entry = listed.get(copy.rel_path)
    if entry is None:
        return "not found, rescan this store"
    kind, _, digest = content_key.partition(":")
    now = entry.hashes.get(kind)
    if now is None:
        # Weaker than a hash: a file replaced with the same size and time goes unnoticed.
        # A missing hash is never a match by hash.
        same_time = entry.mtime is not None and entry.mtime == copy.mtime
        same = entry.size == copy.size and same_time
    else:
        same = entry.size == copy.size and now == digest
    return None if same else "changed since scan, rescan this store"


def _with_moov(cloud: CloudReader, head: Head) -> tuple[bytes, bool] | None:
    """The bytes to parse, and whether they hold the ``moov`` of a file that has one.

    None when the tail was needed and could not be read.
    """
    data, size = head.data, head.copy.size
    if classify_kind(PurePosixPath(head.copy.rel_path).name) == "photo":
        return data, True  # HEIC photos are built from the same boxes, but have no moov
    need = moov_missing(data, size)
    if need is Moov.HEAD_IS_ENOUGH:
        return data, True
    if need is Moov.READ_TAIL:
        tail = cloud.tail(head, min(TAIL_BYTES, size - len(data)))
        if tail is None:
            return None
        joined = join_moov(data, tail, size)
        if joined is not None:
            return joined, True
    return data, False  # some files carry a camera outside moov


def _ask(executable: str, data: bytes) -> dict[str, object]:
    try:
        return read_buffer(executable, data)
    except ExifToolError:
        return read_buffer(executable, data)  # once more, without downloading again


def read_cloud(
    catalog: Catalog,
    items: Sequence[PlannedRead],
    cloud: CloudReader,
    executable: str,
    progress: Callable[[int, int], None] | None = None,
) -> None:
    """Read cloud photos and videos with ExifTool and cache what it reports.

    Finished reads are saved however the run ends.
    """
    stats = cloud.stats
    max_year = datetime.now(tz=UTC).year + 1
    failures = 0
    with _Batch(catalog) as batch:
        for done, item in enumerate(items, 1):
            head = cloud.head(item)
            content = None if head is None else _with_moov(cloud, head)
            if head is not None and content is not None:
                data, fits = content
                try:
                    raw = _ask(executable, data)
                except NoAnswerError as exc:
                    stats.errors.append(f"{head.name}: {exc}")
                    failures = 0
                except ExifToolError as exc:
                    stats.errors.append(f"{head.name}: {exc}")
                    failures += 1
                    if failures >= _MAX_FAILURES_IN_A_ROW:
                        with ExifTool(executable) as tool:
                            _stop_unless_answering(tool, executable, failures)
                        failures = 0
                else:
                    failures = 0
                    fields = parse_exif(raw, max_year=max_year)
                    batch.add(item.content_key, fields, "exif_checked", EXIF_VERSION, partial=True)
                    stats.read += 1
                    stats.unfit += not fits
            if batch.save_if_due() and progress:
                progress(done, len(items))


class _Named(io.BytesIO):
    """A file in memory with a name: mutagen also scores the file type by its extension."""

    def __init__(self, data: bytes, name: str) -> None:
        super().__init__(data)
        self.name = name


def _music_fields(
    cloud: CloudReader, head: Head, max_year: int
) -> tuple[AudioFields, bool] | None:
    """The tags of one cloud file, and whether they were within reach.

    None when a needed tail could not be read.
    """
    name = PurePosixPath(head.copy.rel_path).name
    is_mp3 = name.lower().endswith(".mp3")

    def parse(data: bytes) -> AudioFields:
        return read_audio(_Named(data, name), max_year=max_year)

    larger = head.copy.size > len(head.data)
    if larger and tag_is_cut(head.data):
        repaired = drop_cut_tag(head.data)
        fields = AudioFields() if repaired is None else parse(repaired)
        # No fall back to ID3v1 here: it cuts names at 30 characters.
        return (fields, True) if fields.artist and fields.album else (AudioFields(), False)
    content = _with_moov(cloud, head)
    if content is None:
        return None
    data, fits = content
    # Not after a tail was read for a moov, in an M4A file named .mp3: one tail is the limit.
    only_head = larger and fits and data is head.data
    # The tag can end so late that no whole MPEG frame follows. Only for MP3: in a FLAC file with
    # an ID3 tag in front, a cut album name would run on into the added bytes.
    if only_head and is_mp3 and data.startswith(b"ID3"):
        data += SILENCE
    fields = parse(data)
    if only_head and is_mp3 and fields == AudioFields():
        tail = cloud.tail(head, min(ID3V1_BYTES, head.copy.size - len(head.data)))
        if tail is None:
            return None
        fields = parse(data + tail)
    # WAV and AIFF can hold their tags after the sound, FLAC behind an ID3 tag that says nothing.
    may_be_later = data.startswith((b"RIFF", b"FORM")) or (data.startswith(b"ID3") and not is_mp3)
    if larger and fields == AudioFields() and may_be_later:
        fits = False
    return fields, fits


def read_cloud_music(
    catalog: Catalog,
    items: Sequence[PlannedRead],
    cloud: CloudReader,
    progress: Callable[[int, int], None] | None = None,
) -> None:
    """Read the tags of cloud music files and cache them.

    Raises AudioLibraryError; the files finished before it are saved.
    """
    max_year = datetime.now(tz=UTC).year + 1
    read_audio(io.BytesIO(), max_year=max_year)  # a broken mutagen must cause no traffic
    with _Batch(catalog) as batch:
        for done, item in enumerate(items, 1):
            head = cloud.head(item)
            result = None if head is None else _music_fields(cloud, head, max_year)
            if result is not None:
                fields, fits = result
                batch.add(item.content_key, fields, "audio_checked", AUDIO_VERSION, partial=True)
                cloud.stats.read += 1
                cloud.stats.unfit += not fits
            if batch.save_if_due() and progress:
                progress(done, len(items))
