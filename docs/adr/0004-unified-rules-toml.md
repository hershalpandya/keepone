# Unified `rules.toml` with namespaced `[tags.<facet>]` tables

Tag matching rules (Slice 1), **Library** layout templates and path overrides (Slice 2), and the companion UI's Rule Studio (Slice 5) share a single user-authored `rules.toml` file (defaulting next to `catalog.db`, parsed with Python ≥ 3.11 stdlib `tomllib`). Tag rules live under `[tags.<facet>]` (e.g. `[tags.school]`) rather than top-level tables so user-invented facets can never collide with organiser sections such as `[layout]` or `[[override]]`.

## Considered Options

- **Separate `tags-rules.toml` and `organize-rules.toml` files**: keeps each file simpler, but splits one mental model ("how my files are classified and placed") across two files that reference the same facets and must be kept in sync by hand.
- **Top-level `[school]` / `[person]` tables in a single file**: shorter to type, but reserves or collides with any top-level section name needed by the organiser (`layout`, `override`, `rule`).

## Consequences

- `requires-python` moves from `>=3.10` to `>=3.11` so `rules.toml` is parsed with stdlib `tomllib` and zero runtime dependencies.
- Slice 1 ignores unknown top-level organiser sections (`[layout]`, `[[override]]`) so one file works across Slice 1 and Slice 2 without breaking older commands.
