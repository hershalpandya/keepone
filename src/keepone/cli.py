"""``keepone`` command line."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import TextIO

from . import __version__
from .catalog import Catalog, default_catalog_path, normalize_known_path
from .executor import apply_plan, export_cloud_deletes, purge_run, undo_run
from .matching import find_groups
from .metadata_audio import AudioLibraryError, audio_problem
from .metadata_cloud import CloudReader, download_limit, read_cloud, read_cloud_music
from .metadata_exiftool import MIN_EXIFTOOL, ExifToolStatus, find_exiftool
from .metadata_extract import (
    MetadataPlan,
    ReadStats,
    classify_names,
    geocode,
    plan_metadata,
    read_local,
    read_music,
    rows_to_geocode,
)
from .metadata_geo import GeocoderError, geocoder_problem
from .metadata_video import VideoLibraryError, video_problem
from .organize import (
    build_organize_plan,
    read_organize_plan,
    write_organize_plan,
)
from .organize_exec import apply_organize_plan, undo_organize_run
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
from .tags import (
    TagMutationResult,
    add_tags,
    auto_tag,
    export_tags,
    find_items,
    import_tags,
    reconcile_keys,
    remove_tags,
    render_suggested_rules,
    show_tags,
    suggest_rules,
    tags_summary,
    write_suggested_rules,
)
from .transfer import Transfer
from .units import build_unit_protection

# Control characters (terminal escapes) and bidirectional overrides, which can hide or
# rewrite text on screen. File names on a foreign drive can contain them.
_UNSAFE_TEXT = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069]")


def echo(*values: object, end: str = "\n", file: TextIO | None = None) -> None:
    """``print`` for text that may contain file names."""
    text = " ".join(str(v) for v in values)
    print(_UNSAFE_TEXT.sub(lambda m: ascii(m[0])[1:-1], text), end=end, file=file)


def _safe_inline(value: str) -> str:
    """Escape line breaks in untrusted single-line values so they cannot spoof CLI output lines."""
    return value.replace("\r", "\\r").replace("\n", "\\n")


def _catalog(args) -> Catalog:
    return Catalog(args.catalog)


def _format_caps(caps: StoreCapabilities) -> str:
    rw = "rw" if (caps.can_read and caps.can_write) else ("r" if caps.can_read else "w")
    algos = "/".join(caps.hash_algorithms) if caps.hash_algorithms else "-"
    return f"{rw} hashes={algos}"


def cmd_init(args) -> int:
    with _catalog(args) as c:
        echo(f"Catalog ready at {c.path}")
    return 0


def cmd_add_store(args) -> int:
    with _catalog(args) as c:
        s = c.add_store(args.name, args.root, provider=args.provider, priority=args.priority)
        echo(f"Added {s.provider} store {s.name!r} -> {s.root} (priority {s.priority})")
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
            echo(f"{s.name:<14}{s.provider:<10}{s.priority:>5}  {s.root}  [{caps}]")
    return 0


def cmd_scan(args) -> int:
    with _catalog(args) as c:
        s = c.store(args.store)
        st = scan_store(
            c,
            s,
            progress=lambda n: echo(f"  … {n:,} files", file=sys.stderr),
            json_file=args.json,
        )
        unhashable = f"without hash {st.unhashable:,}; " if (not s.is_local or st.unhashable) else ""
        echo(
            f"Scanned {s.name}: {st.files:,} files, {human(st.bytes)}; skipped {st.skipped:,}; "
            f"{unhashable}no longer present {st.missing:,}"
        )
        for e in st.errors[:20]:
            echo(f"  error: {e}")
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
            echo(
                f"Store {s.name!r} ({s.provider}) does not support local hashing; "
                "provider hashes are collected during 'keepone scan' without downloading files."
            )
            return 0
        eta = _eta_printer()
        st = hash_store(c, store, all_files=args.all, progress=eta)
        if eta.used:
            echo(file=sys.stderr)
        echo(f"Hashed {st.hashed:,} files ({human(st.bytes)}) on {s.name}")
        if not args.all:
            echo("  (only files whose size matches another file; use --all before consolidating)")
        for e in st.errors[:20]:
            echo(f"  error: {e}")
    return 0


def _print_extractors(exiftool: ExifToolStatus, geo_problem: str | None) -> None:
    echo("Extractors:")
    state = f"ready ({exiftool.version})" if exiftool.usable else f"unavailable: {exiftool.problem}"
    echo(f"  exiftool          {_safe_inline(state)}")
    for name, problem in (
        ("mutagen", audio_problem()),
        ("guessit", video_problem()),
        ("reverse_geocoder", geo_problem),
    ):
        state = "ready" if problem is None else f"unavailable: {problem}"
        echo(f"  {name:<17} {state}")


def _print_metadata_plan(plan: MetadataPlan) -> None:
    echo("Photos, videos and music:")
    echo(f"  local reads: {len(plan.local):,}")
    echo(f"  local music reads: {len(plan.music):,}")
    echo(f"  video names to classify: {len(plan.names):,}")
    cloud = plan.cloud + plan.cloud_music
    limit = f" (at most {human(download_limit(cloud))})" if cloud else ""
    echo(f"  cloud header reads: {len(cloud):,}{limit}")
    echo(f"  already inspected: {plan.inspected:,}")
    for label, count in (
        ("on unplugged drives only", plan.unplugged),
        ("cloud only, left out by --local-only", plan.cloud_left_out),
        ("empty (0-byte) files", plan.empty),
        ("hash-conflict groups", plan.conflicts),
        ("unhashed cloud files (the provider gave no hash)", plan.unhashed_cloud),
    ):
        if count:
            echo(f"  skipped, {label}: {count:,}")
    for store, count in sorted(plan.unhashed.items()):
        echo(
            f"  skipped, unhashed files: {count:,}"
            f" (run 'keepone hash {_safe_inline(store)} --all')"
        )


def _progress(done: int, total: int) -> None:
    echo(f"  … {done:,}/{total:,} files", file=sys.stderr)


def _print_read_errors(stats: ReadStats) -> None:
    for e in stats.errors[:20]:
        echo(f"  error: {_safe_inline(e)}")
    if len(stats.errors) > 20:
        echo(f"  … and {len(stats.errors) - 20:,} more error(s)")


def _print_skipped_extra(what: str, count: int, package: str, problem: str) -> None:
    echo(
        f"{what} skipped for {count:,} item(s): {package} {problem};"
        " install 'keepone[organize]' and run again."
    )


def _inspect_photos_and_videos(c: Catalog, plan: MetadataPlan, exiftool: ExifToolStatus) -> None:
    if not (plan.local or plan.cloud):
        return
    if not exiftool.usable:
        need = ".".join(str(part) for part in MIN_EXIFTOOL)
        echo(
            f"Photos and videos not inspected: {_safe_inline(str(exiftool.problem))}."
            f" Install ExifTool {need}+ (https://exiftool.org) and run again."
        )
        return
    if not plan.local:
        return
    assert exiftool.path is not None
    stats = ReadStats()
    try:
        read_local(c, plan, exiftool.path, stats, progress=_progress)
    finally:
        echo(f"Read {stats.read:,} file(s)")
        _print_read_errors(stats)


def _inspect_music(c: Catalog, plan: MetadataPlan) -> None:
    count = len(plan.music) + len(plan.cloud_music)
    if not count:
        return
    problem = audio_problem()
    if problem is not None:
        _print_skipped_extra("Music tags", count, "mutagen", problem)
        return
    if not plan.music:
        return
    stats = ReadStats()
    try:
        read_music(c, plan, stats, progress=_progress)
    except AudioLibraryError as e:
        echo(f"  error: {_safe_inline(str(e))}")
    finally:
        echo(f"Read tags of {stats.read:,} music file(s)")
        _print_read_errors(stats)


def _inspect_cloud(c: Catalog, plan: MetadataPlan, exiftool: ExifToolStatus) -> None:
    """Read what is only in the cloud. Without its extractor, content causes no traffic."""
    photos = plan.cloud if exiftool.usable else []
    music = plan.cloud_music if audio_problem() is None else []
    if not (photos or music):
        return
    stats = ReadStats()
    try:
        with CloudReader(photos + music, stats) as cloud:
            if photos:
                assert exiftool.path is not None
                read_cloud(c, photos, cloud, exiftool.path, progress=_progress)
            if music:
                try:
                    read_cloud_music(c, music, cloud, progress=_progress)
                except AudioLibraryError as e:
                    echo(f"  error: {_safe_inline(str(e))}")
    finally:
        echo(f"Read {stats.read:,} cloud file(s), {human(stats.downloaded)} downloaded")
        if stats.unfit:
            echo(
                f"{stats.unfit:,} cloud file(s) may hold metadata outside the part that is read;"
                " run with --refresh while a drive holding a copy is plugged in to read it in full."
            )
        _print_read_errors(stats)


def _inspect_video_names(c: Catalog, plan: MetadataPlan) -> None:
    if not plan.names:
        return
    problem = video_problem()
    if problem is not None:
        _print_skipped_extra("Video names", len(plan.names), "guessit", problem)
        return
    stats = ReadStats()
    try:
        classify_names(c, plan, stats)
    except VideoLibraryError as e:
        echo(f"  error: {_safe_inline(str(e))}")
    finally:
        echo(f"Classified {stats.read:,} video name(s)")


def cmd_metadata(args) -> int:
    with _catalog(args) as c:
        if args.store is not None:
            c.store(args.store)  # validate before anything is written
        exiftool = find_exiftool()
        geo_problem = geocoder_problem()
        if not args.dry_run:
            reconcile_keys(c)
        plan = plan_metadata(c, args.store, refresh=args.refresh, local_only=args.local_only)
        if args.dry_run:
            _print_extractors(exiftool, geo_problem)
        _print_metadata_plan(plan)
        if args.dry_run:
            waiting = len(rows_to_geocode(c, plan, refresh=args.refresh))
            echo(f"  geocoding lookups: {waiting:,} (cached coordinates; new reads may add more)")
            echo("Dry run: no media file was opened and nothing was saved.")
            return 0

        # Names last: they look at the camera that the ExifTool reads found.
        _inspect_photos_and_videos(c, plan, exiftool)
        _inspect_music(c, plan)
        _inspect_cloud(c, plan, exiftool)
        _inspect_video_names(c, plan)

        rows = rows_to_geocode(c, plan, refresh=args.refresh)
        if rows and geo_problem is not None:
            echo(
                f"Geocoding skipped for {len(rows):,} item(s): reverse_geocoder {geo_problem}."
                " Coordinates are cached; install 'keepone[geo]' and run again."
            )
            return 0
        try:
            looked_up = geocode(c, rows)
        except GeocoderError as e:
            echo(f"  error: {_safe_inline(str(e))}")
            looked_up = 0
        echo(f"Geocoding lookups: {looked_up:,}")
    return 0


def cmd_report(args) -> int:
    with _catalog(args) as c:
        echo(build_report(c, top=args.top, cloud_only=args.cloud_only))
    return 0


def cmd_organize_plan(args) -> int:
    with _catalog(args) as c:
        plan = build_organize_plan(c, store_name=args.store, rules_path=args.rules)
        write_organize_plan(plan, args.out)
        if not plan.has_tags:
            echo(
                "warning: catalog has no active tags yet — run 'keepone tags auto' first",
                file=sys.stderr,
            )
        s = plan.summary()
        echo(
            f"Organize plan written to {args.out} for store {plan.store.name!r}: "
            f"{s['move']:,} move, {s['review']:,} review, "
            f"{s['keep']:,} keep, {s['skip']:,} skip ({s['total']:,} total)"
        )
    return 0


def cmd_organize_apply(args) -> int:
    with _catalog(args) as c:
        try:
            rows = read_organize_plan(args.plan)
            res = apply_organize_plan(
                c,
                rows,
                dry_run=args.dry_run,
                prune=not args.no_prune,
                on_run=lambda run_id: echo(f"Starting run {run_id}"),
            )
        except (ValueError, OSError) as e:
            echo(f"error: {e}", file=sys.stderr)
            return 1
        if args.dry_run:
            echo(
                f"Dry run: would move {len(res.moved):,} file(s), "
                f"skip {len(res.skipped):,}"
            )
        else:
            prune_note = (
                f", pruned {res.pruned_dirs:,} empty dir(s)"
                if not args.no_prune
                else ""
            )
            echo(
                f"Moved {len(res.moved):,} file(s); "
                f"skipped {len(res.skipped):,}; "
                f"failed {len(res.failed):,}{prune_note}"
            )
        for label, why in res.skipped[:50]:
            echo(f"  skipped {label}: {why}")
        for label, why in res.failed[:50]:
            echo(f"  failed {label}: {why}")
        for w in res.warnings:
            echo(f"  warning: {w}")
        if res.run_id:
            echo(f"Run id: {res.run_id}   (undo with: keepone organize undo {res.run_id})")
    return 1 if res.failed else 0


def cmd_organize_undo(args) -> int:
    with _catalog(args) as c:
        try:
            res = undo_organize_run(c, args.run_id, prune=not args.no_prune)
        except (ValueError, OSError) as e:
            echo(f"error: {e}", file=sys.stderr)
            return 1
        prune_note = (
            f", pruned {res.pruned_dirs:,} empty dir(s)" if not args.no_prune else ""
        )
        echo(
            f"Restored {len(res.restored):,} file(s); "
            f"conflicts {len(res.conflicts):,}; "
            f"failed {len(res.failed):,}{prune_note}"
        )
        for p, why in res.conflicts[:50]:
            echo(f"  conflict {p}: {why}")
        for p, why in res.failed[:50]:
            echo(f"  failed {p}: {why}")
        for w in res.warnings:
            echo(f"  warning: {w}")
    return 0 if not (res.failed or res.conflicts) else 1


def cmd_plan(args) -> int:
    with _catalog(args) as c:
        delete_from = set(args.delete_from.split(",")) if args.delete_from else None
        if delete_from:
            for name in delete_from:
                c.store(name)  # validate
        rows = build_plan(
            find_groups(c),
            delete_from=delete_from,
            include_cloud=args.include_cloud,
            unit_protection=build_unit_protection(c),
        )
        write_plan(rows, args.out)
        s = summarize(rows)
        echo(f"Plan written to {args.out}: {s['groups']:,} groups; "
              f"{s['quarantine_files']:,} local files to quarantine ({human(s['quarantine_bytes'])})"
              + (f"; {s['cloud_delete_files']:,} cloud files ({human(s['cloud_delete_bytes'])})" if args.include_cloud else ""))
        echo("Review it (you may change any 'quarantine' to 'keep'), then run: keepone apply", args.out)
    return 0


def cmd_apply(args) -> int:
    with _catalog(args) as c:
        rows = read_plan(args.plan)
        res = apply_plan(c, rows, dry_run=args.dry_run)
        verb = "Would quarantine" if args.dry_run else "Quarantined"
        echo(f"{verb} {len(res.done):,} files ({human(res.bytes)}); skipped {len(res.skipped):,}")
        for label, why in res.skipped[:50]:
            echo(f"  skipped {label}: {why}")
        if res.run_id:
            echo(f"Run id: {res.run_id}   (undo with: keepone undo {res.run_id})")
        if args.cloud_list_dir:
            lists, refused = export_cloud_deletes(c, rows, args.cloud_list_dir)
            for label, why in refused[:50]:
                echo(f"  not listed {label}: {why}")
            for name, f, n, cmd in lists:
                echo(f"Cloud list for {name}: {n:,} files in {f}\n  {cmd}")
    return 0


def cmd_undo(args) -> int:
    with _catalog(args) as c:
        res = undo_run(c, args.run_id)
        echo(f"Restored {len(res.restored):,} files")
        for p, why in res.problems:
            echo(f"  problem {p}: {why}")
    return 0 if not res.problems else 1


def cmd_purge(args) -> int:
    if not args.yes:
        answer = input(f"PERMANENTLY delete quarantined files of run {args.run_id}? Type the run id to confirm: ")
        if answer.strip() != args.run_id:
            echo("Not confirmed; nothing deleted.")
            return 1
    with _catalog(args) as c:
        res = purge_run(c, args.run_id)
        echo(f"Deleted {len(res.deleted):,} files, freed {human(res.bytes)}")
        for p, why in res.problems:
            echo(f"  problem {p}: {why}")
    return 0 if not res.problems else 1


def cmd_consolidate(args) -> int:
    with _catalog(args) as c:
        src, dst = c.store(args.from_), c.store(args.to)
        res = Transfer(c).consolidate(
            src,
            dst,
            subdir=args.subdir,
            dry_run=args.dry_run,
            force=args.force,
            max_transfer=args.max_transfer,
        )
        echo(
            f"{len(res.planned):,} files ({human(res.bytes)}) to transfer; already on {dst.name} {res.already_present:,}"
            + (f"; no content (e.g. Google Docs) {res.no_content:,}" if res.no_content else "")
        )
        if res.not_hashed:
            echo(f"  {res.not_hashed:,} files are not hashed yet and were NOT considered — run: keepone hash {src.name} --all")
        if args.dry_run:
            for rel, dest in res.planned[:20]:
                echo(f"  {rel}  ->  {dst.name}:{dest}")
            for w in res.warnings:
                echo(f"  warning: {w}")
            for p, why in res.failed[:50]:
                echo(f"  SKIPPED {p}: {why}")
            return 0 if not res.failed else 1
        for w in res.warnings:
            echo(f"  warning: {w}")
        echo(f"Verified on {dst.name}: {len(res.verified):,} of {len(res.planned):,}")
        for p, why in res.failed[:50]:
            echo(f"  NOT VERIFIED {p}: {why}")
        if res.planned and not res.complete:
            echo("Run the same command again to transfer what is still missing.")
    return 0 if res.complete else 1


def cmd_restore(args) -> int:
    with _catalog(args) as c:
        res = Transfer(c).restore(
            c.store(args.from_),
            c.store(args.to),
            subdir=args.subdir,
            only=args.only,
            dry_run=args.dry_run,
            force=args.force,
            max_transfer=args.max_transfer,
        )
        echo(f"{res.files:,} files ({human(res.bytes)}) in the selection")
        if args.dry_run:
            return 0
        for w in res.warnings:
            echo(f"  warning: {w}")
        echo(f"Verified on {args.to}: {res.verified:,}; failed {len(res.failed):,}; "
              f"no hash to compare {len(res.unverifiable):,}")
        for p, why in res.failed[:50]:
            echo(f"  FAILED {p}: {why}")
    return 0 if not res.failed else 1


def cmd_verify(args) -> int:
    with _catalog(args) as c:
        s = c.store(args.store)
        res = c.open_store(args.store).verify(c)
        summary = (
            f"OK {res.ok:,}; corrupted {len(res.corrupted):,}; missing {len(res.missing):,}; "
            f"not hashed {res.not_hashed:,}"
        )
        if not s.is_local:
            summary += f"; new {res.new:,}"
        echo(summary)
        limit = 50 if not s.is_local else None
        for p in res.corrupted[:limit]:
            echo(f"  CORRUPTED {p}")
        for p in res.unreadable[:limit]:
            echo(f"  UNREADABLE {p}")
        for p in res.missing[:50]:
            echo(f"  missing {p}")
        for w in res.warnings[:50]:
            echo(f"  warning: {w}")
    return 0 if not (res.corrupted or res.unreadable or res.missing or res.warnings) else 2


def _print_tag_result(
    res: TagMutationResult, target: str | None, *, verb_dry: str, verb_apply: str
) -> None:
    verb = verb_dry if res.dry_run else verb_apply
    echo(f"{verb} {res.affected_rows:,} tag(s) across {len(res.content_keys):,} item(s)")
    if res.dry_run:
        tag_strs = ", ".join(f"{f}:{v}" for f, v, _vn in res.tags)
        for ck in res.content_keys[:20]:
            echo(f"  {ck}: {tag_strs}")
    if res.skipped_unhashed:
        store_name = target.split(":", 1)[0] if target else "<store>"
        echo(f"  skipped {res.skipped_unhashed:,} unhashed file(s) — run 'keepone hash {store_name} --all'")
    if res.skipped_conflicts:
        echo(f"  skipped {res.skipped_conflicts:,} hash-conflict group(s)")


def _split_target_and_tags(items: list[str], where: list[str] | None) -> tuple[str | None, list[str]]:
    if where:
        if not items:
            raise ValueError("at least one tag is required")
        return None, items
    if len(items) < 2:
        raise ValueError("expected a target and at least one tag (or use --where)")
    return items[0], items[1:]


def cmd_tags_auto(args) -> int:
    with _catalog(args) as c:
        res = auto_tag(c, rules_path=args.rules)
        echo(
            f"Auto-tagged {res.tagged_items:,} item(s): "
            f"wrote {res.tags_written:,}, pruned {res.tags_pruned:,}"
        )
        if res.skipped_empty:
            echo(f"  skipped {res.skipped_empty:,} empty (0-byte) file(s)")
        if res.skipped_unhashed:
            echo(
                f"  skipped {res.skipped_unhashed:,} unhashed file(s)"
                " — run 'keepone hash <store> --all'"
            )
        if res.skipped_conflicts:
            echo(f"  skipped {res.skipped_conflicts:,} hash-conflict group(s)")
    return 0


def cmd_tags_suggest(args) -> int:
    with _catalog(args) as c:
        res = suggest_rules(c, min_files=args.min_files, rules_path=args.rules)
        if args.out is not None:
            path = write_suggested_rules(res, args.out, force=args.force)
            n = len(res.suggestions)
            echo(f"Wrote {n:,} suggested rule(s) to {path}")
        else:
            echo(render_suggested_rules(res), end="")
    return 0


def cmd_tags_add(args) -> int:
    target, tags = _split_target_and_tags(args.items, args.where)
    with _catalog(args) as c:
        res = add_tags(c, target, tags, where=args.where, dry_run=args.dry_run)
        _print_tag_result(res, target, verb_dry="Would add/update", verb_apply="Added/updated")
    return 0


def cmd_tags_remove(args) -> int:
    target, tags = _split_target_and_tags(args.items, args.where)
    with _catalog(args) as c:
        res = remove_tags(c, target, tags, where=args.where, dry_run=args.dry_run)
        _print_tag_result(res, target, verb_dry="Would remove", verb_apply="Removed")
    return 0


def cmd_tags_show(args) -> int:
    with _catalog(args) as c:
        items = show_tags(c, args.target, where=args.where)
        if not items:
            label = args.target if args.target is not None else " ".join(args.where or [])
            echo(f"No hashed items found for {label}")
            return 0
        for entry in items:
            echo(_safe_inline(entry.content_key))
            if entry.members:
                for m in entry.members:
                    echo(f"  copy: {_safe_inline(m.store.name)}:{_safe_inline(m.rel_path)}")
            else:
                echo("  (no present copies)")
            if entry.tags:
                for t in entry.tags:
                    echo(f"  {_safe_inline(t.facet)}:{_safe_inline(t.value)} ({t.origin})")
            else:
                echo("  (no tags)")
            current_paths = {
                (m.store.name, normalize_known_path(p) or p)
                for m in entry.members
                for p in (m.rel_path, *m.aliases)
            }
            previous_paths = sorted(
                {
                    (kp.store_name, kp.rel_path)
                    for kp in entry.known_paths
                    if (kp.store_name, kp.rel_path) not in current_paths
                }
            )
            if previous_paths:
                echo("  Previously seen at:")
                for store_name, rel_path in previous_paths:
                    echo(f"    {_safe_inline(store_name)}:{_safe_inline(rel_path)}")
    return 0


def cmd_tags_summary(args) -> int:
    with _catalog(args) as c:
        summary = tags_summary(c, facet=args.facet)
        pct = (100.0 * summary.tagged_items / summary.total_items) if summary.total_items else 0.0
        echo(
            f"Coverage: {summary.tagged_items:,}/{summary.total_items:,} item(s) tagged "
            f"({pct:.1f}%), {summary.untagged_items:,} untagged"
        )
        if not summary.facets:
            echo("(no active tags)")
            return 0
        for facet_name, values in summary.facets.items():
            echo(f"{facet_name}:")
            for val, count in values:
                echo(f"  {val} ({count:,})")
    return 0


def cmd_tags_export(args) -> int:
    with _catalog(args) as c:
        res = export_tags(c, args.out)
        echo(
            f"Exported {res.exported_tags:,} tag(s) across {res.exported_keys:,} item(s) "
            f"to {res.path}"
        )
    return 0


def cmd_tags_import(args) -> int:
    with _catalog(args) as c:
        res = import_tags(c, args.src, dry_run=args.dry_run)
        verb = "Would import" if res.dry_run else "Imported"
        echo(
            f"{verb} {res.records_read:,} record(s) from {res.path}: "
            f"matched {res.matched_local:,}, preserved {res.unmatched_preserved:,}; "
            f"tags added {res.tags_added:,}, updated {res.tags_updated:,}, "
            f"unchanged {res.tags_unchanged:,}"
        )
    return 0


def cmd_find(args) -> int:
    with _catalog(args) as c:
        results = find_items(c, args.terms, store=args.store)
        if args.as_json:
            print(json.dumps([r.to_dict() for r in results], indent=2))
            return 0
        if not results:
            echo("No matching items.")
            return 0
        for r in results:
            primary = r.members[0]
            copy_label = "1 copy" if len(r.members) == 1 else f"{len(r.members):,} copies"
            echo(
                f"{primary.store.name}:{primary.rel_path}  "
                f"({copy_label}, {human(r.size)})  [{r.content_key}]"
            )
            if r.tags:
                echo("  tags: " + " ".join(f"{t.facet}:{t.value}" for t in r.tags))
            else:
                echo("  tags: (none)")
    return 0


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

    a = sub.add_parser(
        "metadata",
        help="read facts about photos, videos and music into the catalog (read-only)",
        description=(
            "Read date, camera and GPS from photos and videos with ExifTool, music tags with"
            " mutagen, and movie or TV details from video file names with guessit, and cache"
            " them in the catalog. A file with no mounted copy is read from the cloud: at most"
            " 512 KB of it, never the whole of a larger file. Files are never changed."
        ),
    )
    a.add_argument(
        "store",
        nargs="?",
        default=None,
        metavar="STORE",
        help="only content with a copy on this store (it may be read from another mounted store)",
    )
    a.add_argument("--dry-run", action="store_true", help="show what would be read; open no media file and save nothing")
    a.add_argument("--refresh", action="store_true", help="inspect again content already inspected")
    a.add_argument("--local-only", action="store_true", help="leave out content with no mounted local copy but a cloud copy")
    a.set_defaults(func=cmd_metadata)

    a = sub.add_parser("report", help="summary of stores and duplicates")
    a.add_argument("--top", type=int, default=20)
    a.add_argument("--cloud-only", action="store_true", help="list content that exists only in the cloud")
    a.set_defaults(func=cmd_report)

    org = sub.add_parser("organize", help="plan, apply or undo Library organisation from tags")
    org_sub = org.add_subparsers(dest="organize_cmd", required=True)
    oplan = org_sub.add_parser(
        "plan",
        help="write a reviewable organize.csv plan from tags and [layout] templates (read-only)",
    )
    oplan.add_argument(
        "--store",
        default=None,
        help="Store name (default: highest-priority Master store with priority >= 100)",
    )
    oplan.add_argument(
        "--rules",
        type=Path,
        default=None,
        help="path to rules.toml (default: rules.toml next to catalog.db)",
    )
    oplan.add_argument(
        "--out",
        default="organize.csv",
        help="output CSV path (default: %(default)s)",
    )
    oplan.set_defaults(func=cmd_organize_plan)

    oapply = org_sub.add_parser(
        "apply",
        help="execute move and review actions from a reviewed organize.csv plan",
    )
    oapply.add_argument("plan", help="path to organize.csv")
    oapply.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and report planned moves without modifying files or the catalog",
    )
    oapply.add_argument(
        "--no-prune",
        action="store_true",
        help="do not remove empty directories left behind by moves",
    )
    oapply.set_defaults(func=cmd_organize_apply)

    oundo = org_sub.add_parser(
        "undo",
        help="reverse all completed moves from an organize run",
    )
    oundo.add_argument("run_id")
    oundo.add_argument(
        "--no-prune",
        action="store_true",
        help="do not remove empty directories left behind by undo",
    )
    oundo.set_defaults(func=cmd_organize_undo)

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
    a.add_argument("--force", action="store_true", help="ignore the free-space check")
    a.add_argument("--max-transfer", help="stop after this much, e.g. 700G (Google's daily limit is ~750G)")
    a.set_defaults(func=cmd_consolidate)

    a = sub.add_parser("restore", help="copy a store (cloud or local) onto a local drive and verify every file")
    a.add_argument("--from", dest="from_", required=True)
    a.add_argument("--to", required=True)
    a.add_argument("--subdir", help="folder on the drive to restore into (default: drive root)")
    a.add_argument("--only", help="restore only this folder of the Master, e.g. Photos")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--force", action="store_true", help="ignore the free-space check")
    a.add_argument("--max-transfer", help="stop after this much, e.g. 700G")
    a.set_defaults(func=cmd_restore)

    a = sub.add_parser("verify", help="re-check a drive (re-hash) or cloud store (re-list) against the catalog")
    a.add_argument("store")
    a.set_defaults(func=cmd_verify)

    t = sub.add_parser("tags", help="compute, edit, inspect, or transfer content-keyed tags")
    tags_sub = t.add_subparsers(dest="tags_cmd", required=True)

    tauto = tags_sub.add_parser(
        "auto",
        help="compute built-in automatic tags and apply rules.toml [tags.<facet>] rules",
    )
    tauto.add_argument(
        "--rules",
        type=Path,
        default=None,
        help="path to rules.toml (default: rules.toml next to catalog.db)",
    )
    tauto.set_defaults(func=cmd_tags_auto)

    tsug = tags_sub.add_parser(
        "suggest",
        help="mine frequent folder names and emit starter commented rules.toml entries",
    )
    tsug.add_argument(
        "--min-files",
        type=int,
        default=5,
        help="minimum number of copies or Known Paths in a folder (default: %(default)s)",
    )
    tsug.add_argument(
        "--rules",
        type=Path,
        default=None,
        help="existing rules.toml to skip covered folders (default: rules.toml next to catalog.db)",
    )
    tsug.add_argument(
        "--out",
        type=Path,
        default=None,
        help="write suggested rules to this path instead of stdout",
    )
    tsug.add_argument(
        "--force",
        action="store_true",
        help="allow overwriting an existing --out file",
    )
    tsug.set_defaults(func=cmd_tags_suggest)

    ta = tags_sub.add_parser("add", help="attach facet:value tags to files, a content key, or --where matches")
    ta.add_argument("items", nargs="+", metavar="[target] tag", help="target and facet:value tag(s) (omit target with --where)")
    ta.add_argument("--where", action="append", default=None, metavar="QUERY", help="select items matching a query (repeatable)")
    ta.add_argument("--dry-run", action="store_true", help="preview changes without modifying the catalog")
    ta.set_defaults(func=cmd_tags_add)

    tr = tags_sub.add_parser("remove", help="remove facet:value tags from files, a content key, or --where matches")
    tr.add_argument("items", nargs="+", metavar="[target] tag", help="target and facet:value tag(s) (omit target with --where)")
    tr.add_argument("--where", action="append", default=None, metavar="QUERY", help="select items matching a query (repeatable)")
    tr.add_argument("--dry-run", action="store_true", help="preview changes without modifying the catalog")
    tr.set_defaults(func=cmd_tags_remove)

    ts = tags_sub.add_parser("show", help="show copies, active tags, and historical Known Paths for files, a content key, or --where matches")
    ts.add_argument("target", nargs="?", default=None, help="<store>:<rel_path> or raw content key (<algo>:<digest>)")
    ts.add_argument("--where", action="append", default=None, metavar="QUERY", help="select items matching a query (repeatable)")
    ts.set_defaults(func=cmd_tags_show)

    tsum = tags_sub.add_parser("summary", help="show facet value counts and tagging coverage")
    tsum.add_argument("--facet", help="filter counts to a single facet")
    tsum.set_defaults(func=cmd_tags_summary)

    texp = tags_sub.add_parser("export", help="export tags, tombstones, and Known Paths to a portable JSONL file")
    texp.add_argument("out", help="output JSONL file path")
    texp.set_defaults(func=cmd_tags_export)

    timp = tags_sub.add_parser("import", help="import tags, tombstones, and Known Paths from a portable JSONL file")
    timp.add_argument("src", help="input JSONL file path")
    timp.add_argument("--dry-run", action="store_true", help="preview changes without modifying the catalog")
    timp.set_defaults(func=cmd_tags_import)

    f = sub.add_parser("find", help="search catalog items by tags, facets, or path text")
    f.add_argument("terms", nargs="*", metavar="term", help="facet:value, -facet:value, facet:*, -facet:*, or bare word")
    f.add_argument("--store", help="only include items with a copy on this store")
    f.add_argument("--json", dest="as_json", action="store_true", help="output results as JSON")
    f.set_defaults(func=cmd_find)
    return p


def _is_negated_query_term(token: str) -> bool:
    return token.startswith("-") and not token.startswith("--") and ":" in token


def _normalize_argv(argv: list[str]) -> list[str]:
    """Allow negated query terms like ``-kind:photo`` without requiring ``--``."""
    out: list[str] = []
    i = 0
    # 1. Combine ``--where -facet:value`` into ``--where=-facet:value``.
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            out.extend(argv[i:])
            return out
        if tok == "--where" and i + 1 < len(argv) and _is_negated_query_term(argv[i + 1]):
            out.append(f"--where={argv[i + 1]}")
            i += 2
            continue
        out.append(tok)
        i += 1

    # 2. For ``find``, move known options before ``--`` when negated query terms are present.
    cmd_idx: int | None = None
    j = 0
    while j < len(out):
        tok = out[j]
        if tok == "--catalog":
            j += 2
            continue
        if tok.startswith("--catalog=") or tok in ("-h", "--help", "--version"):
            j += 1
            continue
        cmd_idx = j
        break

    if cmd_idx is None or out[cmd_idx] != "find":
        return out

    tail = out[cmd_idx + 1 :]
    if "--" in tail or not any(_is_negated_query_term(t) for t in tail):
        return out

    opts: list[str] = []
    terms: list[str] = []
    k = 0
    while k < len(tail):
        tok = tail[k]
        if tok == "--store" and k + 1 < len(tail):
            opts.extend([tok, tail[k + 1]])
            k += 2
        elif tok.startswith("--store=") or tok in ("--json", "-h", "--help"):
            opts.append(tok)
            k += 1
        elif tok.startswith("-") and not _is_negated_query_term(tok):
            # Preserve unknown flags so argparse reports them normally.
            opts.append(tok)
            k += 1
        else:
            terms.append(tok)
            k += 1

    return [*out[: cmd_idx + 1], *opts, "--", *terms]


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(_normalize_argv(raw_argv))
    try:
        return args.func(args)
    except (
        KeyError,
        OSError,
        sqlite3.Error,
        ValueError,
        RuntimeError,
        UnsupportedOperation,
    ) as e:
        echo(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
