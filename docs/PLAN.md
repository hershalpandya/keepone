# KeepOne — consolidation and organisation plan

Documents: **[REQUIREMENTS.md](REQUIREMENTS.md)** (final list, with status) ·
**PLAN.md** (this file: strategy and phases) ·
**[ARCHITECTURE.md](ARCHITECTURE.md)** (diagrams) ·
**[STORAGE.md](STORAGE.md)** (how each drive and cloud account is connected) ·
**[USAGE.md](USAGE.md)** (every command) ·
**[GLOSSARY.md](../GLOSSARY.md)** · **[ADRs](adr/)**

## 0. Current status and next steps (December 2026)

**Built and tested:** Slices 0, 1, 2, 2.1, 2.2, 2.3 and 3 (code and automated local-remote `rclone`
verification), on top of v0.2. That covers cataloguing, duplicate reports, clean-up with Quarantine,
consolidation (including cloud empty directories in **Atomic Folders**), whole-unit protection,
restore, Tags, **Known Paths**, **Media Metadata**, `find`, and organising with undo. [USAGE.md](USAGE.md) explains
every command.

**Not yet tried on real Google Drive or OneDrive.** Automated cloud tests run against
`tests/fake_rclone.py` and a pinned `rclone` binary using a local-folder remote. Live Google Drive
and OneDrive OAuth smoke testing remains for the owner before any real data.

**Not built:** Slices 4 and 5. Slice 3 still needs its `harden` pass.

**Decisions:** see [REQUIREMENTS.md §7](REQUIREMENTS.md#7-decisions-resolved-december-2026).

### Next steps for the owner (no code needed)
1. Confirm how each drive is formatted when plugged in: add it as a Store and run
   `keepone stores`, or run `diskutil info /Volumes/<name>`.
2. Measure the home **upload** speed ([STORAGE.md §3.5](STORAGE.md#35-upload-speed-is-the-real-bottleneck)).
3. Install rclone locally and connect Google Drive and OneDrive (`rclone config`).
4. Run the **real Google Drive smoke test** on a small throwaway folder using the checklist in
   [USAGE.md §10](USAGE.md#10-real-google-drive-smoke-test-checklist).
5. Run the **read-only** inventory (Phase 1) and `keepone report`.

### Development slices

| Slice | Status | What it delivers |
|-------|--------|------------------|
| **Slice 0: Store & Transfer foundation** | ✅ Shipped | `Store` classes, `Transfer` coordinator, `add-store`, one `scan` for drives and clouds ([ADR-0001](adr/0001-rclone-backed-cloud-stores.md), [ADR-0002](adr/0002-store-and-transfer-separation.md)) |
| **Slice 1: Core Tags** | ✅ Shipped | **Content Keys**, `tags` commands, `find`, `rules.toml`, `tags.jsonl` ([ADR-0003](adr/0003-content-keyed-external-tags.md), [ADR-0004](adr/0004-unified-rules-toml.md)) |
| **Slice 2: Organiser** | ✅ Shipped | `organize plan/apply/undo`, `[layout]`, `[[override]]`, **Atomic Folders**, `_Review/`, **Sidecars** that move with their photo ([ADR-0005](adr/0005-file-granular-organize-moves.md)) |
| **Slice 2.1: Placement memory** | ✅ Shipped | Content-keyed **Known Paths** in schema v5 (`known_paths`), keeping placement memory across `tags auto`, `organize plan`, `tags suggest`, `find`, `tags show`, and `tags.jsonl` export/import ([ADR-0006](adr/0006-content-keyed-known-paths.md)) |
| **Slice 2.2: Whole projects everywhere** | ✅ Shipped | Copies **Atomic Folders** and **Sidecar** pairs whole in `consolidate`, refuses colliding `name (2).ext` renames inside them, carries empty directories on `local -> local`, and protects them (plus hard-link aliases) in `plan`, `apply`, and cloud delete lists via shared `units.py` ([ADR-0007](adr/0007-whole-unit-protection.md)) |
| **Slice 2.3: Real rclone** | 🟡 Code & local-remote CI shipped; Drive/OneDrive smoke test pending | Runs Store contract tests against a real `rclone` local-folder remote in CI; carries empty dirs inside **Atomic Folders** on cloud consolidation (`rclone mkdir`); uses a run-scoped `lsjson -R` snapshot for live cloud `organize apply`/`undo` (~1 `moveto` per file); guards duplicate cloud paths in `scan`/`verify`/`consolidate`/`organize`; handles 0-byte files and `--max-transfer` exit 8. Live Drive/OneDrive OAuth smoke test still pending ([USAGE.md §10](USAGE.md#10-real-google-drive-smoke-test-checklist)) |
| **Slice 3: Rich media metadata** | 🟡 Built; hardening pass pending; not tried on real Drive or OneDrive (#3 to #7) | Dedicated resumable `keepone metadata [STORE]` populating schema v6 `media_metadata` (reconciled on hash promotion) and projected by `tags auto` into Tier 0 dates, camera, GPS `location`, music, and `video_type` (`home`/`movie`/`tv`) **Tags** plus `video.movie`/`video.tv` `[layout]` templates; core stays stdlib-only with direct `exiftool` subprocess, optional `keepone[organize]` (`mutagen`, `guessit`) and `keepone[geo]` (`reverse_geocoder`), and bounded in-memory cloud header/tail reads via `Store.read_bytes()` (`rclone cat --head`/`--tail`, ≤512 KB) ([ADR-0008](adr/0008-optional-content-keyed-media-metadata.md)) |
| **Slice 4: Photo app export** | 📐 Designed | `tags export-xmp` writes Sidecars. Moving Sidecars already works (Slice 2). First give `organize.csv` a parent column, instead of reading the photo's path out of `reason`, and extract a shared `partition_store_units` helper in `units.py` |
| **Slice 5: Companion UI** | 📐 Designed | `keepone ui`, a local web page: Stores & Stats, Rule Studio, Review Desk, Facet Search. Not a file explorer. First open the catalog read-only for commands that only read, give clean-up and organise one shared journal module, consolidate hash-conflict detection across `catalog.py`/`matching.py`, extract a shared `content_index` module, move `transfer.py`'s content-group lookup / `ConsolidatePlan` into `matching.py`, unify `validate_rel_path`, avoid `RcloneCloudStore` imports outside `stores/`, and add a provider-owned `rclone` copy flags hook if another unhashable-doc provider is added |

Every slice ends with a `harden` pass (the skill in `.agents/skills/harden/`). Change lists:
[Slices 0–2](audits/2026-12-hardening.md), [Slice 2.1](audits/2026-12-slice-2-1.md), [Slice 2.2](audits/2026-12-slice-2-2.md), [Slice 2.3](audits/2026-12-slice-2-3.md).

### Known gaps, not in a slice yet
* **Photos with only a folder year go to `_Review/`**, because the default `photo` template
  requires `{month}`. [USAGE.md §8](USAGE.md#8-rulestoml) shows a template that does not.
* **Moving the catalog to another computer** needs a way to change a Store's root
  (`keepone set-root`).
* `purge`, both `undo` commands and `tags auto` have no `--dry-run`.
* `consolidate` accepts a QuickXorHash match as "already in the Master". It is a checksum, not proof
  against a deliberately forged file.
* Between checking that a destination is free and moving there, another program could create it. A
  rename that refuses to replace needs a platform-specific call. During live cloud `organize apply`
  and `organize undo` runs, the run-scoped `lsjson -R` listing snapshot (Slice 2.3,
  [ADR-0005](adr/0005-file-granular-organize-moves.md)) widens this window from per-file to
  per-run: another client creating, deleting, or replacing a file on the **Store** mid-run is not seen
  before `rclone moveto` (which overwrites an existing destination by default).
* `consolidate --from <cloud>` does not automatically re-scan a cloud source **Store** for
  duplicate filenames before copying (already-populated `src_store.duplicate_paths` and `restore()`
  cloud sources are refused; run `keepone verify <source>` before cloud-to-cloud consolidation off
  Google Drive). Planned as a follow-up before trusting unattended cloud-to-cloud consolidation.
* **After an interrupted `organize` run, run `organize undo` before you move files by hand.** To settle the
  file it stopped at, KeepOne checks only that a file exists at one of the two paths, not that it is the same file. If
  you put another file there first, `undo` moves that one. A size and date check would close this.

## 1. The core idea: identify files by *content*, never by metadata

Created/modified dates, names and folders change every time a file is copied,
synced, opened or moved. The **bytes** do not. So KeepOne identifies every file
by a cryptographic hash of its contents (SHA-256). Two files with the same size
and the same SHA-256 are byte-for-byte identical — the chance of an accidental
collision is effectively zero (far smaller than the chance of a disk error).
Before anything is ever deleted we additionally re-read both files and compare
them byte by byte, so we do not even rely on the hash alone.

Metadata (names, dates, folders) is still recorded, but only to help *choose
which copy to keep* — never to decide *whether* two files are the same.

## 2. You do not need to download everything

The trick that makes this work even with limited free space on a laptop (e.g. ~30 GB):

| Location            | How we get a content fingerprint                  | Download needed? |
|---------------------|---------------------------------------------------|------------------|
| SSD / HDD (USB)     | Read file once, compute SHA-256 + MD5 + SHA-1 + QuickXorHash in one pass | No (read in place) |
| Google Drive        | Google already stores an **MD5** (and SHA-1/SHA-256) for every uploaded file; we read it through the API | **No** |
| OneDrive            | Microsoft stores a **QuickXorHash** for every file; we read it through the API | **No** |

Because KeepOne computes *all* of these hashes for local files, a local file can
be matched against Google Drive (via MD5) and OneDrive (via QuickXorHash) without
pulling the cloud copy down. Cloud listings are fetched with
[rclone](https://rclone.org) (`rclone lsjson --hash`), a mature, widely used
open-source tool, so we never have to write our own Google/Microsoft login code.

Only one rare case needs a download: a Google Drive file and a OneDrive file that
exist *only* in the cloud, have the same size, and share no common hash type.
KeepOne lists these so they can be fetched one at a time and checked.

Google-native Docs/Sheets/Slides have no file bytes (and no hash); they are
reported separately and left alone.

## 3. Hardware recommendation

**Indexing** needs almost no space: the catalog is a single SQLite file, roughly
1 KB per file (≈ 0.5–1 GB even for a million files).

**Consolidating** (ending up with one clean, organised copy of everything)
needs a destination big enough for the unique data:

For example, with two partially full 1 TB drives plus cloud storage:

* SSD ~700 GB used + HDD ~700 GB used + Google Drive + OneDrive.
* Worst case (nothing is a duplicate) that is 1.4 TB plus whatever is in the cloud.
* Realistically, decades of copies usually shrink by 30–60 % after dedupe.

### Chosen direction (Dec 2026): a cloud Master, then refill the old drives

Instead of a new disk, buy extra **cloud storage** and use it as both the
playground and the final consolidated library. At the end, wipe the SSD and
HDD and copy the clean library back onto them.

**Which cloud?** For this project, **upgrade the existing Google account
(Google One, 2 TB tier)**:

* rclone gets **MD5, SHA-1 and SHA-256** for every uploaded file without
  downloading, so KeepOne can prove each upload is byte-identical.
* Part of the data is already there, so it does not need uploading again.
* The family can browse it (Photos, Drive app, sharing) with no extra tools.
* Uploads go straight from the USB drive to the cloud, so a laptop's
  limited free space is never used for staging.
* Limit: Google caps uploads at about **750 GB per day**, so 1.4 TB takes
  2–3 days of uploading. That is fine.

Alternatives considered:

* **OneDrive.** Microsoft 365 Family gives 1 TB *per person*, not a shared
  pool, so one 1.5 TB library does not fit. Its only hash is QuickXorHash.
* **Backblaze B2 / Cloudflare R2** (S3-style object storage). Best for code:
  no daily cap, cheap per TB, server-side SHA-1 (B2), object lock against
  ransomware. But the family cannot comfortably browse it. A good
  *second* off-site backup later, not the family library.

Check current prices before buying; plans change.

**The 1 TB drives might be too small.** If the deduplicated library is
bigger than about 900 GB, one old 1 TB drive cannot hold a full copy. Run
`keepone report` first, then decide:

* ≤ 900 GB: each old drive gets a full copy (cloud + SSD + HDD = 3 copies).
* Bigger: split it (SSD = photos/documents, HDD = media), or buy one larger
  drive.

**Safe order for wiping (never fewer than two verified copies):**

1. Upload every unique file to the cloud Master. Re-list it with rclone and
   check that every local SHA-256/MD5 now exists in the cloud.
2. Wipe the **SSD** only. The HDD still holds the originals. Add the empty drive as a
   new Store and run `keepone restore --from master --to ssd-new`, which checks every file.
3. Now cloud + SSD both hold verified copies. Wipe the **HDD** and restore it the same way.
4. Keep the cloud copy. That is the 3-2-1 rule: 3 copies, 2 kinds of
   media, 1 off-site.

### An always-on Linux PC (Ubuntu) and Nextcloud

**Recommended use: make a dedicated Ubuntu PC the always-on "KeepOne workstation".**

* Hashing ~1.4 TB over USB and uploading for 2–3 days would tie up a
  laptop. A dedicated Linux hub can do it unattended, with external drives plugged into
  it.
* **Linux reads and writes NTFS drives**, which macOS cannot. If any old
  drives are NTFS, a Linux hub can quarantine files on them.
* KeepOne uses only the Python standard library plus rclone, so it runs on
  Ubuntu as-is. The catalog lives on the hub's internal disk.
* Check for **USB 3** ports (blue). Old USB 2 tops out around 35 MB/s, which
  means about 11 hours per full read of a 1.4 TB set. A cheap USB 3 PCIe card
  fixes that in a desktop.
* A desktop often has free 3.5" bays. An internal 4 TB HDD is cheaper
  than an external one and gives a real local Master or Backup.

**Nextcloud on a home server: possible, but not as the only "final" copy.**

* Good: a private Google-Drive-like web UI and app for the family, no
  subscription, and rclone supports it with MD5/SHA-1 checksums.
* But it sits in your house. Fire, theft or a dead PC takes it and any
  drives next to it, so it is **not off-site**. It also needs upkeep
  (updates, backups of its database, and care if exposed to the internet).
  Its storage is only as big as the disks inside the machine.
* Verdict: start without it. Use Google One as the off-site Master and a
  Linux hub as the worker. If you later want a private home cloud, add
  Nextcloud (or plain Samba file sharing, which is simpler) on a big internal
  disk as an *extra* copy. KeepOne treats it as just another
  rclone Store.

### Alternative: a new local disk

If you would rather not depend on the cloud, buy two 4 TB external HDDs (Master
and Backup). The same rule applies: **do not wipe anything until two verified
copies exist elsewhere.**

Format the new drives as **APFS** (Mac-only) or **exFAT** (Mac + Windows for the
family). Note: macOS cannot write to NTFS drives, so if the existing drives are
NTFS, KeepOne can index them but cannot quarantine files on them from a Mac.

## 4. Safety rules (built into the software, not just good intentions)

1. **Read-only by default.** `scan`, `hash`, `report`, `plan` and `organize plan`
   never change your files.
2. **Plans are files you review.** `plan` writes a CSV listing every proposed
   action, which copy is kept and why. Nothing happens until you run `apply`.
3. **Re-verification at the moment of action.** `apply` re-reads both the file
   to be removed *and* the copy being kept, checks size and SHA-256 again, and
   (when both are on reachable disks) compares them byte-by-byte. If anything
   changed since the plan was made, that action is skipped.
4. **Quarantine, not delete.** Duplicates are *moved* into a
   `.keepone-quarantine/<run-id>/` folder on the **same drive** (an instant
   rename — no copying, no extra space). Their original paths are journaled.
5. **Undo.** `undo <run-id>` puts every quarantined file back where it was.
6. **Purge is separate and deliberate.** Emptying the quarantine is its own
   command, requires typing a confirmation, only touches quarantine folders, and
   deletes a file only after finding the same content in another copy: a local copy is
   read again, and a cloud provider is asked again for its SHA-256.
7. **Never the last copy.** A plan never proposes removing every member of a
   duplicate group, and the kept copy must be on a plugged-in local drive.
8. **Hard links / clones are not duplicates.** Two paths pointing at the same
   inode are recorded but never treated as removable duplicates (deleting one
   frees no space).
9. **KeepOne never deletes cloud files.** `plan --include-cloud`, then
   `apply --cloud-list-dir DIR`, writes a list for `rclone delete --files-from-raw` (which sends
   files to the cloud's own trash). The cloud copies are checked against the catalog, not
   re-read, so read the list first.
10. **Interrupted runs can be undone.** Each move is written to the journal before it happens
   and confirmed after, so a crash in between leaves nothing `undo` cannot find.

## 5. Workflow, step by step

```
Phase 0  Setup        install KeepOne + rclone, buy Master drive(s)
Phase 1  Inventory    index every Store (read-only)
Phase 2  Analyse      find duplicate groups, see how much space is wasted
Phase 3  Consolidate  copy one verified copy of every unique file to Master
Phase 4  Verify       hash-check the Master against the catalog
Phase 5  Clean up     plan → review → apply (quarantine) → wait → purge
Phase 6  Organise     sort the Master by year / school / job / album … (server-side moves)
```

### Phase 1 — Inventory (all read-only)

```bash
keepone init                                  # creates ~/.keepone/catalog.db
keepone add-store ssd /Volumes/SSD1TB --provider ssd --priority 20
keepone add-store hdd /Volumes/HDD1TB --provider hdd --priority 10
keepone add-store gdrive gdrive: --provider gdrive --priority 5
keepone add-store onedrive onedrive: --provider onedrive --priority 5
keepone scan ssd                              # fast: names + sizes only
keepone scan hdd
keepone scan gdrive                           # runs `rclone lsjson -R --files-only --hash --no-mimetype`
keepone scan onedrive
keepone hash ssd                              # hashes files whose size collides
keepone hash hdd
```

**Order matters:** scan *every* Store before hashing, because "does this
size collide?" can only be answered once all sizes are known. If you add a
Store later, just run `hash` again; `keepone report` prints a
"NOT COMPLETE" warning naming the Stores that still need it.

Scanning is **incremental and resumable**: if a drive is unplugged midway, run
the command again and already-hashed files (same path, size and mtime) are
skipped. Drives do not need to be connected at the same time — the catalog
remembers everything.

*Size-first optimisation:* a file whose size is unique across all Stores cannot
have a duplicate, so by default only size-colliding files are hashed. Use
`hash --all` before consolidation so every file on Master can be verified later.

### Phase 2 — Analyse

```bash
keepone report             # wasted space per Store, biggest duplicate groups
```

### Phase 3–4 — Consolidate into the cloud Master & verify (v0.2)

```bash
# the Master is a folder inside Google Drive; priority >= 100 = never cleaned up
keepone add-store master "gdrive:KeepOne Library" --provider gdrive --priority 100
keepone hash ssd --all && keepone hash hdd --all       # every file needs a fingerprint
keepone consolidate --from ssd --to master --dry-run    # what would be uploaded
keepone consolidate --from ssd --to master --max-transfer 700G
keepone consolidate --from hdd --to master --max-transfer 700G
keepone consolidate --from onedrive --to master         # cloud -> cloud, streamed
keepone consolidate --from gdrive --to master           # loose Google files too
keepone verify master                                   # re-list, compare with catalog
```

What `consolidate` does to a cloud Master:

1. It re-lists the Master (or re-scans a Master on a drive) and re-scans a source drive, so the
   decisions use fresh data. A file it could not see on the Master does not count as copied.
2. For loose files, it uploads only content the Master does not already have ("same content"
   is decided by fingerprints, never by names, so a loose photo already uploaded
   from the SSD is skipped when it is found again on the HDD under another
   name). **Atomic Folders** and **Sidecar** pairs are copied whole even when
   member bytes exist elsewhere in the Master ([ADR-0007](adr/0007-whole-unit-protection.md);
   details in [USAGE.md §3](USAGE.md#3-consolidate-into-the-master)). The upload keeps the folder layout as
   `<Master>/<Store name>/<original path>`.
3. It **never overwrites**. For loose files, if a different file already has that name, the
   new file is uploaded as `name (2).ext`. Inside an **Atomic Folder** or **Sidecar** pair,
   any destination collision skips the entire colliding unit and reports it as failed rather
   than renaming to `name (2).ext` ([ADR-0007](adr/0007-whole-unit-protection.md)).
4. It re-lists the Master and checks that every upload has the right size
   and fingerprints. OneDrive → Google copies share no fingerprint type, so
   rclone streams both copies and compares the bytes (`rclone check
   --download`). That needs no laptop disk space.
5. It refuses to start if the Master lacks the free space (override with
   `--force`).
6. It is safe to interrupt. Running the same command again uploads only
   what is still missing. `--max-transfer 700G` stays under Google's daily
   upload limit; just run it again the next day.

`keepone hash` shows progress with throughput and an ETA.

### Phase 4b — Wipe and refill the old drives (v0.2)

After the Master is complete and verified, follow the wipe order in section 3:

```bash
# format the SSD yourself (Disk Utility / Ubuntu Disks), then:
keepone add-store ssd-new /Volumes/SSD --provider ssd --priority 50
keepone restore --from master --to ssd-new --dry-run     # size check
keepone restore --from master --to ssd-new               # copy + hash + verify every file
# library bigger than the drive? restore part of it:
keepone restore --from master --to ssd-new --only ssd/Photos
```

`restore` refuses to start if the drive is too small. Afterwards it hashes
every restored file and compares it with the Master's fingerprints, and it
lists anything that is missing or different.

### Phase 5 — Clean up

```bash
keepone plan --out plan.csv        # review this in Numbers/Excel
keepone apply plan.csv             # quarantines; prints a run id
keepone undo <run-id>              # if anything looks wrong
keepone purge <run-id>             # weeks later, when you are sure
```

Which copy is kept: a copy on a local drive if there is one, then the highest
priority, then a path that does not look like junk (`Trash`, `Copy of`, `(1)`, temp folders),
then the shorter path, then the older file. The Master is never cleaned up, whichever copy is kept.

### Phase 6a — Tags: many ways to find a file, one place to keep it

A file can only sit in **one** folder, but it can carry many tags. A photo
lives in `Photos/2014/2014-07 Paris trip/` and is *also* tagged
`person: Mom`, `person: Raj`, `location: Paris, France`, `event: Paris trip 2014`,
`year: 2014`, `found-on: hdd`. The folder is the main organisation; tags
cover all the others and make the Master searchable:
`keepone find person:Mom "location:Paris, France"`.

#### Where tags live, so they survive moves, renames, copies and operating systems

| Option | Survives moving / renaming? | Works for every file type? | Changes the file? | Verdict |
|--------|-------------------|---------------------|---------------|---------|
| macOS Finder tags / Windows properties | no: lost on upload or copy to another OS | no | no | ✗ not portable |
| Embedded XMP / IPTC / ID3 inside the file | yes | photos, PDFs and music only; not text, code, zip… | **yes**: the bytes and fingerprint change, and the original is rewritten | ✗ not as the source of truth |
| Google Drive file properties | inside Drive only | yes | no | ✗ tied to one provider |
| **Index keyed by the content fingerprint (SHA-256)** | **yes**: identity *is* the content, so even a copy found years later on another disk gets its tags back after hashing | **yes** | **no** | ✅ **source of truth** |
| XMP sidecar `IMG.jpg.xmp` | yes, if moved together with the file (KeepOne's organiser does) | photos and videos | no | ✅ **export** for photo apps |

So:

1. **Source of truth:** the `tags` and `known_paths` tables in the catalog, keyed by content
   (`sha256:…`). `keepone tags export FILE` writes them as plain text (mode `0600`), one line per file with its fingerprints,
   **Known Paths** (without historical `mtime`) and tags. To keep it with a cloud Library, copy it there:
   `rclone copyto tags.jsonl "gdrive:KeepOne Library/.keepone/tags.jsonl"`. Any
   program can read it, and `keepone tags import` rebuilds both **Tags** and **Known Paths** on another
   computer (for example a family member's) by matching fingerprints.
2. **Export for photo apps** (Slice 4): XMP sidecars with hierarchical keywords
   (`Person|Mom`, `School|UCLA`). Lightroom, digiKam, darktable and Immich
   read these, and Immich prefers the sidecar over embedded tags. Originals
   are never rewritten.

#### Where tags come from: scan, suggest, then confirm with rules

The task is too big to tag by hand, so tags come from many places, each
recorded with its **origin** so you can see why a file got a tag:

| Facet | Automatic sources |
|-------|-------------------|
| `kind` | file extension (photo, video, music, document, code, archive, software, email) |
| `year`, `month` | capture date (**ExifTool**) → date in the file name (`IMG_20120513`) → year in the innermost folder name (a month only from `YYYY/YYYY-MM`; skipping "Backup 2012"-style folders) → oldest file date on any copy. Movies and dated music use the release year |
| `found-on` | which drive or cloud each copy was found on |
| `camera`, `location` | photo and video **Media Metadata**; `location` from GPS via **reverse_geocoder** (offline) |
| `artist`, `album_artist`, `album` | music tags (**mutagen**) |
| `video_type`, `title`, `show`, `season` | video file names (**guessit**); a camera means a home video |
| `school`, `job`, `person`, `event`, `location`, any facet you invent | **your rules file**: words matched against the folder and file names of **every copy** of the file |

The trick that makes this work at multi-decade scale: **every copy contributes.**
The same photo may be `Camera Roll/IMG_1234.jpg` on OneDrive (says nothing) and
`Backup 2012/Paris Trip 2014/IMG_1234.jpg` on the HDD (says a lot). Because
KeepOne knows both are the same content, the best folder names from *all*
copies are used. **Known Paths** remember every observed `(Store, rel_path)` in
the **Catalog**, so rule Tags, `found-on`, and dates survive `organize apply`
moves and wiped/re-scanned drives.

**Suggestions do most of the work.** `keepone tags suggest` mines every
folder name across all drives, clouds, and historical **Known Paths**. It drops generic names (`DCIM`,
`Desktop`, `New Folder`, `100CANON`…), ranks the rest by how many files sit
under them, guesses a facet (school-like words → `school`, company-like
words → `job`, event-like words → `event`), and can write a **starter rules
file** with every suggestion commented out. You uncomment and adjust lines
instead of typing from scratch:

```toml
[tags.school]
"UCLA" = ["UCLA", "Bruin", "CS 31"]

[tags.job]
"Acme Corp" = ["Acme", "acme-corp"]

[tags.person]
"Mom" = ["Mom", "Mummy"]

[tags.event]
"Paris trip 2014" = ["Paris Trip 2014", "Paris 2014"]
```

`keepone tags auto` then (re)computes every automatic and rule-based tag.
It is idempotent and safe to re-run whenever rules change. Tags you add by
hand are never touched, and tags you remove are remembered so `auto` does
not bring them back.

#### Tags drive the organiser

The organiser's folder templates use tags, for example
`Photos/{year}/{event}`, `Documents/School/{school}`. Organising is then
just "pick one facet per kind for the folder; everything else stays
searchable as tags".

```mermaid
flowchart LR
    subgraph Copies["All copies of one photo (same SHA-256)"]
        C1["onedrive: Camera Roll/IMG_1234.jpg"]
        C2["hdd: Backup 2012/Paris Trip 2014/IMG_1234.jpg"]
        C3["ssd: Pictures/Mom & Raj/IMG_1234.jpg"]
    end
    Copies --> AUTO["tags auto<br/>name dates · folder years ·<br/>rules · found-on · kind"]
    RULES[/"rules.toml<br/>(started from tags suggest)"/] --> AUTO
    MEDIA["keepone metadata<br/>ExifTool · mutagen · guessit ·<br/>reverse_geocoder"] --> AUTO
    AUTO --> T[("tags table<br/>sha256:… →<br/>year 2014 · event Paris trip 2014 ·<br/>person Mom · person Raj ·<br/>found-on hdd, ssd, onedrive")]
    USER(("You: tags add / remove")) --> T
    T --> FIND["keepone find person:Mom year:2014"]
    T --> JSONL[/"tags.jsonl<br/>(tags export)"/]
    T --> XMP[/"XMP sidecars<br/>(photo apps)"/]
    T --> ORG["organiser templates<br/>Photos/{year}/{event}"]
```

### Phase 6 — Organise the final library (Slices 2 and 3 built)

Goal: the Master ends up sorted by the dimension that suits each kind of
data, for example photos by year, music by artist and album, documents by
school or job, and code by project.

#### Principles

1. **Upload first, organise in place afterwards.** Files go up as
   `<Store name>/<original path>`, then are *moved inside* the Master.
   On Google Drive a move inside the same Drive happens on Google's side
   (`rclone moveto`): nothing is re-uploaded, and it does not count
   against the 750 GB/day limit. Live cloud `organize apply`/`undo` uses one upfront `rclone lsjson -R` snapshot (~1 `rclone moveto` per moved file; see [USAGE.md §7](USAGE.md#7-organise-the-library) and [ADR-0005](adr/0005-file-granular-organize-moves.md)), so we can refine the rules and re-run as often as we like.
2. **Same safety pattern as cleanup.** `keepone organize plan` writes
   `organize.csv` (current path → proposed path → rule and reason). You
   review and edit it, `apply` performs the moves, and `organize undo RUN_ID` moves
   everything back. It never overwrites: a clash becomes `name (2).ext`.
3. **Organise before refilling the drives.** `restore` then copies the
   organised layout onto the wiped SSD/HDD.
4. **Metadata belongs to the content.** Dates and tags are stored per
   SHA-256, not per path. All copies of a photo share them, and the
   *oldest* modification time seen on *any* copy across all scanned drives
   is kept as a fallback date. That is usually closer to the truth than
   any single copy's date.
5. **Unsure means a review folder, never a guess.** Files no rule can place
   go to `_Review/<Store name>/<original path>`, keeping their old structure.

#### Library layout

The built-in templates and what goes to `_Review/` are in
[USAGE.md §7](USAGE.md#7-organise-the-library). Films and shows recognised by
`keepone metadata` have their own templates:

```
Videos/Movies/{title} ({year})/
Videos/TV/{show}/Season {season}/
```

Every other video uses the `Videos/Home/` template.

#### How each kind of data is recognised and placed

| Kind | Detected by | Date / grouping comes from | Reuse |
|------|-------------|----------------------------|-------|
| Photos | extension (jpg, heic, png, raw…) | EXIF `DateTimeOriginal` → `CreateDate` → date in file name (`IMG_20120513_…`) → year in folder name → oldest mtime across copies. *Event* comes from your rules | **ExifTool**, run directly (no `pyexiftool`, [ADR-0008](adr/0008-optional-content-keyed-media-metadata.md)): the reference reader that Phockup, Elodie and sortphotos all wrap |
| Home videos | every video not recognised as a movie or TV; camera metadata always means home | QuickTime `CreateDate`, then same fallbacks | ExifTool |
| Movies / TV | video **without** camera metadata, name looks like a release. A movie needs a title and a year, and the year in brackets or a release marker such as `1080p`, `BluRay` or `x264`: `Birthday 2015.mp4` is a home video | title / year / season / episode parsed from the file name | **guessit** (Python) |
| Music | mp3, m4a, flac, ogg, wma | ID3 / MP4 / Vorbis tags: album artist, album, year, track | **mutagen** for reading tags; **beets** (MusicBrainz) optionally to fix badly tagged albums before they move |
| Documents | pdf, doc(x), xls(x), ppt(x), txt, pages… | **your rules** (below) + original folder names + oldest mtime | — |
| Code projects | a folder containing `.git`, `setup.py`, `package.json`, `*.sln`, `pom.xml`, `Makefile`… | protected as one unit across `consolidate`, `plan`, `apply`, cloud delete lists, and `organize` ([ADR-0007](adr/0007-whole-unit-protection.md)) | — |
| Software | dmg, exe, msi, pkg, deb… (`.iso` counts as an archive) | — | — |

#### "By school, by job": your rules file

No file metadata says "this belongs to my university" or "this belongs to
my job at X". The old folder names usually do, scattered across years
of copies. So:

1. `keepone tags suggest` lists the most frequent folder names in the
   whole catalog, with counts (`UCLA` 1,204 files, `Acme
   Corp` 310, `Resume` 45 …).
2. You turn those into a small, readable unified rules file (`rules.toml`, see [ADR-0004](adr/0004-unified-rules-toml.md)):

   ```toml
   [tags.school]
   "UCLA" = ["UCLA", "Bruin", "CS 31"]

   [tags.job]
   "Acme" = ["Acme", "acme-corp"]

   [tags.topic]
   "Finance" = ["Taxes", "W-2", "1099"]

   # Slice 2 organiser overrides / layout templates live in the same file:
   [[override]]
   match = ["Taxes", "W-2", "1099"]
   to    = "Documents/Personal/Finance/{year}"
   ```
3. `organize plan` applies the rules. The first matching rule wins, rules
   beat the built-in type defaults, and the CSV shows which rule placed
   each file, so a wrong rule is easy to spot.
4. Optional later (opt-in only, because it sends content to an API):
   Claude-assisted *suggestions* for what is left in `_Review`, using
   file names and first-page text. These are suggestions in the CSV for you
   to accept, never automatic moves.

#### Where the metadata is read

*Built in Slice 3.*

* **A separate command,** `keepone metadata`, reads it. It is not part of `scan` or `hash`,
  and it can be stopped and run again.
* **Local drives:** a mounted copy is always preferred. One long-running ExifTool process
  serves many files.
* **Cloud-only files:** only the first 256 KB (`rclone cat --head`) and, when that can help,
  up to 256 KB from the end (`--tail`, for example MP4/MOV) are fetched, held in memory and
  given to ExifTool or mutagen. No full downloads.

```mermaid
flowchart LR
    CAT[("catalog<br/>files + hashes")] --> META["keepone metadata<br/>ExifTool · mutagen · guessit ·<br/>reverse_geocoder<br/>(local read or rclone cat)"]
    META --> MT[("media_metadata table<br/>per Content Key: date, camera,<br/>artist, album, title…")]
    RULES[/"rules.toml<br/>school · job · topics"/] --> AUTO
    MT --> AUTO["tags auto"]
    AUTO --> T[("Tags")]
    T --> ORG["organize plan<br/>override → template →<br/>_Review fallback"]
    RULES --> ORG
    ORG --> CSV[/"organize.csv<br/>old → new · rule · reason"/]
    CSV --> YOU(("You review"))
    YOU --> APPLY["organize apply<br/>rclone moveto (server-side)<br/>never overwrite · journal"]
    APPLY --> MASTER[("Master<br/>Library/…")]
    APPLY -.->|"organize undo RUN_ID"| MASTER
```

#### Tools considered and not used as the engine

**Phockup**, **Elodie**, **sortphotos** and **PhotoSort** organise photos
well, but they move or copy files themselves on a local disk, without our
review CSV, undo journal, cloud server-side moves, or knowledge of all the
other copies. We reuse what they are built on (ExifTool) and copy their
proven fallback order: EXIF, then file name, then folder, then file date.
For music, **beets** is excellent and stays an optional "fix tags first"
step. **FileBot** / **tinyMediaManager** are options if the movie collection
is large and messy.

## 6. What "duplicate" deliberately does NOT cover (yet)

* The same photo re-saved, resized or with edited EXIF tags is **not** byte-identical.
  A later phase can add perceptual image hashing to *report* (never auto-delete)
  near-duplicates.
* The same song encoded at different bitrates, same for video.
* Different versions of the same document.

These are visual/human decisions; KeepOne will only ever suggest them.

## 7. Existing tools and libraries — what we reuse and why we still write code

Researched December 2026. The principle: reuse mature tools wherever they fit,
and write code only for the glue none of them provide.

### Duplicate finders (local disks)

| Tool | Strengths | Why it is not enough on its own |
|------|-----------|---------------------------------|
| **fclones** (Rust) | Fastest by far; report-first (`group` → review → `remove`/`move`/`link`); `--isolate` to compare trees; hash cache | Only sees mounted paths; its hashes (metro/xxh/blake3) cannot be matched against Google's MD5 or OneDrive's QuickXorHash; no memory of unplugged drives |
| **Czkawka** (Rust, GUI) | Friendly GUI, also finds similar images, empty/broken files | Same: no persistent multi-drive + cloud catalog; reviewers note no final byte-by-byte check |
| **rmlint** | Writes a reviewable shell script; byte-by-byte confirm | Linux-centric; local only |
| **jdupes / fdupes** | Simple, exact matches, byte compare | Slow on large sets; local only |
| **dupeGuru** | GUI, fuzzy filename/music/picture modes | Reported to use 16 GB RAM on ~400k files; local only |
| **git-annex** | Tracks content across disconnected drives and clouds — conceptually the closest fit | Steep learning curve, turns the library into a git repo; too complex to hand to family |

### Cloud
* **rclone** is the clear choice for Google Drive and OneDrive: OAuth login,
  `lsjson -R --hash` returns provider-side MD5 / QuickXorHash **without
  downloading**, `copy --files-from` fetches selected files, `delete --files-from`
  sends files to the cloud trash. We call rclone; we do not reimplement any API.
* `rclone dedupe --by-hash` exists but works inside **one** remote only, so it
  cannot find a photo that is on both the HDD and Google Drive.

### Python libraries considered
| Library | Decision |
|---------|----------|
| `hashlib` (stdlib) | **Use** for SHA-256 / MD5 / SHA-1. Hashing is limited by USB-disk speed (≈100–150 MB/s for the HDD), not CPU, so faster hashes (BLAKE3, xxHash) buy nothing and would not match the cloud hashes anyway. |
| `quickxorhash` (PyPI, C extension) | **Test-only cross-check.** Our pure-Python version gives identical digests and measured ~3× faster in local benchmarks (346 vs 114 MB/s), and avoids a compiled dependency for end-user installs. |
| `sqlite3` (stdlib) | **Use** for the catalog: one file, zero setup, robust. (DuckDB considered; unnecessary at this scale.) |
| `pytest` | **Use** for tests (dev dependency). |
| `send2trash` | Not used: our same-drive quarantine is journaled and supports `undo`. |
| `exiftool` | **Use** (optional program, run directly; `pyexiftool` is not used): photo/video dates, camera and GPS (the reference tool; Phockup/Elodie/sortphotos wrap it). |
| `mutagen` | **Use** (`keepone[organize]`): music tags (artist, album, year, track). Pure Python. |
| `guessit` | **Use** (`keepone[organize]`): movie/TV title, year, season and episode from file names. |
| `reverse_geocoder` | **Use** (`keepone[geo]`): nearest city from GPS, offline. |
| `beets` | Optional, before organising: fix bad music tags via MusicBrainz. |
| `imagehash`, `osxphotos` | Later: similar-photo report; exporting an Apple Photos library with its albums. |
| Existing PyPI "dupe finder" packages (dup-file-finder, fscatalog, hoardy, dedrive…) | Small/young projects, local-only or single-cloud; none matches across local + Google + OneDrive with a safety journal. |

### So what does KeepOne actually add?
1. A **persistent catalog** spanning drives that are never plugged in together
   *and* cloud accounts.
2. **Multi-hash identity**: one disk read yields SHA-256 + MD5 + SHA-1 +
   QuickXorHash so local files link to both clouds; union-find joins it all.
3. **Safety workflow** for non-technical users: plan CSV → re-verify → same-drive
   quarantine → undo → deliberate purge, with a journal.

Everything else (cloud access, downloading, cloud trash) is rclone's job. For a
quick one-off scan of a single plugged-in drive, `fclones group /Volumes/X` is a
fine complement and needs nothing from us.

## 8. Software architecture

Moved to **[ARCHITECTURE.md](ARCHITECTURE.md)** (component, data-model,
safety-pipeline and project-flow diagrams). How each drive and cloud account
connects is in **[STORAGE.md](STORAGE.md)**.

## 9. Roadmap

Shipped and planned slices are listed once, in [section 0](#0-current-status-and-next-steps-december-2026).
Before the slices:

* v0.1 ✅ catalog, scan, hash, cloud listing, matching, report, plan, apply/undo/purge,
  consolidate to a drive, verify.
* v0.2 ✅ consolidate into a cloud Master, `restore`, cloud `verify`, Master protection.

Later, not in a slice yet: `report --html`; a similar-photo report; optional Claude-assisted
suggestions for `_Review/`.
