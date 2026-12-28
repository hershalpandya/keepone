import hashlib
import os

from keepone.hashing import hash_file
from keepone.quickxor import QuickXorHash


def test_hash_file_all_algorithms(tmp_path):
    data = os.urandom(3_000_000)  # spans several chunks
    p = tmp_path / "f.bin"
    p.write_bytes(data)
    h = hash_file(p, chunk_size=160 * 100)
    assert h.size == len(data)
    assert h.sha256 == hashlib.sha256(data).hexdigest()
    assert h.md5 == hashlib.md5(data).hexdigest()
    assert h.sha1 == hashlib.sha1(data).hexdigest()
    assert h.quickxor == QuickXorHash(data).hexdigest()


def test_hash_ignores_metadata(tmp_path):
    a, b = tmp_path / "a.jpg", tmp_path / "sub" / "renamed.JPG"
    b.parent.mkdir()
    a.write_bytes(b"same bytes")
    b.write_bytes(b"same bytes")
    os.utime(a, (1, 1))
    os.utime(b, (2_000_000_000, 2_000_000_000))
    assert hash_file(a) == hash_file(b)
