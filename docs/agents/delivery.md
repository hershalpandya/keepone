# Delivery settings

The shared skills `orchestrate`, `pickup-issue`, `harden` and `human-replacement` read these settings.

## Checks

- Before committing: `ruff check src tests && mypy && pytest`.
- Before merging, also: `coverage run -m pytest` and `coverage report`. When hook or scope scripts change, run `bash tests/prose-only.sh` and `bash tests/pre-commit-scope.sh`.
- Exercise the change through the `keepone` command, on throwaway folders. When packaging or imports change, include an install without the dev extras, because the package may use only the Python standard library.

## Approvals

After Go, an independent agent review may approve code, tests and docs, including any sign-off a skill or doc asks for. A change to a requirement or to an accepted ADR goes to the owner. An agent review may approve a new ADR.

## Stops

- Anything that would touch a real drive, a real cloud account or `rclone config`. Test with throwaway Stores and `tests/fake_rclone.py`, or `pytest -m real_rclone`, which uses only local-folder remotes.

## Paid calls

None are part of this project. Any paid call is a stop.

## Private material

Keep real file names, folder listings, catalogs and account details out of issues, PRs, commits and logs. Use invented examples.

## Labels and releases

- In progress: `in-progress`.
- PRs: the matching category label from `.github/release.yml`.
- Leave `v*` tags untouched unless the owner asks for one.

## Cost log

Include token usage: input, output, cached or thinking if available, and the total with subagents. Where the environment does not expose token counts, say so.

## Cleanup

Remove other finished worktrees that have no active session, no uncommitted changes and no unmerged commits, and name the ones you keep with the reason. Clear caches that can be downloaded again when less than 10 GB of disk is free.

## Harden

- **Severity:** by harm to the user's files: lost or overwritten, then misplaced, then misreported, then everything else.
- **Safety checks:** every check between a plan and a user's file: re-verification, never-overwrite, containment and symlink refusal, Master and Quarantine protection, journal and undo state, and "verified" claims.
- **Stand-ins:** `tests/fake_rclone.py` stands in for rclone. Compare exit codes, overwriting, listing a missing or empty folder, and partial transfers with rclone's documentation and with `tests/test_real_rclone.py`, which runs the real program on local folders.
- **Change list:** `docs/audits/`. New slices and known gaps go in `docs/PLAN.md` §0.

## Human replacement

- **Sources of truth:** `docs/REQUIREMENTS.md`, `docs/ARCHITECTURE.md` and `docs/STORAGE.md`. The slices are the table in `docs/PLAN.md` §0, in table order.
- **Invariants:** standard library only where specified, review before apply, and safe undo.
- **Out of scope:** the owner's next steps in `docs/PLAN.md` §0, which need no code.
- **Human-only:** real credentials, physical drives and live cloud accounts, such as the real rclone smoke test.
