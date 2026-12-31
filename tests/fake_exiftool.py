"""A stand-in for ExifTool, run as a real subprocess. It only reads.

Supported: ``-config "" -ver`` and ``-config "" -stay_open True -@ -``. Arguments on stdin
follow ExifTool's argfile rules: one per line, leading whitespace removed, blank lines and
lines starting "#" ignored, a line starting "-" is an option, anything else is a file.
Any option it does not know, or a read without ``-n``, is a loud failure.

Test media are files made by :func:`fake_media`. Any other content answers with an
``Error`` entry, and so does a file that cannot be opened. A file that is not there gets a
message on stderr and no JSON entry.

Environment switches (the substrings match against the file path):
  FAKE_EXIFTOOL_VERSION=x.yz   version reported (default: 13.68)
  FAKE_EXIFTOOL_CRASH=sub      exit without answering
  FAKE_EXIFTOOL_CRASH_ONCE=f   crash only while marker file f does not exist, then create it
  FAKE_EXIFTOOL_HANG=sub       never answer
  FAKE_EXIFTOOL_GARBAGE=sub    answer with text that is not JSON
  FAKE_EXIFTOOL_LOG=f          append one JSON line per file asked for:
                               {"pid": ..., "file": ..., "args": [options of that command]}
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Mapping

MAGIC = b"FAKEEXIF"
DEFAULT_VERSION = "13.68"

# File names that an argument file or Perl's open() could mistake for something else.
AWKWARD_NAMES = (
    "-leading-dash.jpg",
    "#leading-hash.jpg",
    "trailing-pipe.jpg |",
    "  leading spaces.jpg",
    "trailing spaces.jpg  ",
    "inner   spaces.jpg",
    "caf\u00e9 \u00fcn\u00efcode \u5199\u771f.jpg",
)

_TAG_OPTIONS = (
    "-DateTimeOriginal",
    "-CreateDate",
    "-MediaCreateDate",
    "-Make",
    "-Model",
    "-Composite:GPSLatitude",
    "-Composite:GPSLongitude",
    "-Error",
)


def fake_media(tags: Mapping[str, object] | None = None) -> bytes:
    """File content that the fake reads ``tags`` from (plain names, e.g. GPSLatitude)."""
    return MAGIC + json.dumps(dict(tags or {})).encode()


def _fail(message: str) -> None:
    sys.stderr.write(f"fake exiftool: {message}\n")
    sys.stderr.flush()
    sys.exit(2)


def _entry(path: str, options: list[str]) -> dict[str, object] | None:
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except PermissionError:
        return {"SourceFile": path, "Error": "Error opening file"}
    except OSError:
        sys.stderr.write(f"Error: File not found - {path}\n")
        sys.stderr.flush()
        return None
    if data.startswith(MAGIC):
        tags = json.loads(data[len(MAGIC) :])
    else:
        tags = {"Error": "File format error" if data else "File is empty"}
    # Without -G, -j prints "Composite:GPSLatitude" as plain "GPSLatitude".
    wanted = [option[1:].split(":")[-1] for option in options if option in _TAG_OPTIONS]
    return {"SourceFile": path, **{name: tags[name] for name in wanted if name in tags}}


def _execute(number: str, options: list[str], files: list[str]) -> None:
    if files and ("-j" not in options or "-n" not in options):
        _fail("expected -j and -n")
    log = os.environ.get("FAKE_EXIFTOOL_LOG")
    entries = []
    for path in files:
        if log:
            with open(log, "a", encoding="utf-8") as handle:
                record = {"pid": os.getpid(), "file": path, "args": options}
                handle.write(json.dumps(record) + "\n")

        def hit(name: str, path: str = path) -> bool:
            wanted = os.environ.get(f"FAKE_EXIFTOOL_{name}")
            return wanted is not None and wanted != "" and wanted in path

        marker = os.environ.get("FAKE_EXIFTOOL_CRASH_ONCE")
        if marker and not os.path.exists(marker):
            open(marker, "w").close()
            os._exit(1)
        if hit("CRASH"):
            os._exit(1)
        if hit("HANG"):
            time.sleep(600)
        if hit("GARBAGE"):
            sys.stdout.buffer.write(b"[{ this is not JSON\n")
            continue
        entry = _entry(path, options)
        if entry is not None:
            entries.append(entry)
    if entries:
        text = json.dumps(entries, ensure_ascii=False) + "\n"
        sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
    sys.stdout.buffer.write(f"{{ready{number}}}\n".encode())
    sys.stdout.buffer.flush()


def _stay_open() -> None:
    options: list[str] = []
    files: list[str] = []
    stopping = False
    for raw in iter(sys.stdin.buffer.readline, b""):
        line = os.fsdecode(raw.rstrip(b"\r\n").lstrip())
        if not line or line.startswith("#"):
            continue
        if stopping:
            if line != "False":
                _fail(f"unknown -stay_open value {line!r}")
            return
        execute = re.fullmatch(r"-execute(\d*)", line)
        if execute:
            _execute(execute[1], options, files)
            options, files = [], []
        elif line == "-stay_open":
            stopping = True
        elif line in ("-j", "-n", *_TAG_OPTIONS):
            options.append(line)
        elif line == "-api":
            value = os.fsdecode(sys.stdin.buffer.readline().strip())
            if value != "LargeFileSupport=1":
                _fail(f"unknown -api value {value!r}")
            options += [line, value]
        elif line.startswith("-"):
            _fail(f"unknown option {line!r}")
        else:
            files.append(line)


def main(argv: list[str]) -> None:
    if argv == ["-config", "", "-ver"]:
        print(os.environ.get("FAKE_EXIFTOOL_VERSION", DEFAULT_VERSION))
    elif argv == ["-config", "", "-stay_open", "True", "-@", "-"]:
        _stay_open()
    else:
        _fail(f"unknown command line {argv!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
