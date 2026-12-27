"""``keepone`` command line."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import __version__
from .catalog import Catalog, default_catalog_path
from .cloudmaster import consolidate_to_remote, restore_from_remote
from .consolidate import consolidate
from .executor import apply_plan, export_cloud_deletes, purge_run, undo_run
from .matching import find_groups
from .planner import build_plan, read_plan, summarize, write_plan
from .report import build_report, human
from .scanner import hash_store, scan_store
from .stores import (
    KNOWN_PROVIDERS,
    LocalDiskStore,
    StoreCapabilities,
    UnsupportedOperation,
    create_store,
    registered_providers,
)


def _catalog(args) -> Catalog:
    return Catalog(args.catalog)


def _format_caps(caps: StoreCapabilities) -> str:
    rw = "rw" if (caps.can_read and caps.can_write) else ("r" if caps.can_read else "w")
    algos = "/".join(caps.hash_algorithms) if caps.hash_algorithms else "-"
    return f"{rw} hashes={algos}"


def cmd_init(args) -> int:
    with _catalog(args) as c:
        print(f"Catalog ready at {c.path}")
    return 0


def cmd_add_store(args) -> int:
    with _catalog(args) as c:
        s = c.add_store(args.name, args.root, provider=args.provider, priority=args.priority)
        print(f"Added {s.provider} store {s.name!r} -> {s.root} (priority {s.priority})")
    return 0


def cmd_stores(args) -> int:
    registered = set(registered_providers())
    with _catalog(args) as c:
        for s in c.stores():
            if s.provider in registered:
                store = create_store(s)
                if isinstance(store, LocalDiskStore):
                    if store.is_available():
                        info = store.volume_info()
                        caps = _format_caps(store.capabilities)
                        if info is not None:
                            if info.filesystem and info.writable is False:
                                caps = f"{caps} fs={info.filesystem} (read-only)"
                            elif info.filesystem:
                                caps = f"{caps} fs={info.filesystem}"
                            elif info.writable is False:
                                caps = f"{caps} (read-only)"
                    else:
                        caps = "offline"
                else:
                    caps = _format_caps(store.capabilities)
            else:
                caps = "unregistered"
            print(f"{s.name:<14}{s.provider:<10}{s.priority:>5}  {s.root}  [{caps}]")
    return 0


def cmd_scan(args) -> int:
    with _catalog(args) as c:
        s = c.store(args.store)
        st = scan_store(
            c,
            s,
            progress=lambda n: print(f"  … {n:,} files", file=sys.stderr),
            json_file=args.json,
        )
        unhashable = f"without hash {st.unhashable:,}; " if (not s.is_local or st.unhashable) else ""
        print(
            f"Scanned {s.name}: {st.files:,} files, {human(st.bytes)}; skipped {st.skipped:,}; "
            f"{unhashable}no longer present {st.missing:,}"
        )
        for e in st.errors[:20]:
            print(f"  error: {e}")
    return 0


def _eta_printer():
    start = time.time()

    def show(i: int, n: int, done: int, total: int) -> None:
        elapsed = max(time.time() - start, 1e-6)
        rate = done / elapsed
        eta = (total - done) / rate if rate else 0
        h, rem = divmod(int(eta), 3600)
        print(f"\r  {i:,}/{n:,} files  {human(done)} of {human(total)}  {human(int(rate))}/s  "
              f"ETA {h}h{rem // 60:02d}m   ", end="", file=sys.stderr, flush=True)

    _orig = show

    def wrapped(*a) -> None:
        wrapped.used = True  # type: ignore[attr-defined]
        _orig(*a)

    wrapped.used = False  # type: ignore[attr-defined]
    return wrapped


def cmd_hash(args) -> int:
    with _catalog(args) as c:
        s = c.store(args.store)
        store = c.open_store(args.store)
        if not store.capabilities.supports_local_hash:
            print(
                f"Store {s.name!r} ({s.provider}) does not support local hashing; "
                "provider hashes are collected during 'keepone scan' without downloading files."
            )
            return 0
        eta = _eta_printer()
        st = hash_store(c, store, all_files=args.all, progress=eta)
        if eta.used:
            print(file=sys.stderr)
        print(f"Hashed {st.hashed:,} files ({human(st.bytes)}) on {s.name}")
        if not args.all:
            print("  (only files whose size matches another file; use --all before consolidating)")
        for e in st.errors[:20]:
            print(f"  error: {e}")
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
                c.store(name)  # validate
        rows = build_plan(find_groups(c), delete_from=delete_from, include_cloud=args.include_cloud)
        write_plan(rows, args.out)
        s = summarize(rows)
        print(f"Plan written to {args.out}: {s['groups']:,} groups; "
              f"{s['quarantine_files']:,} local files to quarantine ({human(s['quarantine_bytes'])})"
              + (f"; {s['cloud_delete_files']:,} cloud files ({human(s['cloud_delete_bytes'])})" if args.include_cloud else ""))
        print("Review it (you may change any 'quarantine' to 'keep'), then run: keepone apply", args.out)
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
            print(f"Run id: {res.run_id}   (undo with: keepone undo {res.run_id})")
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
        src, master = c.store(args.from_), c.store(args.to)
        if not master.is_local:
            return _consolidate_cloud(c, src, master, args)
        res = consolidate(c, src, master, subdir=args.subdir, dry_run=args.dry_run)
        verb = "Would copy" if args.dry_run else "Copied and verified"
        print(f"{verb} {len(res.copied):,} files ({human(res.bytes)}); already on master {res.already_present:,}")
        if res.not_hashed:
            print(f"  {res.not_hashed:,} files are not hashed yet — run: keepone hash {args.from_} --all")
        for p, why in res.errors[:50]:
            print(f"  error {p}: {why}")
    return 0 if not res.errors else 1


def _consolidate_cloud(c, src, master, args) -> int:
    res = consolidate_to_remote(
        c, src, master, subdir=args.subdir, dry_run=args.dry_run, force=args.force, max_transfer=args.max_transfer
    )
    print(f"{len(res.planned):,} files ({human(res.bytes)}) to upload; already in the Master {res.already_present:,}"
          + (f"; no content (e.g. Google Docs) {res.no_content:,}" if res.no_content else ""))
    if res.not_hashed:
        print(f"  {res.not_hashed:,} files are not hashed yet and were NOT considered — run: keepone hash {src.name} --all")
    if args.dry_run:
        for rel, dest in res.planned[:20]:
            print(f"  {rel}  ->  {master.name}:{dest}")
        return 0
    for w in res.rclone_warnings:
        print(f"  warning: {w}")
    print(f"Verified in the Master: {len(res.verified):,} of {len(res.planned):,}")
    for p, why in res.failed[:50]:
        print(f"  NOT VERIFIED {p}: {why}")
    if res.planned and not res.complete:
        print("Run the same command again to upload what is still missing.")
    return 0 if res.complete else 1


def cmd_restore(args) -> int:
    with _catalog(args) as c:
        res = restore_from_remote(c, c.store(args.from_), c.store(args.to), subdir=args.subdir,
                                  only=args.only, dry_run=args.dry_run, force=args.force)
        print(f"{res.files:,} files ({human(res.bytes)}) in the selection")
        if args.dry_run:
            return 0
        for w in res.rclone_warnings:
            print(f"  warning: {w}")
        print(f"Verified on {args.to}: {res.verified:,}; failed {len(res.failed):,}; "
              f"no hash to compare {len(res.unverifiable):,}")
        for p, why in res.failed[:50]:
            print(f"  FAILED {p}: {why}")
    return 0 if not res.failed else 1


def cmd_verify(args) -> int:
    with _catalog(args) as c:
        s = c.store(args.store)
        res = c.open_store(args.store).verify(c)
        if not s.is_local:
            print(
                f"OK {res.ok:,}; corrupted {len(res.corrupted):,}; missing {len(res.missing):,}; "
                f"not hashed {res.not_hashed:,}; new {res.new:,}"
            )
            for p in res.corrupted[:50]:
                print(f"  CORRUPTED {p}")
            for p in res.missing[:50]:
                print(f"  missing {p}")
            return 0 if not (res.corrupted or res.missing) else 2
        print(
            f"OK {res.ok:,}; corrupted {len(res.corrupted):,}; missing {len(res.missing):,}; "
            f"not hashed {res.not_hashed:,}"
        )
        for p in res.corrupted:
            print(f"  CORRUPTED {p}")
        for p in res.missing[:50]:
            print(f"  missing {p}")
    return 0 if not res.corrupted else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="keepone", description="Safely find and clean up byte-identical files across drives and clouds.")
    p.add_argument("--catalog", type=Path, default=default_catalog_path(), help="catalog file (default: %(default)s)")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the catalog").set_defaults(func=cmd_init)

    a = sub.add_parser("add-store", help="register a drive folder or cloud store")
    a.add_argument("name")
    a.add_argument("root", help="folder path, or rclone remote such as gdrive:")
    a.add_argument("--provider", choices=sorted(KNOWN_PROVIDERS), required=True)
    a.add_argument("--priority", type=int, default=0, help="higher = preferred copy to keep")
    a.set_defaults(func=cmd_add_store)

    sub.add_parser("stores", help="list stores").set_defaults(func=cmd_stores)

    a = sub.add_parser("scan", help="record entries and provider hashes of a store")
    a.add_argument("store")
    a.add_argument("--json", help="use a saved rclone lsjson -R --hash output for a cloud store")
    a.set_defaults(func=cmd_scan)

    a = sub.add_parser("hash", help="hash files on a local store (read-only; cloud stores provide hashes via scan)")
    a.add_argument("store")
    a.add_argument("--all", action="store_true", help="hash every file, not only size collisions")
    a.set_defaults(func=cmd_hash)

    a = sub.add_parser("report", help="summary of stores and duplicates")
    a.add_argument("--top", type=int, default=20)
    a.add_argument("--cloud-only", action="store_true", help="list content that exists only in the cloud")
    a.set_defaults(func=cmd_report)

    a = sub.add_parser("plan", help="write a reviewable CSV of proposed actions (changes nothing)")
    a.add_argument("--out", default="plan.csv")
    a.add_argument("--delete-from", help="comma-separated stores allowed to lose copies (default: all)")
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

    a = sub.add_parser("consolidate", help="copy content missing from the Master (drive or cloud), with verification")
    a.add_argument("--from", dest="from_", required=True)
    a.add_argument("--to", required=True)
    a.add_argument("--subdir", help="folder in the Master (default: the store name)")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--force", action="store_true", help="cloud: ignore the free-space check")
    a.add_argument("--max-transfer", help="cloud: stop after this much, e.g. 700G (Google's daily limit is ~750G)")
    a.set_defaults(func=cmd_consolidate)

    a = sub.add_parser("restore", help="copy the cloud Master onto a (wiped) drive and verify every file")
    a.add_argument("--from", dest="from_", required=True)
    a.add_argument("--to", required=True)
    a.add_argument("--subdir", help="folder on the drive to restore into (default: drive root)")
    a.add_argument("--only", help="restore only this folder of the Master, e.g. Photos")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--force", action="store_true", help="ignore the free-space check")
    a.set_defaults(func=cmd_restore)

    a = sub.add_parser("verify", help="re-check a drive (re-hash) or cloud store (re-list) against the catalog")
    a.add_argument("store")
    a.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (KeyError, FileNotFoundError, ValueError, RuntimeError, UnsupportedOperation) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
