# KeepOne — plan for consolidating 20 years of files

Documents: **[REQUIREMENTS.md](REQUIREMENTS.md)** (final list, with status) ·
**PLAN.md** (this file: strategy and phases) ·
**[ARCHITECTURE.md](ARCHITECTURE.md)** (diagrams) ·
**[STORAGE.md](STORAGE.md)** (how each drive and cloud account is connected) ·
**[GLOSSARY.md](../GLOSSARY.md)** · **[ADRs](adr/)**

## 0. Current status and next steps (December 2026)

**Built and tested (v0.2, 83 tests):** catalog across drives and clouds;
fingerprints without cloud downloads; duplicate report; reviewable clean-up
with quarantine, undo and purge; consolidation into a drive or **cloud Master**
with verification; **restore** onto wiped drives with verification; health checks.
Not yet run against a real Google Drive or OneDrive: tests use a stand-in for
rclone.

**Designed, not built:** tags (Phase 6a) and organising (Phase 6), below.

**Decisions locked (Dec 2026):** Google One 2 TB as Cloud Master
(`gdrive:KeepOne Library/`), starting on the **Mac**, top-level Library layout
confirmed, Immich/Paperless-ngx **out of scope**, Cloud Master is the central
home for now (drives emptied; manual backup/download later). Drive formats
(likely FAT/FAT32) TBD later.

### Next steps for the owner (no code needed)
1. Confirm how each drive is formatted when plugged in (`diskutil info /Volumes/<name>`,
   line "File System Personality").
2. Measure the home **upload** speed (decides how many days uploading takes;
   [STORAGE.md §3.5](STORAGE.md)).
3. Install rclone on the Mac and connect Google Drive and OneDrive (`rclone config`).
4. Run the **read-only** inventory (Phase 1) and `keepone report`.

### Next development steps (vertical slices)
1. **Slice 0 — Unified Store & Transfer foundation:** `Store` ABC + `StoreCapabilities`, `LocalDiskStore` (`SSDStore`/`HDDStore` + `VolumeInspector` with `MacOSVolumeInspector`), `RcloneCloudStore` (`GoogleDriveStore`/`OneDriveStore`/`GenericRcloneStore`), `Transfer` coordinator, clean `Store` schema/CLI (`add-store`, unified `scan`), shared Store contract tests ([ADR-0001](adr/0001-rclone-backed-cloud-stores.md), [ADR-0002](adr/0002-store-and-transfer-separation.md)).
2. **Real rclone smoke test** on a small throwaway Google Drive folder.
3. **Slice 1 — Core Tags (stdlib only, Python ≥ 3.11):** **Content Key** (`sha256` → `md5` → `sha1` → `quickxor` + auto-promotion), `tags` table (schema v3), `tags suggest` → unified `rules.toml` (`[tags.<facet>]`), `tags auto/add/remove/show/summary`, `find`, portable `tags.jsonl` export/import ([ADR-0003](adr/0003-content-keyed-external-tags.md), [ADR-0004](adr/0004-unified-rules-toml.md)).
4. **Slice 2 — Organiser (stdlib only):** **Atomic Folders** (code repos / `.keepone-bundle` highest priority), unified `rules.toml` templates (`manual` beats `rule`/`auto`; optional placeholders collapse; missing required or ambiguous → `_Review/`), sub-path trimming, `organize plan/apply/undo` via `Store.move()`, empty-dir pruning.
5. **Slice 3 — Rich Media Metadata (`keepone[organize]` extra):** `ExifTool` (EXIF/GPS), `mutagen`, `guessit`, cloud header-only reads (`rclone cat --head`).
6. **Slice 4 — Photo App Export:** explicit `tags export-xmp` sidecars with companion-move support.
7. **Slice 5 — Companion UI (`keepone ui`, v0.4):** lightweight local web dashboard (`localhost`) sharing `catalog.db`, `rules.toml`, and CSV plans with the CLI/agent — 4 focused views: **Stores & Stats** (with duplicate markers), **Rule Studio** (click-to-build rules from suggestions), **Review Desk** (`plan.csv`, `organize.csv`, `_Review/` inbox), and **Facet Search** (`find` + reveal in Finder/Drive). Not a file-explorer clone.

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

The trick that makes this work with ~30 GB free on the laptop:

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

* SSD ~700 GB used + HDD ~700 GB used + Google Drive + OneDrive.
* Worst case (nothing is a duplicate) that is 1.4 TB plus whatever is in the cloud.
* Realistically, 20 years of copies usually shrink by 30–60 % after dedupe.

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
* Uploads go straight from the USB drive to the cloud, so the laptop's
  ~30 GB free space is never used for staging.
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
2. Wipe the **SSD** only. The HDD still holds the originals, so two copies
   exist throughout. Copy the library down from the cloud and run
   `keepone verify ssd`.
3. Now cloud + SSD both hold verified copies. Wipe the **HDD**, copy, and
   verify.
4. Keep the cloud copy. That is the 3-2-1 rule: 3 copies, 2 kinds of
   media, 1 off-site.

### The old Dell PC (Ubuntu) and Nextcloud

**Recommended use: make the Dell the always-on "KeepOne workstation".**

* Hashing about 1.4 TB over USB and uploading for 2–3 days would tie up the
  Mac. The Dell can do it unattended, with the external drives plugged into
  it.
* **Linux reads and writes NTFS drives**, which macOS cannot. If the old
  drives are NTFS, only the Dell can quarantine files on them.
* KeepOne uses only the Python standard library plus rclone, so it runs on
  Ubuntu as-is. The catalog lives on the Dell's internal disk.
* Check for **USB 3** ports (blue). Old USB 2 tops out around 35 MB/s, which
  means about 11 hours per full read of a 1.4 TB set. A cheap USB 3 PCIe card
  fixes that in a desktop.
* An old desktop often has free 3.5" bays. An internal 4 TB HDD is cheaper
  than an external one and gives a real local Master or Backup.

**Nextcloud on the Dell: possible, but not as the only "final" copy.**

* Good: a private Google-Drive-like web UI and app for the family, no
  subscription, and rclone supports it with MD5/SHA-1 checksums.
* But it sits in your house. Fire, theft or a dead old PC takes it and any
  drives next to it, so it is **not off-site**. It also needs upkeep
  (updates, backups of its database, and care if exposed to the internet).
  Its storage is only as big as the disks inside the Dell.
* Verdict: start without it. Use Google One as the off-site Master and the
  Dell as the worker. If the family later wants a private home cloud, add
  Nextcloud (or plain Samba file sharing, which is simpler) on a big internal
  disk in the Dell as an *extra* copy. KeepOne treats it as just another
  rclone source.

### Alternative: a new local disk

If you would rather not depend on the cloud, buy two 4 TB external HDDs (Master
and Backup). The same rule applies: **do not wipe anything until two verified
copies exist elsewhere.**

Format the new drives as **APFS** (Mac-only) or **exFAT** (Mac + Windows for the
family). Note: macOS cannot write to NTFS drives, so if the existing drives are
NTFS, KeepOne can index them but cannot quarantine files on them from a Mac.

## 4. Safety rules (built into the software, not just good intentions)

1. **Read-only by default.** `scan`, `hash`, `import-rclone`, `report` and `plan`
   never change a single file.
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
   command, requires typing a confirmation, and only touches quarantine folders.
7. **Never the last copy.** A plan never proposes removing every member of a
   duplicate group, and the "keeper" must be present on an online source.
8. **Hard links / clones are not duplicates.** Two paths pointing at the same
   inode are recorded but never treated as removable duplicates (deleting one
   frees no space).
9. **Cloud deletions are not automated in v1.** For Google Drive/OneDrive,
   KeepOne exports a list you can feed to `rclone delete --files-from` (which
   sends files to the cloud's own trash, recoverable for 30 days).

## 5. Workflow, step by step

```
Phase 0  Setup        install KeepOne + rclone, buy Master drive(s)
Phase 1  Inventory    index every source (read-only)
Phase 2  Analyse      find duplicate groups, see how much space is wasted
Phase 3  Consolidate  copy one verified copy of every unique file to Master
Phase 4  Verify       hash-check the Master against the catalog; mirror to Backup
Phase 5  Clean up     plan → review → apply (quarantine) → wait → purge
Phase 6  Organise     sort the Master by year / school / job / album … (server-side moves)
```

### Phase 1 — Inventory (all read-only)

```bash
keepone init                                  # creates ~/.keepone/catalog.db
keepone add-source ssd   /Volumes/SSD1TB  --priority 20
keepone add-source hdd   /Volumes/HDD1TB  --priority 10
keepone add-source gdrive gdrive:         --kind rclone --priority 5
keepone add-source onedrive onedrive:     --kind rclone --priority 5
keepone scan ssd                              # fast: names + sizes only
keepone scan hdd
keepone import-rclone gdrive                  # runs `rclone lsjson -R --hash`
keepone import-rclone onedrive
keepone hash ssd                              # hashes files whose size collides
keepone hash hdd
```

**Order matters:** scan/import *every* source before hashing, because "does this
size collide?" can only be answered once all sizes are known. If you add a
source later, just run `hash` again; `keepone report` prints a
"NOT COMPLETE" warning naming the sources that still need it.

Scanning is **incremental and resumable**: if a drive is unplugged midway, run
the command again and already-hashed files (same path, size and mtime) are
skipped. Drives do not need to be connected at the same time — the catalog
remembers everything.

*Size-first optimisation:* a file whose size is unique across all sources cannot
have a duplicate, so by default only size-colliding files are hashed. Use
`hash --all` before consolidation so every file on Master can be verified later.

### Phase 2 — Analyse

```bash
keepone report             # wasted space per source, biggest duplicate groups
```

### Phase 3–4 — Consolidate into the cloud Master & verify (v0.2)

```bash
# the Master is a folder inside Google Drive; priority >= 100 = never cleaned up
keepone add-source master "gdrive:KeepOne Library" --kind rclone --priority 100
keepone hash ssd --all && keepone hash hdd --all       # every file needs a fingerprint
keepone consolidate --from ssd --to master --dry-run    # what would be uploaded
keepone consolidate --from ssd --to master --max-transfer 700G
keepone consolidate --from hdd --to master --max-transfer 700G
keepone consolidate --from onedrive --to master         # cloud -> cloud, streamed
keepone consolidate --from gdrive --to master           # loose Google files too
keepone verify master                                   # re-list, compare with catalog
```

What `consolidate` does to a cloud Master:

1. It re-lists the Master, so the decisions use fresh data.
2. It uploads only content the Master does not already have. "Same content"
   is decided by fingerprints, never by names, so a photo already uploaded
   from the SSD is skipped when it is found again on the HDD under another
   name. The upload keeps the folder layout as
   `<Master>/<source name>/<original path>`.
3. It **never overwrites**. If a different file already has that name, the
   new file is uploaded as `name (2).ext`.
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
keepone add-source ssd-new /Volumes/SSD --priority 50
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

Which copy is kept is decided by, in order: source priority (Master highest),
files not in obvious junk locations (`Trash`, `Copy of`, `(1)`, temp folders),
shallower/shorter path, older modification time.

### Phase 6a — Tags: many ways to find a file, one place to keep it

A file can only sit in **one** folder, but it can carry many tags. A photo
lives in `Photos/2014/2014-07 Paris trip/` and is *also* tagged
`person: Mom`, `person: Raj`, `location: Paris, France`, `event: Paris trip 2014`,
`year: 2014`, `found-on: hdd`. The folder is the main organisation; tags
cover all the others and make the Master searchable:
`keepone find person:Mom location:Paris`.

#### Where tags live, so they survive moves, renames, copies and operating systems

| Option | Survives moving / renaming? | Works for every file type? | Changes the file? | Verdict |
|--------|-------------------|---------------------|---------------|---------|
| macOS Finder tags / Windows properties | no: lost on upload or copy to another OS | no | no | ✗ not portable |
| Embedded XMP / IPTC / ID3 inside the file | yes | photos, PDFs and music only; not text, code, zip… | **yes**: the bytes and fingerprint change, and the original is rewritten | ✗ not as the source of truth |
| Google Drive file properties | inside Drive only | yes | no | ✗ tied to one provider |
| **Index keyed by the content fingerprint (SHA-256)** | **yes**: identity *is* the content, so even a copy found years later on another disk gets its tags back after hashing | **yes** | **no** | ✅ **source of truth** |
| XMP sidecar `IMG.jpg.xmp` | yes, if moved together with the file (KeepOne's organiser does) | photos and videos | no | ✅ **export** for photo apps |

So:

1. **Source of truth:** the `tags` table in the catalog, keyed by content
   (`sha256:…`). It is exported as **`.keepone/tags.jsonl` inside the Master
   library itself**: plain text, one line per file with its fingerprints,
   known paths and tags. It travels and is backed up with the library, any
   program can read it, and `keepone tags import` rebuilds tags on another
   computer (for example a family member's) by matching fingerprints.
2. **Export for photo apps** (v0.3b): XMP sidecars with hierarchical keywords
   (`Person|Mom`, `School|UCLA`). Lightroom, digiKam, darktable and Immich
   read these, and Immich prefers the sidecar over embedded tags. Originals
   are never rewritten.

#### Where tags come from: scan, suggest, then confirm with rules

The task is too big to tag by hand, so tags come from many places, each
recorded with its **origin** so you can see why a file got a tag:

| Facet | Automatic sources (now) | Later sources |
|-------|-------------------------|---------------|
| `kind` | file extension (photo, video, music, document, code, archive, software, email) | — |
| `year`, `month` | date in the file name (`IMG_20120513`) → year in the innermost folder name (skipping "Backup 2012"-style folders) → oldest file date on any copy | EXIF date via **ExifTool** |
| `found-on` | which drive or cloud each copy was found on | — |
| `school`, `job`, `person`, `event`, `location`, any facet you invent | **your rules file**: words matched against the folder and file names of **every copy** of the file | `location` from GPS via **reverse_geocoder** (offline); `person` from **Immich** face recognition (joined by SHA-1, which Immich stores); document topics from **Paperless-ngx** |

The trick that makes this work at 20-year scale: **every copy contributes.**
The same photo may be `Camera Roll/IMG_1234.jpg` on OneDrive (says nothing) and
`Backup 2012/Paris Trip 2014/IMG_1234.jpg` on the HDD (says a lot). Because
KeepOne knows both are the same content, the best folder names from *all*
copies are used.

**Suggestions do most of the work.** `keepone tags suggest` mines every
folder name across all drives and clouds. It drops generic names (`DCIM`,
`Desktop`, `New Folder`, `100CANON`…), ranks the rest by how many files sit
under them, guesses a facet (school-like words → `school`, company-like
words → `job`, names with a year → `event`), and can write a **starter rules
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
    LATER["later: ExifTool · GPS →<br/>reverse_geocoder · Immich faces ·<br/>Paperless-ngx"] -.-> AUTO
    AUTO --> T[("tags table<br/>sha256:… →<br/>year 2014 · event Paris trip 2014 ·<br/>person Mom · person Raj ·<br/>found-on hdd, ssd, onedrive")]
    USER(("You: tags add / remove")) --> T
    T --> FIND["keepone find person:Mom year:2014"]
    T --> JSONL[/".keepone/tags.jsonl<br/>inside the Master"/]
    T --> XMP[/"XMP sidecars<br/>(photo apps)"/]
    T --> ORG["organiser templates<br/>Photos/{year}/{event}"]
```

### Phase 6 — Organise the final library (design for v0.3)

Goal: the Master ends up sorted by the dimension that suits each kind of
data, for example photos by year, music by artist and album, documents by
school or job, and code by project.

#### Principles

1. **Upload first, organise in place afterwards.** Files go up as
   `<source>/<original path>` (v0.2), then are *moved inside* the Master.
   On Google Drive a move inside the same Drive happens on Google's side
   (`rclone moveto`): instant, nothing re-uploaded, and it does not count
   against the 750 GB/day limit. So we can refine the rules and re-run as
   often as we like.
2. **Same safety pattern as cleanup.** `keepone organize plan` writes
   `organize.csv` (current path → proposed path → rule and reason). You
   review and edit it, `apply` performs the moves, and `undo RUN_ID` moves
   everything back. It never overwrites: a clash becomes `name (2).ext`.
3. **Organise before refilling the drives.** `restore` then copies the
   organised layout onto the wiped SSD/HDD.
4. **Metadata belongs to the content.** Dates and tags are stored per
   SHA-256, not per path. All copies of a photo share them, and the
   *oldest* modification time seen on *any* copy across 20 years of drives
   is kept as a fallback date. That is usually closer to the truth than
   any single copy's date.
5. **Unsure means a review folder, never a guess.** Files no rule can place
   go to `_Review/<source>/<original path>`, keeping their old structure.

#### Proposed top-level layout (to confirm with you)

```
Library/
  Photos/{year}/{year}-{month} {event}/          camera photos, phone pictures, scans
  Videos/Home/{year}/{year}-{month} {event}/     home videos (have camera metadata)
  Videos/Movies/{title} ({year})/                films (recognised from the file name)
  Videos/TV/{show}/Season {nn}/
  Music/{album artist}/{album} ({year})/{nn} {title}
  Documents/School/{school}/{…original sub-folders}
  Documents/Work/{employer}/{…original sub-folders}
  Documents/Personal/{topic}/{year}/             finance, medical, house, cars, …
  Code/{project}/                                whole project folders, never split
  Software/                                      installers, ISOs, drivers
  _Review/                                       anything no rule could place
```

#### How each kind of data is recognised and placed

| Kind | Detected by | Date / grouping comes from | Reuse |
|------|-------------|----------------------------|-------|
| Photos | extension + MIME (jpg, heic, png, raw…) | EXIF `DateTimeOriginal` → `CreateDate` → date in file name (`IMG_20120513_…`) → year in folder name → oldest mtime across copies. *Event* = original folder name unless generic (`DCIM`, `100CANON`, `Camera Roll`) | **ExifTool** (via `pyexiftool`): the reference reader that Phockup, Elodie and sortphotos all wrap |
| Home videos | mov/mp4/avi/mts **with** camera metadata | QuickTime `CreateDate`, then same fallbacks | ExifTool |
| Movies / TV | video **without** camera metadata, name looks like a release | title / year / season / episode parsed from the file name | **guessit** (Python) |
| Music | mp3, m4a, flac, ogg, wma | ID3 / MP4 / Vorbis tags: album artist, album, year, track | **mutagen** for reading tags; **beets** (MusicBrainz) optionally to fix badly tagged albums before they move |
| Documents | pdf, doc(x), xls(x), ppt(x), txt, pages… | **your rules** (below) + original folder names + oldest mtime | — |
| Code projects | a folder containing `.git`, `setup.py`, `package.json`, `*.sln`, `pom.xml`, `Makefile`… | the whole project root moves as one unit | — |
| Software | dmg, exe, msi, iso, pkg | — | — |

#### "By school, by job": your rules file

No file metadata says "this belongs to my university" or "this belongs to
my job at X". The old folder names usually do, scattered across 20 years
of copies. So:

1. `keepone organize suggest` lists the most frequent folder names in the
   whole catalog, with counts and examples (`UCLA` 1,204 files, `Acme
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

* **Local drives:** in the same pass that computes the fingerprints, so the
  drive is read only once. ExifTool's batch mode gives about one process
  per folder, not one per file.
* **Cloud-only files:** only the first ~256 KB is fetched with
  `rclone cat --head 262144` and given to ExifTool. EXIF sits at the start
  of JPEG/HEIC files. For MP4/MOV whose metadata is at the end, fall back to
  `--tail`. No full downloads.

```mermaid
flowchart LR
    CAT[("catalog<br/>files + hashes")] --> META["metadata pass<br/>ExifTool · mutagen · guessit<br/>(local read or rclone cat --head)"]
    META --> MT[("media table<br/>per SHA-256: date, camera,<br/>artist, album, title…")]
    RULES[/"keepone-rules.toml<br/>school · job · topics"/] --> ORG
    MT --> ORG["organize plan<br/>type → template → rules →<br/>_Review fallback"]
    CAT --> ORG
    ORG --> CSV[/"organize.csv<br/>old → new · rule · reason"/]
    CSV --> YOU(("You review"))
    YOU --> APPLY["organize apply<br/>rclone moveto (server-side)<br/>never overwrite · journal"]
    APPLY --> MASTER[("Master<br/>Library/…")]
    APPLY -.->|"undo RUN_ID"| MASTER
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
| `quickxorhash` (PyPI, C extension) | **Test-only cross-check.** Our pure-Python version gives identical digests and measured ~3× faster on this Mac (346 vs 114 MB/s), and avoids a compiled dependency for family installs. |
| `sqlite3` (stdlib) | **Use** for the catalog: one file, zero setup, robust. (DuckDB considered; unnecessary at this scale.) |
| `pytest` | **Use** for tests (dev dependency). |
| `send2trash` | Not used: our same-drive quarantine is journaled and supports `undo`. |
| `exiftool` + `pyexiftool` | **v0.3 organiser**: photo/video dates and camera metadata (the reference tool; Phockup/Elodie/sortphotos wrap it). |
| `mutagen` | **v0.3 organiser**: music tags (artist, album, year, track). Pure Python. |
| `guessit` | **v0.3 organiser**: movie/TV title, year, season and episode from file names. |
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

* v0.1 ✅ catalog, scan, hash, rclone import, matching, report, plan,
  apply/undo/purge, consolidate to a drive, verify.
* v0.2 ✅ consolidate into a **cloud Master** with re-list + hash verification
  (byte check for cloud→cloud without a shared hash), never-overwrite, resumable,
  free-space check, `--max-transfer`; `restore` onto a wiped drive (whole or
  `--only` a folder) with full verification; cloud `verify`; nested sources
  (Master folder inside `gdrive:`) not double counted; Masters (priority ≥ 100)
  protected from cleanup; hashing progress with ETA.
* v0.3a: **tags**: content-keyed tag index, `tags suggest` (mines folder names
  across every copy, writes a starter rules file), `tags auto` (file-name dates,
  folder years, file dates, kind, found-on, rules), manual add/remove that `auto`
  respects, `find`, portable `tags.jsonl` export/import.
* v0.3b: **organiser** (Phase 6): metadata pass (ExifTool, mutagen, guessit;
  header-only reads for cloud files), per-content media table, `organize
  suggest`, rules file, `organize plan/apply/undo` with server-side moves,
  XMP sidecar export, EXIF/GPS (ExifTool + reverse_geocoder), Immich people import;
  a real-rclone smoke test against a throwaway Google Drive folder.
* v0.4 (**Slice 5**): **Companion UI** (`keepone ui` local web cockpit sharing `catalog.db`, `rules.toml`, and CSV plans with the CLI/agent: Stores & Stats with duplicate markers, Rule Studio, Review Desk for `plan.csv`/`organize.csv`/`_Review/`, Facet Search); `report --html`; perceptual photo similarity report; optional Claude-assisted suggestions for `_Review`.
