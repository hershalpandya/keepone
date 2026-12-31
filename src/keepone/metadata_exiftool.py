"""Read Media Metadata from photo and video files with ExifTool (https://exiftool.org).

One ``exiftool -stay_open`` process serves many local files. Bytes held in memory, such as the
head of a cloud file, go to a one-shot process on stdin and are never written to disk.
ExifTool is only ever asked to read.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO

# Bump when a change here should make `keepone metadata` inspect content again.
EXIF_VERSION = 1

# Older versions can run a file name ending in "|" as a command (CVE-2022-23935)
# or code inside a crafted file (CVE-2021-22204).
MIN_EXIFTOOL = (12, 38)

_VERSION_TIMEOUT = 10.0
_CLOSE_TIMEOUT = 2.0
_MAX_ANSWER = 4 * 1024 * 1024
_MAX_LINE = 64 * 1024

# Read only: never add a write, copy, -struct, -ee, -b or -tagsFromFile option.
_READ_ARGS = (
    "-j",
    "-n",
    # Before 12.88 ExifTool stops at a block over 4 GB, so a long video would look empty.
    "-api",
    "LargeFileSupport=1",
    "-DateTimeOriginal",
    "-CreateDate",
    "-MediaCreateDate",
    "-Make",
    "-Model",
    "-Composite:GPSLatitude",
    "-Composite:GPSLongitude",
    "-Error",
)

_DATE = re.compile(
    r"(\d{4}):(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?",
    re.ASCII,
)

_BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_MAX_TEXT = 200


class ExifToolError(RuntimeError):
    """The process died, timed out or answered nonsense for this file."""


class NoAnswerError(RuntimeError):
    """ExifTool is alive but could not say anything about this file."""


@dataclass(frozen=True)
class ExifToolStatus:
    path: str | None
    version: str | None
    problem: str | None

    @property
    def usable(self) -> bool:
        return self.path is not None and self.problem is None


def find_exiftool() -> ExifToolStatus:
    """Find ``exiftool`` on PATH and check that its version is safe to use."""
    exe = shutil.which("exiftool")
    if exe is None:
        return ExifToolStatus(None, None, "exiftool was not found on PATH")
    exe = os.path.abspath(exe)
    try:
        proc = subprocess.run(
            [exe, "-config", "", "-ver"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_VERSION_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ExifToolStatus(exe, None, "exiftool could not run")
    version = proc.stdout.decode("ascii", errors="replace").strip()
    match = re.fullmatch(r"(\d+)\.(\d+)", version, re.ASCII)
    if proc.returncode != 0 or match is None:
        return ExifToolStatus(exe, None, "exiftool could not run")
    if (int(match[1]), int(match[2])) < MIN_EXIFTOOL:
        need = ".".join(str(part) for part in MIN_EXIFTOOL)
        problem = (
            f"exiftool {version} is not supported: before {need}, a crafted file or file name"
            " can make it run commands"
        )
        return ExifToolStatus(exe, version, problem)
    return ExifToolStatus(exe, version, None)


def _parse_answer(output: bytes) -> dict[str, object]:
    """The tags in ExifTool's JSON answer about one file."""
    if not output.strip():
        raise NoAnswerError("exiftool gave no answer for this file")
    try:
        answer = json.loads(output.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        answer = None
    if not (isinstance(answer, list) and len(answer) == 1 and isinstance(answer[0], dict)):
        raise ExifToolError("exiftool gave an answer that could not be understood")
    # An existing file it cannot open still gets an entry. That says nothing about the content.
    error = str(answer[0].get("Error", ""))
    if error.startswith(("Error opening", "Error reading")):
        raise NoAnswerError(f"exiftool: {clean_text(error)}")
    return answer[0]


def read_buffer(executable: str, data: bytes, *, timeout: float = 60.0) -> dict[str, object]:
    """Return the tags ExifTool reports for content held in memory.

    One process per call, with ``data`` on its stdin.
    """
    try:
        # run() kills the process on a timeout or Ctrl-C, and ignores a broken pipe: ExifTool
        # may answer without reading all of its input.
        proc = subprocess.run(
            [executable, "-config", "", *_READ_ARGS, "-"],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ExifToolError(f"exiftool gave no reply in {timeout:g}s") from None
    except OSError as exc:
        raise ExifToolError(f"exiftool could not run: {exc}") from exc
    if len(proc.stdout) > _MAX_ANSWER:
        raise ExifToolError("exiftool gave an answer that is too long")
    # The exit status is 1 for content with an Error entry, so only silence makes it matter.
    if proc.returncode != 0 and not proc.stdout.strip():
        raise ExifToolError("exiftool stopped unexpectedly")
    return _parse_answer(proc.stdout)


def _pump(stream: IO[bytes], lines: queue.SimpleQueue[bytes]) -> None:
    """Move output lines to a queue so that a read can time out. b"" marks the end."""
    try:
        for line in iter(lambda: stream.readline(_MAX_LINE), b""):
            lines.put(line)
    except (OSError, ValueError):
        pass
    finally:
        lines.put(b"")


class ExifTool:
    """A long-running ExifTool process, started on the first read."""

    def __init__(self, executable: str, *, timeout: float = 60.0) -> None:
        self._executable = executable
        self._timeout = timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.SimpleQueue[bytes] = queue.SimpleQueue()
        self._reader: threading.Thread | None = None
        self._count = 0

    def __enter__(self) -> ExifTool:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def read(self, path: Path) -> dict[str, object]:
        """Return the tags ExifTool reports for one file."""
        name = os.fspath(path)
        # A line starting "-" or "#" would be an option or a comment, and a line break
        # would start another argument.
        if not path.is_absolute() or "\n" in name or "\r" in name:
            raise ValueError(f"need an absolute path without line breaks: {name!r}")
        try:
            output = self._execute(os.fsencode(name))
        except BaseException:
            # Also on Ctrl-C: a half-read answer must not be taken for the next file's.
            self._kill()
            raise
        try:
            return _parse_answer(output)
        except ExifToolError:
            self._kill()
            raise

    def close(self) -> None:
        """Stop the process. Never raises."""
        proc = self._proc
        if proc is None:
            return
        try:
            assert proc.stdin is not None
            proc.stdin.write(b"-stay_open\nFalse\n")
            proc.stdin.close()
            proc.wait(timeout=_CLOSE_TIMEOUT)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        finally:
            self._kill()

    def _start(self) -> subprocess.Popen[bytes]:
        try:
            proc = subprocess.Popen(
                [self._executable, "-config", "", "-stay_open", "True", "-@", "-"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ExifToolError(f"exiftool could not start: {exc}") from exc
        assert proc.stdout is not None
        self._proc = proc
        self._lines = queue.SimpleQueue()
        self._reader = threading.Thread(target=_pump, args=(proc.stdout, self._lines), daemon=True)
        self._reader.start()
        return proc

    def _execute(self, name: bytes) -> bytes:
        proc = self._proc or self._start()
        assert proc.stdin is not None
        self._count += 1
        args = [arg.encode("ascii") for arg in _READ_ARGS]
        args += [name, b"-execute%d" % self._count]
        try:
            proc.stdin.write(b"".join(arg + b"\n" for arg in args))
            proc.stdin.flush()
        except OSError as exc:
            raise ExifToolError("exiftool stopped unexpectedly") from exc
        ready = b"{ready%d}" % self._count
        deadline = time.monotonic() + self._timeout
        output: list[bytes] = []
        size = 0
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise ExifToolError(f"exiftool gave no reply in {self._timeout:g}s") from None
            if not line:
                raise ExifToolError("exiftool stopped unexpectedly")
            if line.rstrip(b"\r\n") == ready:
                return b"".join(output)
            output.append(line)
            size += len(line)
            if size > _MAX_ANSWER:
                raise ExifToolError("exiftool gave an answer that is too long")

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        reader, self._reader = self._reader, None
        if proc is None:
            return
        proc.kill()
        # A process stuck on a failing drive may outlive even this: do not wait for ever.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_CLOSE_TIMEOUT)
        if reader is not None:
            reader.join(timeout=_CLOSE_TIMEOUT)
        # Closing a pipe that the reader is still blocked on would block here too.
        streams = [proc.stdin]
        if reader is None or not reader.is_alive():
            streams.append(proc.stdout)
        for stream in streams:
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


@dataclass(frozen=True)
class ExifFields:
    """The Media Metadata that one ExifTool answer holds."""

    taken_year: int | None = None
    taken_month: int | None = None
    taken_at: str | None = None
    camera: str | None = None
    gps_lat: float | None = None
    gps_lon: float | None = None


def clean_text(value: object) -> str | None:
    """Make text from a file safe to store and print. None when nothing is left."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    text = "".join(
        ch for ch in text if ch not in _BIDI and unicodedata.category(ch) not in ("Cc", "Cs")
    )
    return " ".join(text.split())[:_MAX_TEXT].rstrip() or None


def _taken(raw: Mapping[str, object], max_year: int) -> datetime | None:
    for tag in ("DateTimeOriginal", "CreateDate", "MediaCreateDate"):
        value = raw.get(tag)
        if not isinstance(value, str):
            continue
        match = _DATE.fullmatch(value.strip())
        if match is None:
            continue
        year, month, day, hour, minute, second = (int(part) for part in match.groups())
        try:
            taken = datetime(year, month, day, hour, minute, second)
        except ValueError:  # zero or impossible date
            continue
        if 1970 <= taken.year <= max_year:
            return taken
    return None


def _camera(raw: Mapping[str, object]) -> str | None:
    make, model = clean_text(raw.get("Make")), clean_text(raw.get("Model"))
    if make is None or model is None:
        return model or make
    if model.casefold().split()[0] == make.casefold().split()[0]:
        return model
    return clean_text(f"{make} {model}")


def _degrees(value: object, limit: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number) or abs(number) > limit:
        return None
    return number


def parse_exif(raw: Mapping[str, object], *, max_year: int) -> ExifFields:
    """Take date, camera and GPS from one ExifTool answer, dropping unusable values.

    The date keeps the wall clock as written: any fraction and zone are dropped.
    """
    taken = _taken(raw, max_year)
    lat = _degrees(raw.get("GPSLatitude"), 90)
    lon = _degrees(raw.get("GPSLongitude"), 180)
    if lat is None or lon is None or (lat == 0 and lon == 0):
        lat = lon = None
    return ExifFields(
        taken_year=taken.year if taken else None,
        taken_month=taken.month if taken else None,
        taken_at=taken.isoformat() if taken else None,
        camera=_camera(raw),
        gps_lat=lat,
        gps_lon=lon,
    )
