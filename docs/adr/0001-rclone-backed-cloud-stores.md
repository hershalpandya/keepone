# Rclone-backed cloud stores

Cloud **Store** implementations (`GoogleDriveStore`, `OneDriveStore`, `GenericRcloneStore`) delegate transport, OAuth login, listing, and streaming transfers to `rclone` rather than calling Google Drive or Microsoft Graph Python SDKs directly. Each provider subclass encapsulates its own capabilities and quirks (hash types, daily upload caps, unhashable native docs, server-side moves) while keeping KeepOne's core Python standard-library-only and avoiding OAuth token maintenance.

## Considered Options

- **Direct provider SDKs (`google-api-python-client`, `msgraph-sdk`)**: gives fine-grained API control, but pulls in heavy dependency trees, forces KeepOne to own OAuth flows and token refresh per provider, and loses `rclone`'s built-in streaming cloud-to-cloud transfers and 70+ backend ecosystem.

## Consequences

- `rclone` remains a required external binary for cloud operations.
- Automated tests continue to use `tests/fake_rclone.py` as a stand-in, supplemented by a manual smoke test against a throwaway Google Drive folder.
