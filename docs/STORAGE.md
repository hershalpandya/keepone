# KeepOne: how each storage device is connected

This document explains, in plain terms, how every drive, computer and cloud
account plugs into KeepOne, what flows where in each phase, and the practical
limits (file systems, upload speed, logins).

See also: [REQUIREMENTS.md](REQUIREMENTS.md) · [PLAN.md](PLAN.md) ·
[ARCHITECTURE.md](ARCHITECTURE.md)

---

## 1. The big picture

One computer is the **hub**: it runs KeepOne, holds the catalog and does
the long jobs. Drives are plugged into it by USB. Cloud accounts are
reached over the internet through **rclone**, which handles the logins and
transfers. Data never needs to pass through the laptop's small disk.

**Current decision:** start with a laptop (e.g. macOS) as the hub. A dedicated Linux hub is optional later; the
diagrams show that later setup.

```mermaid
flowchart LR
    subgraph House["At home"]
        subgraph Hub["HUB: dedicated Linux PC · Ubuntu<br/>(or a laptop, for a start)"]
            KO["keepone"]
            RC["rclone<br/>(cloud logins + transfers)"]
            CAT[("~/.keepone/catalog.db<br/>the only thing kept on the hub")]
            KO --- CAT
            KO --> RC
        end
        SSD[["SSD (e.g. 1 TB)"]]
        HDD[["HDD (e.g. 1 TB)<br/>own power supply"]]
        MAC["Laptop<br/>(controls the hub over SSH)"]
        ROUTER(("home router"))
    end
    subgraph Internet["Cloud (off-site)"]
        GD[("Google Drive<br/>incl. folder 'KeepOne Library' = MASTER")]
        OD[("OneDrive")]
    end

    SSD ==>|"USB 3 cable"| Hub
    HDD ==>|"USB 3 cable"| Hub
    MAC -.->|"SSH over Wi-Fi/LAN"| Hub
    Hub ===|"Ethernet cable (recommended)"| ROUTER
    ROUTER ===|"internet: the upload speed is the bottleneck"| GD
    ROUTER === OD
```

## 2. Connection matrix

| Device / account | Role | Physical link | How KeepOne reaches it | Fingerprints available | KeepOne Store (example) | Does KeepOne write to it? |
|------------------|------|---------------|------------------------|------------------------|--------------------------|---------------------------|
| **Linux PC (Ubuntu)** | hub: runs KeepOne, holds the catalog, runs multi-day jobs | Ethernet to router; USB 3 to the drives | runs locally | — | — | only its own catalog in `~/.keepone/` |
| **Laptop (e.g. macOS)** | remote control for the hub; can also be the hub at first | Wi-Fi | `ssh <hub>` then `keepone …` | — | — | no |
| **SSD (e.g. 1 TB)** | old files → later a refilled copy of the library | USB 3 → hub | mounted folder, e.g. `/media/<user>/SSD` | computed by KeepOne (SHA-256, MD5, SHA-1, QuickXor) in one read | `keepone add-store ssd /media/<user>/SSD --provider ssd --priority 20` | phase 5: moves duplicates into `.keepone-quarantine/` · phase 4b: refilled by `restore` |
| **HDD (e.g. 1 TB)** | old files → later a refilled copy | USB 3 → hub (use its own power supply if it has one) | mounted folder, e.g. `/media/<user>/HDD` | computed by KeepOne | `keepone add-store hdd /media/<user>/HDD --provider hdd --priority 10` | same as SSD |
| **Google Drive (existing files)** | existing files | internet | rclone remote `gdrive:` | **MD5, SHA-1, SHA-256** stored by Google (no download) | `keepone add-store gdrive gdrive: --provider gdrive --priority 5` | never directly; deletions only via an exported list you run |
| **Google Drive folder "KeepOne Library"** | **the MASTER** (final consolidated library) | internet | rclone remote path `"gdrive:KeepOne Library"` | MD5, SHA-1, SHA-256 | `keepone add-store master "gdrive:KeepOne Library" --provider gdrive --priority 100` | yes: uploads (never overwriting), later organising moves on Google's side |
| **OneDrive** | existing files | internet | rclone remote `onedrive:` | **QuickXorHash** (no download) | `keepone add-store onedrive onedrive: --provider onedrive --priority 5` | never directly |
| **Nextcloud on the hub** *(optional, later)* | extra home copy and web access | inside the Linux hub | rclone WebDAV remote `nextcloud:` | MD5 / SHA-1 | `--provider rclone` | only if you make it a target |

The Master folder sits *inside* `gdrive:`, but KeepOne knows this and does
not count those files twice.

## 3. Key concepts

### 3.1 The catalog is the only thing that must live on the hub
`~/.keepone/catalog.db` (SQLite) records every file on every Store: path,
size, date and fingerprints. It is small (about 1 KB per file), so **drives
do not have to be connected at the same time**. Plug in the SSD, scan it,
unplug it, plug in the HDD. The catalog remembers both. Keep **one** catalog
(on the hub). The laptop works on it over SSH instead of keeping a second copy.

### 3.2 Fingerprints: why nothing needs downloading
A fingerprint (hash) is a short code calculated from a file's bytes. Same
bytes, same code, whatever the name or date.
* **Drives:** KeepOne reads each file once and computes all four fingerprint
  types at the same time.
* **Google Drive** already stores MD5/SHA-1/SHA-256 and **OneDrive** stores
  QuickXorHash for every file. rclone lists them **without downloading**.
* A drive file therefore matches its Google copy (via MD5) and its OneDrive
  copy (via QuickXor) at the same time.

### 3.3 rclone does all cloud work
rclone is a widely used open-source tool for logging into Google Drive,
OneDrive and about 70 other services. KeepOne never handles your Google or
Microsoft password. rclone keeps a login token in `~/.config/rclone/rclone.conf`
on the hub.

* **Set up once per account:** `rclone config` → "new remote" → choose Google
  Drive or OneDrive → log in in the browser.
* **On a headless hub without a screen:** run `rclone authorize "drive"` on your laptop,
  log in there, and paste the token into the hub's `rclone config`.
* **Recommended for Google:** create your own Google API "client ID" (rclone's
  docs explain how). The shared default ID is slow when many people use it.
* **Protect the tokens:** set a config password in `rclone config` (it
  encrypts `rclone.conf`). The tokens are never committed to the repo.

### 3.4 File systems: who can write what
The hub's operating system must be able to *write* to a drive for quarantine
and refill. Check what each drive is formatted as before choosing the hub
(on macOS: `diskutil info /Volumes/<name>`, line "File System Personality").

| Drive format | macOS reads / writes | Ubuntu (Linux hub) reads / writes | Consequence |
|--------------|--------------------|------------------------------|-------------|
| **FAT32** | ✅ / ✅ | ✅ / ✅ | any hub works, but no file can be larger than 4 GB, so large videos cannot be restored to it |
| **exFAT** | ✅ / ✅ | ✅ / ✅ | any hub works; best for refilled drives shared with Windows |
| **NTFS** (Windows) | ✅ / ❌ | ✅ / ✅ | quarantine must run on the **Linux hub** |
| **APFS** (modern macOS) | ✅ / ✅ | read-only at best | quarantine must run on **macOS** |
| **HFS+ / Mac OS Extended** | ✅ / ✅ | read-only (journaled) | quarantine must run on **macOS** |
| ext4 (Linux) | ❌ / ❌ | ✅ / ✅ | Linux hub only |

Scanning and uploading only *read* the old drives, so these phases work from
any hub that can read the format.

### 3.5 Upload speed is the real bottleneck
Google allows about **750 GB of uploads per day**, but most home internet
uploads more slowly than that. Rough guide for an example **1.4 TB** archive:

| Home upload speed | Per day (24 h) | 1.4 TB takes |
|-------------------|----------------|--------------|
| 20 Mbit/s | ≈ 210 GB | ≈ 7 days |
| 50 Mbit/s | ≈ 530 GB | ≈ 3 days |
| 100 Mbit/s+ | capped at ≈ 750 GB by Google | ≈ 2 days |

The real amount will be smaller, because deduplicated content and files
already in Google Drive are not uploaded. This is why an **always-on, wired**
hub helps. Uploads resume where they stopped (`keepone consolidate`
again). Downloads for the refill are usually much faster. Measure your speed
(e.g. fast.com, "upload") before planning.

### 3.6 Local disk speeds
| Link | Typical speed | Reading 700 GB once |
|------|---------------|---------------------|
| HDD over USB 3 | 100–150 MB/s | ~1.5–2 h |
| SSD over USB 3 | 300–450 MB/s | ~30 min |
| any drive over **USB 2** (older ports) | ~35 MB/s | ~6 h |

Blue USB ports are USB 3. If an older desktop has none, a USB 3 PCIe card is
inexpensive.

### 3.7 Long jobs survive disconnection
Run long commands on the hub inside `tmux` (`tmux new -s keepone`). If your
laptop goes to sleep or the SSH session drops, the job keeps running; reattach
with `tmux attach -t keepone`.

## 4. What is connected in each phase, and which way data flows

| Phase | Connected | Data flow | Writes to old drives? |
|-------|-----------|-----------|-----------------------|
| 1 Inventory | SSD, HDD (one at a time is fine), Google, OneDrive | drives → catalog (names, sizes, fingerprints); cloud listings → catalog | **no** (read-only) |
| 2 Analyse | nothing extra (catalog only) | catalog → report | no |
| 3 Consolidate | one drive at a time + internet | drive → **Master** (only content the Master lacks); OneDrive → Master streams through the hub's memory, not its disk | no |
| 4 Verify | internet | Master listing → compared with catalog | no |
| 5 Clean up *(optional before wiping)* | the drive being cleaned, and the drive holding the kept copy | duplicate → `.keepone-quarantine/` on the **same** drive | yes: moves only, undoable |
| 6 Organise | internet | moves inside the Master, done on Google's side (no re-upload) | no |
| 4b Wipe + refill SSD | SSD + internet (HDD still holds the originals) | Master → SSD, then every file is verified | the SSD is reformatted by **you**, then refilled |
| 4b Wipe + refill HDD | HDD + internet (Master + SSD now verified) | Master → HDD, then verified | the HDD is reformatted by you, then refilled |

```mermaid
sequenceDiagram
    participant SSD
    participant HDD
    participant Hub as Hub (Linux/macOS + keepone + rclone)
    participant M as Master (Google Drive)
    participant OD as OneDrive

    Note over SSD,OD: Inventory: read-only everywhere
    SSD->>Hub: scan + fingerprints
    HDD->>Hub: scan + fingerprints
    M->>Hub: listing + MD5/SHA (no download)
    OD->>Hub: listing + QuickXor (no download)

    Note over SSD,OD: Consolidate: only missing content moves
    SSD->>M: upload uniques (verified)
    HDD->>M: upload uniques not already in Master (verified)
    OD->>M: stream uniques via hub (byte-checked)

    Note over SSD,OD: Organise: Google-side moves inside the Master

    Note over SSD,OD: Wipe + refill, one drive at a time (≥ 2 verified copies always)
    M->>SSD: restore + verify every file
    M->>HDD: restore + verify every file
```

## 5. Hub setup checklist (Linux, Ubuntu)

1. Install **Ubuntu LTS**. Connect by **Ethernet**. Disable sleep or
   suspend while jobs run.
2. Install tools: `sudo apt install python3 python3-venv git tmux exfatprogs`,
   plus rclone from rclone.org (newer than the Ubuntu package).
3. `git clone` the repository, create a venv and `pip install -e .`
4. `rclone config`: add `gdrive` and `onedrive` (see 3.3) and set a config
   password.
5. Enable SSH (`sudo apt install openssh-server`) so another machine can control it.
6. Plug in a drive and check it mounts and that its format is writable
   (see 3.4).
7. `keepone init`, then the `add-store` lines from the connection matrix.

Until a dedicated Linux hub is ready, a **laptop (e.g. macOS) can be the hub** for inventory and
analysis. Those steps only read, and the catalog is small. Move the catalog
to a Linux hub later by copying `~/.keepone/catalog.db`. The drives' mount paths
differ between macOS (`/Volumes/SSD`) and Ubuntu (`/media/<user>/SSD`), so
each Store's folder path must then be updated. That needs a small
`keepone set-root` command, which is **not built yet** (listed in
[PLAN.md](PLAN.md#0-current-status-and-next-steps-december-2026)).
