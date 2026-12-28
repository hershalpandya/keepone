"""A tiny stand-in for rclone used by the tests. Remotes are plain folders.

Behaviour switches (environment variables):
  FAKE_RCLONE_CORRUPT=substr   flip one byte of every copied file whose path contains substr
  FAKE_RCLONE_FAIL_AFTER=N     copy only N files, then exit 8 (like an interrupted transfer)
  FAKE_RCLONE_RMDIR_FAIL=1     every `rmdir` fails
  FAKE_RCLONE_FREE=bytes       free space reported by `about`
A file named .fake-rclone-hashes in a remote folder (or a parent) lists which
hash types that "provider" reports, e.g. "quickxor" for OneDrive. Default:
md5,sha1,sha256 (like Google Drive).
"""

import hashlib
import json
import os
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from keepone.quickxor import QuickXorHash  # noqa: E402

MARKER = ".fake-rclone-hashes"


def byte_size(spec: str) -> int:
    """rclone sizes: a plain number, or a number with a binary K/M/G suffix."""
    unit = {"K": 1024, "M": 1024**2, "G": 1024**3}.get(spec[-1:].upper())
    return int(float(spec[:-1]) * unit) if unit else int(spec)


copied = 0
transferred_bytes = 0


def hash_types(root: Path) -> list[str]:
    for p in [root, *root.parents]:
        m = p / MARKER
        if m.exists():
            return [t.strip() for t in m.read_text().split(",") if t.strip()]
    return ["md5", "sha1", "sha256"]


def file_hashes(path: Path, types: list[str]) -> dict:
    data = path.read_bytes()
    out = {}
    for t in types:
        if t == "quickxor":
            out[t] = QuickXorHash(data).hexdigest()
        else:
            out[t] = hashlib.new(t, data).hexdigest()
    return out


def walk(root: Path):
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if f == MARKER:
                continue
            p = Path(dirpath) / f
            yield p.relative_to(root).as_posix(), p


def opt(args, name):
    return args[args.index(name) + 1] if name in args else None


def positional(args):
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("--"):
            if a in (
                "--files-from-raw",
                "--combined",
                "--stats",
                "--max-transfer",
                "--cutoff-mode",
                "--max-depth",
                "--head",
                "--retries",
            ):
                skip = True
            continue
        if a.startswith("-"):
            continue
        out.append(a)
    return out


def copy_one(src: Path, dst: Path, ignore_existing: bool, max_bytes: int | None = None) -> None:
    global copied, transferred_bytes
    if dst.exists() and (ignore_existing or dst.read_bytes() == src.read_bytes()):
        return
    if max_bytes is not None and transferred_bytes >= max_bytes:
        return
    limit = os.environ.get("FAKE_RCLONE_FAIL_AFTER")
    if limit is not None and copied >= int(limit):
        sys.exit(8)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    copied += 1
    transferred_bytes += dst.stat().st_size
    bad = os.environ.get("FAKE_RCLONE_CORRUPT")
    if bad and bad in str(dst):
        data = bytearray(dst.read_bytes())
        if data:
            data[len(data) // 2] ^= 0xFF
            dst.write_bytes(bytes(data))


def main(argv):
    cmd, args = argv[0], argv[1:]
    pos = positional(args)
    if cmd == "lsjson":
        root = Path(pos[0])
        if not root.exists():
            print(f"directory not found: {root}", file=sys.stderr)
            return 3
        want_hash = "--hash" in args
        if "--stat" in args:
            st = root.stat()
            if root.is_dir():
                entry = {
                    "Path": root.name,
                    "Name": root.name,
                    "Size": -1,
                    "IsDir": True,
                    "ModTime": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
                }
            else:
                entry = {
                    "Path": root.name,
                    "Name": root.name,
                    "Size": st.st_size,
                    "IsDir": False,
                    "ModTime": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
                }
                if want_hash:
                    entry["Hashes"] = file_hashes(root, hash_types(root.parent))
            print(json.dumps(entry))
            return 0
        print("[")
        lines = []
        if root.is_file():
            types = hash_types(root.parent)
            st = root.stat()
            entry = {
                "Path": root.name, "Name": root.name, "Size": st.st_size, "IsDir": False,
                "ModTime": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
            }
            if want_hash:
                entry["Hashes"] = file_hashes(root, types)
            lines.append(json.dumps(entry))
        elif opt(args, "--max-depth") == "1":
            types = hash_types(root)
            for p in sorted(root.iterdir()):
                if p.name == MARKER:
                    continue
                st = p.stat()
                if p.is_dir():
                    lines.append(json.dumps({
                        "Path": p.name, "Name": p.name, "Size": -1, "IsDir": True,
                        "ModTime": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
                    }))
                else:
                    entry = {
                        "Path": p.name, "Name": p.name, "Size": st.st_size, "IsDir": False,
                        "ModTime": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
                    }
                    if want_hash:
                        entry["Hashes"] = file_hashes(p, types)
                    lines.append(json.dumps(entry))
        else:
            types = hash_types(root)
            for rel, p in sorted(walk(root)):
                st = p.stat()
                entry = {
                    "Path": rel, "Name": p.name, "Size": st.st_size, "IsDir": False,
                    "ModTime": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
                }
                if want_hash:
                    entry["Hashes"] = file_hashes(p, types)
                lines.append(json.dumps(entry))
        print(",\n".join(lines))
        print("]")
    elif cmd == "moveto":
        src, dst = Path(pos[0]), Path(pos[1])
        if not src.exists():
            print(f"file not found: {src}", file=sys.stderr)
            return 3
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    elif cmd == "copy":
        src, dst = Path(pos[0]), Path(pos[1])
        listing = opt(args, "--files-from-raw")
        max_spec = opt(args, "--max-transfer")
        max_bytes = byte_size(max_spec) if max_spec else None
        rels = Path(listing).read_text().splitlines() if listing else [r for r, _ in walk(src)]
        for rel in rels:
            if rel:
                copy_one(src / rel, dst / rel, "--ignore-existing" in args, max_bytes=max_bytes)
    elif cmd == "copyto":
        max_spec = opt(args, "--max-transfer")
        max_bytes = byte_size(max_spec) if max_spec else None
        copy_one(Path(pos[0]), Path(pos[1]), "--ignore-existing" in args, max_bytes=max_bytes)
    elif cmd == "check":
        src, dst = Path(pos[0]), Path(pos[1])
        rels = Path(opt(args, "--files-from-raw")).read_text().splitlines()
        out, bad = [], 0
        for rel in rels:
            if not (dst / rel).exists():
                out.append(f"- {rel}")
                bad += 1
            elif (src / rel).read_bytes() == (dst / rel).read_bytes():
                out.append(f"= {rel}")
            else:
                out.append(f"* {rel}")
                bad += 1
        Path(opt(args, "--combined")).write_text("\n".join(out) + "\n")
        return 1 if bad else 0
    elif cmd == "cat":
        path = Path(pos[0])
        if not path.exists() or not path.is_file():
            print(f"object not found: {path}", file=sys.stderr)
            return 3
        data = path.read_bytes()
        head = opt(args, "--head")
        if head is not None:
            data = data[: int(head)]
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    elif cmd == "rmdir":
        root = Path(pos[0])
        if not root.exists():
            print(f"directory not found: {root}", file=sys.stderr)
            return 3
        if os.environ.get("FAKE_RCLONE_RMDIR_FAIL") or any(root.iterdir()):
            print(f"directory not empty: {root}", file=sys.stderr)
            return 1
        root.rmdir()
    elif cmd == "about":
        root = Path(pos[0])
        free = int(os.environ.get("FAKE_RCLONE_FREE", shutil.disk_usage(root).free))
        print(json.dumps({"total": free * 2, "used": free, "free": free}))
    else:
        print(f"fake rclone: unsupported command {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
