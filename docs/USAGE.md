# KeepOne: how to use it

Every task, in the order you would normally do them. Terms such as **Store**,
**Master** and **Library** are defined in the [glossary](../GLOSSARY.md). Run
`keepone COMMAND --help` for every option.

| Provider (`--provider`) | Use it for | Root looks like |
|---|---|---|
| `ssd`, `hdd` | a folder on a drive or computer | `/Volumes/SSD` |
| `gdrive` | Google Drive through rclone | `gdrive:` or `"gdrive:KeepOne Library"` |
| `onedrive` | OneDrive through rclone | `onedrive:` |
| `rclone` | anything else rclone supports | `nextcloud:` |

`--priority` (default 0) says which copy you prefer to keep. **100 or more marks
the Master**: clean-up never proposes removing its files.

## 1. Catalogue your files

```bash
keepone init
keepone add-store ssd /Volumes/SSD --provider ssd --priority 20
keepone add-store hdd /Volumes/HDD --provider hdd --priority 10
keepone add-store gdrive gdrive: --provider gdrive --priority 5
keepone add-store onedrive onedrive: --provider onedrive --priority 5
keepone stores                 # list them, with file system and read-only state
keepone scan ssd               # repeat for every Store
keepone hash ssd               # local Stores only; after every Store is scanned
keepone report                 # add --cloud-only to list content that is only in the cloud
```

* Drives do not need to be plugged in at the same time.
* `hash` reads only files whose size matches another file. `hash --all` reads every
  file. You need `--all` before consolidating or tagging a local Store.
* Cloud Stores get their hashes from `scan`. There is nothing to `hash`.
* You can run `scan` and `hash` again at any time. Unchanged files are not re-read.

## 2. Clean up duplicates

```bash
keepone plan --out plan.csv
keepone apply plan.csv --dry-run
keepone apply plan.csv
```

Open `plan.csv` first. Change `quarantine` to `keep` on any row you disagree with.

KeepOne keeps one copy per group. It prefers a copy on a local drive, then the
higher priority, then a path that does not look like junk (`Copy of`, `(1)`,
`tmp`), then the shorter path, then the older file. Limit which Stores may
lose files with `plan --delete-from hdd`.

* **Both drives must be plugged in** when the duplicate and the kept copy are on
  different drives. Otherwise `apply` skips the row.
* **Whole units are protected.** **Atomic Folders**, **Sidecars**, **Sidecar**-owning primary
  photos/videos, and their hard-link aliases on the same Store are always kept in `plan`.
  Editing a `plan.csv` row to remove one is refused by `apply` and `--cloud-list-dir`
  ([ADR-0007](adr/0007-whole-unit-protection.md)).

### Undo and purge

```bash
keepone undo RUN_ID            # put a clean-up back
keepone purge RUN_ID           # delete that run's Quarantine for good
```

Quarantined files still use space on the drive until you `purge`. After that,
`undo` cannot bring them back.

`purge` reads another copy first, and keeps the file when it finds none with the same content. So plug in the
drive with the kept copies. A cloud copy counts only if the provider reports a SHA-256: Google
Drive does, OneDrive does not.

### Duplicates in the cloud

KeepOne does not delete cloud files. It can write a list for you:

```bash
keepone plan --include-cloud --out plan.csv
keepone apply plan.csv --cloud-list-dir lists   # also applies any `quarantine` rows
```

It then prints an `rclone delete … --dry-run` command for each cloud Store. Rows are checked
against the catalog, and a kept copy on a local drive is read again. A kept copy in
the cloud is not, so scan first and read the list. Files that match only by OneDrive's QuickXorHash
are never listed, because that hash is not proof enough to delete.

## 3. Consolidate into the Master

```bash
keepone add-store master "gdrive:KeepOne Library" --provider gdrive --priority 100
keepone hash ssd --all
keepone consolidate --from ssd --to master --dry-run
keepone consolidate --from ssd --to master --max-transfer 700G
keepone verify master
```

Repeat `consolidate` for each Store. Files land in `<Store name>/<original path>`
(change the first part with `--subdir`). Content the Master already has is
skipped, nothing is overwritten, and every copy is checked. If it stops, run the same
command again.

`consolidate` first re-scans the Master and a source drive (a cloud source you scan yourself). It does
not hash the source: files added or changed since the last `hash --all` are reported as "not hashed"
and are not copied, and the exit code is then 1. Google Docs and similar have no content to copy; they
are counted, but do not change the exit code. Neither does anything in a `--dry-run`.

**Atomic Folders** and **Sidecar** pairs are copied as whole units, even if their bytes already
exist elsewhere in the Master. Empty directories inside **Atomic Folders** are also carried on
both local and cloud consolidation (on cloud **Stores** via `rclone mkdir`; `rclone mkdir`
failures fail consolidation on `gdrive`/`onedrive` and warn on generic `rclone` **Stores**). Inside a
whole unit, a destination collision is never renamed to `name (2).ext`: the entire colliding
unit is skipped and reported as failed until resolved
([ADR-0007](adr/0007-whole-unit-protection.md)).

## 4. Refill a drive

```bash
keepone add-store ssd-new /Volumes/SSD --provider ssd --priority 50
keepone restore --from master --to ssd-new --dry-run
keepone restore --from master --to ssd-new
keepone restore --from master --to ssd-new --only Photos     # one folder
```

`restore` checks every file. Follow the
[wipe order](PLAN.md#3-hardware-recommendation) so two checked copies always exist.
Give the refilled drive a new Store name. **Known Paths** keep historical folder
names in the **Catalog** even if an old **Store** is wiped and re-scanned, so
rule Tags, `found-on`, and dates remain intact.

## 5. Tag files

A **Tag** is `facet:value`, for example `person:Mom`. It belongs to the content,
so all copies share it. Your files are never changed.

```bash
keepone hash ssd --all                              # only hashed files can be tagged
keepone tags suggest                                # print starter rules from folder names
keepone tags auto                                   # compute automatic and rule Tags
keepone tags add "ssd:Pictures/Paris" person:Mom    # a file or a whole folder
keepone tags add --where kind:photo --where paris "event:Paris trip 2014"
keepone tags remove "ssd:Pictures/Paris/a.jpg" person:Mom
keepone tags show "ssd:Pictures/Paris"
keepone tags summary                                # add --facet person for one facet
```

`tags add` and `tags remove` accept `--dry-run`. `tags show` also lists
`Previously seen at:` when a file has historical **Known Paths** outside its
current locations.

`tags auto` sets `kind`, `year`, `month` and `found-on`, plus the rules in
`rules.toml`. The date comes from the file name, else the year in a folder name (with the month only for `YYYY/YYYY-MM`),
else the oldest file date. Run it again whenever files or rules change. It
never undoes your manual Tags or removals.

Move Tags and **Known Paths** to another catalog, or back them up (`tags.jsonl` is written
readable only by you and carries `(Store, rel_path)` **Known Paths**, without historical `mtime`):

```bash
keepone tags export tags.jsonl
keepone tags import tags.jsonl --dry-run
keepone tags import tags.jsonl
```

## 6. Find files

```bash
keepone find person:Mom year:2014         # both must match
keepone find paris -kind:document         # path or Tag contains "paris", not a document
keepone find "person:*" "-event:*"        # has any person, has no event
keepone find kind:photo --store ssd --json
```

`facet:value` matches the **whole** value, ignoring case: `location:Paris` does not
find `location:Paris, France`. A plain word matches part of any current path,
historical **Known Path**, or Tag value.

## 7. Organise the Library

```bash
keepone tags auto                          # organising uses Tags
keepone organize plan                      # writes organize.csv, changes no files
keepone organize apply organize.csv --dry-run
keepone organize apply organize.csv        # prints a run id
keepone organize undo RUN_ID
```

`organize plan` works on the Master with the highest priority; pick another with `--store`.
Edit `organize.csv` before applying: change `dst_path`, or set `action` to `keep`.

| `action` | Meaning |
|---|---|
| `move` | goes to `dst_path` |
| `review` | goes to `_Review/`; `reason` says why |
| `keep` | already in the right place |
| `skip` | cannot be moved, such as a Google Doc |

* Use `organize undo`, not `undo`: each refuses the other's runs. Undo the newest run first.
* Nothing is overwritten. A name clash becomes `name (2).ext`.
* Folders emptied by the run are removed; other empty folders stay. Turn this off with `--no-prune`.
* Live cloud `organize apply` and `organize undo` take one upfront `rclone lsjson -R`
  snapshot and then ~1 `rclone moveto` per moved file, so a large Library still takes
  time. If it stops, make a new plan and apply
  that. The next `apply` or `undo` first settles the file it stopped at.
* `IMG.jpg.xmp` and `IMG.xmp` **Sidecars** move with their photo or video. If one of them
  cannot move, the others are moved back; if that fails too, a warning says which files are separated.

### Where files go

KeepOne decides in this order: **Atomic Folder**, then the first matching
`[[override]]`, then `[layout]`. A manual Tag beats a rule or automatic one in the same facet.
These are the built-in templates:

| Key | Template |
|---|---|
| `photo` | `Photos/{year}/{year}-{month}{ event?}` |
| `video` | `Videos/Home/{year}/{year}-{month}{ event?}` |
| `music` | `Music/{album_artist}/{album}{ ({year?})}` |
| `document.school` | `Documents/School/{school}/{subpath?}` |
| `document.job` | `Documents/Work/{job}/{subpath?}` |
| `document.topic` | `Documents/Personal/{topic}/{year}/{subpath?}` |
| `software` | `Software/{subpath?}` |
| `code` | `Code/{atomic_name}` |
| `bundle` | `Bundles/{atomic_name}` |

These go to `_Review/` until you add a Tag or a rule:

* photos and videos dated only by a folder year, because they have no month (`photo` template below);
* music, because nothing sets `album_artist` and `album` automatically yet;
* documents with no `school`, `job` or `topic` Tag, or with more than one of them;
* loose code files outside a project;
* kinds with no template: `archive` (which includes `.iso`), `email` and `other`;
* files with two values for a facet the template uses.

### Atomic Folders

A folder that holds `.git`, `pyproject.toml`, `setup.py`, `package.json`, `Cargo.toml`,
`go.mod`, `pom.xml`, `build.gradle`, `Makefile`, `CMakeLists.txt`, `*.sln` or
`*.xcodeproj` moves as one unit to `Code/`. The outermost such folder wins.

To keep any other folder together, put a file named `.keepone-bundle` in it, then scan
(and hash, on a local Store). Leave the file empty to use `Bundles/<folder name>`,
or write a destination on its first line, for example `Documents/House/Renovation`.

A stray marker file at the top of a consolidated drive (`<Store name>/Makefile`) is ignored.

**Known Paths** remember pre-move locations in the **Catalog**, so re-running
`tags auto` and `organize plan` after `organize apply` is idempotent.
Organiser-generated destinations are not recorded during `organize apply`, so
an immediate `organize undo` (before a later `scan`) does not leave undone folders behind.

## 8. `rules.toml`

One file holds tag rules and layout. It lives next to the catalog
(`~/.keepone/rules.toml`); use another with `--rules PATH`.

```toml
# Tag every file whose folder or file name contains one of these words
[tags.school]
"UCLA" = ["UCLA", "CS 31"]

[tags.event]
"Paris trip 2014" = ["Paris Trip 2014"]

# Change or add templates
[layout]
photo = "Photos/{year}/{year}{-{month?}}{ event?}"   # allow photos with no month
archive = "Archives/{subpath?}"

# Send matching files somewhere specific; the first match wins
[[override]]
match = ["Taxes", "W-2", "1099"]
to = "Documents/Personal/Finance/{year}"

[[override]]
tags = { kind = "document", person = "Mom" }
to = "Documents/Mom/{subpath?}"
```

* **Patterns** match whole words, ignoring case and punctuation. `"UCLA/CS 31"` matches a
  `CS 31` folder directly inside a `UCLA` folder.
* **`[[override]]`** needs `to`, and `match`, `tags` or both. With both, both must match.
* **Templates** build a folder path; file names stay the same. `{name}` is
  required: a file without that Tag goes to `_Review/`. `{name?}` may be missing.
  Spaces or text inside the braces, as in `{ event?}` and `{-{month?}}`, disappear with it.
* `{subpath?}` is the original folder path after the folder that matched. If no folder matched,
  it is the whole original path without the leading Store name.
* `tags suggest --out FILE` refuses to replace an existing file. Do not use
  `--force` on your real `rules.toml`; it overwrites your rules.

## 9. Check for damage

```bash
keepone verify ssd        # reads every hashed file again
keepone verify master     # lists the cloud again, downloads nothing
```

The exit code is 2 when a file is corrupted, missing, unreadable, or has warnings (e.g. duplicate cloud filenames).

## 10. Real Google Drive smoke-test checklist

Automated CI tests run against a real `rclone` binary using a local-folder remote.
Run this human-only checklist against a small **throwaway** Google Drive folder
before pointing KeepOne at real data.

### Prerequisites

* `rclone` installed and connected to Google Drive (`rclone config`).
* A throwaway Drive folder such as `"gdrive:KeepOne SmokeTest"` (never your real Library).
* An isolated temp catalog passed **before** every subcommand:
  `--catalog /tmp/keepone-smoke.db`.

### 1. Seed tiny test fixtures

* Local folder `/tmp/keepone-smoke-src` containing:
  * an **Atomic Folder** containing a file inside `.git/` alongside an empty subfolder (e.g. `repo/.git/HEAD` and empty `repo/.git/refs/heads/`),
  * a **Sidecar** pair with non-empty files (e.g. `photo.jpg` and `photo.jpg.xmp`),
  * a 0-byte file (e.g. `empty.txt`).
* Inside `"gdrive:KeepOne SmokeTest"`:
  * one Google Doc (`Size: -1`),
  * optionally, two Drive files sharing the same filename in one folder (to verify duplicate-path protection).

### 2. Run the throwaway workflow

```bash
keepone --catalog /tmp/keepone-smoke.db init
keepone --catalog /tmp/keepone-smoke.db add-store smoke-local /tmp/keepone-smoke-src --provider ssd --priority 20
keepone --catalog /tmp/keepone-smoke.db add-store smoke-drive "gdrive:KeepOne SmokeTest" --provider gdrive --priority 100

keepone --catalog /tmp/keepone-smoke.db scan smoke-local
keepone --catalog /tmp/keepone-smoke.db scan smoke-drive
keepone --catalog /tmp/keepone-smoke.db hash smoke-local --all

keepone --catalog /tmp/keepone-smoke.db consolidate --from smoke-local --to smoke-drive --dry-run
keepone --catalog /tmp/keepone-smoke.db consolidate --from smoke-local --to smoke-drive
keepone --catalog /tmp/keepone-smoke.db verify smoke-drive   # exit 0 when clean; 2 on duplicate/corrupt/missing/warning

keepone --catalog /tmp/keepone-smoke.db tags auto
keepone --catalog /tmp/keepone-smoke.db organize plan --store smoke-drive --out /tmp/keepone-smoke-organize.csv
keepone --catalog /tmp/keepone-smoke.db organize apply /tmp/keepone-smoke-organize.csv --dry-run
keepone --catalog /tmp/keepone-smoke.db organize apply /tmp/keepone-smoke-organize.csv   # note printed "Run id: ..."
keepone --catalog /tmp/keepone-smoke.db organize undo RUN_ID
```

(`--rules /tmp/keepone-smoke-rules.toml` is optional on `tags auto`, `tags suggest`, and `organize plan` if you create that file first.)

### 3. Drive-only quirks to verify

* [ ] **Google Docs (`Size: -1`, no hash):** counted under `without hash` during `scan` and under `no content (e.g. Google Docs)` when `gdrive` is the `--from` source during `consolidate` (does not fail the exit code; e.g. run `consolidate --from smoke-drive --to smoke-local --dry-run`). `--drive-skip-gdocs` is passed only when the source is `gdrive` (in both `consolidate` and `restore`).
* [ ] **Duplicate filenames sharing one Drive path** (if seeded): `scan` prints `  error: duplicate cloud filename ...; run 'rclone dedupe' before trusting or modifying it` (first 20; exit `0`) and skips `mark_missing`; `verify` lists them under `UNREADABLE` with exit code `2`; `consolidate` refuses to count them as copied on the destination (and `restore` / populated `consolidate` skip known source duplicates); live (non-`--dry-run`) batch `organize apply`/`undo` refuses moves touching them (`organize apply --dry-run` uses `lsjson --stat` and will not detect Drive duplicates). Resolve on the throwaway folder with `rclone dedupe --dry-run` first, then `rclone dedupe`.
* [ ] **Provider hashes:** confirm `MD5`, `SHA-1`, and `SHA-256` appear in `rclone lsjson --hash` without downloading file contents, and `verify` matches them.
* [ ] **0-byte file hashes:** check whether Drive returns hashes or empty `{}` for `empty.txt`, and confirm `keepone verify smoke-drive` counts it as `OK` (not `not hashed`).
* [ ] **Server-side `moveto` & empty dirs:** confirm `organize apply` moves server-side (no re-upload) using the upfront `rclone lsjson -R` snapshot (~1 `rclone moveto` per moved file; swaps take 2 `moveto` steps and `carry_empty_dirs()`/`prune_empty_dirs()` issue extra `lsjson --max-depth 1`, `lsjson -R`, and `rmdir` calls outside the snapshot), preserves `.git/refs/heads` via `rclone mkdir`, and `organize undo RUN_ID` restores cleanly.
* [ ] **Transfer limit behavior** (optional): `--max-transfer` uses `--cutoff-mode soft`; `rclone` exit code `8` prints `  warning: reached --max-transfer limit ...; rerun to transfer remaining files` (exit `1` on `consolidate`; `restore` prints `restore` instead of `transfer`).

### 4. Cleanup

* Delete `/tmp/keepone-smoke.db`, `/tmp/keepone-smoke-src`, `/tmp/keepone-smoke-organize.csv`, and `/tmp/keepone-smoke-rules.toml` (if created).
* Delete the throwaway `"gdrive:KeepOne SmokeTest"` folder in Google Drive.
* If you also use OneDrive, repeat a quick throwaway `scan` / `consolidate` / `verify` pass to confirm `QuickXorHash` matching before real data.
