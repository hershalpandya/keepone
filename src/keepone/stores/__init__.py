"""KeepOne store implementations and registry."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Store, StoreCapabilities, StoreEntry, UnsupportedOperation, VerifyResult
from .local import (
    QUARANTINE_DIR,
    SKIP_DIRS,
    SKIP_NAMES,
    HDDStore,
    LocalDiskStore,
    SSDStore,
    should_skip_file,
)
from .registry import (
    CLOUD_PROVIDERS,
    KNOWN_PROVIDERS,
    LOCAL_PROVIDERS,
    create_store,
    register_store,
    registered_providers,
)
from .volume import (
    FallbackVolumeInspector,
    MacOSVolumeInspector,
    VolumeInfo,
    VolumeInspector,
    default_volume_inspector,
)

if TYPE_CHECKING:
    from .cloud import (
        GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES,
        GenericRcloneStore,
        GoogleDriveStore,
        OneDriveStore,
        RcloneCloudStore,
    )

_CLOUD_EXPORTS = frozenset(
    {
        "GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES",
        "GenericRcloneStore",
        "GoogleDriveStore",
        "OneDriveStore",
        "RcloneCloudStore",
    }
)


def __getattr__(name: str):
    if name in _CLOUD_EXPORTS:
        from . import cloud

        return getattr(cloud, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CLOUD_PROVIDERS",
    "FallbackVolumeInspector",
    "GOOGLE_DRIVE_DAILY_UPLOAD_LIMIT_BYTES",
    "GenericRcloneStore",
    "GoogleDriveStore",
    "HDDStore",
    "KNOWN_PROVIDERS",
    "LOCAL_PROVIDERS",
    "LocalDiskStore",
    "MacOSVolumeInspector",
    "OneDriveStore",
    "QUARANTINE_DIR",
    "RcloneCloudStore",
    "SKIP_DIRS",
    "SKIP_NAMES",
    "SSDStore",
    "Store",
    "StoreCapabilities",
    "StoreEntry",
    "UnsupportedOperation",
    "VerifyResult",
    "VolumeInfo",
    "VolumeInspector",
    "create_store",
    "default_volume_inspector",
    "register_store",
    "registered_providers",
    "should_skip_file",
]
