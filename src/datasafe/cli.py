"""``datasafe`` command line."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .catalog import Catalog, default_catalog_path
from .cloud import import_rclone
from .consolidate import consolidate, verify_source
from .executor import apply_plan, export_cloud_deletes, purge_run, undo_run
from .matching import find_groups
from .planner import build_plan, read_plan, summarize, write_plan
from .report import build_report, human
from .scanner import hash_source, scan_source


def _catalog(args) -> Catalog:
    return Catalog(args.catalog)


def cmd_init(args) -> int:
    with _catalog(args) as c:
        print(f"Catalog ready at {c.path}")
    return 0


def cmd_add_source(args) -> int:
    with _catalog(args) as c:
        s = c.add_source(args.name, args.root, kind=args.kind, priority=args.priority)
        print(f"Added {s.kind} source {s.name!r} -> {s.root} (priority {s.priority})")
    return 0


def cmd_sources(args) -> int:
    with _catalog(args) as c:
        for s in c.sources():
            print(f"{s.name:<14}{s.kind:<8}{s.priority:>5}  {s.root}")
    return 0


def cmd_scan(args) -> int:
    with _catalog(args) as c:
        s = c.source(args.source)
        st = scan_source(c, s, progress=lambda n: print(f"  … {n:,} files", file=sys.stderr))
        print(f"Scanned {s.name}: {st.files:,} files, {human(st.bytes)}; skipped {st.skipped:,}; "
              f"no longer present {st.missing:,}")
        for e in st.errors[:20]:
            print(f"  error: {e}")
    return 0


def cmd_hash(args) -> int:
    with _catalog(args) as c:
        s = c.source(args.source)
        st = hash_source(c, s, all_files=args.all,
                         progress=lambda i, n: print(f"  … {i:,}/{n:,}", file=sys.stderr))
        print(f"Hashed {st.hashed:,} files ({human(st.bytes)}) on {s.name}")
        if not args.all:
            print("  (only files whose size matches another file; use --all before consolidating)")
        for e in st.errors[:20]:
            print(f"  error: {e}")
    return 0


def cmd_import_rclone(args) -> int:
    with _catalog(args) as c:
        s = c.source(args.source)
        st = import_rclone(c, s, json_file=args.json)
        print(f"Imported {st.files:,} files ({human(st.bytes)}) from {s.name}; "
              f"without hash {st.unhashable:,}; no longer present {st.missing:,}")
    return 0


def cmd_report(args) -> int:
    with _catalog(args) as c:
        print(build_report(c, top=args.top, cloud_only=args.cloud_only))
    return 0


def cmd_plan(args) -> int:
    with _catalog(args) as c:
        delete_from = set(args.delete_from.split(",")) if args.delete_from else None
        if delete_from:
            for name in delete_from:
                c.source(name)  # validate
        rows = build_plan(find_groups(c), delete_from=delete_from, include_cloud=args.include_cloud)
        write_plan(rows, args.out)
        s = summarize(rows)
        print(f"Plan written to {args.out}: {s['groups']:,} groups; "
              f"{s['quarantine_files']:,} local files to quarantine ({human(s['quarantine_bytes'])})"
              + (f"; {s['cloud_delete_files']:,} cloud files ({human(s['cloud_delete_bytes'])})" if args.include_cloud else ""))
        print("Review it (you may change any 'quarantine' to 'keep'), then run: datasafe apply", args.out)
    return 0


def cmd_apply(args) -> int:
    with _catalog(args) as c:
        rows = read_plan(args.plan)
        res = apply_plan(c, rows, dry_run=args.dry_run)
        verb = "Would quarantine" if args.dry_run else "Quarantined"
        print(f"{verb} {len(res.done):,} files ({human(res.bytes)}); skipped {len(res.skipped):,}")
        for label, why in res.skipped[:50]:
            print(f"  skipped {label}: {why}")
        if res.run_id:
            print(f"Run id: {res.run_id}   (undo with: datasafe undo {res.run_id})")
        if args.cloud_list_dir:
            for name, f, n, cmd in export_cloud_deletes(c, rows, args.cloud_list_dir):
                print(f"Cloud list for {name}: {n:,} files in {f}\n  {cmd}")
    return 0


def cmd_undo(args) -> int:
    with _catalog(args) as c:
        res = undo_run(c, args.run_id)
        print(f"Restored {len(res.restored):,} files")
        for p, why in res.problems:
            print(f"  problem {p}: {why}")
    return 0 if not res.problems else 1


def cmd_purge(args) -> int:
    if not args.yes:
        answer = input(f"PERMANENTLY delete quarantined files of run {args.run_id}? Type the run id to confirm: ")
        if answer.strip() != args.run_id:
            print("Not confirmed; nothing deleted.")
            return 1
    with _catalog(args) as c:
        res = purge_run(c, args.run_id)
        print(f"Deleted {len(res.deleted):,} files, freed {human(res.bytes)}")
        for p, why in res.problems:
            print(f"  problem {p}: {why}")
    return 0


def cmd_consolidate(args) -> int:
    with _catalog(args) as c:
        res = consolidate(c, c.source(args.from_), c.source(args.to), subdir=args.subdir, dry_run=args.dry_run)
        verb = "Would copy" if args.dry_run else "Copied and verified"
        print(f"{verb} {len(res.copied):,} files ({human(res.bytes)}); already on master {res.already_present:,}")
        if res.not_hashed:
            print(f"  {res.not_hashed:,} files are not hashed yet — run: datasafe hash {args.from_} --all")
        for p, why in res.errors[:50]:
            print(f"  error {p}: {why}")
    return 0 if not res.errors else 1


def cmd_verify(args) -> int:
    with _catalog(args) as c:
        res = verify_source(c, c.source(args.source))
        print(f"OK {res.ok:,}; corrupted {len(res.corrupted):,}; missing {len(res.missing):,}; not hashed {res.not_hashed:,}")
        for p in res.corrupted:
            print(f"  CORRUPTED {p}")
        for p in res.missing[:50]:
            print(f"  missing {p}")
    return 0 if not res.corrupted else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="datasafe", description="Safely find and clean up byte-identical files across drives and clouds.")
    p.add_argument("--catalog", type=Path, default=default_catalog_path(), help="catalog file (default: %(default)s)")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the catalog").set_defaults(func=cmd_init)

    a = sub.add_parser("add-source", help="register a drive folder or an rclone remote")
    a.add_argument("name")
    a.add_argument("root", help="folder path, or rclone remote such as gdrive:")
    a.add_argument("--kind", choices=["local", "rclone"], default="local")
    a.add_argument("--priority", type=int, default=0, help="higher = preferred copy to keep")
    a.set_defaults(func=cmd_add_source)

    sub.add_parser("sources", help="list sources").set_defaults(func=cmd_sources)

    a = sub.add_parser("scan", help="record names/sizes of a local source (read-only)")
    a.add_argument("source")
    a.set_defaults(func=cmd_scan)

    a = sub.add_parser("hash", help="hash files on a local source (read-only)")
    a.add_argument("source")
    a.add_argument("--all", action="store_true", help="hash every file, not only size collisions")
    a.set_defaults(func=cmd_hash)

    a = sub.add_parser("import-rclone", help="list a cloud source with provider hashes (no download)")
    a.add_argument("source")
    a.add_argument("--json", help="use a saved `rclone lsjson -R --hash` output instead of running rclone")
    a.set_defaults(func=cmd_import_rclone)

    a = sub.add_parser("report", help="summary of sources and duplicates")
    a.add_argument("--top", type=int, default=20)
    a.add_argument("--cloud-only", action="store_true", help="list content that exists only in the cloud")
    a.set_defaults(func=cmd_report)

    a = sub.add_parser("plan", help="write a reviewable CSV of proposed actions (changes nothing)")
    a.add_argument("--out", default="plan.csv")
    a.add_argument("--delete-from", help="comma-separated sources allowed to lose copies (default: all)")
    a.add_argument("--include-cloud", action="store_true", help="also propose removing cloud duplicates")
    a.set_defaults(func=cmd_plan)

    a = sub.add_parser("apply", help="verify and quarantine files from a reviewed plan")
    a.add_argument("plan")
    a.add_argument("--dry-run", action="store_true", help="verify everything but move nothing")
    a.add_argument("--cloud-list-dir", help="also write rclone --files-from lists for cloud deletions here")
    a.set_defaults(func=cmd_apply)

    a = sub.add_parser("undo", help="put back every file quarantined by a run")
    a.add_argument("run_id")
    a.set_defaults(func=cmd_undo)

    a = sub.add_parser("purge", help="PERMANENTLY delete the quarantine of one run")
    a.add_argument("run_id")
    a.add_argument("--yes", action="store_true", help="skip the typed confirmation (scripts/tests)")
    a.set_defaults(func=cmd_purge)

    a = sub.add_parser("consolidate", help="copy content missing from the master drive, with verification")
    a.add_argument("--from", dest="from_", required=True)
    a.add_argument("--to", required=True)
    a.add_argument("--subdir", help="folder on master (default: the source name)")
    a.add_argument("--dry-run", action="store_true")
    a.set_defaults(func=cmd_consolidate)

    a = sub.add_parser("verify", help="re-hash a source and report corrupted or missing files")
    a.add_argument("source")
    a.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (KeyError, FileNotFoundError, ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
