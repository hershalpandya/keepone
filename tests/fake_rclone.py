"""A tiny stand-in for rclone used by the tests. Remotes are plain folders.

Behaviour switches (environment variables):
  FAKE_RCLONE_CORRUPT=substr      flip one byte of every copied file whose path contains substr
  FAKE_RCLONE_FAIL_AFTER=N        copy only N files, then exit 8 (like an interrupted transfer)
  FAKE_RCLONE_MKDIR_FAIL=1        every `mkdir` fails
  FAKE_RCLONE_RMDIR_FAIL=1        every `rmdir` fails
  FAKE_RCLONE_FREE=bytes          free space reported by `about`
  FAKE_RCLONE_MISSING_FILE_RC=N   return exit code N for missing paths on `lsjson`, `lsjson --stat`,
                                  and `cat` when the target's parent directory exists (default: 3,
                                  matching real rclone v1.76.1 local backend)
  FAKE_RCLONE_GDOCS=a,b           comma-separated substrings/rel paths treated as Google Docs
                                  (emit Size -1 and Hashes {})
  FAKE_RCLONE_OMIT_EMPTY_HASHES=1 when truthy (1/true/yes), omit Hashes for 0-byte files even when
                                  --hash is passed (default: off, matching local backend)
  FAKE_RCLONE_TIME_TRUNC=unit     truncate ModTime precision: s/second, ms/millisecond,
                                  us/microsecond, ns/nanosecond (default: ns)
  FAKE_RCLONE_DUPLICATES=a,b      comma-separated rel paths emitted twice in list `lsjson` modes
                                  (not `--stat`) sharing the same Path
  FAKE_RCLONE_CHECK_ERROR=a,b     comma-separated substrings producing `! <rel>` in `check`
  FAKE_RCLONE_CAT_FAIL=substr     `cat` of a path containing substr writes half of the bytes it
                                  would have served, prints an error and exits 1
  FAKE_RCLONE_CAT_SHORT=substr    like CAT_FAIL, but exits 0 and prints no error
  FAKE_RCLONE_SERVED_LOG=file     `cat` appends one JSON line per file it prints:
                                  {"path": the file's path, "bytes": bytes really written}

Marker files (in a remote folder or any parent; all `.fake-rclone-*` files are hidden from
listings):
  .fake-rclone-hashes             comma-separated hash types that "provider" reports, e.g.
                                  "quickxor" for OneDrive. Default: md5,sha1,sha256 (Google Drive).
  .fake-rclone-gdocs              one relative path per line treated as Google Docs
  .fake-rclone-duplicates         one relative path per line emitted twice in list `lsjson` modes
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import shutil
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
from keepone.quickxor import QuickXorHash  # noqa: E402

MARKER_PREFIX = ".fake-rclone-"
MARKER = ".fake-rclone-hashes"
GDOCS_MARKER = ".fake-rclone-gdocs"
DUPLICATES_MARKER = ".fake-rclone-duplicates"

_VALUE_OPTIONS = frozenset(
    {
        "--files-from-raw",
        "--combined",
        "--stats",
        "--max-transfer",
        "--cutoff-mode",
        "--max-depth",
        "--head",
        "--tail",
        "--retries",
        "--transfers",
    }
)

_TIME_TRUNC_DIGITS = {
    "s": 0,
    "second": 0,
    "ms": 3,
    "millisecond": 3,
    "us": 6,
    "microsecond": 6,
    "ns": 9,
    "nanosecond": 9,
}

_TRUTHY = frozenset({"1", "true", "yes"})


class _TransferStopped(Exception):
    """Raised to abort copy/copyto cleanly with exit code 8."""


@dataclass
class _State:
    copied: int = 0
    transferred_bytes: int = 0


def byte_size(spec: str) -> int:
    """rclone sizes: a plain number, or a number with a binary K/M/G suffix."""
    unit = {"K": 1024, "M": 1024**2, "G": 1024**3}.get(spec[-1:].upper())
    return int(float(spec[:-1]) * unit) if unit else int(spec)


def _is_marker(name: str) -> bool:
    return name.startswith(MARKER_PREFIX)


def _is_truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in _TRUTHY


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [tok.strip() for tok in value.split(",") if tok.strip()]


def _format_modtime(mtime_ns: int, trunc: str = "ns") -> str:
    key = trunc.strip().lower()
    if key not in _TIME_TRUNC_DIGITS:
        raise ValueError(f"invalid FAKE_RCLONE_TIME_TRUNC value: {trunc!r}")
    digits = _TIME_TRUNC_DIGITS[key]
    sec, rem_ns = divmod(mtime_ns, 1_000_000_000)
    base = datetime.fromtimestamp(sec, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    if digits == 0:
        return f"{base}Z"
    frac = f"{rem_ns:09d}"[:digits].rstrip("0")
    return f"{base}.{frac}Z" if frac else f"{base}Z"


def _mime_type(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _missing_rc(path: Path, env: Mapping[str, str], default: int = 3) -> int:
    override = env.get("FAKE_RCLONE_MISSING_FILE_RC")
    if override is not None and override.strip() and path.parent.is_dir():
        return int(override.strip())
    return default


def _marker_entries(root: Path, marker_name: str) -> tuple[Path | None, set[str]]:
    for p in [root, *root.parents]:
        m = p / marker_name
        if m.is_file():
            lines = {
                line.strip()
                for line in m.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }
            return p, lines
    return None, set()


def _matches_marker_rel(
    rel: str,
    path: Path,
    marker_dir: Path | None,
    marker_lines: set[str],
) -> bool:
    if rel in marker_lines:
        return True
    if marker_dir is not None:
        try:
            if path.relative_to(marker_dir).as_posix() in marker_lines:
                return True
        except ValueError:
            pass
    return False


def _is_gdoc(
    rel: str,
    path: Path,
    marker_dir: Path | None,
    marker_lines: set[str],
    env_tokens: list[str],
) -> bool:
    if _matches_marker_rel(rel, path, marker_dir, marker_lines):
        return True
    return any(tok in rel for tok in env_tokens)


def _is_duplicate(
    rel: str,
    path: Path,
    marker_dir: Path | None,
    marker_lines: set[str],
    env_set: set[str],
) -> bool:
    if rel in env_set:
        return True
    return _matches_marker_rel(rel, path, marker_dir, marker_lines)


def hash_types(root: Path) -> list[str]:
    for p in [root, *root.parents]:
        m = p / MARKER
        if m.exists():
            return [t.strip() for t in m.read_text(encoding="utf-8").split(",") if t.strip()]
    return ["md5", "sha1", "sha256"]


def file_hashes(path: Path, types: list[str]) -> dict[str, str]:
    data = path.read_bytes()
    out: dict[str, str] = {}
    for t in types:
        if t == "quickxor":
            out[t] = QuickXorHash(data).hexdigest()
        else:
            out[t] = hashlib.new(t, data).hexdigest()
    return out


def walk(root: Path) -> Iterator[tuple[str, Path]]:
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if _is_marker(f):
                continue
            p = Path(dirpath) / f
            yield p.relative_to(root).as_posix(), p


def opt(args: list[str], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


def positional(args: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("--"):
            if a in _VALUE_OPTIONS:
                skip = True
            continue
        if a.startswith("-"):
            continue
        out.append(a)
    return out


def _write_text(stream: IO[bytes], text: str) -> None:
    stream.write(text.encode("utf-8"))
    stream.flush()


def _make_file_entry(
    rel: str,
    path: Path,
    types: list[str],
    *,
    want_hash: bool,
    no_mimetype: bool,
    no_modtime: bool,
    time_trunc: str,
    omit_empty_hashes: bool,
    is_gdoc: bool,
) -> dict[str, object]:
    st = path.stat()
    entry: dict[str, object] = {
        "Path": rel,
        "Name": path.name,
        "Size": -1 if is_gdoc else st.st_size,
        "IsDir": False,
    }
    if not no_mimetype:
        entry["MimeType"] = _mime_type(path)
    if not no_modtime:
        entry["ModTime"] = _format_modtime(st.st_mtime_ns, time_trunc)
    if want_hash:
        if is_gdoc:
            entry["Hashes"] = {}
        elif not (omit_empty_hashes and st.st_size == 0):
            entry["Hashes"] = file_hashes(path, types)
    return entry


def _make_dir_entry(
    rel: str,
    name: str,
    path: Path,
    *,
    no_mimetype: bool,
    no_modtime: bool,
    time_trunc: str,
) -> dict[str, object]:
    st = path.stat()
    entry: dict[str, object] = {
        "Path": rel,
        "Name": name,
        "Size": -1,
        "IsDir": True,
    }
    if not no_mimetype:
        entry["MimeType"] = "inode/directory"
    if not no_modtime:
        entry["ModTime"] = _format_modtime(st.st_mtime_ns, time_trunc)
    return entry


def copy_one(
    src: Path,
    dst: Path,
    ignore_existing: bool,
    *,
    state: _State,
    env: Mapping[str, str],
    max_bytes: int | None = None,
) -> None:
    if dst.exists() and (ignore_existing or dst.read_bytes() == src.read_bytes()):
        return
    if max_bytes is not None and state.transferred_bytes >= max_bytes:
        raise _TransferStopped()
    limit = env.get("FAKE_RCLONE_FAIL_AFTER")
    if limit is not None and state.copied >= int(limit):
        raise _TransferStopped()
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    state.copied += 1
    state.transferred_bytes += dst.stat().st_size
    bad = env.get("FAKE_RCLONE_CORRUPT")
    if bad and bad in str(dst):
        data = bytearray(dst.read_bytes())
        if data:
            data[len(data) // 2] ^= 0xFF
            dst.write_bytes(bytes(data))


def run_main(
    argv: list[str],
    *,
    env: Mapping[str, str] | None = None,
    stdin: IO[bytes] | None = None,
    stdout: IO[bytes] | None = None,
    stderr: IO[bytes] | None = None,
) -> int:
    del stdin
    active_env = os.environ if env is None else env
    out_stream = sys.stdout.buffer if stdout is None else stdout
    err_stream = sys.stderr.buffer if stderr is None else stderr

    cmd, args = argv[0], argv[1:]
    pos = positional(args)
    state = _State()

    if cmd == "lsjson":
        root = Path(pos[0])
        if not root.exists():
            _write_text(err_stream, f"directory not found: {root}\n")
            return _missing_rc(root, active_env, default=3)

        want_hash = "--hash" in args
        no_mimetype = "--no-mimetype" in args
        no_modtime = "--no-modtime" in args
        time_trunc = active_env.get("FAKE_RCLONE_TIME_TRUNC", "ns")
        omit_empty_hashes = _is_truthy(active_env.get("FAKE_RCLONE_OMIT_EMPTY_HASHES"))
        gdoc_tokens = _split_csv(active_env.get("FAKE_RCLONE_GDOCS"))
        dup_env = set(_split_csv(active_env.get("FAKE_RCLONE_DUPLICATES")))
        marker_root = root.parent if root.is_file() else root
        gdoc_dir, gdoc_lines = _marker_entries(marker_root, GDOCS_MARKER)
        dup_dir, dup_lines = _marker_entries(marker_root, DUPLICATES_MARKER)

        if "--stat" in args:
            if root.is_dir():
                entry = _make_dir_entry(
                    "",
                    "",
                    root,
                    no_mimetype=no_mimetype,
                    no_modtime=no_modtime,
                    time_trunc=time_trunc,
                )
            else:
                types = hash_types(root.parent)
                entry = _make_file_entry(
                    root.name,
                    root,
                    types,
                    want_hash=want_hash,
                    no_mimetype=no_mimetype,
                    no_modtime=no_modtime,
                    time_trunc=time_trunc,
                    omit_empty_hashes=omit_empty_hashes,
                    is_gdoc=_is_gdoc(root.name, root, gdoc_dir, gdoc_lines, gdoc_tokens),
                )
            _write_text(out_stream, json.dumps(entry) + "\n")
            return 0

        lines: list[str] = []

        def emit_file(rel: str, path: Path, types: list[str]) -> None:
            entry = _make_file_entry(
                rel,
                path,
                types,
                want_hash=want_hash,
                no_mimetype=no_mimetype,
                no_modtime=no_modtime,
                time_trunc=time_trunc,
                omit_empty_hashes=omit_empty_hashes,
                is_gdoc=_is_gdoc(rel, path, gdoc_dir, gdoc_lines, gdoc_tokens),
            )
            if _is_duplicate(rel, path, dup_dir, dup_lines, dup_env):
                for idx in (1, 2):
                    dup_entry = dict(entry)
                    dup_entry["ID"] = f"fake-dup-{idx}"
                    lines.append(json.dumps(dup_entry))
            else:
                lines.append(json.dumps(entry))

        if root.is_file():
            emit_file(root.name, root, hash_types(root.parent))
        elif opt(args, "--max-depth") == "1":
            types = hash_types(root)
            files_only = "--files-only" in args
            for p in sorted(root.iterdir()):
                if _is_marker(p.name):
                    continue
                if p.is_dir():
                    if files_only:
                        continue
                    lines.append(
                        json.dumps(
                            _make_dir_entry(
                                p.name,
                                p.name,
                                p,
                                no_mimetype=no_mimetype,
                                no_modtime=no_modtime,
                                time_trunc=time_trunc,
                            )
                        )
                    )
                else:
                    emit_file(p.name, p, types)
        else:
            types = hash_types(root)
            files_only = "--files-only" in args
            entries: list[tuple[str, bool, Path]] = []
            for dirpath, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if not _is_marker(d)]
                if not files_only:
                    for d in dirs:
                        dp = Path(dirpath) / d
                        entries.append((dp.relative_to(root).as_posix(), True, dp))
                for f in files:
                    if _is_marker(f):
                        continue
                    fp = Path(dirpath) / f
                    entries.append((fp.relative_to(root).as_posix(), False, fp))
            for rel, is_dir, p in sorted(entries, key=lambda item: item[0]):
                if is_dir:
                    lines.append(
                        json.dumps(
                            _make_dir_entry(
                                rel,
                                p.name,
                                p,
                                no_mimetype=no_mimetype,
                                no_modtime=no_modtime,
                                time_trunc=time_trunc,
                            )
                        )
                    )
                else:
                    emit_file(rel, p, types)

        _write_text(out_stream, "[\n" + ",\n".join(lines) + "\n]\n")
        return 0

    if cmd == "moveto":
        src, dst = Path(pos[0]), Path(pos[1])
        if not src.exists():
            _write_text(err_stream, f"no such file or directory: {src}\n")
            return 1
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return 0

    if cmd == "copy":
        src, dst = Path(pos[0]), Path(pos[1])
        listing = opt(args, "--files-from-raw")
        max_spec = opt(args, "--max-transfer")
        max_bytes = byte_size(max_spec) if max_spec else None
        rels = (
            Path(listing).read_text(encoding="utf-8").splitlines()
            if listing
            else [r for r, _ in sorted(walk(src))]
        )
        try:
            for rel in rels:
                if rel:
                    copy_one(
                        src / rel,
                        dst / rel,
                        "--ignore-existing" in args,
                        state=state,
                        env=active_env,
                        max_bytes=max_bytes,
                    )
        except _TransferStopped:
            return 8
        return 0

    if cmd == "copyto":
        max_spec = opt(args, "--max-transfer")
        max_bytes = byte_size(max_spec) if max_spec else None
        try:
            copy_one(
                Path(pos[0]),
                Path(pos[1]),
                "--ignore-existing" in args,
                state=state,
                env=active_env,
                max_bytes=max_bytes,
            )
        except _TransferStopped:
            return 8
        return 0

    if cmd == "check":
        src, dst = Path(pos[0]), Path(pos[1])
        listing = opt(args, "--files-from-raw")
        combined = opt(args, "--combined")
        one_way = "--one-way" in args
        error_tokens = _split_csv(active_env.get("FAKE_RCLONE_CHECK_ERROR"))
        src_rels = (
            [line for line in Path(listing).read_text(encoding="utf-8").splitlines() if line]
            if listing
            else [r for r, _ in sorted(walk(src))]
        )
        out: list[str] = []
        for rel in src_rels:
            src_p = src / rel
            dst_p = dst / rel
            if any(tok in rel for tok in error_tokens):
                out.append(f"! {rel}")
            elif not src_p.exists():
                if dst_p.exists() and not one_way:
                    out.append(f"- {rel}")
                elif not dst_p.exists():
                    out.append(f"! {rel}")
            elif not dst_p.exists():
                out.append(f"+ {rel}")
            elif src_p.read_bytes() == dst_p.read_bytes():
                out.append(f"= {rel}")
            else:
                out.append(f"* {rel}")
        if not one_way:
            src_set = set(src_rels)
            dst_rels = {r for r, _ in walk(dst)}
            for rel in sorted(dst_rels - src_set):
                if any(tok in rel for tok in error_tokens):
                    out.append(f"! {rel}")
                else:
                    out.append(f"- {rel}")
        if combined is not None:
            Path(combined).write_text("\n".join(out) + ("\n" if out else ""), encoding="utf-8")
        has_diff = any(line[:1] in {"+", "-", "*", "!"} for line in out)
        return 1 if has_diff else 0

    if cmd == "cat":
        path = Path(pos[0])
        if not path.exists():
            _write_text(err_stream, f"object not found: {path}\n")
            return _missing_rc(path, active_env, default=3)
        # Like real rclone: a folder prints every file below it, --head/--tail limit each file
        # separately, and 0 means no limit. Real rclone's order across folders is not fixed.
        head = int(opt(args, "--head") or 0)
        tail = int(opt(args, "--tail") or 0)
        fail = active_env.get("FAKE_RCLONE_CAT_FAIL")
        short = active_env.get("FAKE_RCLONE_CAT_SHORT")
        log = active_env.get("FAKE_RCLONE_SERVED_LOG")
        rc = 0
        for file in [p for _, p in sorted(walk(path))] if path.is_dir() else [path]:
            name = str(file) if path.is_dir() else pos[0]
            data = file.read_bytes()
            if head > 0:
                data = data[:head]
            if tail > 0:
                data = data[-tail:]
            failing = bool(fail and fail in name)
            if failing or (short and short in name):
                data = data[: len(data) // 2]
            out_stream.write(data)
            if log:
                with open(log, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"path": name, "bytes": len(data)}) + "\n")
            if failing:
                _write_text(err_stream, f"cat failed (simulated): {name}\n")
                rc = 1
        out_stream.flush()
        return rc

    if cmd == "mkdir":
        target = Path(pos[0])
        if active_env.get("FAKE_RCLONE_MKDIR_FAIL"):
            _write_text(err_stream, f"mkdir failed (simulated): {target}\n")
            return 1
        target.mkdir(parents=True, exist_ok=True)
        return 0

    if cmd == "rmdir":
        root = Path(pos[0])
        if not root.exists():
            _write_text(err_stream, f"no such file or directory: {root}\n")
            return 1
        if not root.is_dir():
            _write_text(err_stream, f"not a directory: {root}\n")
            return 1
        if active_env.get("FAKE_RCLONE_RMDIR_FAIL") or any(root.iterdir()):
            _write_text(err_stream, f"directory not empty: {root}\n")
            return 1
        root.rmdir()
        return 0

    if cmd == "about":
        root = Path(pos[0])
        free = int(active_env.get("FAKE_RCLONE_FREE", shutil.disk_usage(root).free))
        _write_text(out_stream, json.dumps({"total": free * 2, "used": free, "free": free}) + "\n")
        return 0

    _write_text(err_stream, f"fake rclone: unsupported command {cmd}\n")
    return 2


def main(argv: list[str]) -> int:
    return run_main(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
