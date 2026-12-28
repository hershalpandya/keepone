# Hardening, December 2026: the change list

**Scope:** the whole repository after Slices 0–2 (commit `3632ab0`).
**Reviews:** architecture (A), security (S), tests (T), standards (C), spec (B, P, N) and docs (D), each by a
separate read-only reviewer. Findings with one root cause are merged; every row lists the IDs it covers.

**Limits of this pass**

* The security review was one reviewer's pass, not the full multi-agent audit that the
  `security-audit` skill describes. Its result is therefore "incomplete" by that skill's own rules.
* Nothing ran against real rclone, a real cloud account, Windows or a Linux desktop.
* Deliberately breaking the code ("mutation") showed that 41 of 46 safety checks could be removed without
  the test files run against them noticing. After the fixes, the independent reviewer repeated 30 of them: 23 were
  noticed. Tests were added for the real gaps among the other seven. Checks known to be covered only by a second
  check behind them: the size check after an rclone transfer, and blocking files that wait for a stuck one.

## Fixed: could lose or misplace files

| Finding | What went wrong | Now |
|---|---|---|
| C1 P1 P2 S4 S5 B1 T1 T5 | A file was moved first and recorded afterwards. A crash, or an old catalog row at the destination, left a moved file that `undo` could not find | Every move is journaled as `pending` before it happens; the next `apply` or `undo` settles what was interrupted |
| S1 S9 P9 T3 T14 | `purge` followed symbolic links out of the Quarantine folder, and deleted the last copy when the kept copy was gone | Deletes only regular files really inside that run's folder, and only after reading another copy (or asking the cloud provider for its SHA-256) |
| S2 T10 | Copies used a predictable temporary name, so a planted link could make KeepOne overwrite another file. Leftovers were catalogued as real files | Random, exclusively created names; leftovers are ignored by `scan` |
| T4 | `consolidate` to a drive trusted the old catalog: a file deleted there since still counted as "already present" | Re-scans the destination first |
| P3 B2 T2 | Undoing an older organise run moved whichever file was now at that path | Refused, with the advice to undo the later run first |
| P4 B4 S8 | Organising a git repository dropped empty folders that git needs, and pruning removed empty folders across the whole Store | Those folders are carried along; only folders the run emptied are removed |
| P10 C2 P11 B10 T9 | A photo and its Sidecar could be separated, and a failed swap left a file under a temporary name | If one cannot move, the others are moved back; what cannot be moved back is reported. The planner skips parked files and names the `undo` command |
| S3 T21 | Copies and moves could leave the Store through a symbolic link or `..` | Refused |
| S6 S7 T7 | Cloud delete lists: a line break in a file name could add another file to the list, and a QuickXorHash match alone was enough | Such names are refused, `--files-from-raw` is used, rows are re-checked, QuickXorHash alone never proposes a deletion |
| B7 B12 T6 | One unreadable folder marked all its files as missing | Nothing is marked missing when a scan had errors |
| D2 | `plan` proposed removing a Sidecar on its own | Sidecars of a photo or video are never proposed |
| B8 S12 S13 S14 N2 T8 T11 | One I/O error stopped a whole `apply`, `undo` or `purge`; protected folders could be reached in another letter case | Errors are reported per file and work is committed per file; comparisons ignore case |

### Found by the independent review of these fixes

Two reviews rejected earlier versions of the fixes; a third check approved them. R- is the first review, Q- the
second, V- the third:

| Finding | What went wrong | Now |
|---|---|---|
| R-B1 | `consolidate` still trusted the old catalog when one folder on the destination was unreadable | Only files seen by the new scan count as copied |
| R-B2 M6 | `purge` accepted a damaged kept copy of the same size, or an old cloud listing, as the other copy; it said nothing about files of an interrupted run | Compares the content; interrupted entries are listed |
| R-B3 H1 | A cloud move that happened just before the connection dropped was recorded as failed; one entry that could not be settled blocked every later run | The entry stays open; other work goes on |
| R-B4 M1 | An I/O error, or a stuck file elsewhere, could still separate a photo from its Sidecar | The group is moved back |
| R-H2 H3 | One unreadable folder stopped a whole `undo` (Python 3.12 and 3.13); git's empty folders were removed although copying them had failed | Reported per file; the folders stay |
| R-M2 M3 M4 | Slow with thousands of equal names, Sidecars or git files | 20,000 equal names: 1.2 s |
| R-M5 | `consolidate` said "complete" although files were added to the source since its last scan | The source drive is re-scanned; files left out make it incomplete |
| Q-B1 Q-B2 Q-B3 | After several errors in a row, or a kill during a case-only rename, settling could take one file for another, and `undo` then moved the wrong one. Nothing was lost, but a file stayed under a temporary name | The newest step decides where a file is; while a move is unsettled, no other file may use its two paths; "not allowed to look" is not "not there" |
| Q-M1 Q-M2 Q-L2 Q-L3 | `consolidate` stopped at an unreadable destination folder (Python 3.12 and 3.13); an empty file could count as copied from an old listing; `purge` could take the quarantined file itself for the other copy if its folder was added as a Store | Fails for that file only; the new scan decides; skipped |
| Q-L4 Q-L5 | After an error that was none, the catalog can keep the planned letter case; empty git folders can stay behind when an undo needs two runs | Known, harmless: `undo` still works |
| V-M1 V-L1 V-L2 | Third check, approved. Two runs after a killed swap could block each other's `undo`; an unplugged drive with an unsettled move was not mentioned; one warning never went away | The parked file waits for the newer run to be undone; both warnings are right |
| V-M2 | Settling checks that a file exists at a path, not that it is the same file | Planned: known gap in PLAN.md §0 |
| R-L1 L2 | A `2010-11` school year was read as November 2010; `find --json` could print invalid JSON | Only `2014/2014-07 …` gives a month; plain JSON |

## Fixed: wrong results

| Finding | What went wrong | Now |
|---|---|---|
| P5 P6 P7 B14 P17 | Organising twice nested files deeper (`Documents/…/Documents/…`), nested `_Review/`, or numbered a Sidecar differently from its photo | A second plan is empty (see Slice 2.1 for rules that match folder names); a photo and its Sidecars get the same number |
| P13 P14 C3 C4 B9 | A stray `Makefile` at the top of a drive turned the drive into one project; overlapping project destinations were merged | Store folders are never a project; overlaps go to `_Review/` |
| P15 P21 B13 | An unreadable `.keepone-bundle` counted as empty; an override with a missing Tag fell through to a default | Both go to `_Review/` with the reason |
| P8 B16 P22 P24 T12 | Letter case: renames to the same path were planned, real case-only renames were refused | Planned as `keep`; an edited plan can rename by case |
| P16 P19 P20 B11 B15 | Removed Tags came back in the organiser; plans saved by Excel could not be read | Same Tag rules as `find`; byte-order mark accepted |
| B17 D10 | `undo` on an organise run printed "Restored 0 files" and exited 0 | Each `undo` refuses the other's runs and unknown ids |
| T13 D28 | `apply --dry-run` promised more than `apply` did; `verify` exited 0 with files missing | Same answer; exit code 2 |
| B3 (part) | Organised photos lost their month at the next `tags auto` | The month is read from the organiser's `YYYY/YYYY-MM` folders |

## Fixed: hardening, tests and docs

| Finding | Change |
|---|---|
| S10 | File names cannot send control codes to the terminal |
| S11 | File names cannot act as formulas when a plan is opened in a spreadsheet |
| S15 S16 D5 | A new catalog is readable only by you; the commit hook and `.gitignore` also block `*.csv`, `*.jsonl` and `rules*.toml` |
| C5 A2 | Organising asks the `Store` interface instead of testing for Store classes |
| C11 C12 C21 T42 | Dead code removed: `import_rclone`, `files_identical`, `sha256_file` |
| T45 (part) | A drive's writability is looked up once, not once per moved file |
| T46 (part) | rclone's "file not found" exit code (4) is understood, as well as 3 |
| T15–T20 T22 T23 T25 (part) | Tests for the unprotected checks |
| T26–T31 T33–T35 T38–T41 | Duplicate tests removed; tests that could not fail repaired |
| T43 T44 | The rclone stand-in starts faster: the suite takes about 30 s on 7 processes |
| C24–C29 D3 D6–D9 D11 D12 D14–D27 D29–D33 | Docs corrected; [USAGE.md](../USAGE.md) is new. D3 was a wipe order that told you to run the wrong check |

## Planned

| Finding | Slice in [PLAN.md §0](../PLAN.md#0-current-status-and-next-steps-december-2026) |
|---|---|
| A3 A4 B3 P12 D4 | **2.1 Placement memory**, before the first real `organize apply` |
| N1 N3 T45 T46 and a real rclone smoke test | **2.3 Real rclone** |
| A6 C18 | Parent column in `organize.csv`, before Slice 4 |
| A1 A8 P18 | One journal module and a read-only catalog, before Slice 5 |
| A7 C10 C13–C17 C19 C20 C22 C23 T24 T32 T36 T37 | Import cycle, duplicated helpers, long functions, tests of private helpers, real kill-the-process tests: fix when the code is next touched |
| C6 C9 D25 P23 P25 S17 | Known gaps: `--dry-run` for `undo` and `purge`, size check before an organise move, warnings for misspelt placeholders, `.DS_Store` and links left behind, a rename that cannot replace |

## Questions for the owner

| Finding | Question | Recommended |
|---|---|---|
| A5 B5 B6 C8 D1 | Two projects share a `LICENSE`. `consolidate` copies it once, so the second project arrives incomplete, and `plan` can propose removing it. Should projects and Sidecars be copied whole, even though that keeps some duplicates? | Yes: Slice 2.2, before any real `consolidate` or wiping a drive |
| S7 (part) | May `consolidate` treat a QuickXorHash match as "already there"? | Yes. It is a good checksum against accidents, and nobody is attacking your own files |
| D13 | Should photos dated only by a year be placed, instead of going to `_Review/`? | Yes: make the month optional in the default `photo` template |

## Rejected

| Finding | Reason |
|---|---|
| T5's suggestion to give the journal change its own slice | It was the cause of the worst findings, so it was fixed here. The table did not change, only two new status values |
