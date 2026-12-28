# Rclone-backed cloud stores

Cloud **Store** implementations (`GoogleDriveStore`, `OneDriveStore`, `GenericRcloneStore`) delegate transport, OAuth login, listing, and streaming transfers to `rclone` rather than calling Google Drive or Microsoft Graph Python SDKs directly. Each provider subclass encapsulates its own capabilities and quirks (hash types, daily upload caps, unhashable native docs, server-side moves) while keeping KeepOne's core Python standard-library-only and avoiding OAuth token maintenance.

## Considered Options

- **Direct provider SDKs (`google-api-python-client`, `msgraph-sdk`)**: gives fine-grained API control, but pulls in heavy dependency trees, forces KeepOne to own OAuth flows and token refresh per provider, and loses `rclone`'s built-in streaming cloud-to-cloud transfers and 70+ backend ecosystem.

## Consequences

- `rclone` remains a required external binary for cloud operations.
- Automated tests continue to use `tests/fake_rclone.py` as a stand-in, supplemented by `@pytest.mark.real_rclone` contract and probe tests against a temp local-folder remote (auto-skipped locally when `rclone` is absent, run in CI with a SHA-256-pinned binary) and a manual smoke test against a throwaway Google Drive folder (see `docs/USAGE.md`).
- KeepOne stays on **Catalog** schema v5 rather than storing provider object IDs: duplicate Drive filenames sharing one `rel_path` are detected during full listings (`scan`, `verify`, `consolidate` destination re-listing, and batch `organize` snapshots), suppress `mark_missing` on ambiguous scans, warn advising `rclone dedupe`, return `False` from `holds()` on any **Store** instance that has already loaded a full listing or active `batch_listing()`, and refuse ambiguous moves. `purge_run()` enters `batch_listing()` once per cloud **Store** before calling `holds()` so duplicates are always loaded prior to deletion.
- Single-path probes use `lsjson --stat` (which returns only one object on duplicate Drive names), so duplicate-filename detection relies on full listings rather than extra parent-folder queries per file.
- `StoreCapabilities.supports_empty_dirs` captures whether a **Store** preserves empty directories (`True` for local, Google Drive, and OneDrive; `False` for `GenericRcloneStore`, where `rclone mkdir` errors warn instead of failing consolidation).
