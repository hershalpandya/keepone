"""Turn duplicate groups into a reviewable CSV plan. Never touches files.

Rules:
* Exactly one keeper per group; it is never listed for removal.
* If the group has any copy on a local drive, the keeper is a local copy, so
  every removal can later be verified byte-by-byte against it.
* Local duplicates -> ``quarantine`` (done later by ``apply``).
* Cloud duplicates -> ``cloud-delete`` only with ``include_cloud`` (by default the
  cloud is treated as your off-site backup and left alone).
* Groups whose members disagree on any hash are skipped entirely.
* Sources with priority >= 100 (your Master copies) are never proposed for removal.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .matching import Group, Member

JUNK_PATTERNS = [
    r"(^|/)\.?trash",
    r"(^|/)\$recycle\.bin",
    r"(^|/)recycler(/|$)",
    r"(^|/)(tmp|temp)(/|$)",
    r"(^|/)copy of ",
    r" - copy(\.[^/]*)?$",
    r" copy( \d+)?(\.[^/]*)?$",
    r" \(\d+\)(\.[^/]*)?$",
    r"(^|/)~\$",
    r"(^|/)cache(s)?(/|$)",
]
_JUNK = re.compile("|".join(JUNK_PATTERNS), re.IGNORECASE)

PLAN_FIELDS = [
    "group",
    "action",
    "file_id",
    "source",
    "path",
    "size",
    "sha256",
    "keeper_file_id",
    "keeper_source",
    "keeper_path",
    "reason",
]

KEEP, QUARANTINE, CLOUD_DELETE = "keep", "quarantine", "cloud-delete"

# Sources with at least this priority are Masters: never proposed for removal.
PROTECTED_PRIORITY = 100


def junk_score(rel_path: str) -> int:
    return 1 if _JUNK.search(rel_path) else 0


def keeper_sort_key(m: Member) -> tuple:
    """Lower is better: highest priority source, not junk, shallowest path,
    shortest path, oldest file, then stable by path."""
    return (
        -m.source.priority,
        junk_score(m.rel_path),
        m.rel_path.count("/"),
        len(m.rel_path),
        m.mtime if m.mtime is not None else float("inf"),
        m.source.name,
        m.rel_path,
    )


def choose_keeper(group: Group) -> Member:
    candidates = [m for m in group.members if m.source.is_local] or group.members
    return min(candidates, key=keeper_sort_key)


@dataclass
class PlanRow:
    group: int
    action: str
    member: Member
    keeper: Member
    reason: str

    def as_dict(self) -> dict:
        return {
            "group": self.group,
            "action": self.action,
            "file_id": self.member.file_id,
            "source": self.member.source.name,
            "path": self.member.rel_path,
            "size": self.member.size,
            "sha256": self.member.sha256 or "",
            "keeper_file_id": self.keeper.file_id,
            "keeper_source": self.keeper.source.name,
            "keeper_path": self.keeper.rel_path,
            "reason": self.reason,
        }


def build_plan(
    groups: Iterable[Group],
    *,
    delete_from: set[str] | None = None,
    include_cloud: bool = False,
) -> list[PlanRow]:
    """``delete_from``: only these source names may lose files (None = any)."""
    rows: list[PlanRow] = []
    for g in groups:
        if g.conflict:
            continue
        keeper = choose_keeper(g)
        rows.append(PlanRow(g.id, KEEP, keeper, keeper, _keep_reason(g, keeper)))
        for m in g.members:
            if m is keeper:
                continue
            if m.source.priority >= PROTECTED_PRIORITY:
                rows.append(PlanRow(g.id, KEEP, m, keeper, "protected Master (priority >= 100)"))
            elif delete_from is not None and m.source.name not in delete_from:
                rows.append(PlanRow(g.id, KEEP, m, keeper, "source not selected for cleanup"))
            elif m.source.is_local:
                rows.append(PlanRow(g.id, QUARANTINE, m, keeper, "identical content, keeper is local"))
            elif include_cloud:
                rows.append(PlanRow(g.id, CLOUD_DELETE, m, keeper, "identical content (provider hash)"))
            else:
                rows.append(PlanRow(g.id, KEEP, m, keeper, "cloud copy kept as off-site backup"))
    return rows


def _keep_reason(g: Group, keeper: Member) -> str:
    bits = [f"priority {keeper.source.priority}"]
    if not junk_score(keeper.rel_path):
        bits.append("clean path")
    if not keeper.source.is_local:
        bits.append("no local copy exists")
    return "keeper: " + ", ".join(bits)


def write_plan(rows: list[PlanRow], out: str | Path) -> None:
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=PLAN_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow(r.as_dict())


def read_plan(path: str | Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    missing = set(PLAN_FIELDS) - set(rows[0].keys() if rows else PLAN_FIELDS)
    if missing:
        raise ValueError(f"plan file is missing columns: {sorted(missing)}")
    return rows


def summarize(rows: list[PlanRow]) -> dict[str, int]:
    out = {"groups": len({r.group for r in rows}), "quarantine_files": 0, "quarantine_bytes": 0,
           "cloud_delete_files": 0, "cloud_delete_bytes": 0}
    for r in rows:
        if r.action == QUARANTINE:
            out["quarantine_files"] += 1
            out["quarantine_bytes"] += r.member.size
        elif r.action == CLOUD_DELETE:
            out["cloud_delete_files"] += 1
            out["cloud_delete_bytes"] += r.member.size
    return out
