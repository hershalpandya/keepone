# Optional content-keyed Media Metadata with bounded cloud reads

**Media Metadata** is extracted by a dedicated, resumable `keepone metadata` command and cached in a content-keyed `media_metadata` table in `catalog.db` (schema v6, reconciled alongside **Tags** and **Known Paths** on hash promotion), then projected into **Tags** (`origin='auto'`) by `keepone tags auto`. The core package stays strictly Python standard-library only: `exiftool` is invoked directly via stdlib `subprocess` (batch `-stay_open` for local files, `stdin` for cloud buffers), `mutagen` and `guessit` ship in an optional `keepone[organize]` extra, and `reverse_geocoder` ships in a separate optional `keepone[geo]` extra. When a **Content Key** exists only in the cloud, `Store.read_bytes()` reads bounded head/tail slices via `rclone cat --head` / `--tail` (≤512 KB total, stitching MP4/MOV/M4A/M4V `ftyp` + `moov` boxes in memory) without full downloads or disk staging files.

## Considered Options

- **Extract metadata inside `keepone hash` or `keepone tags auto`**: avoids a new command, but couples `hash` to optional extractors (and leaves already-hashed or cloud-only files uncovered) or turns `tags auto` from a fast, offline **Catalog** pass into a network- and subprocess-heavy operation.
- **Depend on `pyexiftool` and bundle `reverse_geocoder` into `keepone[organize]`**: convenient wrapper and single extra, but adds an extra Python dependency over a thin stdlib `subprocess` wrapper and pulls `numpy`/`scipy` wheels into `keepone[organize]` for users who only want music or video classification.
- **Store raw Media Metadata directly in `tags` or export it in `tags.jsonl`**: avoids a new table, but cannot track per-extractor attempt state (to skip re-fetching untagged cloud headers) or preserve raw GPS coordinates separately from formatted **Tags**; projected **Tags** already travel in `tags.jsonl`.
- **Stage cloud downloads to temporary files on disk**: simplifies ExifTool/mutagen invocation for cloud-only files, but violates the low-disk-space laptop constraint and risks leaving temp files behind on interruption.

## Consequences

- `keepone hash` remains stdlib-only disk hashing, and `keepone tags auto` remains offline and deterministic while applying Tier 0 **Media Metadata** dates and `video_type` / music / location facets (respecting `manual > rule > auto` precedence and `removed` tombstones).
- Any missing optional tool or extra (`exiftool`, `mutagen`, `guessit`, `reverse_geocoder`) degrades cleanly without breaking core commands; `keepone metadata --dry-run` reports extractor availability and planned local vs cloud header reads.
- When a **Content Key** has both a mounted local copy and a cloud copy, local reads are always preferred; cloud-only reads stay bounded at ≤512 KB per file and never touch disk.
