from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import write

from keepone.catalog import Catalog, StoreRecord
from keepone.cli import main
from keepone.quickxor import QuickXorHash
from keepone.stores import (
    QUARANTINE_DIR,
    HDDStore,
    LocalDiskStore,
    SSDStore,
    Store,
    StoreCapabilities,
    StoreEntry,
    UnsupportedOperation,
    VerifyResult,
    create_store,
    register_store,
    registered_providers,
)
from keepone.stores import registry as store_registry


@dataclass
class StoreFixture:
    store: Store
    record: StoreRecord
    root: Path
    catalog: Catalog
    provider: str


@pytest.fixture(params=["ssd", "hdd"])
def local_store(request, catalog: Catalog, tmp_path: Path) -> StoreFixture:
    provider: str = request.param
    root = tmp_path / f"drive-{provider}"
    root.mkdir()
    record = catalog.add_store(f"store-{provider}", str(root), provider=provider, priority=10)
    store = catalog.open_store(record.name)
    return StoreFixture(store=store, record=record, root=root, catalog=catalog, provider=provider)


def test_store_types_and_capabilities(local_store: StoreFixture) -> None:
    s = local_store.store
    expected_cls = SSDStore if local_store.provider == "ssd" else HDDStore
    assert isinstance(s, expected_cls)
    assert isinstance(s, LocalDiskStore)
    assert isinstance(s, Store)
    assert s.is_local is True
    assert s.provider == local_store.provider
    assert s.priority == 10

    caps = s.capabilities
    assert caps.can_read is True
    assert caps.can_write is True
    assert caps.supports_local_hash is True
    assert caps.supports_quarantine is True
    assert caps.supports_free_space is True
    assert caps.supports_server_side_move is False
    assert caps.hash_algorithms == ("sha256", "md5", "sha1", "quickxor")
    assert caps.rclone_spec == str(local_store.root.resolve())


def test_is_available(local_store: StoreFixture) -> None:
    s = local_store.store
    assert s.is_available() is True
    moved = local_store.root.with_name(local_store.root.name + "-unplugged")
    local_store.root.rename(moved)
    assert s.is_available() is False


def test_list_entries_finds_regular_files_and_skips_junk_and_symlinks(
    local_store: StoreFixture,
) -> None:
    root = local_store.root
    write(root, "Photos/2020/a.jpg", b"photo-bytes")
    write(root, "notes.txt", b"hello")
    write(root, ".DS_Store", b"junk")
    write(root, "._a.jpg", b"appledouble")
    write(root, "Thumbs.db", b"thumbs")
    write(root, f"{QUARANTINE_DIR}/run1/old.bin", b"quarantined")
    write(root, ".Trashes/deleted.bin", b"trashed")
    write(root, "nested/skip_me.bin", b"nested")
    os.symlink(root / "notes.txt", root / "link.txt")

    skips = 0

    def on_skip() -> None:
        nonlocal skips
        skips += 1

    entries = list(local_store.store.list_entries(exclude_prefixes=("nested",), on_skip=on_skip))
    by_path = {e.rel_path: e for e in entries}
    assert sorted(by_path) == ["Photos/2020/a.jpg", "notes.txt"]
    assert skips == 4  # .DS_Store, ._a.jpg, Thumbs.db, link.txt

    note = by_path["notes.txt"]
    assert note.size == 5
    assert note.mtime is not None
    assert isinstance(note.device, int)
    assert isinstance(note.inode, int)


def test_list_entries_unavailable_raises_eagerly(local_store: StoreFixture) -> None:
    local_store.root.rename(local_store.root.with_name("missing-root"))
    with pytest.raises(FileNotFoundError):
        local_store.store.list_entries()


def test_hash_entries_matches_hashlib_and_quickxor(local_store: StoreFixture) -> None:
    data = b"keepone contract test payload" * 100
    write(local_store.root, "sub/file.bin", data)

    results = dict(local_store.store.hash_entries(["sub/file.bin"]))
    assert list(results) == ["sub/file.bin"]
    h = results["sub/file.bin"]
    assert h.size == len(data)
    assert h.sha256 == hashlib.sha256(data).hexdigest()
    assert h.md5 == hashlib.md5(data).hexdigest()
    assert h.sha1 == hashlib.sha1(data).hexdigest()
    assert h.quickxor == QuickXorHash(data).hexdigest()


def test_hash_entries_error_handling_and_unavailable(local_store: StoreFixture) -> None:
    write(local_store.root, "ok.bin", b"ok")
    errors: list[tuple[str, Exception]] = []

    results = dict(
        local_store.store.hash_entries(
            ["missing.bin", "ok.bin"],
            on_error=lambda rel, exc: errors.append((rel, exc)),
        )
    )
    assert list(results) == ["ok.bin"]
    assert len(errors) == 1
    assert errors[0][0] == "missing.bin"
    assert isinstance(errors[0][1], OSError)

    with pytest.raises(OSError):
        list(local_store.store.hash_entries(["missing.bin"]))

    local_store.root.rename(local_store.root.with_name("missing-root"))
    with pytest.raises(FileNotFoundError):
        local_store.store.hash_entries(["ok.bin"])


def test_free_bytes(local_store: StoreFixture) -> None:
    free = local_store.store.free_bytes()
    assert isinstance(free, int)
    assert free > 0

    local_store.root.rename(local_store.root.with_name("missing-root"))
    with pytest.raises(FileNotFoundError):
        local_store.store.free_bytes()


def test_move_happy_path_and_safety_checks(local_store: StoreFixture) -> None:
    root = local_store.root
    write(root, "src.txt", b"payload")
    dst_rel = local_store.store.move("src.txt", "a/b/moved.txt")
    assert dst_rel == "a/b/moved.txt"
    assert not (root / "src.txt").exists()
    assert (root / "a/b/moved.txt").read_bytes() == b"payload"

    # refuses to overwrite existing file
    write(root, "other.txt", b"other")
    with pytest.raises(FileExistsError):
        local_store.store.move("other.txt", "a/b/moved.txt")
    assert (root / "other.txt").read_bytes() == b"other"
    assert (root / "a/b/moved.txt").read_bytes() == b"payload"

    # refuses to overwrite symlink destination
    os.symlink(root / "a/b/moved.txt", root / "dst_link.txt")
    with pytest.raises(FileExistsError):
        local_store.store.move("other.txt", "dst_link.txt")
    assert (root / "other.txt").read_bytes() == b"other"

    # missing source and symlink source raise FileNotFoundError
    with pytest.raises(FileNotFoundError):
        local_store.store.move("does_not_exist.txt", "x.txt")
    os.symlink(root / "other.txt", root / "src_link.txt")
    with pytest.raises(FileNotFoundError):
        local_store.store.move("src_link.txt", "y.txt")

    # path traversal and absolute paths raise ValueError
    with pytest.raises(ValueError):
        local_store.store.move("other.txt", "../escape.txt")
    with pytest.raises(ValueError):
        local_store.store.move("../escape.txt", "z.txt")
    with pytest.raises(ValueError):
        local_store.store.move("other.txt", str(root / "abs.txt"))

    # unavailable store raises FileNotFoundError
    root.rename(root.with_name("missing-root"))
    with pytest.raises(FileNotFoundError):
        local_store.store.move("other.txt", "gone.txt")


def test_quarantine_happy_path_and_safety_checks(local_store: StoreFixture) -> None:
    root = local_store.root
    write(root, "dup/file.txt", b"duplicate")
    dest = local_store.store.quarantine("dup/file.txt", "run-1")
    expected = root.resolve() / QUARANTINE_DIR / "run-1" / "dup/file.txt"
    assert dest == expected
    assert dest.read_bytes() == b"duplicate"
    assert not (root / "dup/file.txt").exists()

    # refuses to overwrite existing quarantine destination
    write(root, "dup/file.txt", b"second")
    with pytest.raises(FileExistsError):
        local_store.store.quarantine("dup/file.txt", "run-1")
    assert dest.read_bytes() == b"duplicate"
    assert (root / "dup/file.txt").read_bytes() == b"second"

    # rejects invalid run_id values
    for bad_run_id in ("../bad", "a/b", "", ".", ".."):
        with pytest.raises(ValueError):
            local_store.store.quarantine("dup/file.txt", bad_run_id)

    # rejects path traversal
    with pytest.raises(ValueError):
        local_store.store.quarantine("../escape.txt", "run-2")


def test_verify_classifies_all_states_and_unavailable(local_store: StoreFixture) -> None:
    root = local_store.root
    cat = local_store.catalog
    store_id = local_store.record.id

    ok_data = b"good bytes"
    corrupt_data = b"original bytes"
    missing_data = b"vanished bytes"

    write(root, "ok.bin", ok_data)
    write(root, "corrupt.bin", corrupt_data)
    write(root, "unhashed.bin", b"no hash yet")

    cat.upsert_file(
        store_id,
        "ok.bin",
        len(ok_data),
        None,
        hashes={"sha256": hashlib.sha256(ok_data).hexdigest()},
    )
    cat.upsert_file(
        store_id,
        "corrupt.bin",
        len(corrupt_data),
        None,
        hashes={"sha256": hashlib.sha256(corrupt_data).hexdigest()},
    )
    cat.upsert_file(
        store_id,
        "missing.bin",
        len(missing_data),
        None,
        hashes={"sha256": hashlib.sha256(missing_data).hexdigest()},
    )
    cat.upsert_file(store_id, "unhashed.bin", 11, None)
    cat.commit()

    # flip a byte in corrupt.bin
    (root / "corrupt.bin").write_bytes(b"corrupted!!!!")

    res = local_store.store.verify(cat)
    assert res.ok == 1
    assert res.corrupted == [str(root.resolve() / "corrupt.bin")]
    assert res.missing == [str(root.resolve() / "missing.bin")]
    assert res.not_hashed == 1

    root.rename(root.with_name("missing-root"))
    with pytest.raises(FileNotFoundError):
        local_store.store.verify(cat)


class _ReadOnlyStore(Store):
    @property
    def capabilities(self) -> StoreCapabilities:
        return StoreCapabilities(can_read=True, can_write=False)

    def is_available(self) -> bool:
        return True

    def list_entries(
        self,
        *,
        exclude_prefixes: Sequence[str] = (),
        on_skip: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> Iterator[StoreEntry]:
        return iter(())

    def free_bytes(self) -> int | None:
        return None

    def verify(self, catalog: Catalog) -> VerifyResult:
        return VerifyResult()


def test_readonly_store_defaults_raise_unsupported_eagerly() -> None:
    s = _ReadOnlyStore(id=1, name="ro", provider="custom", root="ro:")
    with pytest.raises(UnsupportedOperation):
        s.hash_entries(["a.txt"])
    with pytest.raises(UnsupportedOperation):
        s.move("a.txt", "b.txt")
    with pytest.raises(UnsupportedOperation):
        s.quarantine("a.txt", "run-1")


def test_registry_and_catalog_schema(catalog: Catalog, tmp_path: Path, monkeypatch) -> None:
    providers = registered_providers()
    assert "ssd" in providers and "hdd" in providers

    ssd_rec = catalog.add_store("ssd1", str(tmp_path / "ssd1"), provider="ssd")
    hdd_rec = catalog.add_store("hdd1", str(tmp_path / "hdd1"), provider="hdd")
    assert isinstance(create_store(ssd_rec), SSDStore)
    assert isinstance(create_store(hdd_rec), HDDStore)

    unreg = StoreRecord(id=99, name="g", provider="gdrive", root="gdrive:", priority=0)
    with pytest.raises(ValueError, match="not registered"):
        create_store(unreg)
    unknown = StoreRecord(id=100, name="u", provider="unknown", root="u:", priority=0)
    with pytest.raises(ValueError, match="not registered"):
        create_store(unknown)

    # register_store works and cleans up via monkeypatch
    try:
        register_store("custom", _ReadOnlyStore)
        assert "custom" in registered_providers()
        rec = StoreRecord(id=101, name="c", provider="custom", root="c:", priority=0)
        assert isinstance(create_store(rec), _ReadOnlyStore)
    finally:
        store_registry._REGISTRY.pop("custom", None)
    assert "custom" not in registered_providers()

    # invalid provider rejected by Catalog.add_store
    with pytest.raises(ValueError, match="unknown provider"):
        catalog.add_store("bad", str(tmp_path / "bad"), provider="dropbox")

    # schema v2 uses stores table and store_id column
    ver = catalog.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    assert ver == "2"
    tables = {
        r[0] for r in catalog.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "stores" in tables
    assert "sources" not in tables
    file_cols = {r[1] for r in catalog.db.execute("PRAGMA table_info(files)")}
    assert "store_id" in file_cols
    assert "source_id" not in file_cols


def test_cli_store_commands_and_round_trip(tmp_path: Path, capsys, monkeypatch) -> None:
    db = str(tmp_path / "cat.db")
    ssd_root = tmp_path / "ssd"
    hdd_root = tmp_path / "hdd"
    write(ssd_root, "a.txt", b"hello")
    write(hdd_root, "b.txt", b"world")

    def run(*a: str) -> int:
        return main(["--catalog", db, *a])

    # --provider is required and must be valid
    with pytest.raises(SystemExit) as exc:
        run("add-store", "bad", str(ssd_root))
    assert exc.value.code != 0
    with pytest.raises(SystemExit) as exc:
        run("add-store", "bad", str(ssd_root), "--provider", "dropbox")
    assert exc.value.code != 0

    assert run("add-store", "ssd", str(ssd_root), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "hdd", str(hdd_root), "--provider", "hdd", "--priority", "10") == 0
    capsys.readouterr()

    assert run("stores") == 0
    out = capsys.readouterr().out
    assert "ssd" in out and "20" in out and str(ssd_root.resolve()) in out
    assert "hdd" in out and "10" in out and str(hdd_root.resolve()) in out
    assert "rw hashes=sha256/md5/sha1/quickxor" in out

    assert run("scan", "ssd") == 0
    assert run("scan", "hdd") == 0
    assert run("hash", "ssd", "--all") == 0
    assert run("hash", "hdd", "--all") == 0
    assert run("verify", "ssd") == 0
    assert "OK 1; corrupted 0; missing 0; not hashed 0" in capsys.readouterr().out

    # verify catches UnsupportedOperation cleanly
    def raise_unsupported(self, catalog):
        raise UnsupportedOperation("not supported here")

    monkeypatch.setattr(LocalDiskStore, "verify", raise_unsupported)
    assert run("verify", "ssd") == 1
    assert "error: not supported here" in capsys.readouterr().err
