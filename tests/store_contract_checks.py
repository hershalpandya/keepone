"""Reusable Store contract assertion helpers."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import write

from keepone.catalog import Catalog, StoreRecord, remote_join
from keepone.cloud import run_rclone_bytes
from keepone.quickxor import QuickXorHash
from keepone.stores import QUARANTINE_DIR, Store, UnsupportedOperation


@dataclass
class StoreFixture:
    store: Store
    record: StoreRecord
    root: Path
    catalog: Catalog
    provider: str


def check_is_available(fx: StoreFixture) -> None:
    assert fx.store.is_available() is True
    fx.root.rename(fx.root.with_name(fx.root.name + "-gone"))
    assert fx.store.is_available() is False


def check_list_entries_and_exclude_prefixes(fx: StoreFixture) -> None:
    root = fx.root
    write(root, "Photos/2020/a.jpg", b"photo-bytes")
    write(root, "notes.txt", b"hello")
    write(root, "nested/skip_me.bin", b"nested")

    entries = list(fx.store.list_entries(exclude_prefixes=("nested",)))
    by_path = {e.rel_path: e for e in entries}
    assert sorted(by_path) == ["Photos/2020/a.jpg", "notes.txt"]
    assert by_path["notes.txt"].size == 5
    assert by_path["notes.txt"].mtime is not None

    if fx.provider == "onedrive":
        assert by_path["notes.txt"].hashes == {"quickxor": QuickXorHash(b"hello").hexdigest()}
    elif fx.provider == "gdrive":
        assert by_path["notes.txt"].hashes == {
            "md5": hashlib.md5(b"hello").hexdigest(),
            "sha1": hashlib.sha1(b"hello").hexdigest(),
            "sha256": hashlib.sha256(b"hello").hexdigest(),
        }
    elif fx.provider == "rclone":
        assert by_path["notes.txt"].hashes

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        fx.store.list_entries()


def check_hash_entries(fx: StoreFixture) -> None:
    write(fx.root, "a.bin", b"abc")
    if fx.store.is_local:
        results = dict(fx.store.hash_entries(["a.bin"]))
        assert results["a.bin"].sha256 == hashlib.sha256(b"abc").hexdigest()
    else:
        with pytest.raises(UnsupportedOperation):
            fx.store.hash_entries(["a.bin"])


def check_free_bytes(fx: StoreFixture) -> None:
    free = fx.store.free_bytes()
    assert isinstance(free, int)
    assert free > 0

    fx.root.rename(fx.root.with_name(fx.root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        fx.store.free_bytes()


def check_move(fx: StoreFixture) -> None:
    root = fx.root
    write(root, "src.txt", b"payload")
    dst_rel = fx.store.move("src.txt", "a/b/moved.txt")
    assert dst_rel == "a/b/moved.txt"
    assert not (root / "src.txt").exists()
    assert (root / "a/b/moved.txt").read_bytes() == b"payload"

    write(root, "other.txt", b"other")
    with pytest.raises(FileExistsError):
        fx.store.move("other.txt", "a/b/moved.txt")
    assert (root / "other.txt").read_bytes() == b"other"
    assert (root / "a/b/moved.txt").read_bytes() == b"payload"

    with pytest.raises(FileNotFoundError):
        fx.store.move("does_not_exist.txt", "x.txt")

    for bad_path in ("../escape.txt", "/abs/path.txt"):
        with pytest.raises(ValueError):
            fx.store.move("other.txt", bad_path)
    if not fx.store.is_local:
        for bad_path in ("a/../b.txt", "C:/win.txt"):
            with pytest.raises(ValueError):
                fx.store.move("other.txt", bad_path)

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        fx.store.move("other.txt", "gone.txt")


def check_quarantine(fx: StoreFixture) -> None:
    root = fx.root
    write(root, "dup/file.txt", b"duplicate")
    if fx.store.is_local:
        dest = fx.store.quarantine("dup/file.txt", "run-1")
        assert dest == root.resolve() / QUARANTINE_DIR / "run-1" / "dup/file.txt"
        assert dest.read_bytes() == b"duplicate"
        assert not (root / "dup/file.txt").exists()
    else:
        with pytest.raises(UnsupportedOperation):
            fx.store.quarantine("dup/file.txt", "run-1")


def check_verify(fx: StoreFixture) -> None:
    root = fx.root
    cat = fx.catalog
    store_id = fx.record.id

    ok_data = b"good bytes"
    corrupt_data = b"original bytes"
    missing_data = b"vanished bytes"

    write(root, "ok.bin", ok_data)
    write(root, "corrupt.bin", corrupt_data)
    write(root, "unhashed.bin", b"no hash yet")
    if not fx.store.is_local:
        write(root, "extra.bin", b"brand new")

    def expected_hashes(data: bytes) -> dict[str, str]:
        if fx.provider == "onedrive":
            return {"quickxor": QuickXorHash(data).hexdigest()}
        return {"sha256": hashlib.sha256(data).hexdigest()}

    cat.upsert_file(store_id, "ok.bin", len(ok_data), None, hashes=expected_hashes(ok_data))
    cat.upsert_file(
        store_id, "corrupt.bin", len(corrupt_data), None, hashes=expected_hashes(corrupt_data)
    )
    cat.upsert_file(
        store_id, "missing.bin", len(missing_data), None, hashes=expected_hashes(missing_data)
    )
    cat.upsert_file(store_id, "unhashed.bin", 11, None)
    cat.commit()

    # Replace corrupt.bin with same-length modified bytes
    (root / "corrupt.bin").write_bytes(b"corrupted!!!!!")

    res = fx.store.verify(cat)
    assert res.ok == 1
    assert res.not_hashed == 1
    if fx.store.is_local:
        assert res.corrupted == [str(root.resolve() / "corrupt.bin")]
        assert res.missing == [str(root.resolve() / "missing.bin")]
    else:
        assert res.corrupted == ["corrupt.bin"]
        assert res.missing == ["missing.bin"]
        assert res.new == 1

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        fx.store.verify(cat)


def check_read_bytes(fx: StoreFixture) -> None:
    root = fx.root
    raw = bytes(range(256))
    write(root, "docs/bin.dat", raw)
    write(root, "docs/empty.bin", b"")
    (root / "docs/empty_dir").mkdir(parents=True)
    write(root, "docs/nonempty_dir/child.bin", b"child")

    # Head reads (default and explicit)
    assert fx.store.read_bytes("docs/bin.dat") == raw
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=10) == raw[:10]
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=10, from_end=False) == raw[:10]
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=len(raw), from_end=False) == raw
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=len(raw) + 50, from_end=False) == raw

    # Tail reads
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=10, from_end=True) == raw[-10:]
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=len(raw), from_end=True) == raw
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=len(raw) + 50, from_end=True) == raw

    # Empty file
    assert fx.store.read_bytes("docs/empty.bin", max_bytes=16, from_end=False) == b""
    assert fx.store.read_bytes("docs/empty.bin", max_bytes=16, from_end=True) == b""

    # Zero max_bytes
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=0, from_end=False) == b""
    assert fx.store.read_bytes("docs/bin.dat", max_bytes=0, from_end=True) == b""

    # Negative max_bytes
    with pytest.raises(ValueError):
        fx.store.read_bytes("docs/bin.dat", max_bytes=-1)
    with pytest.raises(ValueError):
        fx.store.read_bytes("docs/bin.dat", max_bytes=-1, from_end=True)

    # Missing paths
    with pytest.raises(FileNotFoundError):
        fx.store.read_bytes("docs/missing.bin")
    with pytest.raises(FileNotFoundError):
        fx.store.read_bytes("docs/missing.bin", max_bytes=0)
    with pytest.raises(FileNotFoundError):
        fx.store.read_bytes("docs/missing.bin", max_bytes=10, from_end=True)

    # Directories (empty and non-empty, head and tail)
    for folder in ("docs/empty_dir", "docs/nonempty_dir"):
        for from_end in (False, True):
            with pytest.raises(FileNotFoundError):
                fx.store.read_bytes(folder, max_bytes=16, from_end=from_end)

    # Path traversal and absolute paths
    for bad_path in ("../escape.bin", "/abs/path.bin"):
        with pytest.raises(ValueError):
            fx.store.read_bytes(bad_path)
    if not fx.store.is_local:
        for bad_path in ("docs/../docs/bin.dat", "C:/win.bin"):
            with pytest.raises(ValueError):
                fx.store.read_bytes(bad_path)

    # Unavailable store
    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        fx.store.read_bytes("docs/bin.dat")


def check_rclone_cat(root: Path, remote_root: str) -> None:
    """Pin ``rclone cat`` itself: run on real rclone and on the fake, so they cannot drift."""
    payload = bytes(range(256))
    write(root, "sample.bin", payload)
    write(root, "empty.bin", b"")
    (root / "empty_dir").mkdir()
    # No byte repeats across these files, so a sorted comparison identifies every slice.
    write(root, "tree/a.bin", b"abcde")
    write(root, "tree/b.bin", b"fghij")
    write(root, "tree/short.bin", b"k")
    write(root, "tree/sub/deep/c.bin", b"lmnop")

    def cat(rel: str, *limit: str) -> tuple[int, bytes]:
        proc = run_rclone_bytes(["cat", *limit, remote_join(remote_root, rel)], check=False)
        return proc.returncode, proc.stdout

    size = len(payload)
    everything = b"abcdefghijklmnop"
    # limit -> (output for sample.bin, output for tree/ in any order)
    cases: list[tuple[tuple[str, ...], bytes, bytes]] = [
        ((), payload, everything),
        (("--head", "3"), payload[:3], b"abcfghklmn"),
        (("--tail", "3"), payload[-3:], b"cdehijknop"),
        (("--head", str(size)), payload, everything),
        (("--tail", str(size)), payload, everything),
        (("--head", str(size + 50)), payload, everything),
        (("--tail", str(size + 50)), payload, everything),
        # 0 means "no limit", not "no bytes".
        (("--head", "0"), payload, everything),
        (("--tail", "0"), payload, everything),
    ]
    for limit, file_output, tree_output in cases:
        assert cat("sample.bin", *limit) == (0, file_output), limit
        assert cat("empty.bin", *limit) == (0, b""), limit
        assert cat("empty_dir", *limit) == (0, b""), limit
        # A folder prints every file below it, with the limit applied to each file.
        rc, out = cat("tree", *limit)
        assert (rc, sorted(out)) == (0, sorted(tree_output)), limit
        assert cat("missing.bin", *limit)[0] == 3, limit


def check_read_text(fx: StoreFixture) -> None:
    root = fx.root
    write(root, "docs/hello.txt", b"hello world")
    write(root, "docs/utf8.txt", "ééé".encode())
    (root / "docs/empty_dir").mkdir(parents=True)

    assert fx.store.read_text("docs/hello.txt") == "hello world"
    assert fx.store.read_text("docs/hello.txt", max_bytes=5) == "hello"
    assert fx.store.read_text("docs/utf8.txt", max_bytes=3) == "é\ufffd"
    assert fx.store.read_text("docs/hello.txt", max_bytes=0) == ""

    with pytest.raises(ValueError):
        fx.store.read_text("docs/hello.txt", max_bytes=-1)

    with pytest.raises(FileNotFoundError):
        fx.store.read_text("docs/missing.txt")
    with pytest.raises(FileNotFoundError):
        fx.store.read_text("docs/missing.txt", max_bytes=0)
    with pytest.raises(FileNotFoundError):
        fx.store.read_text("docs/empty_dir")

    for bad_path in ("../escape.txt", "/abs/path.txt"):
        with pytest.raises(ValueError):
            fx.store.read_text(bad_path)
    if not fx.store.is_local:
        for bad_path in ("docs/../docs/hello.txt", "C:/win.txt"):
            with pytest.raises(ValueError):
                fx.store.read_text(bad_path)

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        fx.store.read_text("docs/hello.txt")


def check_prune_empty_dirs(fx: StoreFixture) -> None:
    root = fx.root
    (root / "moved/deep/leaf").mkdir(parents=True)
    (root / "moved2").mkdir(parents=True)
    (root / "empty_parent").mkdir(parents=True)
    (root / "untouched/by-this-run").mkdir(parents=True)
    (root / ".keepone/meta").mkdir(parents=True)
    (root / QUARANTINE_DIR / "run-1").mkdir(parents=True)
    write(root, "keep/sub/file.txt", b"stay")

    vacated = [
        "moved/deep/leaf",
        "moved2",
        "empty_parent/missing_child",
        "keep/sub",
        ".keepone/meta",
        "",
        "gone/already",
    ]
    assert fx.store.prune_empty_dirs(vacated) == 5

    assert root.is_dir()
    assert not (root / "moved").exists()
    assert not (root / "moved2").exists()
    assert not (root / "empty_parent").exists()
    # Empty folders this run did not vacate belong to the user.
    assert (root / "untouched/by-this-run").is_dir()
    assert (root / "keep/sub/file.txt").read_bytes() == b"stay"
    assert (root / ".keepone/meta").is_dir()
    assert (root / QUARANTINE_DIR / "run-1").is_dir()

    # Pruning again removes nothing and leaves root intact.
    assert fx.store.prune_empty_dirs(vacated) == 0
    assert root.is_dir()

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        fx.store.prune_empty_dirs(vacated)
