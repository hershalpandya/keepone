"""KeepOne store implementations and registry."""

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

__all__ = [
    "CLOUD_PROVIDERS",
    "HDDStore",
    "KNOWN_PROVIDERS",
    "LOCAL_PROVIDERS",
    "LocalDiskStore",
    "QUARANTINE_DIR",
    "SKIP_DIRS",
    "SKIP_NAMES",
    "SSDStore",
    "Store",
    "StoreCapabilities",
    "StoreEntry",
    "UnsupportedOperation",
    "VerifyResult",
    "create_store",
    "register_store",
    "registered_providers",
    "should_skip_file",
]
