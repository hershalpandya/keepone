# Keep Atomic Folders and Sidecar pairs whole across consolidation and cleanup

Strict deduplication ("every unique file exactly once", M1) splits **Atomic Folders** that share a file (such as `LICENSE`) and can orphan **Sidecars** from their primary photo or video during `consolidate` and `plan`. KeepOne treats **Atomic Folders** and `(primary photo/video, bound Sidecars)` pairs as indivisible units across `consolidate`, `plan`, `apply`, and cloud delete list export, matching `organize`.

## Considered Options

- **Strict M1 deduplication (copy every unique file once)**: avoids duplicate bytes in the **Master**, but leaves a second project missing shared files and detaches **Sidecars** from their primary files.
- **Whole-folder tree deduplication across Stores**: avoids copying identical project clones twice, but is brittle (any single extra, edited, or unhashed file breaks matching, and re-running after `organize` renames folders complicates comparison).
- **Keep per-file `name (2).ext` renaming on destination collision inside whole units (unmodified M3)**: avoids overwriting, but `package (2).json` corrupts a project and `IMG_1.jpg (2).xmp` breaks **Sidecar** name binding.
- **Per-file skip on destination collision instead of whole-unit skip**: backs up non-colliding siblings immediately, but leaves a mixed version of a project or pairs a new photo with a stale **Sidecar** on the destination.
- **Enforce unit protection only in `plan`, allowing manual CSV overrides**: follows C1's editable CSV, but fails to catch stale pre-2.2 plans or accidental edits that break a project or orphan a **Sidecar**.

## Consequences

- **M1 relaxed for whole units**: `consolidate` checks every member of an **Atomic Folder** or **Sidecar** pair directly against `<base>/<rel_path>` (requiring matching `size == 0` for empty files, or matching size and `compare_hashes is True` for non-empty files, and bypassing hard-link alias skipping). Identical cloned projects on different **Stores** both arrive in the **Master**, where `organize` resolves folder collisions as `Code/<name> (2)`.
- **M3 refined for whole units**: `consolidate` never silently renames a colliding file to `name (2).ext` inside an **Atomic Folder** or **Sidecar** pair. If any member collides with different content, an unverifiable hash (`compare_hashes is None`), or an untracked local file at `<base>/<rel_path>`, the entire unit is skipped and reported as failed, keeping `complete == False` until resolved.
- **Deterministic loose-file dedup and resumability**: `consolidate` plans whole units before loose files, seeding `dst_content` only from unit members already verified at `<base>/<rel_path>` or queued for transfer (never from skipped, unhashed, or `size <= 0` members). Unhashed siblings (`not_hashed`) and cloud-native docs (`no_content`) do not block hashed siblings; `--max-transfer` remains resumable per-file (`complete == False` until finished); `local -> local` `consolidate` calls `Store.carry_empty_dirs()` for **Atomic Folders** (cloud empty directories wait for Slice 2.3).
- **Cleanup protection**: `plan`, `apply`, and cloud delete list export protect every **Atomic Folder** member, every **Sidecar**, and every primary file owning a bound **Sidecar** (including hard-link aliases on the same **Store**), evaluated over all present **Catalog** files per **Store**. `choose_keeper` stays unchanged.
- **Shared module**: pure unit detection (reusing `organize`'s exact `known_store_names` container rule, with `.keepone-bundle` always protecting its own folder) moves into a stdlib-only `src/keepone/units.py` module shared by `organize.py`, `transfer.py`, `planner.py`, `cli.py`, `executor.py`, and `tags_auto.py`. `report`, `restore`, and `organize` behavior stay unchanged in Slice 2.2.
