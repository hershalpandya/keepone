"""Turn duplicate groups into a reviewable CSV plan. Never touches files.

Rules:
* Exactly one keeper per group; it is never listed for removal.
* If the group has any copy on a local drive, the keeper is a local copy, so
  every removal can later be verified byte-by-byte against it.
* Local duplicates -> ``quarantine`` (done later by ``apply``).
* Cloud duplicates -> ``cloud-delete`` only with ``include_cloud`` (by default the
  cloud is treated as your off-site backup and left alone), and only when a hash
  stronger than QuickXorHash matches.
* Sidecars (``.xmp`` next to a photo or video) are never proposed for removal:
  they belong to their primary file, not to their identical twins (ADR-0003).
* Groups whose members disagree on any hash are skipped entirely.
* Stores with priority >= 100 (your Master copies) are never proposed for removal.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path

from .csv_plan import read_rows, write_rows
from .matching import Group, Member
from .units import UnitProtection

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
    "store",
    "path",
    "size",
    "sha256",
    "keeper_file_id",
    "keeper_store",
    "keeper_path",
    "reason",
]

KEEP, QUARANTINE, CLOUD_DELETE = "keep", "quarantine", "cloud-delete"

# Stores with at least this priority are Masters: never proposed for removal.
PROTECTED_PRIORITY = 100


# QuickXorHash detects accidents, not tampering: different files can be made to match.
STRONG_HASHES = ("sha256", "md5", "sha1")


def share_strong_hash(a: Member, b: Member) -> bool:
    return any(getattr(a, c) and getattr(a, c) == getattr(b, c) for c in STRONG_HASHES)


def junk_score(rel_path: str) -> int:
    return 1 if _JUNK.search(rel_path) else 0


def keeper_sort_key(m: Member) -> tuple:
    """Lower is better: highest priority store, not junk, shallowest path,
    shortest path, oldest file, then stable by path."""
    return (
        -m.store.priority,
        junk_score(m.rel_path),
        m.rel_path.count("/"),
        len(m.rel_path),
        m.mtime if m.mtime is not None else float("inf"),
        m.store.name,
        m.rel_path,
    )


def choose_keeper(group: Group) -> Member:
    candidates = [m for m in group.members if m.store.is_local] or group.members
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
            "store": self.member.store.name,
            "path": self.member.rel_path,
            "size": self.member.size,
            "sha256": self.member.sha256 or "",
            "keeper_file_id": self.keeper.file_id,
            "keeper_store": self.keeper.store.name,
            "keeper_path": self.keeper.rel_path,
            "reason": self.reason,
        }


def build_plan(
    groups: Iterable[Group],
    *,
    delete_from: set[str] | None = None,
    include_cloud: bool = False,
    sidecar_ids: Collection[int] = (),
    unit_protection: UnitProtection | None = None,
) -> list[PlanRow]:
    """``delete_from``: only these store names may lose files (None = any).
    ``unit_protection``: Atomic Folders, Sidecars, and Sidecar primaries kept whole.
    ``sidecar_ids``: files bound to a photo or video, never removed on their own."""
    rows: list[PlanRow] = []
    for g in groups:
        if g.conflict:
            continue
        keeper = choose_keeper(g)
        rows.append(PlanRow(g.id, KEEP, keeper, keeper, _keep_reason(g, keeper)))
        for m in g.members:
            if m is keeper:
                continue
            if m.store.priority >= PROTECTED_PRIORITY:
                rows.append(PlanRow(g.id, KEEP, m, keeper, "protected Master (priority >= 100)"))
            elif unit_protection is not None and (
                unit_reason := unit_protection.reason_for_member(
                    m.store.id, m.file_id, m.rel_path, m.aliases
                )
            ) is not None:
                rows.append(PlanRow(g.id, KEEP, m, keeper, unit_reason))
            elif m.file_id in sidecar_ids:
                rows.append(PlanRow(g.id, KEEP, m, keeper, "Sidecar: stays with its photo or video"))
            elif delete_from is not None and m.store.name not in delete_from:
                rows.append(PlanRow(g.id, KEEP, m, keeper, "store not selected for cleanup"))
            elif m.store.is_local:
                rows.append(PlanRow(g.id, QUARANTINE, m, keeper, "identical content, keeper is local"))
            elif include_cloud and not share_strong_hash(m, keeper):
                rows.append(PlanRow(g.id, KEEP, m, keeper, "only QuickXorHash matches: not proof enough to delete"))
            elif include_cloud:
                rows.append(PlanRow(g.id, CLOUD_DELETE, m, keeper, "identical content (provider hash)"))
            else:
                rows.append(PlanRow(g.id, KEEP, m, keeper, "cloud copy kept as off-site backup"))
    return rows


def _keep_reason(g: Group, keeper: Member) -> str:
    bits = [f"priority {keeper.store.priority}"]
    if not junk_score(keeper.rel_path):
        bits.append("clean path")
    if not keeper.store.is_local:
        bits.append("no local copy exists")
    return "keeper: " + ", ".join(bits)


def write_plan(rows: list[PlanRow], out: str | Path) -> None:
    write_rows(out, PLAN_FIELDS, (r.as_dict() for r in rows))


def read_plan(path: str | Path) -> list[dict]:
    return list(read_rows(path, PLAN_FIELDS, what="plan"))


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
