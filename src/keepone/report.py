"""Human-readable summaries. Read-only."""

from __future__ import annotations

from .catalog import Catalog
from .matching import find_groups, unresolved_candidates
from .stores.registry import LOCAL_PROVIDERS

_LOCAL_SQL = f"({', '.join(repr(p) for p in sorted(LOCAL_PROVIDERS))})"


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def build_report(catalog: Catalog, *, top: int = 20, cloud_only: bool = False) -> str:
    lines: list[str] = []
    lines.append("Stores")
    lines.append(f"  {'name':<14}{'provider':<10}{'prio':>5}{'files':>11}{'size':>11}{'hashed':>9}  root")
    for s in catalog.stores():
        r = catalog.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(MAX(size,0)),0),"
            " SUM(sha256 IS NOT NULL OR md5 IS NOT NULL OR quickxor IS NOT NULL OR sha1 IS NOT NULL)"
            " FROM files WHERE store_id = ? AND present = 1",
            (s.id,),
        ).fetchone()
        lines.append(
            f"  {s.name:<14}{s.provider:<10}{s.priority:>5}{r[0]:>11,}{human(r[1]):>11}{(r[2] or 0):>9,}  {s.root}"
        )

    pending = catalog.db.execute(
        f"""SELECT s.name, COUNT(*) FROM files f JOIN stores s ON s.id = f.store_id
            WHERE s.provider IN {_LOCAL_SQL} AND f.present = 1 AND f.sha256 IS NULL AND f.size > 0
              AND f.size IN (SELECT size FROM files WHERE present = 1 AND size > 0
                             GROUP BY size HAVING COUNT(*) > 1)
            GROUP BY s.name ORDER BY s.name"""
    ).fetchall()
    if pending:
        lines.append("")
        lines.append("NOT COMPLETE: these files may have duplicates but are not hashed yet:")
        for name, n in pending:
            lines.append(f"  {name}: {n:,} files  ->  run: keepone hash {name}")

    groups = find_groups(catalog)
    wasted = sum(g.wasted_bytes for g in groups)
    conflicts = sum(g.conflict for g in groups)
    lines.append("")
    lines.append(f"Duplicate groups: {len(groups):,}   space taken by extra copies: {human(wasted)}")
    if conflicts:
        lines.append(f"  WARNING: {conflicts} group(s) have conflicting hashes and will never be acted on")
    per_store: dict[str, int] = {}
    for g in groups:
        for m in g.members:
            per_store[m.store.name] = per_store.get(m.store.name, 0) + 1
    if per_store:
        lines.append("  files involved in duplicates per store: " + ", ".join(f"{k}={v:,}" for k, v in sorted(per_store.items())))
    for g in groups[:top]:
        lines.append(f"  #{g.id}  {len(g.members)} copies x {human(g.size)}")
        for m in g.members[:6]:
            alias = f"  (+{len(m.aliases)} hard links)" if m.aliases else ""
            lines.append(f"      {m.display}{alias}")
        if len(g.members) > 6:
            lines.append(f"      … and {len(g.members) - 6} more")

    unhashable = catalog.db.execute(
        f"SELECT COUNT(*) FROM files f JOIN stores s ON s.id = f.store_id"
        f" WHERE s.provider NOT IN {_LOCAL_SQL} AND f.present = 1"
        f" AND f.sha256 IS NULL AND f.md5 IS NULL AND f.sha1 IS NULL AND f.quickxor IS NULL"
    ).fetchone()[0]
    unresolved = unresolved_candidates(catalog)
    lines.append("")
    lines.append(f"Cloud files without any hash (e.g. Google Docs): {unhashable:,}")
    lines.append(f"Same-size pairs that cannot be compared without a download: {len(unresolved):,}")
    for a, b in unresolved[:top]:
        lines.append(f"      {a.display}  <->  {b.display}")

    if cloud_only:
        lines.append("")
        lines.append("Content that exists ONLY in the cloud (not on any local drive):")
        rows = catalog.db.execute(
            f"""
            SELECT s.name, f.rel_path, f.size FROM files f JOIN stores s ON s.id = f.store_id
            WHERE s.provider NOT IN {_LOCAL_SQL} AND f.present = 1 AND f.size > 0
              AND NOT EXISTS (
                SELECT 1 FROM files l JOIN stores ls ON ls.id = l.store_id
                WHERE ls.provider IN {_LOCAL_SQL} AND l.present = 1 AND l.size = f.size AND (
                      (f.md5 IS NOT NULL AND l.md5 = f.md5) OR (f.sha1 IS NOT NULL AND l.sha1 = f.sha1)
                   OR (f.sha256 IS NOT NULL AND l.sha256 = f.sha256)
                   OR (f.quickxor IS NOT NULL AND l.quickxor = f.quickxor)))
            ORDER BY s.name, f.rel_path
            """
        ).fetchall()
        total = sum(r[2] for r in rows)
        lines.append(f"  {len(rows):,} files, {human(total)}")
        for r in rows[: top * 5]:
            lines.append(f"      {r[0]}:{r[1]}  ({human(r[2])})")
    return "\n".join(lines)
