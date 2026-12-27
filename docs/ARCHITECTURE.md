# KeepOne: architecture

How KeepOne is built: what runs where, the modules, the data model, how
files are proven identical, and the safety pipeline. **Solid boxes are built
(v0.2); the planned tagging and organising parts are in the last section.**

See also: [REQUIREMENTS.md](REQUIREMENTS.md) · [PLAN.md](PLAN.md) ·
[STORAGE.md](STORAGE.md) · [GLOSSARY.md](../GLOSSARY.md) · [ADRs](adr/)


## 1. Deployment: what runs where

The physical connections (USB, network, rclone logins, file systems, upload
speeds) are explained in [STORAGE.md](STORAGE.md).

```mermaid
flowchart LR
    subgraph Home["Home"]
        subgraph Dell["Old Dell PC · Ubuntu (KeepOne workstation)"]
            CLI["keepone CLI<br/>(Python stdlib)"]
            DB[("catalog.db<br/>SQLite")]
            RC["rclone"]
            CLI --- DB
            CLI -->|"subprocess"| RC
        end
        SSD[["SSD 1 TB<br/>USB"]]
        HDD[["HDD 1 TB<br/>USB"]]
        MAC["Mac<br/>(optional: run KeepOne here too)"]
    end
    subgraph Cloud["Cloud (off-site)"]
        GD[("Google Drive<br/>Google One 2 TB<br/>= cloud Master<br/>MD5 · SHA-1 · SHA-256")]
        OD[("OneDrive<br/>QuickXorHash")]
    end
    NC[("Nextcloud on Dell<br/>(optional, later)")]

    CLI -->|"read / hash / quarantine"| SSD
    CLI -->|"read / hash / quarantine"| HDD
    RC -->|"lsjson --hash (no download)<br/>copy --files-from (upload)"| GD
    RC -->|"lsjson --hash (no download)"| OD
    RC -.-> NC
```

## 2. Components (modules) and how data flows between them

```mermaid
flowchart TB
    subgraph Inputs["Sources"]
        LOCAL[["Local drives<br/>SSD · HDD · Master"]]
        REMOTE[("rclone remotes<br/>gdrive: · onedrive:")]
    end

    subgraph Core["keepone package"]
        SCAN["scanner.py<br/>walk · skip OS junk ·<br/>size-first selection"]
        HASH["hashing.py + quickxor.py<br/>one read pass →<br/>SHA-256 · MD5 · SHA-1 · QuickXor"]
        CLOUD["cloud.py<br/>stream-parse rclone lsjson"]
        CAT[("catalog.py · SQLite<br/>sources · files · runs · journal")]
        MATCH["matching.py<br/>union-find on (size, any hash)<br/>hard-link collapse · conflict guard"]
        REPORT["report.py<br/>waste · NOT COMPLETE warnings ·<br/>cloud-only · un-comparable pairs"]
        PLAN["planner.py<br/>choose keeper → plan.csv"]
        EXEC["executor.py<br/>re-verify · quarantine ·<br/>undo · purge"]
        CONS["consolidate.py<br/>copy uniques → verify ·<br/>bit-rot check"]
        CM["cloudmaster.py<br/>upload missing content ·<br/>re-list + verify · restore"]
        CLI["cli.py — keepone"]
    end

    HUMAN(("You<br/>review plan.csv"))

    LOCAL --> SCAN --> CAT
    SCAN --> HASH --> CAT
    REMOTE -->|"rclone lsjson --hash"| CLOUD --> CAT
    CAT --> MATCH
    MATCH --> REPORT
    MATCH --> PLAN --> HUMAN -->|"edited plan.csv"| EXEC
    EXEC -->|"rename into .keepone-quarantine/"| LOCAL
    EXEC -->|"journal"| CAT
    EXEC -->|"--files-from lists"| REMOTE
    CAT --> CONS -->|"copy + SHA-256 check"| LOCAL
    CAT --> CM -->|"rclone copy --files-from-raw<br/>then lsjson --hash"| REMOTE
    REMOTE -->|"restore: rclone copy<br/>then hash + compare"| CM
    CLI -.-> CM
    CLI -.-> SCAN & CLOUD & REPORT & PLAN & EXEC & CONS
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
    [*] --> Inventory: scan / import-rclone / hash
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
  quickxor.py    OneDrive QuickXorHash (pure Python, fast block-folding)
  hashing.py     one read pass → sha256, md5, sha1, quickxor
  catalog.py     SQLite schema + queries (sources, files, journal)
  scanner.py     incremental walk of local sources; skips OS junk
  cloud.py       import `rclone lsjson --hash` output
  matching.py    union-find over shared hashes → duplicate groups
  planner.py     pick keeper per group, write reviewable CSV plan
  executor.py    re-verify, quarantine, journal, undo, purge
  consolidate.py copy uniques to a Master *drive* with post-copy verification
  cloudmaster.py upload to / restore from a *cloud* Master, with verification
  cli.py         `keepone` command
  report.py      summaries: waste, NOT COMPLETE warnings, cloud-only content
tests/           pytest suite (temp folders + fake rclone, never real data)
```

Dependencies: the core (catalog, dedupe, cloud Master, restore) stays Python ≥ 3.10
standard library only, plus the external rclone tool. The v0.3 organiser is an
optional extra (`pip install "keepone[organize]"` → pyexiftool, mutagen, guessit,
plus the ExifTool program from Homebrew/apt), so people who only dedupe install
nothing more.

## 7. Data model (catalog.db)

```mermaid
erDiagram
    SOURCES ||--o{ FILES : contains
    RUNS ||--o{ JOURNAL : records
    FILES ||--o{ JOURNAL : "acted on"
    SOURCES {
        int id PK
        text name UK "ssd, hdd, gdrive, onedrive, master"
        text kind "local | rclone"
        text root "/media/u/SSD or gdrive:KeepOne Library"
        int priority "higher = preferred keeper; >=100 protected Master"
    }
    FILES {
        int id PK
        int source_id FK
        text rel_path "path inside the source"
        int size "-1 = no content (Google Docs)"
        real mtime
        int device "local only: detects hard links"
        int inode
        text sha256 "computed locally"
        text md5 "local or Google"
        text sha1 "local or Google"
        text quickxor "local or OneDrive"
        int present "0 = gone since last scan"
    }
    RUNS {
        text id PK "20261211-153000-apply"
        text kind
        real created_at
    }
    JOURNAL {
        int id PK
        text run_id FK
        int file_id FK
        text action "quarantine | ..."
        text original_path
        text quarantine_path
        text keeper_path
        text sha256
        text status "done | skipped | restored | purged"
    }
```

*Identity is content, not path:* two `FILES` rows are "the same file" when
they have the same `size` and share any fingerprint. Linking is transitive
(union-find, `matching.py`).

## 8. Planned components (designed, not built)

### Slice 0: Unified Store & Transfer Foundation ([ADR-0001](adr/0001-rclone-backed-cloud-stores.md), [ADR-0002](adr/0002-store-and-transfer-separation.md))

```mermaid
flowchart TB
    CLI["CLI (keepone)<br/>add-store · scan · hash · consolidate · verify · plan/apply"]
    subgraph Stores["stores/ — Single-Location Contract (ABC + Capabilities)"]
        BASE["Store (ABC)<br/>capabilities · is_available · list_entries · hash_entries ·<br/>free_bytes · move · quarantine · verify"]
        LOCAL["LocalDiskStore<br/>SSDStore · HDDStore"]
        VOL["VolumeInspector (OS seam)<br/>MacOSVolumeInspector now<br/>(Linux / Windows later)"]
        RCLONE["RcloneCloudStore<br/>GoogleDriveStore · OneDriveStore ·<br/>GenericRcloneStore"]
        BASE --> LOCAL --> VOL
        BASE --> RCLONE
    end
    XFER["Transfer Coordinator<br/>Local→Local copy+SHA256 ·<br/>rclone fast-path streaming ·<br/>post-transfer verification"]
    CAT[("Catalog (SQLite)<br/>stores · files · runs · journal")]
    CLI --> Stores & XFER
    XFER --> Stores
    Stores --- CAT
    XFER --- CAT
```

### Slices 1–4: v0.3 Tagging & Organising ([ADR-0003](adr/0003-content-keyed-external-tags.md), [ADR-0004](adr/0004-unified-rules-toml.md))

```mermaid
flowchart TB
    subgraph Built["Foundation (v0.2 + Slice 0)"]
        CAT[("catalog.db")]
        MATCH["matching.py<br/>Content Keys & groups"]
        STORES["Store.move()"]
    end
    subgraph Planned["Planned (v0.3 Slices 1–4)"]
        TAGS["Slice 1: tags.py (stdlib)<br/>Content Key index · auto · suggest ·<br/>add/remove/show/summary · find · tags.jsonl"]
        RULES[/"unified rules.toml<br/>[tags.*] + [layout] + [[override]]"/]
        ORG["Slice 2: organize.py (stdlib)<br/>Atomic Folders · organize.csv ·<br/>journal · undo · _Review · prune"]
        META["Slice 3: metadata.py (optional extra)<br/>ExifTool · mutagen · guessit ·<br/>rclone cat --head"]
        XMP[/"Slice 4: tags export-xmp<br/>XMP sidecars (companion moves)"/]
        UI["Slice 5: Companion UI (localhost)<br/>Stores & Stats · Rule Studio ·<br/>Review Desk · Facet Search"]
    end
    CAT --> MATCH --> TAGS
    RULES --> TAGS & ORG
    META -.-> TAGS
    TAGS --> ORG --> STORES
    TAGS --> XMP
    UI <--> CAT & RULES & ORG
```

New table planned (schema v3): `tags(content_key, facet, value, value_norm, origin, status, updated_at)`. The
**Content Key** prefers `sha256:…` (falling back to `md5:…`, `sha1:…`, or `quickxor:…`
for cloud-only files and auto-promoting when linked), so tags follow the
content through moves, renames and copies without mutating originals.
