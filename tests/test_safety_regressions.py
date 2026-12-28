"""Failures found by the December 2026 audit: lost files, wrong undo, unsafe paths."""

from __future__ import annotations

import contextlib
import errno
import os
import random
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import write

from keepone.catalog import Catalog
from keepone.cli import main
from keepone.executor import apply_plan, export_cloud_deletes, purge_run, undo_run
from keepone.matching import find_groups
from keepone.organize import build_organize_plan, read_organize_plan, write_organize_plan
from keepone.organize_exec import apply_organize_plan, undo_organize_run
from keepone.planner import build_plan
from keepone.scanner import hash_store, scan_store
from keepone.stores.local import LocalDiskStore
from keepone.tags import auto_tag
from keepone.tags_auto import _extract_folder_date
from keepone.transfer import Transfer


@pytest.fixture
def lib(catalog: Catalog, tmp_path: Path) -> Path:
    root = tmp_path / "lib"
    root.mkdir()
    catalog.add_store("master", str(root), provider="ssd", priority=100)
    return root


def _scan(catalog: Catalog, name: str = "master") -> None:
    scan_store(catalog, catalog.store(name))
    hash_store(catalog, catalog.store(name), all_files=True)


def _ids(catalog: Catalog, name: str = "master") -> dict[str, int]:
    return {r["rel_path"]: r["id"] for r in catalog.files(catalog.store(name).id)}


def _move_rows(catalog: Catalog, moves: dict[str, str]) -> list[dict[str, object]]:
    ids = _ids(catalog)
    return [
        {"action": "move", "file_id": ids[s], "store": "master", "src_path": s, "dst_path": d,
         "rule": "", "reason": ""}
        for s, d in moves.items()
    ]


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and not p.is_symlink()
    }


def _is_case_insensitive(folder: Path) -> bool:
    write(folder, "CaseProbe", b"")
    found = (folder / "caseprobe").exists()
    (folder / "CaseProbe").unlink()
    return found


# --- organise: crash safety -------------------------------------------------------------


def test_apply_moves_onto_the_path_of_a_file_deleted_outside_keepone(catalog, lib):
    write(lib, "new.txt", b"new")
    write(lib, "Docs/a.txt", b"old")
    _scan(catalog)
    (lib / "Docs/a.txt").unlink()  # the catalog still has a row for this path
    res = apply_organize_plan(catalog, _move_rows(catalog, {"new.txt": "Docs/a.txt"}))
    assert res.moved == [("new.txt", "Docs/a.txt")]
    present = [r["rel_path"] for r in catalog.files(catalog.store("master").id)]
    assert present == ["Docs/a.txt"]
    assert undo_organize_run(catalog, res.run_id).restored == [("Docs/a.txt", "new.txt")]


def test_move_interrupted_before_the_catalog_update_can_still_be_undone(
    catalog, lib, monkeypatch
):
    write(lib, "a.txt", b"a")
    _scan(catalog)
    rows = _move_rows(catalog, {"a.txt": "Docs/a.txt"})

    def killed(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    run_ids: list[str] = []
    with monkeypatch.context() as m:
        m.setattr(Catalog, "settle_move", killed)
        with pytest.raises(KeyboardInterrupt):
            apply_organize_plan(catalog, rows, on_run=run_ids.append)
    assert _tree(lib) == {"Docs/a.txt": b"a"}

    res = undo_organize_run(catalog, run_ids[0])
    assert res.restored == [("Docs/a.txt", "a.txt")]
    assert _tree(lib) == {"a.txt": b"a"}
    assert list(_ids(catalog)) == ["a.txt"]


def test_undo_interrupted_before_the_catalog_update_is_settled_by_the_next_one(
    catalog, lib, monkeypatch
):
    write(lib, "a.txt", b"a")
    _scan(catalog)
    run_id = apply_organize_plan(catalog, _move_rows(catalog, {"a.txt": "Docs/a.txt"})).run_id

    def killed(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(Catalog, "settle_move", killed)
        with pytest.raises(KeyboardInterrupt):
            undo_organize_run(catalog, run_id)
    res = undo_organize_run(catalog, run_id)
    assert not res.conflicts and not res.failed
    assert _tree(lib) == {"a.txt": b"a"}
    assert list(_ids(catalog)) == ["a.txt"]


def test_failed_swap_puts_the_parked_file_back(catalog, lib, monkeypatch):
    write(lib, "a.txt", b"a")
    write(lib, "b.txt", b"b")
    _scan(catalog)
    rows = _move_rows(catalog, {"a.txt": "b.txt", "b.txt": "a.txt"})
    real_move = LocalDiskStore.move

    def flaky(self: LocalDiskStore, src: str, dst: str) -> str:
        if (src, dst) == ("b.txt", "a.txt"):
            raise PermissionError("locked")
        return real_move(self, src, dst)

    monkeypatch.setattr(LocalDiskStore, "move", flaky)
    res = apply_organize_plan(catalog, rows)
    assert res.moved == []
    assert {src for src, _ in [*res.failed, *res.skipped]} == {"a.txt", "b.txt"}
    assert _tree(lib) == {"a.txt": b"a", "b.txt": b"b"}
    assert sorted(_ids(catalog)) == ["a.txt", "b.txt"]


def test_undoing_an_older_run_first_never_moves_the_wrong_file(catalog, lib):
    write(lib, "a.txt", b"a")
    write(lib, "z.txt", b"z")
    _scan(catalog)
    first = apply_organize_plan(catalog, _move_rows(catalog, {"a.txt": "x/a.txt"})).run_id
    second = apply_organize_plan(
        catalog, _move_rows(catalog, {"x/a.txt": "y/a.txt", "z.txt": "x/a.txt"})
    ).run_id
    res = undo_organize_run(catalog, first)
    assert res.restored == [] and "later run" in res.conflicts[0][1]
    assert _tree(lib) == {"y/a.txt": b"a", "x/a.txt": b"z"}
    undo_organize_run(catalog, second)
    undo_organize_run(catalog, first)
    assert _tree(lib) == {"a.txt": b"a", "z.txt": b"z"}


def test_photo_and_sidecar_are_undone_together_or_not_at_all(catalog, lib):
    write(lib, "in/p.jpg", b"photo")
    write(lib, "in/p.xmp", b"xmp")
    _scan(catalog)
    rows = _move_rows(catalog, {"in/p.jpg": "out/p.jpg", "in/p.xmp": "out/p.xmp"})
    rows[1]["rule"], rows[1]["reason"] = "sidecar", "sidecar of in/p.jpg"
    run_id = apply_organize_plan(catalog, rows).run_id
    write(lib, "in/p.xmp", b"new edits")  # the Sidecar's old place is taken
    res = undo_organize_run(catalog, run_id)
    assert res.restored == [] and res.conflicts
    assert (lib / "out/p.jpg").exists() and (lib / "out/p.xmp").exists()


def test_photo_stays_when_its_sidecar_cannot_follow(catalog, lib):
    write(lib, "in/p.jpg", b"photo")
    write(lib, "in/p.xmp", b"xmp")
    _scan(catalog)
    rows = _move_rows(catalog, {"in/p.jpg": "out/p.jpg", "in/p.xmp": "out/p.xmp"})
    rows[1]["rule"], rows[1]["reason"] = "sidecar", "sidecar of in/p.jpg"
    write(lib, "out/p.xmp", b"someone else's")
    res = apply_organize_plan(catalog, rows)
    assert res.moved == [] and len(res.skipped) == 2
    assert (lib / "in/p.jpg").exists() and (lib / "in/p.xmp").exists()


def test_edited_plan_sending_a_photo_to_its_sidecars_path_terminates(catalog, lib):
    write(lib, "p.jpg", b"photo")
    write(lib, "p.xmp", b"xmp")
    _scan(catalog)
    rows = _move_rows(catalog, {"p.jpg": "p.xmp", "p.xmp": "q.xmp"})
    rows[1]["rule"], rows[1]["reason"] = "sidecar", "sidecar of p.jpg"
    apply_organize_plan(catalog, rows)
    assert sorted(_tree(lib).values()) == [b"photo", b"xmp"]


# --- organise: folders ------------------------------------------------------------------


def test_only_folders_this_run_emptied_are_removed(catalog, lib):
    write(lib, "in/a.txt", b"a")
    (lib / "My empty folder").mkdir()
    _scan(catalog)
    res = apply_organize_plan(catalog, _move_rows(catalog, {"in/a.txt": "out/a.txt"}))
    assert res.pruned_dirs == 1
    assert not (lib / "in").exists() and (lib / "My empty folder").is_dir()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_repository_still_works_after_organise_and_undo(catalog, lib):
    repo = lib / "stuff/proj"
    repo.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def git(where: Path, *args: str) -> str:
        cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args]
        return subprocess.run(
            cmd, cwd=where, env=env, check=True, capture_output=True, text=True
        ).stdout

    git(repo, "init", "-q")
    write(repo, "main.c", b"int main;")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "one")
    git(repo, "gc", "-q")  # packs refs, leaving .git/refs/heads empty
    _scan(catalog)

    plan = build_organize_plan(catalog)
    run_id = apply_organize_plan(catalog, [r.as_dict() for r in plan.rows]).run_id
    assert "one" in git(lib / "Code/proj", "log", "--oneline")
    assert not (lib / "stuff").exists()
    undo_organize_run(catalog, run_id)
    assert "one" in git(repo, "log", "--oneline")


# --- organise: planning -----------------------------------------------------------------


def _apply_plan_and_rescan(catalog: Catalog, rules: Path) -> None:
    plan = build_organize_plan(catalog, rules_path=rules)
    apply_organize_plan(catalog, [r.as_dict() for r in plan.rows])
    _scan(catalog)
    auto_tag(catalog, rules_path=rules)


def test_organising_twice_changes_nothing_the_second_time(catalog, lib, tmp_path):
    rules = tmp_path / "rules.toml"
    rules.write_text('[tags.school]\n"UCLA" = ["UCLA"]\n')
    write(lib, "ssd/Trip 2014-03/p.jpg", b"photo")
    write(lib, "ssd/UCLA/CS 31/hw.pdf", b"homework")
    write(lib, "ssd/tools/setup.exe", b"tool")
    write(lib, "ssd/proj/Makefile", b"all:")
    _scan(catalog)
    auto_tag(catalog, rules_path=rules)
    _apply_plan_and_rescan(catalog, rules)
    after_first = _tree(lib)
    again = build_organize_plan(catalog, rules_path=rules)
    assert [(r.src_path, r.dst_path) for r in again.rows if r.action == "move"] == []
    _apply_plan_and_rescan(catalog, rules)
    assert _tree(lib) == after_first


def test_sidecars_keep_matching_names_when_destinations_clash(catalog, lib, tmp_path):
    rules = tmp_path / "rules.toml"
    rules.write_text('[[override]]\nmatch = ["one", "two"]\nto = "All"\n')
    for d in ("one", "two"):
        write(lib, f"{d}/p.jpg", d.encode())
        write(lib, f"{d}/p.jpg.xmp", b"xmp " + d.encode())
    _scan(catalog)
    plan = build_organize_plan(catalog, rules_path=rules)
    dst = {r.src_path: r.dst_path for r in plan.rows}
    assert dst["one/p.jpg.xmp"] == dst["one/p.jpg"] + ".xmp"
    assert dst["two/p.jpg.xmp"] == dst["two/p.jpg"] + ".xmp"
    assert dst["one/p.jpg"] != dst["two/p.jpg"]


def test_marker_at_the_top_of_a_consolidated_drive_does_not_swallow_it(catalog, lib, tmp_path):
    catalog.add_store("ssd", str(tmp_path / "ssd"), provider="ssd")
    write(lib, "ssd/Makefile", b"all:")
    write(lib, "ssd/Pictures/2014-03-01.jpg", b"photo")
    _scan(catalog)
    auto_tag(catalog)
    dst = {r.src_path: r.dst_path for r in build_organize_plan(catalog).rows}
    assert dst["ssd/Pictures/2014-03-01.jpg"].startswith("Photos/2014/")


def test_unreadable_bundle_marker_goes_to_review(catalog, lib, monkeypatch):
    write(lib, "kit/.keepone-bundle", b"Archive/Kit\n")
    write(lib, "kit/a.bin", b"a")
    _scan(catalog)

    def denied(*_a: object, **_k: object) -> str:
        raise PermissionError("denied")

    monkeypatch.setattr(LocalDiskStore, "read_text", denied)
    rows = {r.src_path: r for r in build_organize_plan(catalog).rows}
    assert rows["kit/a.bin"].action == "review"
    assert "cannot read" in rows["kit/a.bin"].reason


def test_letter_case_only_differences(catalog, lib):
    if not _is_case_insensitive(lib):
        pytest.skip("needs a case-insensitive volume")
    write(lib, "code/app/Makefile", b"all:")
    write(lib, "notes.txt", b"n")
    _scan(catalog)
    rows = {r.src_path: r for r in build_organize_plan(catalog).rows}
    assert rows["code/app/Makefile"].action == "keep"
    res = apply_organize_plan(catalog, _move_rows(catalog, {"notes.txt": "NOTES.txt"}))
    assert res.moved == [("notes.txt", "NOTES.txt")]
    assert "NOTES.txt" in os.listdir(lib)


@pytest.mark.parametrize("dst", [".KeepOne/x.txt", ".KEEPONE-QUARANTINE/r/x.txt"])
def test_protected_folders_are_protected_in_any_letter_case(catalog, lib, dst):
    write(lib, "x.txt", b"x")
    _scan(catalog)
    res = apply_organize_plan(catalog, _move_rows(catalog, {"x.txt": dst}))
    assert res.moved == [] and "protected" in res.skipped[0][1]
    assert _tree(lib) == {"x.txt": b"x"}


def test_plan_survives_formula_like_names_and_an_excel_byte_order_mark(catalog, lib, tmp_path):
    names = ["=HYPERLINK(1).pdf", "+a.pdf", "-b.pdf", "@c.pdf", "'=d.pdf"]
    for n in names:
        write(lib, n, n.encode())
    _scan(catalog)
    out = tmp_path / "organize.csv"
    write_organize_plan(build_organize_plan(catalog), out)
    assert not any(
        cell[:1] in "=+-@" for line in out.read_text().splitlines()[1:]
        for cell in line.split(",") if cell
    )
    out.write_bytes(b"\xef\xbb\xbf" + out.read_bytes())
    assert {r["src_path"] for r in read_organize_plan(out)} == set(names)


# --- clean-up ---------------------------------------------------------------------------


@pytest.fixture
def cleaned(catalog: Catalog, tmp_path: Path) -> tuple[Path, str]:
    """A drive where ``b/dup.txt`` was quarantined; returns ``(root, run_id)``."""
    root = tmp_path / "ssd"
    write(root, "a/dup.txt", b"same bytes")
    write(root, "b/dup.txt", b"same bytes")
    catalog.add_store("ssd", str(root), provider="ssd")
    _scan(catalog, "ssd")
    rows = [{k: str(v) for k, v in r.as_dict().items()} for r in build_plan(find_groups(catalog))]
    run_id = apply_plan(catalog, rows).run_id
    assert run_id is not None and not (root / "b/dup.txt").exists()
    return root, run_id


def test_purge_never_follows_a_symlink_out_of_quarantine(catalog, cleaned, tmp_path):
    root, run_id = cleaned
    outside = tmp_path / "outside"
    quarantine = root / ".keepone-quarantine" / run_id
    shutil.move(str(quarantine), str(outside))
    quarantine.symlink_to(outside)
    victim = next(p for p in outside.rglob("dup.txt"))
    res = purge_run(catalog, run_id)
    assert res.deleted == [] and res.problems
    assert victim.exists()


def test_purge_keeps_the_last_copy(catalog, cleaned):
    root, run_id = cleaned
    (root / "a/dup.txt").unlink()
    res = purge_run(catalog, run_id)
    assert res.deleted == [] and "no other copy" in res.problems[0][1]
    assert undo_run(catalog, run_id).restored


def test_quarantine_interrupted_before_the_catalog_update_can_be_undone(
    catalog, tmp_path, monkeypatch
):
    root = tmp_path / "ssd"
    write(root, "a/dup.txt", b"same bytes")
    write(root, "b/dup.txt", b"same bytes")
    catalog.add_store("ssd", str(root), provider="ssd")
    _scan(catalog, "ssd")
    rows = [{k: str(v) for k, v in r.as_dict().items()} for r in build_plan(find_groups(catalog))]

    def killed(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(Catalog, "settle_quarantine", killed)
        with pytest.raises(KeyboardInterrupt):
            apply_plan(catalog, rows)
    assert not (root / "b/dup.txt").exists()
    run_id = catalog.db.execute("SELECT id FROM runs").fetchone()["id"]
    assert len(undo_run(catalog, run_id).restored) == 1
    assert (root / "b/dup.txt").read_bytes() == b"same bytes"


def test_undo_refuses_the_wrong_kind_of_run(catalog, lib, cleaned):
    write(lib, "a.txt", b"a")
    _scan(catalog)
    organize = apply_organize_plan(catalog, _move_rows(catalog, {"a.txt": "b.txt"})).run_id
    with pytest.raises(ValueError, match="organize undo"):
        undo_run(catalog, organize)
    with pytest.raises(ValueError, match="not an organize run"):
        undo_organize_run(catalog, cleaned[1])
    with pytest.raises(ValueError, match="unknown run"):
        undo_run(catalog, "nope")


def test_sidecars_are_never_proposed_for_removal(tmp_path, capsys):
    root = tmp_path / "ssd"
    for d in ("a", "b"):
        write(root, f"{d}/{d}.jpg", d.encode())
        write(root, f"{d}/{d}.xmp", b"<x:xmpmeta/>")  # untouched Sidecars are often identical
    db, plan = str(tmp_path / "c.db"), tmp_path / "plan.csv"
    for args in (
        ["add-store", "ssd", str(root), "--provider", "ssd"],
        ["scan", "ssd"],
        ["hash", "ssd", "--all"],
        ["plan", "--out", str(plan)],
    ):
        assert main(["--catalog", db, *args]) == 0
    assert "quarantine" not in plan.read_text().replace("keepone-quarantine", "")


def _cloud_pair(catalog: Catalog, name: str, digests: dict[str, str]) -> list[dict[str, str]]:
    a = catalog.add_store("keep", "keep:", provider="rclone", priority=5)
    b = catalog.add_store("lose", "lose:", provider="rclone")
    for store, rel in ((a, "kept.bin"), (b, name)):
        catalog.upsert_file(store.id, rel, 9, 1.0, hashes=digests)
    catalog.commit()
    rows = build_plan(find_groups(catalog), include_cloud=True)
    return [{k: str(v) for k, v in r.as_dict().items()} for r in rows]


def test_cloud_delete_list_refuses_a_name_that_adds_lines(catalog, tmp_path):
    rows = _cloud_pair(catalog, "x\nphotos/keep-me.jpg", {"md5": "a" * 32})
    lists, skipped = export_cloud_deletes(catalog, rows, tmp_path / "lists")
    assert lists == [] and "line break" in skipped[0][1]


def test_quickxor_alone_never_proposes_a_cloud_deletion(catalog):
    rows = _cloud_pair(catalog, "x.bin", {"quickxor": "a" * 40})
    assert {r["action"] for r in rows} <= {"keep"}


# --- copying ----------------------------------------------------------------------------


def test_copy_never_writes_through_a_planted_partial_file(catalog, lib, tmp_path):
    src = tmp_path / "ssd"
    write(src, "a.txt", b"payload")
    catalog.add_store("ssd", str(src), provider="ssd")
    _scan(catalog, "ssd")
    precious = write(tmp_path, "precious.txt", b"precious")
    (lib / "ssd").mkdir()
    for name in ("a.txt.keepone-partial", ".a.txt.keepone-partial"):
        (lib / "ssd" / name).symlink_to(precious)
    res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("master"))
    assert not res.failed
    assert (lib / "ssd/a.txt").read_bytes() == b"payload"
    assert precious.read_bytes() == b"precious"


def test_copy_never_leaves_the_destination_drive(catalog, lib, tmp_path):
    src, outside = tmp_path / "ssd", tmp_path / "outside"
    write(src, "a.txt", b"payload")
    outside.mkdir()
    catalog.add_store("ssd", str(src), provider="ssd")
    _scan(catalog, "ssd")
    (lib / "ssd").symlink_to(outside)
    res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("master"))
    assert res.failed and list(outside.iterdir()) == []


# --- scanning, catalog, output ----------------------------------------------------------


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs folder permissions")
def test_unreadable_folder_does_not_mark_its_files_missing(catalog, lib):
    write(lib, "locked/a.txt", b"a")
    _scan(catalog)
    (lib / "locked").chmod(0)
    try:
        stats = scan_store(catalog, catalog.store("master"))
    finally:
        (lib / "locked").chmod(0o700)
    assert stats.errors
    assert list(_ids(catalog)) == ["locked/a.txt"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_new_catalog_is_private(tmp_path):
    path = tmp_path / "new" / "catalog.db"
    with Catalog(path):
        pass
    assert path.stat().st_mode & 0o077 == 0
    assert path.parent.stat().st_mode & 0o077 == 0


def test_verify_reports_a_missing_local_file_as_a_problem(tmp_path, capsys):
    root, db = tmp_path / "ssd", str(tmp_path / "c.db")
    write(root, "a.txt", b"a")
    main(["--catalog", db, "add-store", "ssd", str(root), "--provider", "ssd"])
    main(["--catalog", db, "scan", "ssd"])
    main(["--catalog", db, "hash", "ssd", "--all"])
    assert main(["--catalog", db, "verify", "ssd"]) == 0
    (root / "a.txt").unlink()
    assert main(["--catalog", db, "verify", "ssd"]) == 2


def test_file_names_cannot_send_terminal_escapes(tmp_path, capsys):
    root, db = tmp_path / "ssd", str(tmp_path / "c.db")
    write(root, "a\x1b[2Jb\u202e.txt", b"a")
    main(["--catalog", db, "add-store", "ssd", str(root), "--provider", "ssd"])
    main(["--catalog", db, "scan", "ssd"])
    main(["--catalog", db, "hash", "ssd", "--all"])
    (root / "a\x1b[2Jb\u202e.txt").unlink()
    main(["--catalog", db, "verify", "ssd"])
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\u202e" not in out and "\\x1b[2Jb" in out


def test_database_errors_are_reported_without_a_traceback(tmp_path, capsys):
    db = str(tmp_path / "c.db")
    add = ["--catalog", db, "add-store", "ssd", str(tmp_path), "--provider", "ssd"]
    assert main(add) == 0
    assert main(add) != 0
    assert "error:" in capsys.readouterr().err
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM stores").fetchone()[0] == 1


# --- found by the independent review of the first fixes ---------------------------------


def _failing_move(monkeypatch, should_fail, *, after: bool = False) -> None:
    real = LocalDiskStore.move

    def move(self: LocalDiskStore, src: str, dst: str) -> str:
        if should_fail(src, dst):
            if after:
                real(self, src, dst)
            raise OSError(errno.EIO, "I/O error")
        return real(self, src, dst)

    monkeypatch.setattr(LocalDiskStore, "move", move)


def _photo_rows(catalog: Catalog, moves: dict[str, str]) -> list[dict[str, object]]:
    ids = _ids(catalog)
    rows = _move_rows(catalog, moves)
    for r in rows:
        src = str(r["src_path"])
        if src.endswith(".xmp") and src[:-4] in ids:
            r["rule"], r["reason"] = "sidecar", f"sidecar of {src[:-4]}"
    return rows


PAIR = {"p/a.jpg": "n/a.jpg", "p/a.jpg.xmp": "n/a.jpg.xmp"}


@pytest.fixture
def photo(catalog: Catalog, lib: Path) -> dict[str, bytes]:
    write(lib, "p/a.jpg", b"photo")
    write(lib, "p/a.jpg.xmp", b"edits")
    _scan(catalog)
    return _tree(lib)


@pytest.mark.parametrize("bad", [".jpg", ".xmp"])
def test_io_error_never_separates_photo_and_sidecar(catalog, lib, photo, monkeypatch, bad):
    with monkeypatch.context() as m:
        _failing_move(m, lambda src, dst: src.endswith(bad) and dst.startswith("n/"))
        res = apply_organize_plan(catalog, _photo_rows(catalog, PAIR))
    assert _tree(lib) == photo and set(_ids(catalog)) == set(photo)
    assert res.moved == [] and res.failed

    run_id = apply_organize_plan(catalog, _photo_rows(catalog, PAIR)).run_id
    moved = _tree(lib)
    assert set(moved) == set(PAIR.values())
    with monkeypatch.context() as m:
        _failing_move(m, lambda src, dst: src.endswith(bad) and dst.startswith("p/"))
        undo = undo_organize_run(catalog, run_id)
    assert _tree(lib) == moved and undo.restored == [] and undo.failed
    assert {e["status"] for e in catalog.journal_entries(run_id)} == {"done"}
    assert len(undo_organize_run(catalog, run_id).restored) == 2
    assert _tree(lib) == photo


def test_undo_blocks_everything_waiting_for_a_blocked_file(catalog, lib, photo):
    write(lib, "q/b.jpg", b"other")
    _scan(catalog)
    run_id = apply_organize_plan(
        catalog, _photo_rows(catalog, {**PAIR, "q/b.jpg": "p/a.jpg"})
    ).run_id
    write(lib, "q/b.jpg", b"new file in the way")
    before = _tree(lib)
    res = undo_organize_run(catalog, run_id)
    assert res.restored == [] and len(res.conflicts) == 2
    assert _tree(lib) == before


@pytest.mark.parametrize("undoing", [False, True])
def test_move_with_unknown_outcome_is_settled_later(catalog, lib, monkeypatch, undoing):
    """The provider moved the file, reported an error, and then the connection dropped."""
    write(lib, "a", b"a")
    _scan(catalog)
    rows = _move_rows(catalog, {"a": "d/a"})

    def offline(*_a: object) -> bool:
        raise OSError(errno.EIO, "connection lost")

    runs: list[str] = []
    if undoing:
        apply_organize_plan(catalog, rows, on_run=runs.append)
    real_exists = LocalDiskStore.exists
    with monkeypatch.context() as m:
        _failing_move(m, lambda *_: True, after=True)
        moving = LocalDiskStore.move

        def move(self: LocalDiskStore, src: str, dst: str) -> str:
            try:
                return moving(self, src, dst)
            finally:
                m.setattr(LocalDiskStore, "exists", offline)

        m.setattr(LocalDiskStore, "move", move)
        res = (
            undo_organize_run(catalog, runs[0])
            if undoing
            else apply_organize_plan(catalog, rows, on_run=runs.append)
        )
    assert LocalDiskStore.exists is real_exists
    assert "the next apply or undo will check" in res.failed[0][1]
    undo_organize_run(catalog, runs[0])
    assert _tree(lib) == {"a": b"a"} and list(_ids(catalog)) == ["a"]


def test_move_reported_as_failed_but_done_is_recorded(catalog, lib, monkeypatch):
    write(lib, "a", b"a")
    _scan(catalog)
    with monkeypatch.context() as m:
        _failing_move(m, lambda *_: True, after=True)
        res = apply_organize_plan(catalog, _move_rows(catalog, {"a": "d/a"}))
    assert res.moved == [("a", "d/a")] and list(_ids(catalog)) == ["d/a"]


def test_entry_that_cannot_be_settled_does_not_block_other_stores(catalog, lib, tmp_path):
    write(lib, "a", b"a")
    _scan(catalog)
    stuck = catalog.new_run("organize")
    catalog.journal(stuck, "move", "a", "pending", file_id=_ids(catalog)["a"], dest_path="n/a")
    (tmp_path / "elsewhere").mkdir()
    (lib / "n").symlink_to(tmp_path / "elsewhere")

    other = tmp_path / "other"
    write(other, "z", b"z")
    catalog.add_store("other", str(other), provider="ssd")
    _scan(catalog, "other")
    row = {"action": "move", "file_id": _ids(catalog, "other")["z"], "store": "other",
           "src_path": "z", "dst_path": "w", "rule": "", "reason": ""}
    res = apply_organize_plan(catalog, [row])
    assert res.moved == [("z", "w")] and stuck in res.warnings[0]
    assert undo_organize_run(catalog, res.run_id).restored == [("w", "z")]
    assert [e["status"] for e in catalog.journal_entries(stuck)] == ["pending"]


def test_parked_file_of_a_killed_swap_is_moved_back(catalog, lib, monkeypatch, tmp_path):
    write(lib, "p/a.jpg", b"a")
    write(lib, "p/b.jpg", b"b")
    _scan(catalog)
    before = _tree(lib)
    rows = _move_rows(catalog, {"p/a.jpg": "p/b.jpg", "p/b.jpg": "p/a.jpg"})
    real, calls = LocalDiskStore.move, []

    def move(self: LocalDiskStore, src: str, dst: str) -> str:
        calls.append(src)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(self, src, dst)

    with monkeypatch.context() as m:
        m.setattr(LocalDiskStore, "move", move)
        with pytest.raises(KeyboardInterrupt):
            apply_organize_plan(catalog, rows)
    parked = [r for r in build_organize_plan(catalog, store_name="master").rows
              if "__keepone_tmp_" in r.src_path]
    assert len(parked) == 1 and parked[0].action == "skip"
    apply_organize_plan(catalog, [])
    assert _tree(lib) == before and set(_ids(catalog)) == set(before)


def test_git_folders_stay_when_they_could_not_be_copied(catalog, lib, monkeypatch):
    write(lib, "g/.git/HEAD", b"ref: refs/heads/main")
    (lib / "g/.git/refs/heads").mkdir(parents=True)
    _scan(catalog)

    def full(*_a: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(LocalDiskStore, "carry_empty_dirs", full)
    res = apply_organize_plan(catalog, _move_rows(catalog, {"g/.git/HEAD": "Code/g/.git/HEAD"}))
    assert res.warnings and (lib / "g/.git/refs/heads").is_dir()


def test_deleted_copy_is_noticed_although_another_folder_is_unreadable(catalog, lib, tmp_path):
    src = tmp_path / "ssd"
    write(src, "a", b"content")
    catalog.add_store("ssd", str(src), provider="ssd")
    _scan(catalog, "ssd")
    write(lib, "ssd/a", b"content")
    write(lib, "locked/x", b"x")
    _scan(catalog)
    (lib / "ssd/a").unlink()
    (lib / "locked").chmod(0)
    try:
        res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("master"))
    finally:
        (lib / "locked").chmod(0o755)
    assert res.already_present == 0 and any("could not read" in w for w in res.warnings)
    assert (lib / res.verified[0]).read_bytes() == b"content"


@pytest.mark.parametrize("other", ["damaged", "cloud-gone", "cloud-changed", "cloud"])
def test_purge_looks_at_the_other_copy_itself(catalog, cleaned, tmp_path, fake_rclone, other):
    root, run_id = cleaned
    if other == "damaged":
        (root / "a/dup.txt").write_bytes(b"SAME BYTES")
    else:
        (root / "a/dup.txt").unlink()
        copy = write(tmp_path / "cloud", "dup.txt", b"same bytes")
        catalog.add_store("c", str(tmp_path / "cloud"), provider="gdrive")
        scan_store(catalog, catalog.store("c"))
        assert next(iter(catalog.files(catalog.store("c").id)))["sha256"]
        if other == "cloud-gone":
            copy.unlink()
        elif other == "cloud-changed":
            copy.write_bytes(b"SAME BYTES")
    res = purge_run(catalog, run_id)
    if other == "cloud":
        assert len(res.deleted) == 1 and not res.problems
    else:
        assert res.deleted == [] and "no other copy" in res.problems[0][1]


def test_purge_names_files_of_an_interrupted_run(catalog, cleaned):
    _, run_id = cleaned
    catalog.db.execute("UPDATE journal SET status = 'pending' WHERE run_id = ?", (run_id,))
    res = purge_run(catalog, run_id)
    assert res.deleted == [] and "stopped halfway" in res.problems[0][1]


def test_one_unreadable_folder_does_not_stop_undo(catalog, tmp_path):
    root = tmp_path / "ssd"
    for name, data in (("k1", b"one"), ("k2", b"three"), ("z/s/d1", b"one"), ("y/d2", b"three")):
        write(root, name, data)
    catalog.add_store("ssd", str(root), provider="ssd")
    _scan(catalog, "ssd")
    rows = [{k: str(v) for k, v in r.as_dict().items()} for r in build_plan(find_groups(catalog))]
    run_id = apply_plan(catalog, rows).run_id
    (root / "z").chmod(0)
    try:
        res = undo_run(catalog, run_id)
    finally:
        (root / "z").chmod(0o755)
    assert len(res.restored) == 1 and (root / "y/d2").exists()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("Photos/2014/2014-07 Tahoe/a.jpg", (2014, 7)),
        ("School/2010-11/a.jpg", (2010, None)),  # a school year
    ],
)
def test_only_the_organisers_own_folders_give_a_month(path, expected):
    assert _extract_folder_date(path, 2026) == expected


# --- found by the second review: several failures in a row ------------------------------


class _Flaky:
    """Makes moves and existence checks fail at random, before or after they happen."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
        self.rng = random.Random(seed)
        self.on = False
        real_move, real_exists = LocalDiskStore.move, LocalDiskStore.exists

        def move(store: LocalDiskStore, src: str, dst: str) -> str:
            self._maybe_fail(0.1)
            done = real_move(store, src, dst)
            self._maybe_fail(0.1)
            return done

        def exists(store: LocalDiskStore, rel: str) -> bool:
            self._maybe_fail(0.1, kill=False)
            return real_exists(store, rel)

        monkeypatch.setattr(LocalDiskStore, "move", move)
        monkeypatch.setattr(LocalDiskStore, "exists", exists)

    def _maybe_fail(self, p: float, *, kill: bool = True) -> None:
        if self.on and kill and self.rng.random() < p / 3:
            raise KeyboardInterrupt
        if self.on and self.rng.random() < p:
            raise OSError(errno.EIO, "I/O error")


@pytest.mark.parametrize("seed", range(40))
def test_random_failures_never_mix_up_files(catalog, lib, monkeypatch, seed):
    """Swaps, chains and Sidecars; every call may fail. Undo must still find everything."""
    rng = random.Random(seed)
    names = [f"{d}/{i}.jpg" for i, d in enumerate("abca")]
    targets = rng.choice([names[1:] + names[:1], [*names[1:], "new/9.jpg"], names[::-1]])
    moves = dict(zip(names, targets, strict=True))
    for n in names:
        write(lib, n, f"photo {n}".encode())
        write(lib, f"{n}.xmp", f"edits {n}".encode())
    _scan(catalog)
    original = _tree(lib)
    rows = _photo_rows(catalog, {**moves, **{f"{a}.xmp": f"{b}.xmp" for a, b in moves.items()}})

    flaky = _Flaky(monkeypatch, seed)
    runs: list[str] = []
    for step in (
        lambda: apply_organize_plan(catalog, rows, on_run=runs.append),
        lambda: undo_organize_run(catalog, runs[0]),
    ):
        flaky.on = True
        with contextlib.suppress(KeyboardInterrupt):
            step()
        flaky.on = False
        catalog.db.rollback()
        assert sorted(_tree(lib).values()) == sorted(original.values())
    for _ in range(3):
        undo_organize_run(catalog, runs[0])
    assert _tree(lib) == original
    assert set(_ids(catalog)) == set(original)


def test_no_file_moves_to_a_place_that_an_unsettled_move_may_hold(catalog, lib, monkeypatch):
    write(lib, "a/1.jpg", b"one")
    write(lib, "b/2.jpg", b"two")
    _scan(catalog)
    rows = _move_rows(catalog, {"a/1.jpg": "new/1.jpg", "b/2.jpg": "a/1.jpg"})
    real_move, real_exists, state = LocalDiskStore.move, LocalDiskStore.exists, {"down": False}

    def move(store: LocalDiskStore, src: str, dst: str) -> str:
        done = real_move(store, src, dst)
        if dst == "new/1.jpg":
            state["down"] = True
            raise OSError(errno.EIO, "connection lost")
        return done

    def exists(store: LocalDiskStore, rel: str) -> bool:
        if state.pop("down", False):
            raise OSError(errno.EIO, "connection lost")
        return real_exists(store, rel)

    with monkeypatch.context() as m:
        m.setattr(LocalDiskStore, "move", move)
        m.setattr(LocalDiskStore, "exists", exists)
        res = apply_organize_plan(catalog, rows)
    assert res.moved == [] and len(res.failed) == 2
    assert _tree(lib) == {"new/1.jpg": b"one", "b/2.jpg": b"two"}
    undo_organize_run(catalog, res.run_id)
    assert _tree(lib) == {"a/1.jpg": b"one", "b/2.jpg": b"two"}


def test_unreadable_folder_is_not_taken_for_an_empty_one(catalog, lib, monkeypatch):
    write(lib, "a", b"a")
    _scan(catalog)

    def killed(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    runs: list[str] = []
    with monkeypatch.context() as m:
        m.setattr(Catalog, "settle_move", killed)
        with pytest.raises(KeyboardInterrupt):
            apply_organize_plan(catalog, _move_rows(catalog, {"a": "d/a"}), on_run=runs.append)
    (lib / "d").chmod(0)
    try:
        assert apply_organize_plan(catalog, []).warnings
    finally:
        (lib / "d").chmod(0o755)
    undo_organize_run(catalog, runs[0])
    assert _tree(lib) == {"a": b"a"}


def test_unsettled_move_of_a_file_that_was_deleted_is_closed_after_a_scan(catalog, lib):
    write(lib, "a", b"a")
    _scan(catalog)
    run_id = catalog.new_run("organize")
    catalog.journal(run_id, "move", "a", "pending", file_id=_ids(catalog)["a"], dest_path="d/a")
    (lib / "a").unlink()
    assert "scan the Store" in apply_organize_plan(catalog, []).warnings[0]
    _scan(catalog)
    assert not apply_organize_plan(catalog, []).warnings


def test_purge_ignores_copies_inside_a_quarantine_added_as_a_store(catalog, cleaned):
    root, run_id = cleaned
    (root / "a/dup.txt").unlink()
    catalog.add_store("odd", str(root / ".keepone-quarantine"), provider="ssd")
    _scan(catalog, "odd")
    assert purge_run(catalog, run_id).deleted == []


def test_consolidate_goes_on_past_an_unreadable_destination_folder(catalog, lib, tmp_path):
    src = tmp_path / "ssd"
    write(src, "d/new", b"for the locked folder")
    write(src, "e/new", b"for another folder")
    catalog.add_store("ssd", str(src), provider="ssd")
    _scan(catalog, "ssd")
    (lib / "ssd/d").mkdir(parents=True)
    (lib / "ssd/d").chmod(0)
    try:
        res = Transfer(catalog).consolidate(catalog.store("ssd"), catalog.store("master"))
    finally:
        (lib / "ssd/d").chmod(0o755)
    assert res.verified == ["ssd/e/new"] and [p for p, _ in res.failed] == ["ssd/d/new"]


def test_two_runs_after_a_killed_swap_can_both_be_undone(catalog, lib, monkeypatch):
    write(lib, "a.jpg", b"one")
    write(lib, "b.jpg", b"two")
    _scan(catalog)
    original, runs = _tree(lib), []
    real = LocalDiskStore.move

    def move(store: LocalDiskStore, src: str, dst: str) -> str:
        if "__keepone_tmp_" in src:
            raise KeyboardInterrupt
        return real(store, src, dst)

    with monkeypatch.context() as m:
        m.setattr(LocalDiskStore, "move", move)
        with pytest.raises(KeyboardInterrupt):
            apply_organize_plan(
                catalog,
                _move_rows(catalog, {"a.jpg": "b.jpg", "b.jpg": "a.jpg"}),
                on_run=runs.append,
            )
    apply_organize_plan(
        catalog, _move_rows(catalog, {"a.jpg": "n/x.jpg"}), on_run=runs.append
    )
    for run_id in reversed(runs):
        assert not undo_organize_run(catalog, run_id).conflicts
    assert _tree(lib) == original


def test_unplugged_drive_with_an_unsettled_move_is_reported(catalog, lib):
    write(lib, "a", b"a")
    _scan(catalog)
    run_id = catalog.new_run("organize")
    catalog.journal(run_id, "move", "a", "pending", file_id=_ids(catalog)["a"], dest_path="d/a")
    lib.rename(lib.with_name("unplugged"))
    assert "not connected" in undo_organize_run(catalog, run_id).warnings[0]
