# KeepOne: architecture

How KeepOne is built: what runs where, the modules, the data model, how
files are proven identical, and the safety pipeline. Everything shown is built
unless it is in section 8.

See also: [REQUIREMENTS.md](REQUIREMENTS.md) · [PLAN.md](PLAN.md) ·
[STORAGE.md](STORAGE.md) · [GLOSSARY.md](../GLOSSARY.md) · [ADRs](adr/)


## 1. Deployment: what runs where

The physical connections (USB, network, rclone logins, file systems, upload
speeds) are explained in [STORAGE.md](STORAGE.md).

```mermaid
flowchart LR
    subgraph Home["Home"]
        subgraph Hub["Linux PC · Ubuntu (optional KeepOne workstation)"]
            CLI["keepone CLI<br/>(Python stdlib)"]
            DB[("catalog.db<br/>SQLite")]
            RC["rclone"]
            CLI --- DB
            CLI -->|"subprocess"| RC
        end
        SSD[["SSD (e.g. 1 TB)<br/>USB"]]
        HDD[["HDD (e.g. 1 TB)<br/>USB"]]
        MAC["Laptop<br/>(optional: run KeepOne here too)"]
    end
    subgraph Cloud["Cloud (off-site)"]
        GD[("Google Drive<br/>= cloud Master<br/>MD5 · SHA-1 · SHA-256")]
        OD[("OneDrive<br/>QuickXorHash")]
    end
    NC[("Nextcloud on hub<br/>(optional, later)")]

    CLI -->|"read / hash / quarantine"| SSD
    CLI -->|"read / hash / quarantine"| HDD
    RC -->|"lsjson --hash (no download)<br/>copy --files-from (upload)"| GD
    RC -->|"lsjson --hash (no download)"| OD
    RC -.-> NC
```

## 2. Components (modules) and how data flows between them

```mermaid
flowchart TB
    CLI["cli.py: keepone"]
    subgraph Stores["stores/ (one location each)"]
        LOCAL["local.py<br/>SSDStore · HDDStore"]
        VOL["volume.py<br/>file system · read-only?"]
        CLOUD["cloud.py<br/>GoogleDriveStore · OneDriveStore ·<br/>GenericRcloneStore"]
        LOCAL --> VOL
    end
    RC["cloud.py<br/>runs rclone, parses lsjson"]
    SCAN["scanner.py + hashing.py + quickxor.py<br/>list · hash"]
    CAT[("catalog.py · SQLite")]
    MEDIA["metadata*.py<br/>keepone metadata"]
    EXT["ExifTool · mutagen · guessit ·<br/>reverse_geocoder (all optional)"]
    MATCH["matching.py<br/>link files by size + any hash"]
    REPORT["report.py"]
    PLAN["planner.py → plan.csv"]
    EXEC["executor.py<br/>re-verify · Quarantine · undo · purge"]
    XFER["transfer.py<br/>consolidate · restore"]
    TAGS["tags*.py<br/>auto · rules · suggest · find · jsonl"]
    UNITS["units.py<br/>Atomic Folders · Sidecar pairs"]
    ORG["organize.py + organize_rules.py<br/>→ organize.csv"]
    OEXEC["organize_exec.py<br/>move · undo"]
    RULES[/"rules.toml"/]
    HUMAN(("You review the CSV"))

    CLI -.-> SCAN & REPORT & PLAN & XFER & TAGS & ORG & MEDIA
    CLOUD --> RC
    Stores --> SCAN --> CAT --> MATCH
    MATCH --> REPORT & PLAN & XFER & TAGS
    Stores -->|"read files or cloud head/tail"| MEDIA
    EXT --- MEDIA
    MEDIA --> CAT
    UNITS --> PLAN & EXEC & XFER & ORG & CLI & TAGS
    PLAN --> HUMAN --> EXEC --> Stores
    RULES --> TAGS & ORG
    TAGS --> ORG --> HUMAN --> OEXEC -->|"Store.move()"| Stores
    XFER --> Stores
    EXEC & OEXEC -->|"journal"| CAT
```

## 3. How two files are proven identical across places

```mermaid
flowchart LR
    G["gdrive:Pictures/IMG.jpg<br/>size 50 000 · md5 a1…"]
    L["SSD/Photos/IMG.jpg<br/>size 50 000 · md5 a1… · quickxor 9f… · sha256 7c…"]
    O["onedrive:Camera Roll/IMG.jpg<br/>size 50 000 · quickxor 9f…"]
    G ---|"same size + MD5"| L
    L ---|"same size + QuickXor"| O
    G -.-|"no shared hash type,<br/>but linked through L"| O
```

## 4. Life of a duplicate: the safety pipeline

```mermaid
sequenceDiagram
    actor You
    participant CLI as keepone
    participant DB as catalog.db
    participant Disk as USB drive

    You->>CLI: plan --out plan.csv
    CLI->>DB: groups + keeper rules
    CLI-->>You: plan.csv (nothing changed yet)
    You->>You: review / veto rows
    You->>CLI: apply plan.csv
    loop each "quarantine" row
        CLI->>DB: row matches catalog? keeper present? not same inode?
        CLI->>Disk: read file + keeper in lockstep
        alt bytes equal AND SHA-256 = catalog
            CLI->>Disk: rename into .keepone-quarantine/RUN_ID/
            CLI->>DB: journal "done"
        else anything differs
            CLI->>DB: journal "skipped" + reason
        end
    end
    CLI-->>You: run id
    opt something looks wrong
        You->>CLI: undo RUN_ID  (files renamed back)
    end
    You->>CLI: purge RUN_ID  (weeks later, typed confirmation)
    CLI->>Disk: delete only inside quarantine/RUN_ID/
```

## 5. The whole project: consolidate, then wipe and refill

```mermaid
stateDiagram-v2
    [*] --> Inventory: scan / hash
    Inventory --> Analyse: report
    Analyse --> UploadToCloud: consolidate --to master
    UploadToCloud --> VerifyCloud: re-list, every hash present?
    VerifyCloud --> UploadToCloud: missing files
    VerifyCloud --> Organise: organize plan → review → apply
    Organise --> Organise: refine rules, re-run
    Organise --> WipeSSD: layout final (HDD still has originals)
    WipeSSD --> RefillSSD: restore --from master
    RefillSSD --> VerifySSD: restore verifies every file
    VerifySSD --> WipeHDD: cloud + SSD verified
    WipeHDD --> RefillHDD
    RefillHDD --> VerifyHDD
    VerifyHDD --> [*]: 3 copies · 2 media · 1 off-site
```

## 6. Source layout

```
src/keepone/
  cli.py             `keepone` command: argument parser and output
  catalog.py         SQLite schema and queries
  stores/base.py     Store interface, StoreCapabilities
  stores/local.py    LocalDiskStore, SSDStore, HDDStore
  stores/volume.py   file system and read-only checks (macOS diskutil, statvfs elsewhere)
  stores/cloud.py    RcloneCloudStore, GoogleDriveStore, OneDriveStore, GenericRcloneStore
  stores/registry.py provider name → Store class
  cloud.py           runs rclone, parses `rclone lsjson --hash`
  scanner.py         scan any Store; hash local Stores
  hashing.py         one read pass → sha256, md5, sha1, quickxor
  quickxor.py        OneDrive QuickXorHash in pure Python
  matching.py        union-find over shared hashes → duplicate groups
  report.py          summaries and NOT COMPLETE warnings
  csv_plan.py        read and write plan CSVs safely (spreadsheet formulas, Excel)
  planner.py         pick the copy to keep, write plan.csv
  executor.py        re-verify, Quarantine, undo, purge, cloud delete lists
  transfer.py        Transfer: consolidate and restore between any Stores, verified
  tags.py            Content Keys, manual Tags, key promotion
  tags_auto.py       kind, year, month, found-on; Media Metadata Tags; applies tag rules
  tags_rules.py      [tags.*] in rules.toml
  tags_suggest.py    starter rules from folder names
  tags_query.py      find, --where, summary
  tags_io.py         tags.jsonl export and import
  metadata.py        cached Media Metadata rows: load, save, merge
  metadata_extract.py   choose what to inspect, read mounted copies
  metadata_exiftool.py  ExifTool process and its answers
  metadata_audio.py  music tags (mutagen)
  metadata_video.py  movie, TV or home, by name (guessit)
  metadata_geo.py    place names (reverse_geocoder)
  metadata_cloud.py  cloud-only content
  metadata_partial.py   which bytes of a partly read file hold metadata
  units.py           Atomic Folder and Sidecar pair detection (shared)
  organize_rules.py  [layout] templates and [[override]]
  organize.py        organise plan: Atomic Folders, Sidecars, _Review → organize.csv
  organize_exec.py   apply and undo an organise plan
tests/               pytest suite (temp folders, fake rclone and ExifTool, and CI real rclone and ExifTool; never real data)
```

KeepOne needs Python 3.11 or newer and only the standard library, plus the external rclone
tool for cloud Stores. `keepone metadata` can also use ExifTool and two optional extras,
`keepone[organize]` (mutagen, guessit) and `keepone[geo]` (reverse_geocoder); see
[ADR-0008](adr/0008-optional-content-keyed-media-metadata.md).

## 7. Data model (catalog.db, schema version 6)

```mermaid
erDiagram
    STORES ||--o{ FILES : contains
    RUNS ||--o{ JOURNAL : records
    FILES ||--o{ JOURNAL : "acted on"
    STORES {
        int id PK
        text name UK "ssd, hdd, gdrive, master"
        text provider "ssd | hdd | gdrive | onedrive | rclone"
        text root "/Volumes/SSD or gdrive:KeepOne Library"
        int priority "higher = preferred copy; >=100 = Master"
        real added_at
    }
    FILES {
        int id PK
        int store_id FK
        text rel_path "path inside the Store; unique per Store"
        int size "-1 = no content (Google Docs)"
        real mtime
        int device "local only: detects hard links"
        int inode
        text sha256 "local or Google"
        text md5 "local or Google"
        text sha1 "local or Google"
        text quickxor "local or OneDrive"
        real hashed_at
        real seen_at
        int present "0 = gone since last scan, or in Quarantine"
    }
    RUNS {
        text id PK "20261211-153000-apply or -organize"
        text kind "apply | organize"
        real created_at
        text note
    }
    JOURNAL {
        int id PK
        text run_id FK
        int file_id FK
        text action "quarantine | move"
        text original_path
        text quarantine_path "quarantine only"
        text keeper_path "quarantine only"
        text dest_path "move only"
        text sha256
        text status "pending | done | undoing | restored | purged | skipped | failed"
        text detail "why it was skipped or failed"
        real at
    }
    TAGS {
        text content_key PK "sha256:..., else md5, sha1, quickxor"
        text facet PK
        text value
        text value_norm PK "case-folded value"
        text origin "auto | rule | manual"
        text status "active | removed"
        real updated_at
    }
    KNOWN_PATHS {
        text content_key PK "sha256:..., else md5, sha1, quickxor"
        text store_name PK
        text rel_path PK
        real mtime
        real first_seen_at
    }
    MEDIA_METADATA {
        text content_key PK "sha256:..., else md5, sha1, quickxor"
        int taken_year
        int taken_month
        text taken_at "wall clock as written"
        text camera
        real gps_lat
        real gps_lon
        text location "City, CC"
        text artist
        text album_artist
        text album
        int music_year
        int track
        text video_type "home | movie | tv"
        text title
        text show
        int season
        int episode
        int release_year
        int exif_checked "extractor version; 0 = never"
        int audio_checked
        int video_checked
        int geo_checked
        real updated_at
    }
    META {
        text key PK
        text value "schema_version"
    }
```

*The journal is written ahead.* An entry is committed as `pending` before a file moves and as `done`
after, together with the file's new catalog path. `undoing` marks a move back in the same way. A run that
stops halfway leaves one such entry, and the next `apply` or `undo` settles it by looking at the disk. So does
a cloud move whose outcome is unknown because the connection dropped. An entry that cannot be settled yet
stays open and is reported as a warning. Until it is settled, no other file moves to or from its two paths.

*Identity is content, not path:* two `files` rows are "the same file" when
they have the same `size` and share any hash. Linking is transitive
(union-find, `matching.py`). Files whose hashes conflict are never acted on.

`tags` has no foreign key to `files`. It joins through the
[Content Key](../GLOSSARY.md), so Tags outlive moved or missing files. When a stronger hash
becomes known, Tags move to the stronger key. A `removed` row remembers a Tag
you removed, so `tags auto` does not add it again.

`known_paths` likewise has no foreign key to `files` and joins through the
[Content Key](../GLOSSARY.md) (reconciled alongside `tags` on hash promotion; see
[ADR-0006](adr/0006-content-keyed-known-paths.md)). It records every observed
`(Store, rel_path)` of a hashed non-empty file from scan, hash, **Transfer**,
`tags import`, and the pre-move source path of `organize apply`, while not recording
organiser-generated destinations during `organize apply` so an immediate `organize undo`
never leaves undone folders behind. Existing v4 **Catalogs** backfill `known_paths` from `files` and
`journal.original_path` on migration to schema version 5.

`media_metadata` also has no foreign key to `files` and joins through the
[Content Key](../GLOSSARY.md). When a stronger hash becomes known, rows are merged under the
stronger key, so content is not read again.

## 8. Planned components (designed, not built)

```mermaid
flowchart LR
    subgraph Built["Built (Slices 0–3, local-remote rclone)"]
        CAT[("catalog.db")]
        UNITS["units.py<br/>Atomic Folders · Sidecar pairs"]
        TAGS["tags*.py"]
        ORG["organize*.py"]
        RULES[/"rules.toml"/]
        MEDIA["metadata*.py"]
    end
    XMP[/"Slice 4: tags export-xmp<br/>writes Sidecars"/]
    UI["Slice 5: Companion UI (localhost)<br/>Stores & Stats · Rule Studio ·<br/>Review Desk · Facet Search"]
    MEDIA --> CAT
    TAGS -.-> XMP
    UI <-.-> CAT & RULES & ORG
```

Slice status is in
[PLAN.md section 0](PLAN.md#0-current-status-and-next-steps-december-2026).
