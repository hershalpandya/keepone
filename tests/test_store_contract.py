from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import lsjson, write

from keepone.catalog import Catalog, StoreRecord
from keepone.cli import main
from keepone.quickxor import QuickXorHash, normalize_quickxor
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
from keepone.stores.cloud import (
    GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES,
    GenericRcloneStore,
    GoogleDriveStore,
    OneDriveStore,
    RcloneCloudStore,
)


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
    with pytest.raises(UnsupportedOperation):
        s.read_text("a.txt")
    with pytest.raises(UnsupportedOperation):
        s.prune_empty_dirs()


def test_registry_and_catalog_schema(catalog: Catalog, tmp_path: Path, monkeypatch) -> None:
    providers = registered_providers()
    assert {"ssd", "hdd", "gdrive", "onedrive", "rclone"}.issubset(providers)

    ssd_rec = catalog.add_store("ssd1", str(tmp_path / "ssd1"), provider="ssd")
    hdd_rec = catalog.add_store("hdd1", str(tmp_path / "hdd1"), provider="hdd")
    gdrive_rec = catalog.add_store("gd1", "gdrive:", provider="gdrive")
    onedrive_rec = catalog.add_store("od1", "onedrive:", provider="onedrive")
    rclone_rec = catalog.add_store("rc1", "remote:", provider="rclone")
    assert isinstance(create_store(ssd_rec), SSDStore)
    assert isinstance(create_store(hdd_rec), HDDStore)
    assert isinstance(create_store(gdrive_rec), GoogleDriveStore)
    assert isinstance(create_store(onedrive_rec), OneDriveStore)
    assert isinstance(create_store(rclone_rec), GenericRcloneStore)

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

    # schema v4 uses stores table, store_id column, and tags table
    ver = catalog.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    assert ver == "4"
    tables = {
        r[0] for r in catalog.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "stores" in tables
    assert "tags" in tables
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


@pytest.fixture(params=["ssd", "hdd", "gdrive", "onedrive", "rclone"])
def any_store(request, catalog: Catalog, tmp_path: Path, fake_rclone) -> StoreFixture:
    provider: str = request.param
    root = tmp_path / f"store-{provider}"
    root.mkdir()
    if provider == "onedrive":
        (root / ".fake-rclone-hashes").write_text("quickxor")
    elif provider == "gdrive":
        (root / ".fake-rclone-hashes").write_text("md5,sha1,sha256")
    record = catalog.add_store(f"any-{provider}", str(root), provider=provider, priority=10)
    store = catalog.open_store(record.name)
    return StoreFixture(store=store, record=record, root=root, catalog=catalog, provider=provider)


def test_contract_capabilities(any_store: StoreFixture) -> None:
    s = any_store.store
    caps = s.capabilities
    assert caps.can_read is True
    assert caps.can_write is True
    assert caps.supports_free_space is True
    assert caps.rclone_spec == any_store.record.root

    if any_store.provider in ("ssd", "hdd"):
        assert isinstance(s, LocalDiskStore)
        assert s.is_local is True
        assert caps.supports_local_hash is True
        assert caps.supports_quarantine is True
        assert caps.supports_server_side_move is False
        assert caps.hash_algorithms == ("sha256", "md5", "sha1", "quickxor")
        assert caps.daily_upload_limit_bytes is None
    elif any_store.provider == "gdrive":
        assert isinstance(s, GoogleDriveStore)
        assert isinstance(s, RcloneCloudStore)
        assert s.is_local is False
        assert caps.supports_local_hash is False
        assert caps.supports_quarantine is False
        assert caps.supports_server_side_move is True
        assert caps.hash_algorithms == ("md5", "sha1", "sha256")
        assert caps.daily_upload_limit_bytes == GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES
        assert s.SUPPORTS_UNHASHABLE_DOCS is True
    elif any_store.provider == "onedrive":
        assert isinstance(s, OneDriveStore)
        assert isinstance(s, RcloneCloudStore)
        assert s.is_local is False
        assert caps.supports_local_hash is False
        assert caps.supports_quarantine is False
        assert caps.supports_server_side_move is True
        assert caps.hash_algorithms == ("quickxor",)
        assert caps.daily_upload_limit_bytes is None
        assert s.SUPPORTS_UNHASHABLE_DOCS is False
    else:
        assert isinstance(s, GenericRcloneStore)
        assert isinstance(s, RcloneCloudStore)
        assert s.is_local is False
        assert caps.supports_local_hash is False
        assert caps.supports_quarantine is False
        assert caps.supports_server_side_move is True
        assert caps.hash_algorithms == ()
        assert caps.daily_upload_limit_bytes is None
        assert s.SUPPORTS_UNHASHABLE_DOCS is False


def test_contract_is_available(any_store: StoreFixture) -> None:
    s = any_store.store
    assert s.is_available() is True
    any_store.root.rename(any_store.root.with_name(any_store.root.name + "-gone"))
    assert s.is_available() is False


def test_contract_list_entries_and_exclude_prefixes(any_store: StoreFixture) -> None:
    root = any_store.root
    write(root, "Photos/2020/a.jpg", b"photo-bytes")
    write(root, "notes.txt", b"hello")
    write(root, "nested/skip_me.bin", b"nested")

    entries = list(any_store.store.list_entries(exclude_prefixes=("nested",)))
    by_path = {e.rel_path: e for e in entries}
    assert sorted(by_path) == ["Photos/2020/a.jpg", "notes.txt"]
    assert by_path["notes.txt"].size == 5
    assert by_path["notes.txt"].mtime is not None

    if any_store.provider == "onedrive":
        assert by_path["notes.txt"].hashes == {"quickxor": QuickXorHash(b"hello").hexdigest()}
    elif any_store.provider == "gdrive":
        assert by_path["notes.txt"].hashes == {
            "md5": hashlib.md5(b"hello").hexdigest(),
            "sha1": hashlib.sha1(b"hello").hexdigest(),
            "sha256": hashlib.sha256(b"hello").hexdigest(),
        }

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        any_store.store.list_entries()


def test_contract_hash_entries(any_store: StoreFixture) -> None:
    write(any_store.root, "a.bin", b"abc")
    if any_store.store.is_local:
        results = dict(any_store.store.hash_entries(["a.bin"]))
        assert results["a.bin"].sha256 == hashlib.sha256(b"abc").hexdigest()
    else:
        with pytest.raises(UnsupportedOperation):
            any_store.store.hash_entries(["a.bin"])


def test_contract_free_bytes(any_store: StoreFixture) -> None:
    free = any_store.store.free_bytes()
    assert isinstance(free, int)
    assert free > 0

    any_store.root.rename(any_store.root.with_name(any_store.root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        any_store.store.free_bytes()


def test_contract_move(any_store: StoreFixture) -> None:
    root = any_store.root
    write(root, "src.txt", b"payload")
    dst_rel = any_store.store.move("src.txt", "a/b/moved.txt")
    assert dst_rel == "a/b/moved.txt"
    assert not (root / "src.txt").exists()
    assert (root / "a/b/moved.txt").read_bytes() == b"payload"

    write(root, "other.txt", b"other")
    with pytest.raises(FileExistsError):
        any_store.store.move("other.txt", "a/b/moved.txt")
    assert (root / "other.txt").read_bytes() == b"other"
    assert (root / "a/b/moved.txt").read_bytes() == b"payload"

    with pytest.raises(FileNotFoundError):
        any_store.store.move("does_not_exist.txt", "x.txt")

    for bad_path in ("../escape.txt", "/abs/path.txt"):
        with pytest.raises(ValueError):
            any_store.store.move("other.txt", bad_path)
    if not any_store.store.is_local:
        for bad_path in ("a/../b.txt", "C:/win.txt"):
            with pytest.raises(ValueError):
                any_store.store.move("other.txt", bad_path)

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        any_store.store.move("other.txt", "gone.txt")


def test_contract_quarantine(any_store: StoreFixture) -> None:
    root = any_store.root
    write(root, "dup/file.txt", b"duplicate")
    if any_store.store.is_local:
        dest = any_store.store.quarantine("dup/file.txt", "run-1")
        assert dest == root.resolve() / QUARANTINE_DIR / "run-1" / "dup/file.txt"
        assert dest.read_bytes() == b"duplicate"
        assert not (root / "dup/file.txt").exists()
    else:
        with pytest.raises(UnsupportedOperation):
            any_store.store.quarantine("dup/file.txt", "run-1")


def test_contract_verify(any_store: StoreFixture) -> None:
    root = any_store.root
    cat = any_store.catalog
    store_id = any_store.record.id

    ok_data = b"good bytes"
    corrupt_data = b"original bytes"
    missing_data = b"vanished bytes"

    write(root, "ok.bin", ok_data)
    write(root, "corrupt.bin", corrupt_data)
    write(root, "unhashed.bin", b"no hash yet")
    if not any_store.store.is_local:
        write(root, "extra.bin", b"brand new")

    def expected_hashes(data: bytes) -> dict[str, str]:
        if any_store.provider == "onedrive":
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

    res = any_store.store.verify(cat)
    assert res.ok == 1
    assert res.not_hashed == 1
    if any_store.store.is_local:
        assert res.corrupted == [str(root.resolve() / "corrupt.bin")]
        assert res.missing == [str(root.resolve() / "missing.bin")]
    else:
        assert res.corrupted == ["corrupt.bin"]
        assert res.missing == ["missing.bin"]
        assert res.new == 1

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        any_store.store.verify(cat)


def test_contract_read_text(any_store: StoreFixture) -> None:
    root = any_store.root
    write(root, "docs/hello.txt", b"hello world")
    write(root, "docs/utf8.txt", "ééé".encode())
    (root / "docs/empty_dir").mkdir(parents=True)

    assert any_store.store.read_text("docs/hello.txt") == "hello world"
    assert any_store.store.read_text("docs/hello.txt", max_bytes=5) == "hello"
    assert any_store.store.read_text("docs/utf8.txt", max_bytes=3) == "é\ufffd"
    assert any_store.store.read_text("docs/hello.txt", max_bytes=0) == ""

    with pytest.raises(ValueError):
        any_store.store.read_text("docs/hello.txt", max_bytes=-1)

    with pytest.raises(FileNotFoundError):
        any_store.store.read_text("docs/missing.txt")
    with pytest.raises(FileNotFoundError):
        any_store.store.read_text("docs/missing.txt", max_bytes=0)
    with pytest.raises(FileNotFoundError):
        any_store.store.read_text("docs/empty_dir")

    for bad_path in ("../escape.txt", "/abs/path.txt"):
        with pytest.raises(ValueError):
            any_store.store.read_text(bad_path)
    if not any_store.store.is_local:
        for bad_path in ("docs/../docs/hello.txt", "C:/win.txt"):
            with pytest.raises(ValueError):
                any_store.store.read_text(bad_path)

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        any_store.store.read_text("docs/hello.txt")


def test_local_read_text_rejects_symlinks(local_store: StoreFixture, tmp_path: Path) -> None:
    root = local_store.root
    write(root, "real/file.txt", b"inside")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")

    os.symlink(root / "real/file.txt", root / "link.txt")
    os.symlink(root / "real", root / "linkdir")
    os.symlink(outside, root / "escape_link.txt")

    with pytest.raises(FileNotFoundError):
        local_store.store.read_text("link.txt")
    with pytest.raises(FileNotFoundError):
        local_store.store.read_text("linkdir/file.txt")
    with pytest.raises(ValueError):
        local_store.store.read_text("escape_link.txt")


def test_contract_prune_empty_dirs(any_store: StoreFixture) -> None:
    root = any_store.root
    (root / "empty/deep/leaf").mkdir(parents=True)
    (root / "empty2").mkdir(parents=True)
    (root / ".keepone/meta").mkdir(parents=True)
    (root / QUARANTINE_DIR / "run-1").mkdir(parents=True)
    write(root, "keep/sub/file.txt", b"stay")

    removed = any_store.store.prune_empty_dirs()
    if any_store.store.is_local:
        assert removed == 4
    else:
        assert removed == 0

    assert root.is_dir()
    assert not (root / "empty").exists()
    assert not (root / "empty2").exists()
    assert (root / "keep/sub/file.txt").read_bytes() == b"stay"
    assert (root / ".keepone/meta").is_dir()
    assert (root / QUARANTINE_DIR / "run-1").is_dir()

    # Pruning again removes nothing and leaves root intact.
    assert any_store.store.prune_empty_dirs() == 0
    assert root.is_dir()

    root.rename(root.with_name(root.name + "-gone"))
    with pytest.raises(FileNotFoundError):
        any_store.store.prune_empty_dirs()


def test_local_prune_empty_dirs_readonly_and_symlinks(tmp_path: Path) -> None:
    from keepone.stores.volume import VolumeInfo, VolumeInspector

    class _ReadOnlyVolume(VolumeInspector):
        def inspect(self, path: Path) -> VolumeInfo | None:
            return VolumeInfo(filesystem="ntfs", writable=False)

    ro_root = tmp_path / "ro-drive"
    (ro_root / "empty").mkdir(parents=True)
    ro_store = HDDStore(
        id=1,
        name="ro-hdd",
        provider="hdd",
        root=str(ro_root),
        volume_inspector=_ReadOnlyVolume(),
    )
    with pytest.raises(UnsupportedOperation):
        ro_store.prune_empty_dirs()
    assert (ro_root / "empty").is_dir()

    rw_root = tmp_path / "rw-drive"
    target = tmp_path / "external-empty"
    target.mkdir()
    (rw_root / "holder").mkdir(parents=True)
    os.symlink(target, rw_root / "holder/link")
    rw_store = SSDStore(id=2, name="rw-ssd", provider="ssd", root=str(rw_root))
    assert rw_store.prune_empty_dirs() == 0
    assert target.is_dir()
    assert (rw_root / "holder/link").is_symlink()


def test_cloud_list_entries_json_file_and_rclone_failure(tmp_path: Path, monkeypatch) -> None:
    import base64

    qx_hex = QuickXorHash(b"onedrive").hexdigest()
    qx_b64 = base64.b64encode(bytes.fromhex(qx_hex)).decode("ascii")
    dump = tmp_path / "listing.json"
    dump.write_text(
        lsjson(
            [
                {"Path": "folder", "Name": "folder", "Size": -1, "IsDir": True},
                {
                    "Path": "doc.gdoc",
                    "Name": "doc.gdoc",
                    "Size": -1,
                    "IsDir": False,
                    "ModTime": "2026-01-01T12:00:00.123456789Z",
                },
                {
                    "Path": "sub/file.txt",
                    "Name": "file.txt",
                    "Size": 8,
                    "IsDir": False,
                    "ModTime": "2026-01-02T00:00:00Z",
                    "Hashes": {"MD5": "ABCDEF0123456789ABCDEF0123456789", "quickxor": qx_b64},
                },
                {"Path": "skip/ignored.txt", "Name": "ignored.txt", "Size": 1, "IsDir": False},
            ]
        ),
        encoding="utf-8",
    )

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root="gdrive:")
    skips = 0

    def on_skip() -> None:
        nonlocal skips
        skips += 1

    entries = list(store.list_entries(json_file=dump, exclude_prefixes=("skip",), on_skip=on_skip))
    assert skips == 1
    assert [e.rel_path for e in entries] == ["doc.gdoc", "sub/file.txt"]
    assert entries[0].size == -1
    assert entries[0].hashes == {}
    assert entries[0].mtime is not None
    assert entries[1].hashes["md5"] == "abcdef0123456789abcdef0123456789"
    assert entries[1].hashes["quickxor"] == normalize_quickxor(qx_b64)

    # Failed remote rclone process raises RuntimeError with stderr detail
    import io
    import subprocess

    class _FakeProc:
        returncode = 7

        def __init__(self, *args, stderr=None, **kwargs):
            self.stdout = io.StringIO("[]\n")
            if stderr is not None:
                stderr.write("remote auth expired\n")

        def wait(self):
            return self.returncode

    monkeypatch.setattr(store, "is_available", lambda: True)
    monkeypatch.setattr("keepone.stores.cloud.rclone_available", lambda: True)
    monkeypatch.setattr(subprocess, "Popen", _FakeProc)

    with pytest.raises(RuntimeError, match=r"rclone failed \(7\): remote auth expired"):
        list(store.list_entries())


def test_cloud_move_fails_closed_on_probe_error(monkeypatch) -> None:
    import subprocess

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root="gdrive:")
    calls: list[list[str]] = []

    def fake_run_rclone(args, *, capture=False, check=True):
        calls.append(list(args))
        if args[-1].endswith("src.txt"):
            return subprocess.CompletedProcess(
                args, 0, stdout='[{"Path":"src.txt","Size":1}]', stderr=""
            )
        return subprocess.CompletedProcess(args, 7, stdout="", stderr="transient error")

    monkeypatch.setattr("keepone.stores.cloud.rclone_available", lambda: True)
    monkeypatch.setattr(store, "is_available", lambda: True)
    monkeypatch.setattr("keepone.stores.cloud.run_rclone", fake_run_rclone)

    with pytest.raises(RuntimeError, match=r"rclone lsjson failed \(7\): transient error"):
        store.move("src.txt", "dst.txt")
    assert all(c[0] != "moveto" for c in calls)
