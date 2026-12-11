# KeepOne: architecture

How KeepOne is built: what runs where, the modules, the data model, how
files are proven identical, and the safety pipeline. **Solid boxes are built
(v0.2); the planned tagging and organising parts are in the last section.**

See also: [REQUIREMENTS.md](REQUIREMENTS.md) · [PLAN.md](PLAN.md) ·
[STORAGE.md](STORAGE.md)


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

```mermaid
flowchart TB
    subgraph Built["Built (v0.2)"]
        CAT[("catalog.db")]
        MATCH["matching.py<br/>content groups"]
        CM["cloudmaster.py"]
    end
    subgraph Planned["Planned (v0.3): see PLAN.md Phase 6 / 6a"]
        META["metadata.py<br/>ExifTool · mutagen · guessit ·<br/>reverse_geocoder (GPS → place)"]
        TAGS["tags.py<br/>tag index keyed by sha256 ·<br/>auto · suggest · rules · find"]
        RULES[/"rules.toml<br/>(owner-edited)"/]
        ORG["organize.py<br/>plan CSV → server-side moves ·<br/>journal · undo · _Review"]
        EXP[/".keepone/tags.jsonl in the Master ·<br/>XMP sidecars for photo apps"/]
        EXT["optional services on the Dell:<br/>Immich (faces → person) ·<br/>Paperless-ngx (document topics)"]
    end
    CAT --> MATCH --> TAGS
    META --> TAGS
    RULES --> TAGS
    EXT -.-> TAGS
    TAGS --> ORG --> CM
    TAGS --> EXP
```

New table planned: `tags(content_key, facet, value, origin, status)`. The
key is `sha256:…`, so tags follow the content through moves, renames and
copies.
