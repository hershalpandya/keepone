"""Provider registry and factory for KeepOne stores."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Store
from .local import HDDStore, SSDStore

if TYPE_CHECKING:
    from ..catalog import StoreRecord

LOCAL_PROVIDERS = frozenset({"ssd", "hdd"})
CLOUD_PROVIDERS = frozenset({"gdrive", "onedrive", "rclone"})
KNOWN_PROVIDERS = LOCAL_PROVIDERS | CLOUD_PROVIDERS

_REGISTRY: dict[str, type[Store]] = {
    "ssd": SSDStore,
    "hdd": HDDStore,
}
_CLOUD_REGISTERED = False


def _ensure_cloud_registered() -> None:
    global _CLOUD_REGISTERED
    if _CLOUD_REGISTERED:
        return
    from .cloud import GenericRcloneStore, GoogleDriveStore, OneDriveStore

    _REGISTRY.setdefault("gdrive", GoogleDriveStore)
    _REGISTRY.setdefault("onedrive", OneDriveStore)
    _REGISTRY.setdefault("rclone", GenericRcloneStore)
    _CLOUD_REGISTERED = True


def register_store(provider: str, cls: type[Store]) -> None:
    _ensure_cloud_registered()
    _REGISTRY[provider] = cls


def registered_providers() -> tuple[str, ...]:
    _ensure_cloud_registered()
    return tuple(sorted(_REGISTRY))


def create_store(record: StoreRecord) -> Store:
    _ensure_cloud_registered()
    cls = _REGISTRY.get(record.provider)
    if cls is None:
        available = ", ".join(registered_providers())
        raise ValueError(
            f"provider {record.provider!r} is not registered yet (available: {available})"
        )
    return cls(
        id=record.id,
        name=record.name,
        provider=record.provider,
        root=record.root,
        priority=record.priority,
    )
