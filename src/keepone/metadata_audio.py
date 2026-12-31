"""Read music tags from audio files with mutagen (https://mutagen.readthedocs.io).

mutagen is an optional package and is only ever given an open file that it cannot write to.
"""

from __future__ import annotations

import errno
import importlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, BinaryIO

from .metadata import find_extra, valid_release_year
from .metadata_exiftool import clean_text

# Bump when a change here should make `keepone metadata` inspect content again.
AUDIO_VERSION = 1

# Per field, in order of preference: easy and Vorbis names, raw ID3 frames (AIFF, WAV),
# then ASF/WMA.
_ARTIST = ("artist", "TPE1", "Author")
_ALBUM_ARTIST = ("albumartist", "album artist", "album_artist", "TPE2", "WM/AlbumArtist")
_ALBUM = ("album", "TALB", "WM/AlbumTitle")
_DATE = ("date", "year", "TDRC", "WM/Year")
_TRACK = ("tracknumber", "TRCK", "WM/TrackNumber")

_YEAR = re.compile(r"(?<!\d)\d{4}(?!\d)", re.ASCII)
_LEADING_NUMBER = re.compile(r"\d+", re.ASCII)


class AudioLibraryError(RuntimeError):
    """mutagen could not be loaded."""


def audio_problem() -> str | None:
    """Say why audio tags cannot be read, without importing mutagen. None when they can."""
    return "not installed" if find_extra("mutagen") is None else None


@dataclass(frozen=True)
class AudioFields:
    """The Media Metadata that one audio file's tags hold."""

    artist: str | None = None
    album_artist: str | None = None
    album: str | None = None
    music_year: int | None = None
    track: int | None = None


class _ReadOnly:
    """What mutagen sees of a file: no way to write, and the first read failure is kept.

    mutagen swallows or converts an OSError, which would make a failing drive look like
    a file without tags.
    """

    def __init__(self, handle: BinaryIO) -> None:
        self._handle = handle
        self.error: OSError | None = None
        # mutagen scores the file type by its extension too.
        name = getattr(handle, "name", None)
        if isinstance(name, str):
            self.name = name

    def read(self, size: int = -1) -> bytes:
        try:
            return self._handle.read(size)
        except OSError as exc:
            self.error = self.error or exc
            raise

    def seek(self, offset: int, whence: int = 0) -> int:
        try:
            return self._handle.seek(offset, whence)
        except OSError as exc:
            # mutagen probes before the start of short files: that is not a failed read.
            if exc.errno != errno.EINVAL:
                self.error = self.error or exc
            raise

    def tell(self) -> int:
        try:
            return self._handle.tell()
        except OSError as exc:
            self.error = self.error or exc
            raise


def _texts(tags: Any, names: tuple[str, ...]) -> Iterator[str]:
    """Yield the usable values under ``names``, cleaned."""
    for name in names:
        value = tags.get(name)
        if value is None:
            continue
        # An ID3 frame holds its values in .text, an ASF attribute in .value.
        for item in getattr(value, "text", value):
            item = getattr(item, "value", item)
            if isinstance(item, (bytes, bool)):
                continue
            text = clean_text(item)
            if text is not None:
                yield text


def _year(tags: Any, max_year: int) -> int | None:
    for text in _texts(tags, _DATE):
        match = _YEAR.search(text)
        year = valid_release_year(int(match[0]) if match else None, max_year)
        if year is not None:
            return year
    return None


def _track(tags: Any) -> int | None:
    for text in _texts(tags, _TRACK):
        match = _LEADING_NUMBER.match(text)
        if match and len(match[0]) <= 4 and int(match[0]) > 0:
            return int(match[0])
    return None


def read_audio(handle: BinaryIO, *, max_year: int) -> AudioFields:
    """Read the tags of one open audio file. Unreadable content gives empty fields.

    An OSError from ``handle`` is raised, never reported as a file without tags.
    """
    try:
        mutagen = importlib.import_module("mutagen")
    except Exception as exc:
        raise AudioLibraryError(f"mutagen could not be loaded: {exc}") from exc
    source = _ReadOnly(handle)
    found = AudioFields()
    try:
        audio = mutagen.File(source, easy=True)
        tags = None if audio is None else audio.tags
        if tags is not None:
            found = AudioFields(
                artist=next(_texts(tags, _ARTIST), None),
                album_artist=next(_texts(tags, _ALBUM_ARTIST), None),
                album=next(_texts(tags, _ALBUM), None),
                music_year=_year(tags, max_year),
                track=_track(tags),
            )
    except ImportError as exc:  # mutagen.File imports its format modules on first use
        raise AudioLibraryError(f"mutagen could not be loaded: {exc}") from exc
    except Exception:  # hostile bytes can raise anything
        pass
    if source.error is not None:
        raise source.error
    return found
