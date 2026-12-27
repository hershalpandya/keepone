# Content-keyed external tags instead of mutating originals

**Tags** are stored externally in `catalog.db` keyed by **Content Key** (`sha256` preferred, falling back to `md5`, `sha1`, or `quickxor` for cloud-only files and auto-promoted when linked) and exported as a portable `.keepone/tags.jsonl` snapshot inside the **Library**, rather than embedded directly into files (XMP/IPTC/ID3). Photo apps that read XMP receive optional sidecar files (`IMG.jpg.xmp`) generated on demand via `keepone tags export-xmp`.

## Considered Options

- **Embed tags inside files (XMP/IPTC/ID3)**: portable across photo/music apps without sidecars, but rewrites original bytes, invalidates content hashes across **Stores**, and cannot cover non-media files (code, archives, plain text, PDFs).
- **OS-native tags (macOS Finder tags / Google Drive properties)**: non-destructive, but lost when copying across operating systems or cloud providers.

## Consequences

- Original files are never modified; content hashes remain stable across all **Stores** forever.
- XMP sidecars must be treated as companion files during `organize apply` / `undo` and excluded from standalone dedupe/organising.
