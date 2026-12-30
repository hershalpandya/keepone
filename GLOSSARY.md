# KeepOne

KeepOne catalogs, deduplicates, consolidates, and organises personal files across local drives and cloud storage without requiring full local downloads.

## Language

**Store**:
A storage location managed by KeepOne, such as an external SSD, external HDD, Google Drive account, or OneDrive account. A **Store** can be read from, written to, or both, depending on its capabilities.
_Avoid_: Source, target, backend, remote

**Master**:
The designated role of the single **Store** that holds the consolidated copy of all unique files (keeping **Atomic Folders** and **Sidecar** pairs whole even when member files share content with another copy). A **Master** is protected from duplicate cleanup. A **Store** is a **Master** when its priority is 100 or more.
_Avoid_: Primary, central drive, main source

**Library**:
The single top-level folder inside the **Master** (`gdrive:KeepOne Library/`) where consolidated and organised files live.
_Avoid_: Archive, vault, root folder

**Transfer**:
The verified movement of unique files from one **Store** to another, choosing the fastest safe transport between their providers.
_Avoid_: Sync, upload, download, mirror

**Quarantine**:
A same-drive holding folder on a local **Store** where duplicate files are moved during cleanup so every run can be undone before deliberate permanent deletion.
_Avoid_: Trash, recycle bin, delete staging

**Content Key**:
The canonical content identifier for a file across **Stores** (`sha256` preferred, falling back to `md5`, `sha1`, or `quickxor` for cloud-only files, and automatically promoted when linked).
_Avoid_: Content hash, file ID, key

**Known Path**:
A `(Store, rel_path)` where a **Content Key** was ever observed, kept in the **Catalog** after the file is moved, consolidated, or its original **Store** is wiped.
_Avoid_: Path history, original path, old path, provenance

**Tag**:
A `facet:value` label attached to a **Content Key** (such as `person:Mom` or `school:UCLA`) with a recorded origin (`auto`, `rule`, or `manual`) so a file lives in one folder in the **Library** but is searchable in many ways.
_Avoid_: Label, keyword, metadata

**Media Metadata**:
Embedded or filename-derived facts about a media file (such as capture date, camera, GPS coordinates, music artist or album, or movie and TV release details) cached per **Content Key** in the **Catalog** and projected into **Tags** without modifying the original file.
_Avoid_: EXIF cache, media tags, file properties

**Atomic Folder**:
A directory whose files belong together as a single indivisible unit (such as a code repository or a folder marked with `.keepone-bundle`) and must be consolidated, protected from duplicate cleanup, and moved intact in the **Library** rather than split by file type.
_Avoid_: Project folder, bundle, package

**Review Folder**:
The `_Review/` directory in the **Library** where files land when no rule matches, a required placeholder is missing, or placement is ambiguous, preserving their original relative paths for later triage.
_Avoid_: Unsorted, inbox, fallback folder, misc

**Sidecar**:
A companion metadata file (such as `IMG_1234.jpg.xmp` or `IMG_1234.xmp`) bound to a sibling primary file so the pair is consolidated, protected from duplicate cleanup, moved, and undone in lockstep rather than handled independently.
_Avoid_: Companion file, auxiliary file, attachment

**Catalog**:
The SQLite file (`catalog.db`) that records every file, hash, **Tag**, **Known Path** and run across all **Stores**.
_Avoid_: Index, database

**Journal**:
The part of the **Catalog** that records each file a run moves, before and after it happens, so the run can be undone.
_Avoid_: Log, history
