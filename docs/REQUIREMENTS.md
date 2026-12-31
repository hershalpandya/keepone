# KeepOne: requirements

The final list of requirements, gathered from the project owner, plus the
safety requirements that follow from them. Each has a status:

* ✅ **Built**: implemented and covered by tests. Not yet run against a real cloud account
* 🟡 **Partly built**: the row says what is missing
* 📐 **Designed**: design agreed in [PLAN.md](PLAN.md), not implemented
* ❓ **Open**: needs a decision from the owner (see the end of this file)

Related documents: [PLAN.md](PLAN.md) (strategy and phases),
[ARCHITECTURE.md](ARCHITECTURE.md) (diagrams), [STORAGE.md](STORAGE.md) (how
each storage device is connected), [GLOSSARY.md](../GLOSSARY.md), and
[ADRs](adr/).

---

## 1. Scope: what data, where

| ID | Requirement | Status |
|----|-------------|--------|
| S1 | Cover a large personal archive (e.g. decades of files) spread over external drives (**1 TB SSD**, **1 TB HDD**), **Google Drive**, and **OneDrive**. | ✅ all four can be catalogued |
| S2 | Handle **all kinds of files**: photographs, home videos, movies, music (MP3…), documents, old programming projects, anything else. | ✅ dedupe works on any type · ✅ organising, including music, films and shows by **Media Metadata** |
| S3 | Work with **very limited free space on a laptop** (e.g. ~30 GB free). Never require downloading everything to one place. | ✅ catalog only; cloud fingerprints read without download; uploads stream from the drive |
| S4 | New storage may be **bought**: extra cloud storage as a "playground" and as the **final consolidated location**. | ✅ Google One 2 TB (chosen) |
| S5 | An **always-on Linux PC** (e.g. Ubuntu) may be used as a hub as part of the setup. | 📐 start on laptop; dedicated hub optional later |
| S6 | **Nextcloud** may be considered. | 📐 optional later, as an extra copy only (not off-site) |

## 2. Finding duplicates

| ID | Requirement | Status |
|----|-------------|--------|
| D1 | Identify files that are **byte-for-byte identical**. | ✅ SHA-256 plus byte-by-byte comparison before any action |
| D2 | **Ignore metadata** that changes on open/copy/move (created/modified dates, names, folders). | ✅ identity = content fingerprint; names and dates only help choose which copy to keep |
| D3 | Find duplicates **across** drives and clouds, including drives that are **never plugged in at the same time**. | ✅ persistent SQLite catalog |
| D4 | Match a local file against Google Drive (MD5) and OneDrive (QuickXorHash) **without downloading** the cloud copy. | ✅ one read pass computes SHA-256, MD5, SHA-1 and QuickXorHash |
| D5 | Detect identical files *between* Google Drive and OneDrive even though they use different fingerprint types. | ✅ linked through a local copy; otherwise listed as "needs a download to compare", or byte-checked by rclone when copying |
| D6 | Report wasted space, the biggest duplicate groups, content that exists **only in the cloud**, and files without fingerprints (Google Docs). | ✅ `keepone report` |
| D7 | Scale to hundreds of thousands of files; be **resumable** after interruptions or unplugged drives. | ✅ incremental scan and hash; size-first hashing |
| D8 | Only **exact** duplicates are acted on. Similar photos (resized, re-edited) or re-encoded music are at most *reported*, never removed automatically. | ✅ exact only · 📐 similar-photo report later |

## 3. Safe clean-up (the non-negotiables)

| ID | Requirement | Status |
|----|-------------|--------|
| C1 | **Nothing is deleted without the owner reviewing a plan** (a CSV they can edit). | ✅ `plan` → review → `apply` |
| C2 | **Re-verify at the moment of action**: the file and the copy being kept must still exist and be identical byte-for-byte and by SHA-256, or the action is skipped. | ✅ for local files. Cloud copies in a delete list (C8) are checked against the catalog, not re-read |
| C3 | **Quarantine, not delete**: duplicates are moved to a folder on the same drive. | ✅ `.keepone-quarantine/<run>/` |
| C4 | **Undo** any run. | ✅ `keepone undo` |
| C5 | Permanent deletion is a **separate, deliberate** step with a typed confirmation. | ✅ `keepone purge` |
| C6 | **Never remove the last copy**; never treat hard links as duplicates. | ✅ |
| C7 | The **Master** copy is never proposed for removal. | ✅ priority ≥ 100 is protected |
| C8 | Cloud duplicates are not deleted automatically: a list is exported for rclone, which sends files to the cloud's own trash. | ✅ `plan --include-cloud`, then `apply --cloud-list-dir` |
| C9 | **Dry-run** for every command that changes files. | 🟡 `apply`, `organize apply`, `consolidate`, `restore`, `tags add/remove/import`. Missing on `undo`, `organize undo` and `purge` |

## 4. Consolidation and the end state

| ID | Requirement | Status |
|----|-------------|--------|
| M1 | Build **one consolidated Master library** containing every unique file (keeping **Atomic Folders** and **Sidecar** pairs whole even when member files share content with another copy; [ADR-0007](adr/0007-whole-unit-protection.md)). | ✅ `consolidate` to a drive or a cloud folder copies unique loose files once and copies **Atomic Folders** and **Sidecar** pairs whole (Slice 2.2, [ADR-0007](adr/0007-whole-unit-protection.md)) |
| M2 | Every copy into the Master is **verified** (size and fingerprint; byte comparison for cloud→cloud copies). | ✅ |
| M3 | Never **overwrite** anything in the Master; a name clash becomes `name (2).ext` for loose files, or skips and fails the colliding **Atomic Folder** / **Sidecar** pair ([ADR-0007](adr/0007-whole-unit-protection.md)). | ✅ `name (2).ext` for loose files; whole-unit collision refusal skips and fails colliding **Atomic Folders** and **Sidecar** pairs (Slice 2.2, [ADR-0007](adr/0007-whole-unit-protection.md)) |
| M4 | Respect cloud limits: check free space first; cap the daily upload (Google ≈ 750 GB/day); resume by re-running. | ✅ `--max-transfer`, free-space check, idempotent |
| M5 | **End state:** Cloud Master (`gdrive:KeepOne Library/`) is the central home for now; old SSD/HDD can be emptied and manually backed up / refilled later. | ✅ `restore` built if/when refilling |
| M6 | **Never fewer than two verified copies** while wiping: wipe one drive at a time, verify before the next. | ✅ procedure in PLAN.md · each `restore` verifies every file |
| M7 | Final protection: **3 copies, 2 kinds of media, 1 off-site** (cloud Master + SSD + HDD). | 📐 follows from M5 |
| M8 | Detect **silent corruption** later (bit rot) on drives, and changed or missing files in the cloud. | ✅ `keepone verify` |

## 5. Organising and tagging the final library

| ID | Requirement | Status |
|----|-------------|--------|
| O1 | Reorganise the Master **by the dimension that suits each kind of data**: photos by year and event, music by artist and album, documents by school / job / topic, code by project. | ✅ `organize`, by Tags and `[layout]`; `keepone metadata` supplies capture dates and music artist/album |
| O2 | The task is too large to do by hand: the tool must **scan everything and suggest** an organisation and tags. | ✅ `tags suggest` reads **Known Paths** (current and historical folder names) across *all copies* of each file |
| O3 | The owner confirms suggestions as **rules** (a simple text file), which the tool applies everywhere. | ✅ `rules.toml` |
| O4 | **Tags** on every file: year, location, job, school, event, person(s), plus any facet the owner invents, so the Master is **searchable** (`find person:Mom year:2014`). | ✅ `tags`, `find`. Kind, date and `found-on` are automatic; camera, GPS location, music and video facets come from `keepone metadata` with the optional ExifTool 12.38+, mutagen, guessit and reverse_geocoder; the rest from rules or by hand |
| O5 | Tags must be **independent of any operating system** and must **not change when files are moved or renamed**. | ✅ keyed by Content Key; `tags export` writes a portable `tags.jsonl` carrying Tags and **Known Paths** (you choose where; it is not copied into the Library for you) |
| O6 | A file can be organised in **one** folder but found in **many** ways, through tags. | ✅ |
| O7 | Organising is reviewable and undoable, like clean-up (plan CSV, journal, undo); moves inside the cloud happen on the provider's side (no re-upload). | ✅ `organize plan/apply/undo`; **Known Paths** keep re-runs idempotent |
| O8 | Files the rules cannot place go to a **review folder**, never to a guessed location. | ✅ `_Review/` |
| O9 | Photo tags also readable by photo apps (Lightroom, digiKam, darktable, Immich), without rewriting the original files. | 📐 Slice 4 writes XMP Sidecars. Existing Sidecars already move with their photo |
| O10 | Optionally use automatic recognition: dates and GPS from photos (ExifTool). Immich and Paperless-ngx are **out of scope**. | ✅ `keepone metadata`, with the optional ExifTool for dates and GPS and reverse_geocoder for place names · ❌ Immich/Paperless out of scope |

## 6. Software and project

| ID | Requirement | Status |
|----|-------------|--------|
| P1 | **Python** based. | ✅ Python ≥ 3.11; the core uses only the standard library |
| P2 | A **proper repository with proper tests**. | ✅ pytest suite; fake drives, fake `rclone`, and CI `@pytest.mark.real_rclone` tests against a pinned `rclone` local-folder remote (never real data) |
| P3 | **Git repository with CI** on GitHub. | ✅ github.com/hershalpandya/keepone; GitHub Actions runs the checks |
| P4 | **Reuse existing tools and libraries**; build only what is missing. | ✅ rclone for every cloud operation; research recorded in PLAN.md §7 |
| P5 | Eventually usable by **family members**. | 📐 simple CLI now; local web page / GUI later (v0.4) |
| P6 | Architecture documented with **diagrams** (Mermaid). | ✅ ARCHITECTURE.md |
| P7 | Name: **KeepOne** (`keepone` command). "datasafe" was taken on PyPI and clashes with Oracle Data Safe. | ✅ |
| P8 | **Privacy**: the catalog, plans and listings contain personal file names and are never committed or sent anywhere except the owner's own storage. | ✅ blocked by `.gitignore` and the pre-commit hook; no telemetry |
| P9 | **Unified Store & Transfer API**: a common `Store` base class (`LocalDiskStore` with `SSDStore`/`HDDStore` + `VolumeInspector`, `RcloneCloudStore` with `GoogleDriveStore`/`OneDriveStore`/`GenericRcloneStore`) and a separate `Transfer` coordinator ([ADR-0001](adr/0001-rclone-backed-cloud-stores.md), [ADR-0002](adr/0002-store-and-transfer-separation.md)). | ✅ Slice 0 |

## 7. Decisions (resolved December 2026)

| ID | Decision | Resolution |
|----|----------|------------|
| Q1 | Which cloud to buy as the Master? | ✅ **Google One 2 TB** (`gdrive:KeepOne Library/`). |
| Q2 | Hub computer? | ✅ **Start on laptop (macOS)** (dedicated Linux hub optional later). |
| Q3 | Format of SSD/HDD & storage API. | ❓ Drive formats (likely FAT/FAT32) to be confirmed; `keepone stores` shows them. ✅ Common `Store` base class built. |
| Q4 | Top-level library layout (`Photos / Videos / Music / Documents / Code / Software / Bundles / _Review` inside `gdrive:KeepOne Library/`). | ✅ Confirmed; `Bundles` was added in Slice 2. |
| Q5 | Run Immich and/or Paperless-ngx? | ✅ **Out of scope.** |
| Q6 | Refilling the 1 TB drives. | ✅ **Cloud Master is the central home for now.** Drives can be emptied; manual download/backup later. |
