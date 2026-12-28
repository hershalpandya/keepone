# Content-keyed Known Paths for placement memory

**Known Paths** are stored in a dedicated `known_paths` table in `catalog.db` keyed by **Content Key** (`content_key`, `store_name`, `rel_path`, `mtime`, `first_seen_at`), reconciled alongside **Tags** when a weaker hash is promoted to a stronger hash, and exported/imported via `tags.jsonl`. Every observation of a hashed non-empty file (scan, hash, **Transfer**, `tags import`, and the pre-move source path of `organize apply`) is recorded, while organiser-generated destinations are not recorded during `organize apply` so `organize undo` or immediate rule edits never leave mistaken folders behind.

## Considered Options

- **Rely on `present = 0` rows in `files`**: avoids a new table, but `UNIQUE(store_id, rel_path)` overwrites a missing row when a wiped **Store** is refilled at the same path, and `relocate_file()` overwrites `rel_path` in place during `organize apply`.
- **Key Known Paths by `files.id`**: handles unhashed files directly, but breaks across wiped/removed **Stores**, complicates cross-**Store** matching, and does not map cleanly to portable `tags.jsonl` snapshots.
- **Record `organize apply` destinations as well**: simpler hook on `relocate_file()`, but a mistaken rule followed by `organize undo` (or a second `organize plan` with fixed rules) would keep matching the undone destination folder.

## Consequences

- `tags auto` (`kind`, `year`/`month` including oldest `mtime`, `found-on`, and `[tags.<facet>]` rules), `tags suggest`, `keepone find`, and `organize plan` (`[[override]]`, `{subpath?}` anchor trimming, and empty `.keepone-bundle` overrides) all consult **Known Paths** across all **Stores**, making organising idempotent and surviving wiped drives.
- Empty files (`size == 0`), cloud-native docs (`size == -1`), hash-conflict groups, protected internal directories (`.keepone-quarantine/`, `.keepone/`), and temporary swap names are excluded; leading `_Review/` prefixes are stripped before recording.
- Existing schema v4 **Catalogs** backfill `known_paths` on migration from `files` (present and non-present) and `journal.original_path`.
