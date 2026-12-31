"""A stand-in for ExifTool, run as a real subprocess. It only reads.

Supported: ``-config "" -ver``, ``-config "" -stay_open True -@ -`` and
``-config "" OPTIONS -``, which reads one file's content from stdin. Arguments of the
``-stay_open`` form follow ExifTool's argfile rules: one per line, leading whitespace removed,
blank lines and lines starting "#" ignored, a line starting "-" is an option, anything else is
a file.
Any option it does not know, or a read without ``-n``, is a loud failure.

Test media are made by :func:`fake_media` and :func:`fake_movie`. As with the real program, cut
media give an entry without tags. Any other content answers with an ``Error`` entry, and so does
a file that cannot be opened. A file that is not there gets a message on stderr and no JSON
entry. Content from stdin is called "-", and an ``Error`` entry for it makes the exit status 1.

Environment switches (the substrings match against the file path, or against the content
decoded as UTF-8 for stdin):
  FAKE_EXIFTOOL_VERSION=x.yz   version reported (default: 13.68)
  FAKE_EXIFTOOL_CRASH=sub      exit without answering
  FAKE_EXIFTOOL_CRASH_ONCE=f   crash only while marker file f does not exist, then create it
  FAKE_EXIFTOOL_HANG=sub       never answer
  FAKE_EXIFTOOL_GARBAGE=sub    answer with text that is not JSON
  FAKE_EXIFTOOL_LOG=f          append one JSON line per file asked for:
                               {"pid": ..., "file": ..., "args": [options of that command]}
                               and for stdin also "bytes": the number received
"""

from __future__ import annotations

import json
import os
import re
import struct
import sys
import time
from collections.abc import Callable, Iterator, Mapping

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


def fake_media(tags: Mapping[str, object] | None = None, *, size: int = 0) -> bytes:
    """File content that the fake reads ``tags`` from (plain names, e.g. GPSLatitude).

    Zero bytes pad it to at least ``size``.
    """
    return (MAGIC + json.dumps(dict(tags or {})).encode()).ljust(size, b"\0")


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def fake_movie(
    tags: Mapping[str, object] | None = None,
    *,
    mdat: int = 0,
    moov_first: bool = False,
    pad: int = 0,
) -> bytes:
    """An MP4 box structure that the fake reads ``tags`` from, only if its moov is complete.

    ``mdat`` is the size of the media data. ``pad`` adds a "free" box of that many bytes
    to the moov.
    """
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    mvhd = (
        struct.pack(">IIIIIIH10x", 0, 0, 0, 1000, 0, 0x10000, 0x100)
        + matrix
        + struct.pack(">24xI", 1)
    )
    inner = _box(b"mvhd", mvhd) + _box(b"udta", fake_media(tags))
    if pad:
        inner += _box(b"free", bytes(pad))
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isommp42")
    parts = [_box(b"mdat", bytes(mdat)), _box(b"moov", inner)]
    if moov_first:
        parts.reverse()
    return ftyp + b"".join(parts)


def _boxes(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    """The type and payload of each box that is there in full, up to the first that is not."""
    start = 0
    while start + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, start)
        header = 8
        if size == 1 and start + 16 <= len(data):
            size, header = struct.unpack_from(">Q", data, start + 8)[0], 16
        if size < header or start + size > len(data):
            return
        yield kind, data[start + header : start + size]
        start += size


def _media_tags(data: bytes) -> dict[str, object]:
    if data[4:8] == b"ftyp":
        for kind, payload in _boxes(data):
            if kind == b"moov":
                for _, child in _boxes(payload):
                    if child.startswith(MAGIC):
                        return _media_tags(child)
        return {}
    if not data.startswith(MAGIC):
        return {"Error": "File format error" if data else "File is empty"}
    try:
        tags, _ = json.JSONDecoder().raw_decode(data[len(MAGIC) :].decode(errors="replace"))
    except ValueError:  # cut off
        return {}
    return dict(tags)


def _fail(message: str) -> None:
    sys.stderr.write(f"fake exiftool: {message}\n")
    sys.stderr.flush()
    sys.exit(2)


def _answer(source: str, data: bytes, options: list[str]) -> dict[str, object]:
    tags = _media_tags(data)
    # Without -G, -j prints "Composite:GPSLatitude" as plain "GPSLatitude".
    wanted = [option[1:].split(":")[-1] for option in options if option in _TAG_OPTIONS]
    return {"SourceFile": source, **{name: tags[name] for name in wanted if name in tags}}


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
    return _answer(path, data, options)


def _require_json(options: list[str]) -> None:
    if "-j" not in options or "-n" not in options:
        _fail("expected -j and -n")


def _log(record: Mapping[str, object]) -> None:
    log = os.environ.get("FAKE_EXIFTOOL_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"pid": os.getpid(), **record}) + "\n")


def _misbehave(subject: str) -> bool:
    """Act on the failure switches. True when garbage was written in place of an answer."""

    def hit(name: str) -> bool:
        wanted = os.environ.get(f"FAKE_EXIFTOOL_{name}")
        return wanted is not None and wanted != "" and wanted in subject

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
        return True
    return False


def _write(entries: list[dict[str, object]]) -> None:
    text = json.dumps(entries, ensure_ascii=False) + "\n"
    sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))


def _execute(number: str, options: list[str], files: list[str]) -> None:
    if files:
        _require_json(options)
    entries = []
    for path in files:
        _log({"file": path, "args": options})
        if _misbehave(path):
            continue
        entry = _entry(path, options)
        if entry is not None:
            entries.append(entry)
    if entries:
        _write(entries)
    sys.stdout.buffer.write(f"{{ready{number}}}\n".encode())
    sys.stdout.buffer.flush()


def _take_option(arg: str, options: list[str], value: Callable[[], str]) -> None:
    """Add one read option to ``options``. ``value`` gives the argument that follows it."""
    if arg in ("-j", "-n", *_TAG_OPTIONS):
        options.append(arg)
    elif arg == "-api":
        setting = value()
        if setting != "LargeFileSupport=1":
            _fail(f"unknown -api value {setting!r}")
        options += [arg, setting]
    else:
        _fail(f"unknown option {arg!r}")


def _from_stdin(args: list[str]) -> None:
    options: list[str] = []
    rest = iter(args)
    for arg in rest:
        _take_option(arg, options, lambda: next(rest, ""))
    _require_json(options)
    data = sys.stdin.buffer.read()
    _log({"file": "-", "args": options, "bytes": len(data)})
    if _misbehave(data.decode(errors="replace")):
        return
    entry = _answer("-", data, options)
    _write([entry])
    if "Error" in entry:
        sys.exit(1)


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
        elif line.startswith("-"):
            _take_option(line, options, lambda: os.fsdecode(sys.stdin.buffer.readline().strip()))
        else:
            files.append(line)


def main(argv: list[str]) -> None:
    if argv == ["-config", "", "-ver"]:
        print(os.environ.get("FAKE_EXIFTOOL_VERSION", DEFAULT_VERSION))
    elif argv == ["-config", "", "-stay_open", "True", "-@", "-"]:
        _stay_open()
    elif argv[:2] == ["-config", ""] and argv[-1] == "-":
        _from_stdin(argv[2:-1])
    else:
        _fail(f"unknown command line {argv!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
