# KeepOne

Find and **safely** clean up byte-for-byte identical files spread across external
drives, Google Drive and OneDrive, without downloading everything first.

* Files are matched by **content hashes**, never by names or dates, so it does not
  matter that copying or opening a file changed its "created" date.
* Cloud files are matched using the hashes Google and Microsoft already store
  (via [rclone](https://rclone.org)): **no download needed**.
* Nothing is ever deleted directly. Duplicates are re-verified byte by byte,
  then moved to a quarantine folder on the same drive. Every run can be undone.

## Documentation

| Document | What it covers |
|----------|----------------|
| [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) | The final list of requirements, each marked built / designed / open, plus the open decisions |
| [docs/PLAN.md](docs/PLAN.md) | Current status and next steps, the strategy, hardware and cloud choices, the phases, existing tools considered, the organising and tagging design |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Diagrams: deployment, modules, data model, cross-cloud matching, safety pipeline, project flow, planned components |
| [docs/STORAGE.md](docs/STORAGE.md) | How each drive, computer and cloud account connects: USB, network, rclone logins, file-system compatibility, upload speeds, what flows where in each phase, hub setup |

## Install

Needs Python 3.10+ (standard library only). For cloud accounts, also install
rclone and run `rclone config` once per account.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Quick start

```bash
keepone init
keepone add-source ssd /Volumes/SSD --priority 20
keepone add-source hdd /Volumes/HDD --priority 10
keepone add-source gdrive gdrive: --kind rclone
keepone scan ssd && keepone scan hdd          # read-only
keepone import-rclone gdrive                   # read-only, no downloads
keepone hash ssd && keepone hash hdd          # read-only; after ALL sources are scanned
keepone report
keepone plan --out plan.csv                    # writes a CSV, changes nothing
keepone apply plan.csv --dry-run               # verifies, moves nothing
keepone apply plan.csv                         # quarantines; prints a run id
keepone undo RUN_ID                            # put everything back
keepone purge RUN_ID                           # permanent, asks you to type the id

# v0.2: a cloud folder as the consolidated Master library
keepone add-source master "gdrive:KeepOne Library" --kind rclone --priority 100
keepone hash ssd --all
keepone consolidate --from ssd --to master --max-transfer 700G   # upload + verify; rerun to resume
keepone restore --from master --to ssd-new                       # refill a wiped drive + verify
```

The catalog lives at `~/.keepone/catalog.db` (override with `--catalog` or
`KEEPONE_CATALOG`). It contains your file names: keep it private and never
commit it.

## Tests

```bash
.venv/bin/python -m pytest
```

To enable the local pre-commit hook (runs scoped Ruff, mypy, pytest, and a
privacy check against committing catalogs/plans):

```bash
git config core.hooksPath .githooks
```

The tests build fake drives in temporary folders and never touch real data.
Cloud features are tested against `tests/fake_rclone.py`, a stand-in that treats
folders as "Google Drive" / "OneDrive" remotes and can simulate corrupted or
interrupted transfers.
They also cross-check the built-in OneDrive QuickXorHash against Microsoft's C
implementation (the `quickxorhash` package) when that package is installed.
