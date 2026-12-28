# File-granular organise moves via `Store.move()`

`organize apply` and `organize undo` move every file individually through `Store.move()` — including every file inside an **Atomic Folder** — rather than issuing directory-level moves. Keeping every move file-granular means `organize.csv`, `catalog.files`, collision checks, partial edits, interrupt recovery, and `undo` journaling share one uniform model across both local and cloud **Stores**.

## Considered Options

- **Directory-level moves (`os.rename` / `rclone move`) for Atomic Folders**: faster on cloud **Stores** with large repositories (one operation instead of one per file), but introduces a second directory-level action type across `organize.csv`, `Store`, `catalog.db`, and `undo`, and complicates partial rollbacks, per-file collision detection, and user edits to the plan.

## Consequences

- Moving a large **Atomic Folder** on a cloud **Store** issues one `rclone moveto` per file, trading raw speed for uniform safety, resumability, and per-file undo. During live `organize apply` and `organize undo` runs (not `--dry-run`), a cloud **Store** loads one run-scoped `lsjson -R` snapshot instead of probing each destination individually (~1 `rclone` call per moved file; widened mid-run TOCTOU window noted in `docs/PLAN.md`). Standalone `Store.move()` still probes both source (rejecting directories) and destination. On unknown move outcomes, both paths are evicted to live `--stat` probes, `_locate()` always bypasses the snapshot, and the snapshot is cleared on exit.
- Empty directories left behind after file moves are cleaned up separately via `Store.prune_empty_dirs()`, given only the directories this run vacated. Other empty directories belong to the user.
- git needs some directories that hold no files (`.git/refs/heads` after `git gc`). They are recreated at the destination via `Store.carry_empty_dirs()` (including on cloud **Stores** via `rclone mkdir` in Slice 2.3), because file moves alone would lose them.
- Every move is journaled as `pending` before it happens and settled after, so an interrupted run can be resumed and undone. A swap parks one file under a temporary name; if the swap fails, the file is moved back at once or, when its place is taken, by `organize undo`. A photo and its **Sidecars** form one group: if one cannot move, those already moved are moved back. When a **Store** cannot say whether a move happened, the entry stays open and the next `apply` or `undo` looks again.
