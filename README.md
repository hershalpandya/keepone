# KeepOne

Find and **safely** clean up byte-for-byte identical files spread across external
drives, Google Drive and OneDrive, bring them together in one **Library**, and
organise and tag what is there, without downloading everything first.

* Files are matched by **content**, never by names or dates, so it does not
  matter that copying or opening a file changed its "created" date.
* Cloud files are matched using the hashes Google and Microsoft already store
  (via [rclone](https://rclone.org)): **no download needed**.
* KeepOne never deletes a duplicate straight away. It re-checks each one byte by
  byte, then moves it to a **Quarantine** folder on the same drive. You can undo
  a clean-up until you `purge` it.
* **Tags** belong to the content, not the path, so they survive moves and renames.
* With optional tools, `keepone metadata` reads capture dates, camera, place, music details and
  movie and TV names, so the **Library** is organised by them.

**Status:** Slices 0–3 are built, with automated local-remote `rclone` tests that CI runs against a
pinned `rclone` local-folder remote. Slice 3's hardening pass is pending. KeepOne has **not** yet
run against a real Google Drive or OneDrive account. Try the throwaway
[Google Drive smoke-test checklist](docs/USAGE.md#10-real-google-drive-smoke-test-checklist) first
(see [plan & status](docs/PLAN.md)).

## Documentation

| Document | What it covers |
|----------|----------------|
| [docs/USAGE.md](docs/USAGE.md) | How to use every command: clean up, consolidate, tag, find, organise, undo; the `rules.toml` format |
| [docs/PLAN.md](docs/PLAN.md) | Current status and next steps, strategy, hardware and cloud choices, designs not built yet |
| [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) | The requirements and the status of each |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Diagrams, modules, data model |
| [docs/STORAGE.md](docs/STORAGE.md) | How each drive, computer and cloud account connects |
| [GLOSSARY.md](GLOSSARY.md) | What Store, Master, Library, Tag and the other terms mean |
| [docs/adr/](docs/adr/) | Design decisions and their reasons |

## Install

Needs Python 3.11 or newer; no other Python packages. For cloud accounts, also
install rclone and run `rclone config` once per account.

```bash
python3 -m venv .venv
source .venv/bin/activate        # makes the `keepone` command available in this shell
pip install -e .
```

Optional, for [`keepone metadata`](docs/USAGE.md#read-dates-music-and-film-details): install
[ExifTool](https://exiftool.org) 12.38 or newer for photos and videos,
`pip install -e ".[organize]"` for music and film names, and `pip install -e ".[geo]"` for
place names.

## Quick start

This finds duplicates on two drives and a Google Drive, then cleans up the drives.

```bash
keepone init
keepone add-store ssd /Volumes/SSD --provider ssd --priority 20
keepone add-store hdd /Volumes/HDD --provider hdd --priority 10
keepone add-store gdrive gdrive: --provider gdrive --priority 5

keepone scan ssd                    # read-only
keepone scan hdd
keepone scan gdrive                 # lists files and their hashes, downloads nothing
keepone hash ssd                    # read-only; run after ALL Stores are scanned
keepone hash hdd
keepone report

keepone plan --out plan.csv         # writes a CSV, changes no files
keepone apply plan.csv --dry-run    # checks everything, moves nothing
keepone apply plan.csv              # moves duplicates to Quarantine; prints a run id
keepone undo RUN_ID                 # put everything back
keepone purge RUN_ID                # PERMANENT; asks you to type the run id
```

Next: [consolidate into a Master](docs/USAGE.md#3-consolidate-into-the-master),
[tag and find files](docs/USAGE.md#5-tag-files), and
[organise the Library](docs/USAGE.md#7-organise-the-library).

The catalog lives at `~/.keepone/catalog.db` (override with `--catalog` or
`KEEPONE_CATALOG`). The catalog, plans (`plan.csv`, `organize.csv`), `rules.toml` and
tag exports contain your file and folder names: keep them private and never commit them.

## Development

```bash
pip install -e ".[dev,organize]"    # without organize, many tests are skipped
ruff check src tests && mypy && pytest
git config core.hooksPath .githooks    # optional pre-commit hook
```

The hook runs the same checks when Python files are staged, and refuses to
commit catalogs, plans, rules, tag exports or cloud listings.

The tests build fake drives in temporary folders and never touch real data.
Cloud features are tested against `tests/fake_rclone.py`, a stand-in that treats
folders as Google Drive or OneDrive and can simulate corrupted or interrupted
transfers. `@pytest.mark.real_rclone` tests also run in CI against a temp local-folder
remote using real `rclone` (and skip locally when `rclone` is absent). `@pytest.mark.real_exiftool`
tests do the same with real ExifTool. The built-in OneDrive QuickXorHash is cross-checked against the
`quickxorhash` package when that package is installed.
