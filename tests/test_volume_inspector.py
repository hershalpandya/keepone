"""Tests for VolumeInspector, MacOSVolumeInspector, and LocalDiskStore read-only enforcement."""

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

from keepone.stores.base import UnsupportedOperation
from keepone.stores.local import QUARANTINE_DIR, HDDStore, SSDStore
from keepone.stores.volume import (
    FallbackVolumeInspector,
    MacOSVolumeInspector,
    VolumeInfo,
    VolumeInspector,
    default_volume_inspector,
)


def _plist_bytes(payload: dict[str, object]) -> bytes:
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML)


class _StubVolumeInspector(VolumeInspector):
    def __init__(self, info: VolumeInfo | None) -> None:
        self._info = info

    def inspect(self, path: Path) -> VolumeInfo | None:
        return self._info


# ---------------------------------------------------------------------------
# MacOSVolumeInspector plist parsing
# ---------------------------------------------------------------------------


def test_macos_inspector_apfs_writable() -> None:
    payload = _plist_bytes(
        {
            "FilesystemName": "APFS",
            "FilesystemType": "apfs",
            "FilesystemUserVisibleName": "APFS",
            "VolumeName": "FastSSD",
            "MountPoint": "/Volumes/FastSSD",
            "Writable": True,
            "WritableVolume": True,
            "ReadOnly": False,
            "ReadOnlyVolume": False,
        }
    )
    inspector = MacOSVolumeInspector(runner=lambda _p: payload)
    info = inspector.inspect(Path("/Volumes/FastSSD"))
    assert info == VolumeInfo(
        filesystem="APFS",
        volume_name="FastSSD",
        writable=True,
        mount_point="/Volumes/FastSSD",
    )


def test_macos_inspector_exfat_writable() -> None:
    payload = _plist_bytes(
        {
            "FilesystemName": "ExFAT",
            "VolumeName": "ShuttleDrive",
            "MountPoint": "/Volumes/ShuttleDrive",
            "WritableVolume": True,
        }
    )
    inspector = MacOSVolumeInspector(runner=lambda _p: payload)
    info = inspector.inspect(Path("/Volumes/ShuttleDrive"))
    assert info == VolumeInfo(
        filesystem="exFAT",
        volume_name="ShuttleDrive",
        writable=True,
        mount_point="/Volumes/ShuttleDrive",
    )


def test_macos_inspector_fat32_variants() -> None:
    for raw_fs in ("MS-DOS FAT32", "FAT32", "msdos"):
        payload = _plist_bytes(
            {
                "FilesystemName": raw_fs,
                "VolumeName": "USBSTICK",
                "MountPoint": "/Volumes/USBSTICK",
                "WritableVolume": True,
            }
        )
        def _runner(_p: Path, data: bytes = payload) -> bytes:
            return data

        info = MacOSVolumeInspector(runner=_runner).inspect(Path("/Volumes/USBSTICK"))
        assert info is not None
        assert info.filesystem == "FAT32"
        assert info.writable is True


def test_macos_inspector_ntfs_readonly() -> None:
    payload = _plist_bytes(
        {
            "FilesystemName": "NTFS",
            "FilesystemUserVisibleName": "Windows NT File System (NTFS)",
            "VolumeName": "ArchiveNTFS",
            "MountPoint": "/Volumes/ArchiveNTFS",
            "WritableVolume": False,
            "ReadOnly": True,
            "ReadOnlyVolume": True,
        }
    )
    inspector = MacOSVolumeInspector(runner=lambda _p: payload)
    info = inspector.inspect(Path("/Volumes/ArchiveNTFS"))
    assert info == VolumeInfo(
        filesystem="NTFS",
        volume_name="ArchiveNTFS",
        writable=False,
        mount_point="/Volumes/ArchiveNTFS",
    )


def test_macos_inspector_ntfs_substring_and_fallback_keys() -> None:
    payload = _plist_bytes(
        {
            "FilesystemUserVisibleName": "Tuxera NTFS",
            "VolumeName": "  MyNTFS  ",
            "MountPoint": "  /Volumes/MyNTFS  ",
            "ReadOnlyVolume": False,
        }
    )
    info = MacOSVolumeInspector(runner=lambda _p: payload).inspect(Path("/Volumes/MyNTFS"))
    assert info == VolumeInfo(
        filesystem="NTFS",
        volume_name="MyNTFS",
        writable=True,
        mount_point="/Volumes/MyNTFS",
    )


def test_macos_inspector_writable_and_readonly_precedence() -> None:
    # ReadOnly=True overrides WritableVolume=True
    ro_override = _plist_bytes({"ReadOnly": True, "WritableVolume": True})
    assert MacOSVolumeInspector(runner=lambda _p: ro_override).inspect(Path("/x")) == VolumeInfo(
        filesystem=None,
        volume_name=None,
        writable=False,
        mount_point=None,
    )

    # Writable=True when WritableVolume absent
    writable_only = _plist_bytes({"Writable": True})
    assert MacOSVolumeInspector(runner=lambda _p: writable_only).inspect(Path("/x")) == VolumeInfo(
        filesystem=None,
        volume_name=None,
        writable=True,
        mount_point=None,
    )

    # ReadOnly=False when no Writable* keys present
    ro_false = _plist_bytes({"ReadOnly": False})
    assert MacOSVolumeInspector(runner=lambda _p: ro_false).inspect(Path("/x")) == VolumeInfo(
        filesystem=None,
        volume_name=None,
        writable=True,
        mount_point=None,
    )


def test_macos_inspector_unknown_filesystem_preserved() -> None:
    payload = _plist_bytes({"FilesystemName": "  HFS+  "})
    info = MacOSVolumeInspector(runner=lambda _p: payload).inspect(Path("/Volumes/Old"))
    assert info == VolumeInfo(filesystem="HFS+", volume_name=None, writable=None, mount_point=None)


def test_macos_inspector_edge_cases() -> None:
    # diskutil returns None (e.g., non-zero exit or OSError)
    assert MacOSVolumeInspector(runner=lambda _p: None).inspect(Path("/Volumes/Missing")) is None

    # Invalid plist bytes
    assert MacOSVolumeInspector(runner=lambda _p: b"not a plist").inspect(Path("/Volumes/X")) is None

    # Non-dict plist (e.g. list)
    list_plist = plistlib.dumps(["a", "b"], fmt=plistlib.FMT_XML)
    assert MacOSVolumeInspector(runner=lambda _p: list_plist).inspect(Path("/Volumes/X")) is None

    # Empty strings collapse to None
    empty_fields = _plist_bytes(
        {
            "FilesystemName": "   ",
            "FilesystemUserVisibleName": "",
            "FilesystemType": "  ",
            "VolumeName": "",
            "MountPoint": "  ",
        }
    )
    assert MacOSVolumeInspector(runner=lambda _p: empty_fields).inspect(Path("/x")) == VolumeInfo(
        filesystem=None,
        volume_name=None,
        writable=None,
        mount_point=None,
    )


# ---------------------------------------------------------------------------
# Platform selector and FallbackVolumeInspector
# ---------------------------------------------------------------------------


def test_default_volume_inspector_platform_selection() -> None:
    assert isinstance(default_volume_inspector("darwin"), MacOSVolumeInspector)
    assert isinstance(default_volume_inspector("linux"), FallbackVolumeInspector)
    assert isinstance(default_volume_inspector("win32"), FallbackVolumeInspector)


def test_fallback_volume_inspector(tmp_path: Path) -> None:
    inspector = FallbackVolumeInspector()
    missing = tmp_path / "does-not-exist"
    assert inspector.inspect(missing) is None

    info = inspector.inspect(tmp_path)
    assert info is not None
    assert info.filesystem is None
    assert info.volume_name is None
    assert info.mount_point is None
    assert info.writable in (True, False, None)


# ---------------------------------------------------------------------------
# LocalDiskStore integration tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("store_cls,provider", [(SSDStore, "ssd"), (HDDStore, "hdd")])
def test_local_store_readonly_ntfs_enforcement(
    tmp_path: Path,
    store_cls: type[SSDStore | HDDStore],
    provider: str,
) -> None:
    src = tmp_path / "photo.jpg"
    src.write_bytes(b"hello")
    ntfs = VolumeInfo(
        filesystem="NTFS",
        volume_name="ArchiveNTFS",
        writable=False,
        mount_point=str(tmp_path),
    )
    store = store_cls(
        id=1,
        name="archive",
        provider=provider,
        root=str(tmp_path),
        volume_inspector=_StubVolumeInspector(ntfs),
    )

    assert store.volume_info() == ntfs
    caps = store.capabilities
    assert caps.can_read is True
    assert caps.can_write is False
    assert caps.supports_quarantine is False

    with pytest.raises(UnsupportedOperation, match=r"move.*archive.*NTFS"):
        store.move("photo.jpg", "nested/photo.jpg")
    assert src.exists()
    assert not (tmp_path / "nested").exists()

    with pytest.raises(UnsupportedOperation, match=r"quarantine.*archive.*NTFS"):
        store.quarantine("photo.jpg", "run-1")
    assert src.exists()
    assert not (tmp_path / QUARANTINE_DIR).exists()

    with pytest.raises(UnsupportedOperation, match=r"consolidate.*archive.*NTFS"):
        store.require_writable("consolidate")


@pytest.mark.parametrize("store_cls,provider", [(SSDStore, "ssd"), (HDDStore, "hdd")])
def test_local_store_writable_apfs_succeeds(
    tmp_path: Path,
    store_cls: type[SSDStore | HDDStore],
    provider: str,
) -> None:
    src = tmp_path / "photo.jpg"
    src.write_bytes(b"hello")
    apfs = VolumeInfo(
        filesystem="APFS",
        volume_name="FastSSD",
        writable=True,
        mount_point=str(tmp_path),
    )
    store = store_cls(
        id=2,
        name="fast",
        provider=provider,
        root=str(tmp_path),
        volume_inspector=_StubVolumeInspector(apfs),
    )

    caps = store.capabilities
    assert caps.can_write is True
    assert caps.supports_quarantine is True

    store.require_writable("consolidate")
    moved = store.move("photo.jpg", "nested/photo.jpg")
    assert moved == "nested/photo.jpg"
    assert (tmp_path / "nested" / "photo.jpg").exists()

    quarantined = store.quarantine("nested/photo.jpg", "run-42")
    assert quarantined == tmp_path / QUARANTINE_DIR / "run-42" / "nested" / "photo.jpg"
    assert quarantined.exists()


def test_local_store_unplugged(tmp_path: Path) -> None:
    missing = tmp_path / "unplugged"
    ntfs = VolumeInfo(filesystem="NTFS", writable=False)
    store = SSDStore(
        id=3,
        name="offline",
        provider="ssd",
        root=str(missing),
        volume_inspector=_StubVolumeInspector(ntfs),
    )
    assert store.volume_info() is None
    with pytest.raises(FileNotFoundError):
        store.require_writable("move")
    with pytest.raises(FileNotFoundError):
        store.move("a", "b")
    with pytest.raises(FileNotFoundError):
        store.quarantine("a", "run-1")
