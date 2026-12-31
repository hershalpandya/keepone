from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import lsjson, record_rclone_calls, write
from store_contract_checks import (
    StoreFixture,
    check_free_bytes,
    check_hash_entries,
    check_is_available,
    check_list_entries_and_exclude_prefixes,
    check_move,
    check_prune_empty_dirs,
    check_quarantine,
    check_read_bytes,
    check_read_text,
    check_verify,
)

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
    VolumeInfo,
    VolumeInspector,
    create_store,
    register_store,
    registered_providers,
)
from keepone.stores import registry as store_registry
from keepone.stores.base import DuplicateCloudPathError, EmptyDirError
from keepone.stores.cloud import (
    GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES,
    GenericRcloneStore,
    GoogleDriveStore,
    OneDriveStore,
    RcloneCloudStore,
)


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
        s.read_bytes("a.txt")
    with pytest.raises(UnsupportedOperation):
        s.read_text("a.txt")
    with pytest.raises(UnsupportedOperation):
        s.listed_for_reading(["a.txt"])
    with pytest.raises(UnsupportedOperation):
        s.prune_empty_dirs(["a"])


def test_local_carry_empty_dirs_refuses_readonly_and_symlink_escape(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    outside = tmp_path / "outside"
    (src_root / "proj/sub/escaped").mkdir(parents=True)
    dst_root.mkdir()
    outside.mkdir()

    # Read-only destination store must refuse carry_empty_dirs (T4).
    class _ROInspector(VolumeInspector):
        def inspect(self, path: Path) -> VolumeInfo:
            return VolumeInfo(filesystem="ntfs", writable=False, mount_point=str(dst_root))

    src_store = SSDStore(id=1, name="src", provider="ssd", root=str(src_root))
    ro_dst = HDDStore(
        id=2, name="dst", provider="hdd", root=str(dst_root), volume_inspector=_ROInspector()
    )
    with pytest.raises(UnsupportedOperation):
        ro_dst.carry_empty_dirs("proj", "src/proj", src_store=src_store)

    # Symlink inside dst_dir must be refused rather than creating dirs outside dst_root (S1/A3).
    rw_dst = HDDStore(id=2, name="dst", provider="hdd", root=str(dst_root))
    (dst_root / "src/proj").mkdir(parents=True)
    os.symlink(outside, dst_root / "src/proj/sub")
    with pytest.raises(ValueError, match="symbolic link"):
        rw_dst.carry_empty_dirs("proj", "src/proj", src_store=src_store)
    assert not (outside / "escaped").exists()

    # V3: empty dst_dir="" carries subdirectories into dst_root safely.
    dst_empty = tmp_path / "dst_empty"
    dst_empty.mkdir()
    rw_empty = HDDStore(id=3, name="dst_empty", provider="hdd", root=str(dst_empty))
    rw_empty.carry_empty_dirs("proj", "", src_store=src_store)
    assert (dst_empty / "sub/escaped").is_dir()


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

    # schema v6 uses stores table, store_id column, tags table, and known_paths table
    ver = catalog.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    assert ver == "6"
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
        assert caps.supports_empty_dirs is True
        assert caps.supports_unhashable_docs is False
        assert caps.hash_algorithms == ("sha256", "md5", "sha1", "quickxor")
        assert caps.daily_upload_limit_bytes is None
    elif any_store.provider == "gdrive":
        assert isinstance(s, GoogleDriveStore)
        assert isinstance(s, RcloneCloudStore)
        assert s.is_local is False
        assert caps.supports_local_hash is False
        assert caps.supports_quarantine is False
        assert caps.supports_server_side_move is True
        assert caps.supports_empty_dirs is True
        assert caps.supports_unhashable_docs is True
        assert caps.hash_algorithms == ("md5", "sha1", "sha256")
        assert caps.daily_upload_limit_bytes == GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES
    elif any_store.provider == "onedrive":
        assert isinstance(s, OneDriveStore)
        assert isinstance(s, RcloneCloudStore)
        assert s.is_local is False
        assert caps.supports_local_hash is False
        assert caps.supports_quarantine is False
        assert caps.supports_server_side_move is True
        assert caps.supports_empty_dirs is True
        assert caps.supports_unhashable_docs is False
        assert caps.hash_algorithms == ("quickxor",)
        assert caps.daily_upload_limit_bytes is None
    else:
        assert isinstance(s, GenericRcloneStore)
        assert isinstance(s, RcloneCloudStore)
        assert s.is_local is False
        assert caps.supports_local_hash is False
        assert caps.supports_quarantine is False
        assert caps.supports_server_side_move is True
        assert caps.supports_empty_dirs is False
        assert caps.supports_unhashable_docs is False
        assert caps.hash_algorithms == ()
        assert caps.daily_upload_limit_bytes is None


def test_contract_is_available(any_store: StoreFixture) -> None:
    check_is_available(any_store)


def test_contract_list_entries_and_exclude_prefixes(any_store: StoreFixture) -> None:
    check_list_entries_and_exclude_prefixes(any_store)


def test_contract_hash_entries(any_store: StoreFixture) -> None:
    check_hash_entries(any_store)


def test_contract_free_bytes(any_store: StoreFixture) -> None:
    check_free_bytes(any_store)


def test_contract_move(any_store: StoreFixture) -> None:
    check_move(any_store)


def test_contract_quarantine(any_store: StoreFixture) -> None:
    check_quarantine(any_store)


def test_contract_verify(any_store: StoreFixture) -> None:
    check_verify(any_store)


def test_contract_read_bytes(any_store: StoreFixture) -> None:
    check_read_bytes(any_store)


def test_local_read_bytes_rejects_symlinks(local_store: StoreFixture, tmp_path: Path) -> None:
    root = local_store.root
    write(root, "real/file.bin", b"inside-bytes")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret-bytes")

    os.symlink(root / "real/file.bin", root / "link.bin")
    os.symlink(root / "real", root / "linkdir")
    os.symlink(outside, root / "escape_link.bin")

    for from_end in (False, True):
        with pytest.raises(FileNotFoundError):
            local_store.store.read_bytes("link.bin", max_bytes=6, from_end=from_end)
        with pytest.raises(FileNotFoundError):
            local_store.store.read_bytes("linkdir/file.bin", max_bytes=6, from_end=from_end)
        with pytest.raises(ValueError):
            local_store.store.read_bytes("escape_link.bin", max_bytes=6, from_end=from_end)


def test_contract_read_text(any_store: StoreFixture) -> None:
    check_read_text(any_store)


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
    check_prune_empty_dirs(any_store)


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
        ro_store.prune_empty_dirs(["empty"])
    assert (ro_root / "empty").is_dir()

    rw_root = tmp_path / "rw-drive"
    target = tmp_path / "external-empty"
    target.mkdir()
    (rw_root / "holder").mkdir(parents=True)
    os.symlink(target, rw_root / "holder/link")
    rw_store = SSDStore(id=2, name="rw-ssd", provider="ssd", root=str(rw_root))
    assert rw_store.prune_empty_dirs(["holder/link", "holder"]) == 0
    assert target.is_dir()
    assert (rw_root / "holder/link").is_symlink()


def test_cloud_list_entries_json_file(tmp_path: Path) -> None:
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


def test_cloud_move_fails_closed_on_probe_error(monkeypatch) -> None:
    import subprocess

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root="gdrive:")
    calls: list[list[str]] = []

    def fake_run_rclone(args, *, capture=False, check=True):
        calls.append(list(args))
        if args[-1].endswith("src.txt"):
            return subprocess.CompletedProcess(
                args, 0, stdout='{"Path":"src.txt","Size":1,"IsDir":false}', stderr=""
            )
        return subprocess.CompletedProcess(args, 7, stdout="", stderr="transient error")

    monkeypatch.setattr("keepone.stores.cloud.rclone_available", lambda: True)
    monkeypatch.setattr(store, "is_available", lambda: True)
    monkeypatch.setattr("keepone.stores.cloud.run_rclone", fake_run_rclone)

    with pytest.raises(RuntimeError, match=r"rclone lsjson failed \(7\): transient error"):
        store.move("src.txt", "dst.txt")
    assert all(c[0] != "moveto" for c in calls)


def test_cloud_stat_exists_for_files_and_dirs(tmp_path: Path, fake_rclone, monkeypatch) -> None:
    import subprocess

    root = tmp_path / "cloud"
    write(root, "file.txt", b"data")
    (root / "empty_dir").mkdir(parents=True)
    write(root, "nonempty_dir/child.txt", b"child")

    store = GenericRcloneStore(id=1, name="rc", provider="rclone", root=str(root))
    assert store.exists("file.txt") is True
    assert store.exists("empty_dir") is True
    assert store.exists("nonempty_dir") is True
    assert store.exists("missing.txt") is False

    for code in (3, 4):
        monkeypatch.setattr(
            "keepone.stores.cloud.run_rclone",
            lambda args, *, capture=False, check=True, rc=code: subprocess.CompletedProcess(
                args, rc, stdout="", stderr="not found"
            ),
        )
        assert store.exists("missing.txt") is False


def test_cloud_move_rejects_dir_source_and_dir_destination(tmp_path: Path, fake_rclone) -> None:
    root = tmp_path / "cloud"
    write(root, "src.txt", b"payload")
    (root / "src_dir").mkdir(parents=True)
    (root / "empty_dst_dir").mkdir(parents=True)
    write(root, "nonempty_dst_dir/child.txt", b"child")
    write(root, "occupied.txt", b"stay")

    store = GenericRcloneStore(id=1, name="rc", provider="rclone", root=str(root))

    with pytest.raises(FileNotFoundError):
        store.move("src_dir", "new_dst")
    with pytest.raises(FileNotFoundError):
        store.move("no_such_file.txt", "new_dst")
    with pytest.raises(FileExistsError):
        store.move("src.txt", "occupied.txt")
    with pytest.raises(FileExistsError):
        store.move("src.txt", "empty_dst_dir")
    with pytest.raises(FileExistsError):
        store.move("src.txt", "nonempty_dst_dir")

    assert (root / "src.txt").read_bytes() == b"payload"
    assert (root / "occupied.txt").read_bytes() == b"stay"
    assert (root / "src_dir").is_dir()


def test_cloud_holds_rejects_dir_and_not_found(tmp_path: Path, fake_rclone, monkeypatch) -> None:
    import subprocess

    root = tmp_path / "cloud"
    payload = b"hash me"
    digest = hashlib.sha256(payload).hexdigest()
    write(root, "file.txt", payload)
    (root / "folder").mkdir(parents=True)

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    assert store.holds("file.txt", digest) is True
    assert store.holds("file.txt", "0" * 64) is False
    assert store.holds("folder", digest) is False

    for code in (3, 4):
        monkeypatch.setattr(
            "keepone.stores.cloud.run_rclone",
            lambda args, *, capture=False, check=True, rc=code: subprocess.CompletedProcess(
                args, rc, stdout="", stderr="not found"
            ),
        )
        assert store.holds("file.txt", digest) is False


def test_cloud_read_bytes_dir_raises_not_found_without_cat(
    tmp_path: Path, fake_rclone, monkeypatch
) -> None:
    root = tmp_path / "cloud"
    (root / "docs/empty_dir").mkdir(parents=True)
    write(root, "docs/nonempty_dir/child.bin", b"child")

    def fail_cat(*args, **kwargs):
        raise AssertionError("rclone cat must not be invoked for directories")

    monkeypatch.setattr("keepone.stores.cloud.run_rclone_bytes", fail_cat)

    store = GenericRcloneStore(id=1, name="rc", provider="rclone", root=str(root))
    for folder in ("docs/empty_dir", "docs/nonempty_dir"):
        for size in (0, 16):
            for from_end in (False, True):
                with pytest.raises(FileNotFoundError):
                    store.read_bytes(folder, max_bytes=size, from_end=from_end)


def test_cloud_read_bytes_refuses_known_duplicates_without_cat(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    import keepone.stores.cloud as cloud_mod

    root = tmp_path / "cloud"
    write(root, "dup.bin", b"0123456789")
    write(root, "clean.bin", b"abcdefghij")
    (root / ".fake-rclone-duplicates").write_text("dup.bin\n")

    def fail_cat(*args, **kwargs):
        raise AssertionError("rclone cat must not be invoked for duplicate cloud paths")

    # Case 1: after list_entries()
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    list(store.list_entries())
    assert store.duplicate_paths == frozenset({"dup.bin"})
    with fake_rclone.context() as mp:
        mp.setattr(cloud_mod, "run_rclone_bytes", fail_cat)
        for from_end in (False, True):
            with pytest.raises(DuplicateCloudPathError, match="rclone dedupe"):
                store.read_bytes("dup.bin", max_bytes=4, from_end=from_end)

    # Case 2: inside batch_listing() on a fresh store instance
    fresh = GoogleDriveStore(id=2, name="gd-fresh", provider="gdrive", root=str(root))
    with fresh.batch_listing():
        with fake_rclone.context() as mp:
            mp.setattr(cloud_mod, "run_rclone_bytes", fail_cat)
            for from_end in (False, True):
                with pytest.raises(DuplicateCloudPathError, match="rclone dedupe"):
                    fresh.read_bytes("dup.bin", max_bytes=4, from_end=from_end)
        # Clean file still reads normally inside batch_listing().
        assert fresh.read_bytes("clean.bin", max_bytes=4, from_end=True) == b"ghij"


def test_cloud_read_bytes_dispatches_head_vs_tail_and_skips_cat_for_zero(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    import keepone.stores.cloud as cloud_mod

    root = tmp_path / "cloud"
    write(root, "sample.bin", b"0123456789abcdef")

    real_run_bytes = cloud_mod.run_rclone_bytes
    cat_calls: list[list[str]] = []

    def spy_run_bytes(args: list[str], *, check: bool = True):
        cat_calls.append(list(args))
        return real_run_bytes(args, check=check)

    fake_rclone.setattr(cloud_mod, "run_rclone_bytes", spy_run_bytes)
    store = GenericRcloneStore(id=1, name="rc", provider="rclone", root=str(root))

    assert store.read_bytes("sample.bin", max_bytes=5, from_end=False) == b"01234"
    assert cat_calls[-1][:3] == ["cat", "--head", "5"]

    assert store.read_bytes("sample.bin", max_bytes=5, from_end=True) == b"bcdef"
    assert cat_calls[-1][:3] == ["cat", "--tail", "5"]

    cat_calls.clear()
    assert store.read_bytes("sample.bin", max_bytes=0, from_end=False) == b""
    assert store.read_bytes("sample.bin", max_bytes=0, from_end=True) == b""
    assert cat_calls == []


def test_cloud_read_bytes_never_returns_more_than_max_bytes(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    write(root, "sample.bin", b"0123456789")
    fake_rclone.setattr(
        "keepone.stores.cloud.run_rclone_bytes",
        lambda args, *, check=True: subprocess.CompletedProcess(args, 0, b"0123456789", b""),
    )
    store = GenericRcloneStore(id=1, name="rc", provider="rclone", root=str(root))

    assert store.read_bytes("sample.bin", max_bytes=4) == b"0123"
    assert store.read_bytes("sample.bin", max_bytes=4, from_end=True) == b"6789"


def test_cloud_listed_for_reading_lists_once_then_only_cats(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    write(root, "a.bin", b"aaaa1111")
    write(root, "sub/b.bin", b"bbbb2222")
    write(root, "other.bin", b"other")
    (root / "folder").mkdir()
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    calls = record_rclone_calls(fake_rclone)

    def commands() -> list[str]:
        out = ["stat" if "--stat" in c else c[0] for c in calls]
        calls.clear()
        return out

    wanted = ["a.bin", "sub/b.bin", "gone.bin", "folder", "../escape.bin"]
    with store.listed_for_reading(wanted) as entries:
        assert sorted(entries) == ["a.bin", "sub/b.bin"]
        assert entries["sub/b.bin"].size == 8
        assert entries["sub/b.bin"].hashes["md5"] == hashlib.md5(b"bbbb2222").hexdigest()
        assert entries["sub/b.bin"].mtime is not None
        assert store.read_bytes("a.bin", max_bytes=4) == b"aaaa"
        assert store.read_bytes("sub/b.bin", max_bytes=4, from_end=True) == b"2222"
        assert store.read_bytes("a.bin", max_bytes=0) == b""
        assert commands() == ["lsjson", "cat", "cat"]

        # A path that was not asked for is checked as usual.
        assert store.read_bytes("other.bin") == b"other"
        assert commands() == ["lsjson", "stat", "cat"]
        with pytest.raises(FileNotFoundError):
            store.read_bytes("gone.bin")
        with pytest.raises(RuntimeError, match="nested"), store.listed_for_reading([]):
            pass
        calls.clear()

    assert store.read_bytes("a.bin") == b"aaaa1111"
    assert commands() == ["lsjson", "stat", "cat"]

    with pytest.raises(KeyError), store.listed_for_reading(["a.bin"]):
        raise KeyError("caller failed")
    calls.clear()
    assert store.read_bytes("a.bin") == b"aaaa1111"
    assert commands() == ["lsjson", "stat", "cat"]


def test_cloud_listed_for_reading_leaves_out_and_remembers_duplicates(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    write(root, "dup.bin", b"0123456789")
    write(root, "clean.bin", b"abcdefghij")
    (root / ".fake-rclone-duplicates").write_text("dup.bin\n")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))

    with store.listed_for_reading(["dup.bin", "clean.bin"]) as entries:
        assert list(entries) == ["clean.bin"]
        with pytest.raises(DuplicateCloudPathError, match="rclone dedupe"):
            store.read_bytes("dup.bin")
    assert store.duplicate_paths == frozenset({"dup.bin"})


def test_cloud_listed_for_reading_follows_onedrive_case_rule(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    write(root, "Photos/Holiday.jpg", b"photo")
    store = OneDriveStore(id=1, name="od", provider="onedrive", root=str(root))

    with store.listed_for_reading(["photos/HOLIDAY.JPG", "Photos/Holiday.jpg"]) as entries:
        assert sorted(entries) == ["Photos/Holiday.jpg", "photos/HOLIDAY.JPG"]
        assert entries["photos/HOLIDAY.JPG"].rel_path == "Photos/Holiday.jpg"
        assert store.read_bytes("PHOTOS/holiday.jpg") == b"photo"


def test_cloud_listed_for_reading_failure_leaves_no_state(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))

    with (
        pytest.raises(RuntimeError, match="rclone failed"),
        store.listed_for_reading(["a.bin"]),
    ):
        pytest.fail("a failed listing must not open the context")

    write(root, "a.bin", b"back again")
    calls = record_rclone_calls(fake_rclone)
    assert store.read_bytes("a.bin") == b"back again"
    assert [c[0] for c in calls] == ["lsjson", "lsjson", "cat"]
    with store.listed_for_reading(["a.bin"]) as entries:
        assert list(entries) == ["a.bin"]


@pytest.mark.parametrize("size", ["minus one", "absent"])
def test_cloud_read_bytes_refuses_tail_of_unknown_size(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch, size: str
) -> None:
    root = tmp_path / "cloud"
    write(root, "report.gdoc", b"0123456789")
    if size == "minus one":
        fake_rclone.setenv("FAKE_RCLONE_GDOCS", "report.gdoc")
    else:
        fake = sys.modules["keepone_tests_fake_rclone"]
        make = fake._make_file_entry

        def make_without_size(*args: Any, **kwargs: Any) -> dict[str, object]:
            entry = make(*args, **kwargs)
            del entry["Size"]
            return entry

        fake_rclone.setattr(fake, "_make_file_entry", make_without_size)
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    calls = record_rclone_calls(fake_rclone)

    def check() -> None:
        calls.clear()
        with pytest.raises(UnsupportedOperation, match="size is unknown"):
            store.read_bytes("report.gdoc", max_bytes=4, from_end=True)
        assert store.read_bytes("report.gdoc", max_bytes=0, from_end=True) == b""
        assert [c for c in calls if c[0] == "cat"] == []
        assert store.read_bytes("report.gdoc", max_bytes=4) == b"0123"

    check()
    with store.listed_for_reading(["report.gdoc"]) as entries:
        assert entries["report.gdoc"].size == -1
        check()


def test_cloud_read_text_dir_raises_not_found_without_cat(
    tmp_path: Path, fake_rclone, monkeypatch
) -> None:
    root = tmp_path / "cloud"
    (root / "docs/empty_dir").mkdir(parents=True)
    write(root, "docs/nonempty_dir/child.txt", b"child")

    def fail_cat(*args, **kwargs):
        raise AssertionError("rclone cat must not be invoked for directories")

    monkeypatch.setattr("keepone.stores.cloud.run_rclone_bytes", fail_cat)

    store = GenericRcloneStore(id=1, name="rc", provider="rclone", root=str(root))
    for size in (0, 4096):
        with pytest.raises(FileNotFoundError):
            store.read_text("docs/empty_dir", max_bytes=size)
        with pytest.raises(FileNotFoundError):
            store.read_text("docs/nonempty_dir", max_bytes=size)


@pytest.mark.parametrize(
    ("post_src", "post_dst", "should_raise"),
    [
        (
            (0, '{"Path":"src.txt","Size":1,"IsDir":false}', ""),
            (0, '{"Path":"dst.txt","Size":1,"IsDir":false}', ""),
            True,
        ),
        # Absent paths return rc=4; rc=0 with "null" now fails closed (S6).
        ((4, "", "not found"), (4, "", "not found"), True),
        (
            (4, "", "not found"),
            (0, '{"Path":"dst.txt","Size":-1,"IsDir":true}', ""),
            True,
        ),
        (
            (4, "", "not found"),
            (0, '{"Path":"dst.txt","Size":1,"IsDir":false}', ""),
            False,
        ),
    ],
)
def test_cloud_move_post_moveto_error_recovery(
    monkeypatch,
    post_src: tuple[int, str, str],
    post_dst: tuple[int, str, str],
    should_raise: bool,
) -> None:
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root="gdrive:")
    moved = False

    def fake_run_rclone(args, *, capture=False, check=True):
        nonlocal moved
        if args[0] == "moveto":
            moved = True
            raise RuntimeError("rclone moveto failed (1): network blip")
        target = args[-1]
        if not moved:
            if target.endswith("src.txt"):
                return subprocess.CompletedProcess(
                    args, 0, stdout='{"Path":"src.txt","Size":1,"IsDir":false}', stderr=""
                )
            return subprocess.CompletedProcess(args, 4, stdout="", stderr="not found")
        rc, out, err = post_src if target.endswith("src.txt") else post_dst
        return subprocess.CompletedProcess(args, rc, stdout=out, stderr=err)

    monkeypatch.setattr("keepone.stores.cloud.rclone_available", lambda: True)
    monkeypatch.setattr("keepone.stores.cloud.run_rclone", fake_run_rclone)

    if should_raise:
        with pytest.raises(RuntimeError, match="network blip"):
            store.move("src.txt", "dst.txt")
    else:
        assert store.move("src.txt", "dst.txt") == "dst.txt"


def test_cloud_verify_duplicate_paths(catalog: Catalog, tmp_path: Path, fake_rclone) -> None:
    root = tmp_path / "cloud"
    ok_data = b"ok payload"
    dup_data = b"dup payload"
    write(root, "ok.bin", ok_data)
    write(root, "dup.bin", dup_data)
    write(root, "extra_dup.bin", b"uncataloged dup")
    rec = catalog.add_store("gd-dup", str(root), provider="gdrive")
    for name, data in (("ok.bin", ok_data), ("dup.bin", dup_data)):
        catalog.upsert_file(
            rec.id,
            name,
            len(data),
            1.0,
            hashes={
                "md5": hashlib.md5(data).hexdigest(),
                "sha1": hashlib.sha1(data).hexdigest(),
                "sha256": hashlib.sha256(data).hexdigest(),
            },
            seen_at=1.0,
        )
    catalog.commit()

    dup_marker = root / ".fake-rclone-duplicates"
    dup_marker.write_text("dup.bin\nextra_dup.bin\n")
    store = catalog.open_store(rec.name)
    assert isinstance(store, GoogleDriveStore)

    res = store.verify(catalog)
    assert res.ok == 1
    assert res.corrupted == []
    assert res.missing == []
    assert res.not_hashed == 0
    assert res.unreadable == ["dup.bin"]
    assert res.new == 1
    assert len(res.warnings) == 2
    assert all("rclone dedupe" in w for w in res.warnings)
    assert any("dup.bin" in w for w in res.warnings)
    assert any("extra_dup.bin" in w for w in res.warnings)
    assert store.duplicate_paths == frozenset({"dup.bin", "extra_dup.bin"})

    dup_marker.unlink()
    res = store.verify(catalog)
    assert res.ok == 2
    assert res.unreadable == []
    assert res.warnings == []
    assert store.duplicate_paths == frozenset()


def test_cloud_holds_refuses_known_duplicates_without_extra_probes(
    tmp_path: Path, fake_rclone, monkeypatch
) -> None:
    import keepone.stores.cloud as cloud_mod

    root = tmp_path / "cloud"
    dup_data = b"dup bytes"
    clean_data = b"clean bytes"
    sha_dup = hashlib.sha256(dup_data).hexdigest()
    sha_clean = hashlib.sha256(clean_data).hexdigest()
    write(root, "dup.bin", dup_data)
    write(root, "clean.bin", clean_data)
    dup_marker = root / ".fake-rclone-duplicates"
    dup_marker.write_text("dup.bin\n")

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    list(store.list_entries())
    assert store.duplicate_paths == frozenset({"dup.bin"})

    real_run = cloud_mod.run_rclone
    calls: list[list[str]] = []

    def spy_run(args, *, capture=False, check=True):
        calls.append(list(args))
        return real_run(args, capture=capture, check=check)

    monkeypatch.setattr(cloud_mod, "run_rclone", spy_run)

    assert store.holds("dup.bin", sha_dup) is False
    assert calls == []

    assert store.holds("clean.bin", sha_clean) is True
    assert len(calls) == 1
    assert calls[0][0] == "lsjson"
    assert "--stat" in calls[0]
    assert "--files-from-raw" not in calls[0]

    dup_marker.unlink()
    list(store.list_entries())
    assert store.duplicate_paths == frozenset()
    calls.clear()
    assert store.holds("dup.bin", sha_dup) is True
    assert len(calls) == 1
    assert calls[0][0] == "lsjson"
    assert "--stat" in calls[0]


def test_cloud_carry_empty_dirs_from_local(tmp_path: Path, fake_rclone, monkeypatch) -> None:
    import keepone.stores.cloud as cloud_mod

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    outside = tmp_path / "outside"
    (src_root / "repo/.git/refs/heads").mkdir(parents=True)
    (src_root / "repo/empty/nested").mkdir(parents=True)
    write(src_root, "repo/nonempty/file.txt", b"stay")
    (outside / "secret_empty").mkdir(parents=True)
    os.symlink(outside, src_root / "repo/escape_link")
    dst_root.mkdir()

    src_store = SSDStore(id=1, name="src", provider="ssd", root=str(src_root))
    dst_store = GoogleDriveStore(id=2, name="gd", provider="gdrive", root=str(dst_root))

    real_run = cloud_mod.run_rclone
    mkdir_targets: list[str] = []

    def spy_run(args, *, capture=False, check=True):
        if args and args[0] == "mkdir":
            mkdir_targets.append(args[1])
        return real_run(args, capture=capture, check=check)

    monkeypatch.setattr(cloud_mod, "run_rclone", spy_run)

    dst_store.carry_empty_dirs("repo", "backup/repo", src_store=src_store)
    assert (dst_root / "backup/repo/.git/refs/heads").is_dir()
    assert (dst_root / "backup/repo/empty/nested").is_dir()
    assert not (dst_root / "backup/repo/nonempty").exists()
    assert not (dst_root / "backup/repo/escape_link").exists()
    assert not (dst_root / "backup/repo/escape_link/secret_empty").exists()
    assert sorted(Path(t).relative_to(dst_root).as_posix() for t in mkdir_targets) == [
        "backup/repo/.git/refs/heads",
        "backup/repo/empty/nested",
    ]

    # Empty src_dir="" and empty dst_dir="" carry from root into root.
    dst_empty = tmp_path / "dst_empty"
    dst_empty.mkdir()
    dst_empty_store = OneDriveStore(id=3, name="od", provider="onedrive", root=str(dst_empty))
    mkdir_targets.clear()
    dst_empty_store.carry_empty_dirs("", "", src_store=src_store)
    assert (dst_empty / "repo/.git/refs/heads").is_dir()
    assert (dst_empty / "repo/empty/nested").is_dir()
    assert not (dst_empty / "repo/nonempty").exists()
    assert not (dst_empty / "repo/escape_link").exists()

    # Traversal / escape paths are refused.
    for bad in ("../escape", "a/../b", "/abs"):
        with pytest.raises(ValueError):
            dst_store.carry_empty_dirs("repo", bad, src_store=src_store)
    with pytest.raises(ValueError):
        dst_store.carry_empty_dirs("../escape", "dst", src_store=src_store)


def test_cloud_carry_empty_dirs_from_cloud(tmp_path: Path, fake_rclone, monkeypatch) -> None:
    import keepone.stores.cloud as cloud_mod

    src_root = tmp_path / "src_cloud"
    dst_root = tmp_path / "dst_cloud"
    (src_root / "repo/.git/refs/heads").mkdir(parents=True)
    (src_root / "repo/empty/deep").mkdir(parents=True)
    write(src_root, "repo/nonempty/file.txt", b"data")
    dst_root.mkdir()

    src_store = GoogleDriveStore(id=1, name="gd-src", provider="gdrive", root=str(src_root))
    dst_store = OneDriveStore(id=2, name="od-dst", provider="onedrive", root=str(dst_root))

    real_run = cloud_mod.run_rclone
    mkdir_calls: list[list[str]] = []

    def spy_run(args, *, capture=False, check=True):
        if args and args[0] == "mkdir":
            mkdir_calls.append(list(args))
        return real_run(args, capture=capture, check=check)

    monkeypatch.setattr(cloud_mod, "run_rclone", spy_run)

    # Cloud -> cloud with explicit dst_dir.
    dst_store.carry_empty_dirs("repo", "copy/repo", src_store=src_store)
    assert (dst_root / "copy/repo/.git/refs/heads").is_dir()
    assert (dst_root / "copy/repo/empty/deep").is_dir()
    assert not (dst_root / "copy/repo/nonempty").exists()
    assert sorted(Path(c[1]).relative_to(dst_root).as_posix() for c in mkdir_calls) == [
        "copy/repo/.git/refs/heads",
        "copy/repo/empty/deep",
    ]

    # src_store=None defaults to self, and dst_dir="" targets root.
    mkdir_calls.clear()
    src_store.carry_empty_dirs("repo", "")
    assert (src_root / ".git/refs/heads").is_dir()
    assert (src_root / "empty/deep").is_dir()
    assert not (src_root / "nonempty").exists()

    # Source tree with no empty directories exits early without calling mkdir.
    no_empty_root = tmp_path / "no_empty"
    write(no_empty_root, "only/files/here.txt", b"hello")
    no_empty_store = GoogleDriveStore(
        id=3, name="gd-ne", provider="gdrive", root=str(no_empty_root)
    )
    mkdir_calls.clear()
    dst_store.carry_empty_dirs("only", "no_empty_dst", src_store=no_empty_store)
    assert mkdir_calls == []
    assert not (dst_root / "no_empty_dst").exists()


def test_cloud_carry_empty_dirs_errors_and_unrelated_src(
    tmp_path: Path, fake_rclone, monkeypatch
) -> None:
    import keepone.stores.cloud as cloud_mod

    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    (src_root / "proj/empty").mkdir(parents=True)
    dst_root.mkdir()

    src_store = SSDStore(id=1, name="src", provider="ssd", root=str(src_root))
    generic_dst = GenericRcloneStore(id=2, name="rc", provider="rclone", root=str(dst_root))

    # rclone mkdir failure raises EmptyDirError even on GenericRcloneStore.
    monkeypatch.setenv("FAKE_RCLONE_MKDIR_FAIL", "1")
    with pytest.raises(EmptyDirError, match="rclone mkdir"):
        generic_dst.carry_empty_dirs("proj", "out", src_store=src_store)

    # Offline destination raises FileNotFoundError (NOT EmptyDirError) even on GenericRcloneStore.
    monkeypatch.delenv("FAKE_RCLONE_MKDIR_FAIL", raising=False)
    missing_dst = GenericRcloneStore(
        id=3, name="missing", provider="rclone", root=str(tmp_path / "does-not-exist")
    )
    with pytest.raises(FileNotFoundError):
        missing_dst.carry_empty_dirs("proj", "out", src_store=src_store)

    # Unrelated non-local, non-cloud Store subclass is a no-op.
    real_run = cloud_mod.run_rclone
    mkdir_calls: list[list[str]] = []

    def spy_run(args, *, capture=False, check=True):
        if args and args[0] == "mkdir":
            mkdir_calls.append(list(args))
        return real_run(args, capture=capture, check=check)

    monkeypatch.setattr(cloud_mod, "run_rclone", spy_run)
    unrelated = _ReadOnlyStore(id=4, name="ro", provider="custom", root="ro:")
    generic_dst.carry_empty_dirs("proj", "out", src_store=unrelated)
    assert mkdir_calls == []


def test_cloud_verify_zero_byte_empty_hashes(
    catalog: Catalog, tmp_path: Path, fake_rclone, monkeypatch
) -> None:
    root = tmp_path / "cloud"
    write(root, "empty_hashed.bin", b"")
    write(root, "empty_unhashed.bin", b"")
    write(root, "nonempty_unhashed.bin", b"abc")
    write(root, "size_mismatch.bin", b"not-empty")

    rec = catalog.add_store("gd-empty", str(root), provider="gdrive")
    empty_sha256 = hashlib.sha256(b"").hexdigest()
    catalog.upsert_file(rec.id, "empty_hashed.bin", 0, None, hashes={"sha256": empty_sha256})
    catalog.upsert_file(rec.id, "empty_unhashed.bin", 0, None)
    catalog.upsert_file(rec.id, "nonempty_unhashed.bin", 3, None)
    catalog.upsert_file(rec.id, "size_mismatch.bin", 0, None, hashes={"sha256": empty_sha256})
    catalog.commit()

    store = catalog.open_store(rec.name)
    assert isinstance(store, GoogleDriveStore)

    # When remote omits hashes for 0-byte files: matching 0-byte rows count as ok,
    # non-empty unhashed stays not_hashed, and 0-byte vs non-zero live stays corrupted.
    monkeypatch.setenv("FAKE_RCLONE_OMIT_EMPTY_HASHES", "1")
    res = store.verify(catalog)
    assert res.ok == 2
    assert res.not_hashed == 1
    assert res.corrupted == ["size_mismatch.bin"]
    assert res.missing == []

    # Without OMIT_EMPTY_HASHES (remote emits hashes for 0-byte files):
    # mismatched hash on a 0-byte file counts as corrupted, and unhashed 0-byte row
    # verified against empty-bytes remote hashes now counts as ok (B5).
    monkeypatch.delenv("FAKE_RCLONE_OMIT_EMPTY_HASHES", raising=False)
    catalog.upsert_file(rec.id, "empty_hashed.bin", 0, None, hashes={"sha256": "0" * 64})
    catalog.commit()
    res_with_hashes = store.verify(catalog)
    assert res_with_hashes.ok == 1
    assert res_with_hashes.not_hashed == 1
    assert sorted(res_with_hashes.corrupted) == ["empty_hashed.bin", "size_mismatch.bin"]
    assert res_with_hashes.missing == []

    # Non-empty file with empty Hashes: {} on remote stays not_hashed, never ok (T6 / M63).
    catalog.upsert_file(rec.id, "nonempty_nohash.bin", 10, None)
    catalog.commit()
    nohash_listing = lsjson(
        [
            {"Path": "nonempty_nohash.bin", "Name": "nonempty_nohash.bin", "Size": 10, "Hashes": {}}
        ]
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            subprocess,
            "Popen",
            lambda *_a, **_kw: type(
                "_NoHashPopen",
                (),
                {
                    "returncode": 0,
                    "stdout": io.StringIO(nohash_listing),
                    "stderr": io.StringIO(""),
                    "poll": lambda self: 0,
                    "wait": lambda self: 0,
                },
            )(),
        )
        res_nonempty = store.verify(catalog)
    assert res_nonempty.ok == 0
    assert res_nonempty.not_hashed == 1


def test_cloud_prune_empty_dirs_protected_nonempty_and_missing_tree(
    tmp_path: Path, fake_rclone
) -> None:
    root = tmp_path / "cloud"
    (root / ".keepone/sub").mkdir(parents=True)
    (root / QUARANTINE_DIR / "sub").mkdir(parents=True)
    (root / "has_file/empty_sub").mkdir(parents=True)
    write(root, "has_file/keep.txt", b"stay")
    (root / "empty_repo/.git/refs/heads").mkdir(parents=True)

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    removed = store.prune_empty_dirs(
        [],
        moved_trees=[".keepone", QUARANTINE_DIR, "has_file", "missing_tree", "empty_repo"],
    )
    assert removed == 4
    assert (root / ".keepone/sub").is_dir()
    assert (root / QUARANTINE_DIR / "sub").is_dir()
    assert (root / "has_file/empty_sub").is_dir()
    assert (root / "has_file/keep.txt").is_file()
    assert not (root / "empty_repo").exists()


def test_cloud_remove_empty_tree_missing_child_continues_to_parent(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    child = root / "tree/a_child"
    child.mkdir(parents=True)
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    prev_run = subprocess.run
    rmdir_targets: list[str] = []

    def fail_child_missing(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and len(args) >= 2 and args[1] == "rmdir":
            target = str(args[-1])
            rmdir_targets.append(target)
            if target.endswith("/a_child"):
                child.rmdir()
                return subprocess.CompletedProcess(args, 3, "", "directory not found")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", fail_child_missing)
    assert store._remove_empty_tree("tree") == 1
    assert not (root / "tree").exists()
    assert any(t.endswith("/a_child") for t in rmdir_targets)
    assert any(t.endswith("/tree") for t in rmdir_targets)


def test_cloud_is_missing_error_branches_in_isolation(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    write(root, "doc.txt", b"hello")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    prev_run = subprocess.run

    for rc, err, should_be_missing in (
        (3, "", True),
        (4, "", True),
        (1, "object not found", True),
        (1, "bucket doesn't exist", True),
        (1, "no such file", True),
        (7, "timeout", False),
    ):
        write(root, "doc.txt", b"hello")
        seen_cat = False

        def fake_cat(
            args: Any,
            *pos: Any,
            _rc: int = rc,
            _err: str = err,
            _confirm_gone: bool = should_be_missing and rc == 1,
            **kw: Any,
        ) -> Any:
            nonlocal seen_cat
            if isinstance(args, (list, tuple)) and len(args) >= 2 and args[1] == "cat":
                seen_cat = True
                return subprocess.CompletedProcess(args, _rc, b"", _err.encode())
            if (
                _confirm_gone
                and seen_cat
                and isinstance(args, (list, tuple))
                and "lsjson" in args
                and "--stat" in args
            ):
                return subprocess.CompletedProcess(args, 4, "", "")
            return prev_run(args, *pos, **kw)

        fake_rclone.setattr(subprocess, "run", fake_cat)
        if should_be_missing:
            with pytest.raises(FileNotFoundError):
                store.read_text("doc.txt")
        else:
            with pytest.raises(RuntimeError, match="timeout"):
                store.read_text("doc.txt")


def test_cloud_prune_empty_dirs_missing_child_does_not_block_parent(
    tmp_path: Path, fake_rclone
) -> None:
    root = tmp_path / "cloud"
    (root / "parent").mkdir(parents=True)
    write(root, "busy/child.txt", b"keep")

    store = GenericRcloneStore(id=1, name="rc", provider="rclone", root=str(root))
    removed = store.prune_empty_dirs(["parent/missing", "busy"])
    assert removed == 1
    assert not (root / "parent").exists()
    assert (root / "busy/child.txt").read_bytes() == b"keep"


def test_cloud_batch_listing_duplicate_path_behavior_and_no_leak(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    dup_data = b"dup bytes"
    sha_dup = hashlib.sha256(dup_data).hexdigest()
    write(root, "dup.txt", dup_data)
    write(root, "ok.txt", b"ok bytes")
    (root / ".fake-rclone-duplicates").write_text("dup.txt\n")

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    calls = record_rclone_calls(fake_rclone)

    with store.batch_listing():
        assert store.exists("dup.txt") is True
        assert store.holds("dup.txt", sha_dup) is False
        with pytest.raises(DuplicateCloudPathError, match="rclone dedupe"):
            store.move("dup.txt", "out.txt")
        with pytest.raises(DuplicateCloudPathError, match="rclone dedupe"):
            store.move("ok.txt", "dup.txt")
        assert [c for c in calls if c and c[0] == "moveto"] == []
        assert [c for c in calls if c and c[0] == "lsjson" and "--stat" in c] == []

    # No stale snapshot duplicate state leaks after exiting batch_listing().
    assert store.duplicate_paths == frozenset()


def test_cloud_batch_listing_case_sensitivity_onedrive_vs_gdrive(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    # OneDriveStore: case-insensitive destination collision and case-only rename.
    od_root = tmp_path / "onedrive"
    write(od_root, "a.txt", b"from-a")
    write(od_root, "b.txt", b"from-b")
    write(od_root, "Photos/A.jpg", b"photo")
    write(od_root, "other.jpg", b"other")
    od_store = OneDriveStore(id=1, name="od", provider="onedrive", root=str(od_root))
    calls = record_rclone_calls(fake_rclone)

    with od_store.batch_listing():
        with pytest.raises(FileExistsError):
            od_store.move("a.txt", "B.txt")
        with pytest.raises(FileExistsError):
            od_store.move("a.txt", "a.txt")
        assert [c for c in calls if c and c[0] == "moveto"] == []

        # Case-only rename succeeds without self-collision and updates snapshot cleanly.
        assert od_store.move("Photos/A.jpg", "Photos/a.jpg") == "Photos/a.jpg"
        assert od_store.exists("Photos/a.jpg") is True
        assert od_store.exists("Photos/A.jpg") is True
        calls.clear()
        with pytest.raises(FileExistsError):
            od_store.move("other.jpg", "Photos/A.JPG")
        assert [c for c in calls if c and c[0] == "moveto"] == []

    # Synthetic lsjson -R with implicit parent dir, same-path file+dir, and dup/DUP.
    dup_listing = lsjson(
        [
            {"Path": "implicit/child.txt", "Name": "child.txt", "Size": 1, "IsDir": False},
            {"Path": "clash", "Name": "clash", "Size": 1, "IsDir": False},
            {"Path": "clash", "Name": "clash", "Size": -1, "IsDir": True},
            {"Path": "dup.txt", "Name": "dup.txt", "Size": 3, "IsDir": False},
            {"Path": "DUP.txt", "Name": "DUP.txt", "Size": 3, "IsDir": False},
            {"Path": "a.txt", "Name": "a.txt", "Size": 3, "IsDir": False},
            {"Path": "b.txt", "Name": "b.txt", "Size": 3, "IsDir": False},
        ]
    )
    moveto_calls: list[list[str]] = []

    def fake_popen_dup(args: Any, *pos: Any, **kw: Any) -> Any:
        del pos, kw
        assert args[0] == "rclone" and "lsjson" in args and "-R" in args
        return type(
            "_StaticPopen",
            (),
            {
                "returncode": 0,
                "stdout": io.StringIO(dup_listing),
                "stderr": io.StringIO(""),
                "poll": lambda self: 0,
                "wait": lambda self: 0,
            },
        )()

    def fake_run_moveto(args: Any, *pos: Any, **kw: Any) -> Any:
        del pos, kw
        moveto_calls.append([str(a) for a in args[1:]])
        return subprocess.CompletedProcess(args, 0, "", "")

    fake_rclone.setattr(subprocess, "Popen", fake_popen_dup)
    fake_rclone.setattr(subprocess, "run", fake_run_moveto)

    with od_store.batch_listing():
        # Implicit parent dir is tracked even without explicit IsDir entry (T4 / M24).
        assert od_store.exists("implicit") is True
        with pytest.raises(FileExistsError):
            od_store.move("a.txt", "implicit")
        # Same-path file + dir cannot be moved as a file (T5 / M39).
        with pytest.raises(FileNotFoundError):
            od_store.move("clash", "out_clash")
        with pytest.raises(DuplicateCloudPathError, match="rclone dedupe"):
            od_store.move("dup.txt", "out1.txt")
        with pytest.raises(DuplicateCloudPathError, match="rclone dedupe"):
            od_store.move("DUP.txt", "out2.txt")
        assert moveto_calls == []

    # GoogleDriveStore: case-sensitive so a.txt -> B.txt and dup.txt / DUP.txt both succeed,
    # while dup.txt -> DUP.txt is refused as a destination collision (T3 / M40).
    gd_store = GoogleDriveStore(id=2, name="gd", provider="gdrive", root=str(tmp_path / "gdrive"))
    with gd_store.batch_listing():
        with pytest.raises(FileExistsError):
            gd_store.move("dup.txt", "DUP.txt")
        assert gd_store.move("a.txt", "B.txt") == "B.txt"
        assert gd_store.move("dup.txt", "out1.txt") == "out1.txt"
        assert gd_store.move("DUP.txt", "out2.txt") == "out2.txt"
    assert len([c for c in moveto_calls if c and c[0] == "moveto"]) == 3


def test_cloud_batch_listing_preflight_refusals_and_conservative_dirs(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    write(root, "dir/a.txt", b"only")
    write(root, "taken.txt", b"taken")
    (root / "empty_dir").mkdir()

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    calls = record_rclone_calls(fake_rclone)

    with store.batch_listing():
        with pytest.raises(FileNotFoundError):
            store.move("missing.txt", "out.txt")
        with pytest.raises(FileNotFoundError):
            store.move("dir", "out_dir")
        with pytest.raises(FileExistsError):
            store.move("dir/a.txt", "taken.txt")
        with pytest.raises(FileExistsError):
            store.move("dir/a.txt", "empty_dir")
        assert [c for c in calls if c and c[0] == "moveto"] == []

        # Move the only file out of dir/ -> other/b.txt.
        assert store.move("dir/a.txt", "other/b.txt") == "other/b.txt"
        calls.clear()
        # dir stays conservatively in dirs, and other was added to dirs.
        with pytest.raises(FileExistsError):
            store.move("taken.txt", "dir")
        with pytest.raises(FileExistsError):
            store.move("taken.txt", "other")
        assert [c for c in calls if c and c[0] == "moveto"] == []


@pytest.mark.parametrize(
    ("rc", "stderr"),
    [
        (1, "no such file or directory"),
        (3, "directory not found"),
        (4, "object not found"),
    ],
)
def test_cloud_batch_listing_moveto_missing_error_codes(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch, rc: int, stderr: str
) -> None:
    root = tmp_path / "cloud"
    write(root, "gone.txt", b"data")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))

    prev_run = subprocess.run
    stat_calls: list[list[str]] = []

    def spy_run(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and args[0] == "rclone":
            argv = [str(a) for a in args[1:]]
            if argv and argv[0] == "lsjson" and "--stat" in argv:
                stat_calls.append(argv)
            if argv and argv[0] == "moveto":
                if rc == 1:
                    # rc=1 confirms absence via live --stat before dropping from snapshot (A2/S2).
                    (root / "gone.txt").unlink()
                return subprocess.CompletedProcess(args, rc, "", stderr)
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", spy_run)

    with store.batch_listing():
        with pytest.raises(FileNotFoundError):
            store.move("gone.txt", "dst.txt")
        if rc in (3, 4):
            assert stat_calls == []
        else:
            assert len(stat_calls) == 2
        stat_calls.clear()
        assert store.exists("gone.txt") is False
        assert stat_calls == []


@pytest.mark.parametrize("mode", ["rc7", "runtime_error"])
def test_cloud_batch_listing_unknown_move_outcome_evicts_to_uncertain(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch, mode: str
) -> None:
    root = tmp_path / "cloud"
    write(root, "src.txt", b"data")
    write(root, "other.txt", b"other")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))

    prev_run = subprocess.run
    stat_calls: list[list[str]] = []

    def spy_run(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and args[0] == "rclone":
            argv = [str(a) for a in args[1:]]
            if argv and argv[0] == "lsjson" and "--stat" in argv:
                stat_calls.append(argv)
            if argv and argv[0] == "moveto":
                if mode == "rc7":
                    return subprocess.CompletedProcess(args, 7, "", "connection reset")
                raise RuntimeError("connection reset")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", spy_run)

    with store.batch_listing():
        with pytest.raises(RuntimeError, match="connection reset"):
            store.move("src.txt", "dst.txt")
        # Zero post-moveto --stat probes inside move().
        assert stat_calls == []

        # Unrelated path still answers from snapshot with 0 probes.
        assert store.exists("other.txt") is True
        assert stat_calls == []

        # Both src and dst were evicted to uncertain and now probe live.
        assert store.exists("src.txt") is True
        assert len(stat_calls) == 1
        assert store.exists("dst.txt") is False
        assert len(stat_calls) == 2

        # A subsequent move touching src probes live before attempting moveto.
        with pytest.raises(RuntimeError, match="connection reset"):
            store.move("src.txt", "dst2.txt")
        assert len(stat_calls) >= 3

        # A subsequent move targeting uncertain dst probes live and refuses overwrite (T1 / M36).
        write(root, "dst.txt", b"created-during-ambiguous-move")
        with pytest.raises(FileExistsError):
            store.move("other.txt", "dst.txt")

        # If uncertain src turned out to be a directory on live re-probe, refuse move (T5 / M103).
        def src_is_dir_stat(args: Any, *pos: Any, **kw: Any) -> Any:
            if (
                isinstance(args, (list, tuple))
                and "lsjson" in args
                and "--stat" in args
                and str(args[-1]).endswith("/src.txt")
            ):
                return subprocess.CompletedProcess(
                    args, 0, '{"Path":"src.txt","Name":"src.txt","Size":-1,"IsDir":true}\n', ""
                )
            return prev_run(args, *pos, **kw)

        fake_rclone.setattr(subprocess, "run", src_is_dir_stat)
        with pytest.raises(FileNotFoundError):
            store.move("src.txt", "dst3.txt")


def test_cloud_batch_listing_exception_teardown_and_nested_reentrancy(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cloud"
    write(root, "a.txt", b"alpha")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    calls = record_rclone_calls(fake_rclone)

    # Nested batch_listing() issues only 1 lsjson -R and stays active until outer exit.
    with store.batch_listing():
        with store.batch_listing():
            assert store.exists("a.txt") is True
        assert store.exists("a.txt") is True
        assert store.is_available() is True
        assert len([c for c in calls if c[:2] == ["lsjson", "-R"]]) == 1
        assert [c for c in calls if c and c[0] == "lsjson" and "--stat" in c] == []
        assert [c for c in calls if c and c[0] == "lsjson" and "--max-depth" in c] == []

    # Exception inside batch_listing() tears down snapshot state cleanly.
    calls.clear()
    with pytest.raises(ValueError, match="boom"), store.batch_listing():
        raise ValueError("boom")

    calls.clear()
    assert store.exists("a.txt") is True
    assert store.is_available() is True
    assert any(c and c[0] == "lsjson" and "--stat" in c for c in calls)
    assert any(c and c[0] == "lsjson" and "--max-depth" in c for c in calls)
    with pytest.raises(FileNotFoundError):
        store.move("missing.txt", "out.txt")
