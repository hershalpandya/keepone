"""Hash a file once, producing every fingerprint we may need to match against.

* sha256   – our canonical identity for a file's content
* md5      – what Google Drive exposes (``md5Checksum``)
* sha1     – exposed by Google Drive and some older OneDrive accounts
* quickxor – what OneDrive exposes (``quickXorHash``)
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from .quickxor import BLOCK, QuickXorHash

# A multiple of 160 keeps QuickXorHash chunk folding aligned and is a good read size.
CHUNK_SIZE = BLOCK * 8192  # 1.25 MiB


@dataclass(frozen=True)
class FileHashes:
    size: int
    sha256: str
    md5: str
    sha1: str
    quickxor: str


def hash_file(path: str | os.PathLike, *, chunk_size: int = CHUNK_SIZE) -> FileHashes:
    sha256, md5, sha1, qx = hashlib.sha256(), hashlib.md5(), hashlib.sha1(), QuickXorHash()
    size = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            size += len(chunk)
            sha256.update(chunk)
            md5.update(chunk)
            sha1.update(chunk)
            qx.update(chunk)
    return FileHashes(size, sha256.hexdigest(), md5.hexdigest(), sha1.hexdigest(), qx.hexdigest())


def sha256_file(path: str | os.PathLike, *, chunk_size: int = CHUNK_SIZE) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def files_identical(a: str | os.PathLike, b: str | os.PathLike, *, chunk_size: int = CHUNK_SIZE) -> bool:
    """Byte-by-byte comparison. The final safety check before removing anything."""
    a, b = Path(a), Path(b)
    if a.stat().st_size != b.stat().st_size:
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            ca, cb = fa.read(chunk_size), fb.read(chunk_size)
            if ca != cb:
                return False
            if not ca:
                return True
