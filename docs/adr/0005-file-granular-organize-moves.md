# File-granular organise moves via `Store.move()`

`organize apply` and `organize undo` move every file individually through `Store.move()` — including every file inside an **Atomic Folder** — rather than issuing directory-level moves. Keeping every move file-granular means `organize.csv`, `catalog.files`, collision checks, partial edits, interrupt recovery, and `undo` journaling share one uniform model across both local and cloud **Stores**.

## Considered Options

- **Directory-level moves (`os.rename` / `rclone move`) for Atomic Folders**: faster on cloud **Stores** with large repositories (one operation instead of one per file), but introduces a second directory-level action type across `organize.csv`, `Store`, `catalog.db`, and `undo`, and complicates partial rollbacks, per-file collision detection, and user edits to the plan.

## Consequences

- Moving a large **Atomic Folder** on a cloud **Store** issues one `rclone moveto` per file, trading raw speed for uniform safety, resumability, and per-file undo.
- Empty directories left behind after file moves are cleaned up separately via `Store.prune_empty_dirs()`.
