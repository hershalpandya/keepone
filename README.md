# DataSafe

Find and **safely** clean up byte-for-byte identical files spread across external
drives, Google Drive and OneDrive, without downloading everything first.

* Files are matched by **content hashes**, never by names or dates, so it does not
  matter that copying or opening a file changed its "created" date.
* Cloud files are matched using the hashes Google and Microsoft already store
  (via [rclone](https://rclone.org)): **no download needed**.
* Nothing is ever deleted directly. Duplicates are re-verified byte by byte,
  then moved to a quarantine folder on the same drive. Every run can be undone.

Read **[docs/PLAN.md](docs/PLAN.md)** for the full strategy: hardware and cloud
choices, existing tools considered, architecture diagrams and the safe order
for wiping and refilling drives.

## Install

Needs Python 3.10+ (standard library only). For cloud accounts, also install
rclone and run `rclone config` once per account.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Quick start

```bash
datasafe init
datasafe add-source ssd /Volumes/SSD --priority 20
datasafe add-source hdd /Volumes/HDD --priority 10
datasafe add-source gdrive gdrive: --kind rclone
datasafe scan ssd && datasafe scan hdd          # read-only
datasafe import-rclone gdrive                   # read-only, no downloads
datasafe hash ssd && datasafe hash hdd          # read-only; after ALL sources are scanned
datasafe report
datasafe plan --out plan.csv                    # writes a CSV, changes nothing
datasafe apply plan.csv --dry-run               # verifies, moves nothing
datasafe apply plan.csv                         # quarantines; prints a run id
datasafe undo RUN_ID                            # put everything back
datasafe purge RUN_ID                           # permanent, asks you to type the id

# v0.2: a cloud folder as the consolidated Master library
datasafe add-source master "gdrive:DataSafe Library" --kind rclone --priority 100
datasafe hash ssd --all
datasafe consolidate --from ssd --to master --max-transfer 700G   # upload + verify; rerun to resume
datasafe restore --from master --to ssd-new                       # refill a wiped drive + verify
```

The catalog lives at `~/.datasafe/catalog.db` (override with `--catalog` or
`DATASAFE_CATALOG`). It contains your file names: keep it private and never
commit it.

## Tests

```bash
.venv/bin/python -m pytest
```

The tests build fake drives in temporary folders and never touch real data.
Cloud features are tested against `tests/fake_rclone.py`, a stand-in that treats
folders as "Google Drive" / "OneDrive" remotes and can simulate corrupted or
interrupted transfers.
They also cross-check the built-in OneDrive QuickXorHash against Microsoft's C
implementation (the `quickxorhash` package) when that package is installed.
