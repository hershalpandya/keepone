"""Tell movies and TV episodes from home videos by file name, with guessit if it is installed.

No file is opened.
"""

from __future__ import annotations

import importlib
import re
import signal
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import PurePosixPath

from .metadata import find_extra, valid_release_year
from .metadata_exiftool import clean_text

# Bump when a change here should make `keepone metadata` classify videos again.
VIDEO_VERSION = 1

_PACKAGE = "guessit"
# Without no_user_config guessit reads settings from the home and current folders.
# Without episode_prefer_number it takes SAM_1234.MP4 or 100_0123.MP4 as season 12 or 1.
_OPTIONS = {"no_user_config": True, "episode_prefer_number": True}

_CAMERA_PREFIX = re.compile(
    r"(?:IMG_|VID_|MOV_|MVI_|DSC_|PXL_|GOPR|GX(?=\d)|DJI_|WP_)", re.IGNORECASE | re.ASCII
)
_LEADING_DATE = re.compile(r"(\d{4})(-?)(\d{2})\2(\d{2})(?!\d)", re.ASCII)
# Not tags_auto's pattern: importing tags_auto first runs into its cycle with tags.
_FULL_DATE = re.compile(r"(?<!\d)\d{4}(?:([-_.])\d{2}\1\d{2}|\d{4})(?!\d)", re.ASCII)
# Seconds of processor time for one name; an ordinary one takes about 0.01. guessit lists
# every number between two ends, so "S01-S9999999" would take hours and all memory.
_MAX_SECONDS = 3.0
_SCREEN_RECORDING = re.compile(r"screen[ ._-]*(?:record|capture|cast)", re.IGNORECASE)

# What guessit must find, and how it must be written, for a name to look like a release.
# guessit also takes "web", "cam", "TS", "DVD" or "VHS" as a source, "4K", "1920x1080",
# "1080i" or "1080p60" as a screen size, and "AVC", "MPEG2" or "DivX" as a codec. People
# and camcorders write those on home videos too. A streaming service needs no entry:
# guessit only reports one beside a source or codec.
_RELEASE_MARKERS = {
    "screen_size": r"\d{3,4}p",
    "source": r"blu-?ray|(?:bd|br|dvd|hdtv|web)-?rip|web-?dl|hd-?dvd|hdtv",
    "video_codec": r"[xh][ .]?26[45]|hevc|xvid|av1",
}


class VideoLibraryError(RuntimeError):
    """guessit could not be loaded."""


def video_problem() -> str | None:
    """Why video names cannot be classified, or None. Does not import the package."""
    return "not installed" if find_extra(_PACKAGE) is None else None


@dataclass(frozen=True)
class VideoFields:
    """The Media Metadata that a video's names hold."""

    video_type: str = "home"
    title: str | None = None
    show: str | None = None
    season: int | None = None
    episode: int | None = None
    release_year: int | None = None


def _camera_name(name: str) -> bool:
    if _CAMERA_PREFIX.match(name):
        return True
    match = _LEADING_DATE.match(name)
    if match is None:
        return False
    year, month, day = int(match[1]), int(match[3]), int(match[4])
    try:
        date(year, month, day)
    except ValueError:
        return False
    return 1900 <= year <= 2099


class _TooSlowError(BaseException):
    """Not an Exception, so that no handler inside guessit swallows it."""


@contextmanager
def _time_limit() -> Iterator[None]:
    """Raise _TooSlowError in the block once it has used _MAX_SECONDS.

    Python handles signals in the main thread only, and Windows has no such timer:
    there the block runs without a limit.
    """
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum: int, frame: object) -> None:
        raise _TooSlowError

    previous = signal.signal(signal.SIGPROF, stop)
    try:
        signal.setitimer(signal.ITIMER_PROF, _MAX_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_PROF, 0)
        signal.signal(signal.SIGPROF, previous)


def _int(value: object) -> int | None:
    """A whole number of at most 4 digits: a name can hold one too large for the Catalog."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 9999:
        return value
    return None


def _title(found: Mapping[str, object]) -> str | None:
    title = found.get("title")
    return clean_text(title) if isinstance(title, str) else None


def _tv(found: Mapping[str, object]) -> VideoFields | None:
    show, season = _title(found), _int(found.get("season"))
    if found.get("type") != "episode" or show is None or season is None:
        return None
    episode = found.get("episode")
    if isinstance(episode, list):
        episode = episode[0] if episode else None
    return VideoFields("tv", show=show, season=season, episode=_int(episode))


def _looks_released(name: str, found: Mapping[str, object]) -> bool:
    return any(
        marker in found
        and re.search(rf"(?<![a-z0-9])(?:{text})(?![a-z0-9])", name, re.IGNORECASE | re.ASCII)
        for marker, text in _RELEASE_MARKERS.items()
    )


def _movie(name: str, found: Mapping[str, object], max_year: int) -> VideoFields | None:
    """The single place that decides whether a name is a movie. In doubt it is not.

    A title and a year are not enough, or "Birthday 2015.mp4" would be one: the year
    must be in brackets, or the name must carry a release marker.
    """
    title, year = _title(found), valid_release_year(_int(found.get("year")), max_year)
    if found.get("type") != "movie" or title is None or year is None:
        return None
    # A full date means a recording or a message attachment, not a release name.
    if _FULL_DATE.search(name) or _SCREEN_RECORDING.search(name):
        return None
    if not re.search(rf"[(\[]\s*{year}\s*[)\]]", name) and not _looks_released(name, found):
        return None
    return VideoFields("movie", title=title, release_year=year)


def classify_video(paths: Iterable[str], *, max_year: int) -> VideoFields:
    """Classify one video by the file names of its paths, given in preference order.

    Any camera-like name makes it a home video. Otherwise the first TV episode wins,
    then the first movie.
    """
    names = list(dict.fromkeys(PurePosixPath(path).name for path in paths))
    if any(_camera_name(name) for name in names):
        return VideoFields()
    try:
        library = importlib.import_module(_PACKAGE)
    except Exception as exc:  # third-party code: a broken install can raise anything
        raise VideoLibraryError(f"{_PACKAGE} failed to load: {type(exc).__name__}: {exc}") from exc
    movie: VideoFields | None = None
    for name in names:
        try:
            with _time_limit():
                found = library.guessit(name, dict(_OPTIONS))
            tv = _tv(found)
            if tv is not None:
                return tv
            movie = movie or _movie(name, found, max_year)
        except (Exception, _TooSlowError):  # third-party code: this name is no match
            continue
    return movie or VideoFields()
