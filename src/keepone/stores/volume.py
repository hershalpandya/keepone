"""OS-boundary volume metadata inspection for local stores."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class VolumeInfo:
    filesystem: str | None = None
    volume_name: str | None = None
    writable: bool | None = None
    mount_point: str | None = None


class VolumeInspector(ABC):
    @abstractmethod
    def inspect(self, path: Path) -> VolumeInfo | None: ...


class FallbackVolumeInspector(VolumeInspector):
    def inspect(self, path: Path) -> VolumeInfo | None:
        if not path.exists():
            return None
        writable: bool | None = None
        if hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
            try:
                st = os.statvfs(path)
                writable = not bool(st.f_flag & os.ST_RDONLY)
            except OSError:
                writable = None
        return VolumeInfo(
            filesystem=None,
            volume_name=None,
            writable=writable,
            mount_point=None,
        )


def _strip_non_empty(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _normalize_filesystem(data: dict[object, object]) -> str | None:
    raw: str | None = None
    for key in ("FilesystemName", "FilesystemUserVisibleName", "FilesystemType"):
        candidate = _strip_non_empty(data.get(key))
        if candidate is not None:
            raw = candidate
            break
    if raw is None:
        return None
    lowered = raw.lower()
    if "apfs" in lowered:
        return "APFS"
    if "exfat" in lowered:
        return "exFAT"
    if lowered == "msdos" or "fat32" in lowered:
        return "FAT32"
    if "ntfs" in lowered:
        return "NTFS"
    return raw


def _extract_writable(data: dict[object, object]) -> bool | None:
    if data.get("ReadOnly") is True or data.get("ReadOnlyVolume") is True:
        return False
    if "WritableVolume" in data and isinstance(data["WritableVolume"], bool):
        return data["WritableVolume"]
    if "Writable" in data and isinstance(data["Writable"], bool):
        return data["Writable"]
    if "ReadOnlyVolume" in data and isinstance(data["ReadOnlyVolume"], bool):
        return not data["ReadOnlyVolume"]
    if "ReadOnly" in data and isinstance(data["ReadOnly"], bool):
        return not data["ReadOnly"]
    return None


def _run_diskutil(path: Path) -> bytes | None:
    try:
        proc = subprocess.run(
            ["diskutil", "info", "-plist", str(path)],
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


class MacOSVolumeInspector(VolumeInspector):
    def __init__(self, runner: Callable[[Path], bytes | None] | None = None) -> None:
        self._runner = runner if runner is not None else _run_diskutil

    def inspect(self, path: Path) -> VolumeInfo | None:
        raw = self._runner(path)
        if raw is None:
            return None
        try:
            data = plistlib.loads(raw)
        except (plistlib.InvalidFileException, ValueError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        return VolumeInfo(
            filesystem=_normalize_filesystem(data),
            volume_name=_strip_non_empty(data.get("VolumeName")),
            writable=_extract_writable(data),
            mount_point=_strip_non_empty(data.get("MountPoint")),
        )


def default_volume_inspector(platform: str | None = None) -> VolumeInspector:
    target = platform if platform is not None else sys.platform
    if target == "darwin":
        return MacOSVolumeInspector()
    return FallbackVolumeInspector()
