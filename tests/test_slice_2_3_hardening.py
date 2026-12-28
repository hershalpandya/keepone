"""Regression tests for the Slice 2.3 hardening pass (docs/audits/2026-12-slice-2-3.md)."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import lsjson, record_rclone_calls, write

from keepone.catalog import Catalog
from keepone.cli import main
from keepone.cloud import duplicate_path_message, import_entries
from keepone.executor import apply_plan, purge_run
from keepone.matching import find_groups
from keepone.organize_exec import apply_organize_plan, undo_organize_run
from keepone.planner import build_plan
from keepone.scanner import hash_store, scan_store
from keepone.stores.base import EmptyDirError, is_protected_path
from keepone.stores.cloud import GoogleDriveStore, OneDriveStore
from keepone.stores.local import SSDStore
from keepone.transfer import Transfer


def _seed(catalog: Catalog, store_id: int, root: Path, rel: str, data: bytes) -> int:
    write(root, rel, data)
    catalog.upsert_file(
        store_id,
        rel,
        len(data),
        1_700_000_000.0,
        hashes={"sha256": hashlib.sha256(data).hexdigest()},
    )
    catalog.commit()
    return int(
        catalog.db.execute(
            "SELECT id FROM files WHERE store_id = ? AND rel_path = ?", (store_id, rel)
        ).fetchone()["id"]
    )


def _plan_row(action: str, file_id: int, store_name: str, src: str, dst: str) -> dict[str, str]:
    return {
        "action": action,
        "file_id": str(file_id),
        "store": store_name,
        "src_path": src,
        "dst_path": dst,
        "rule": "test",
        "reason": "test",
    }


# --- A1 S1 B1 D1: purge_run() loads cloud duplicate paths via batch_listing() ----------


def test_purge_refuses_to_delete_when_only_cloud_keeper_is_duplicate(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    ssd1 = tmp_path / "ssd1"
    ssd2 = tmp_path / "ssd2"
    gd = tmp_path / "gd"
    payload = b"irreplaceable photo bytes"
    write(ssd1, "b/photo.jpg", payload)
    write(ssd2, "a/photo.jpg", payload)
    write(gd, "photo.jpg", payload)
    (gd / ".fake-rclone-duplicates").write_text("photo.jpg\n")

    s1 = catalog.add_store("ssd1", str(ssd1), provider="ssd", priority=10)
    s2 = catalog.add_store("ssd2", str(ssd2), provider="ssd", priority=20)
    sg = catalog.add_store("gd", str(gd), provider="gdrive", priority=100)
    scan_store(catalog, s1)
    hash_store(catalog, s1, all_files=True)
    scan_store(catalog, s2)
    hash_store(catalog, s2, all_files=True)
    scan_store(catalog, sg)

    plan_rows = [
        {k: str(v) for k, v in r.as_dict().items()}
        for r in build_plan(find_groups(catalog))
    ]
    applied = apply_plan(catalog, plan_rows)
    assert applied.run_id is not None
    assert len(applied.done) == 1
    q_path = ssd1 / ".keepone-quarantine" / applied.run_id / "b/photo.jpg"
    assert q_path.is_file()

    # Now ssd2 is gone; the only remaining copy in the catalog is the duplicate Drive path.
    ssd2.rename(tmp_path / "ssd2-offline")
    purged = purge_run(catalog, applied.run_id)
    assert purged.deleted == []
    assert purged.problems
    assert q_path.is_file()


# --- A2 S2 B3: rc=1 stderr substrings must not corrupt _BatchSnapshot or split Sidecars -


def test_move_with_snapshot_rc1_missing_substring_verifies_live_before_evicting(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    root.mkdir()
    store_rec = catalog.add_store("gd", str(root), provider="gdrive", priority=100)
    id_a = _seed(catalog, store_rec.id, root, "a.txt", b"KEEP-A")
    id_b = _seed(catalog, store_rec.id, root, "b.txt", b"NEW-B")

    prev_run = subprocess.run

    def fail_a_with_not_found_rc1(args: Any, *pos: Any, **kw: Any) -> Any:
        if (
            isinstance(args, (list, tuple))
            and len(args) >= 2
            and args[0] == "rclone"
            and args[1] == "moveto"
            and str(args[2]).endswith("/a.txt")
        ):
            return subprocess.CompletedProcess(
                args, 1, "", "destination parent folder not found"
            )
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", fail_a_with_not_found_rc1)

    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_a, "gd", "a.txt", "sub/a.txt"),
            _plan_row("move", id_b, "gd", "b.txt", "a.txt"),
        ],
        prune=False,
    )
    assert (root / "a.txt").read_bytes() == b"KEEP-A"
    assert ("b.txt", "destination already exists") in res.skipped
    assert any(p == "a.txt" for p, _ in res.failed)


def test_move_with_snapshot_rc1_missing_substring_does_not_split_sidecar(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    root.mkdir()
    store_rec = catalog.add_store("gd", str(root), provider="gdrive", priority=100)
    id_img = _seed(catalog, store_rec.id, root, "img.jpg", b"photo-bytes")
    id_xmp = _seed(catalog, store_rec.id, root, "img.jpg.xmp", b"xmp-bytes")

    prev_run = subprocess.run

    def fail_xmp_rc1(args: Any, *pos: Any, **kw: Any) -> Any:
        if (
            isinstance(args, (list, tuple))
            and len(args) >= 2
            and args[0] == "rclone"
            and args[1] == "moveto"
            and str(args[2]).endswith("/img.jpg.xmp")
        ):
            return subprocess.CompletedProcess(args, 1, "", "token file not found")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", fail_xmp_rc1)

    sidecar_row = _plan_row("move", id_xmp, "gd", "img.jpg.xmp", "Photos/img.jpg.xmp")
    sidecar_row["rule"] = "sidecar"
    sidecar_row["reason"] = "sidecar of img.jpg"
    res = apply_organize_plan(
        catalog,
        [_plan_row("move", id_img, "gd", "img.jpg", "Photos/img.jpg"), sidecar_row],
        prune=False,
    )
    # Photo and Sidecar stay together at root (either rolled back or never split).
    assert (root / "img.jpg").is_file()
    assert (root / "img.jpg.xmp").is_file()
    assert not (root / "Photos/img.jpg").exists()
    assert res.failed


def test_read_text_rc1_not_found_substring_checks_live_before_missing(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    name = "notes - file not found.txt"
    write(root, name, b"hello")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    prev_run = subprocess.run

    def fail_cat_rc1(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and len(args) >= 2 and args[1] == "cat":
            return subprocess.CompletedProcess(args, 1, b"", b"HTTP 500: file not found")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", fail_cat_rc1)
    with pytest.raises(RuntimeError, match="rclone cat failed"):
        store.read_text(name)


def test_walk_lsjson_rc1_not_found_substring_raises_runtime_error(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    root.mkdir()
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))

    class _Rc1Popen:
        def __init__(self, args: Any, *, stderr: Any = None, **_kw: Any) -> None:
            del args
            self.stdout = io.StringIO("[]\n")
            if stderr is not None:
                stderr.write("token not found\n")
                stderr.flush()
            self.returncode = 1

        def wait(self) -> int:
            return 1

    fake_rclone.setattr(subprocess, "Popen", _Rc1Popen)
    with pytest.raises(RuntimeError, match="token not found"), store.batch_listing():
        pass


# --- S3: prune_empty_dirs validation and is_protected_path traversal -------------------


def test_is_protected_path_treats_parent_traversal_and_dot_segments_as_protected() -> None:
    assert is_protected_path("a/../.keepone") is True
    assert is_protected_path("../outside") is True
    assert is_protected_path("./.keepone/config") is True
    assert is_protected_path("photos/2020") is False


def test_cloud_prune_empty_dirs_refuses_traversal_and_protected_paths(
    tmp_path: Path, fake_rclone
) -> None:
    parent = tmp_path / "wrap"
    remote = parent / "remote"
    outside = parent / "outside"
    keepone_dir = remote / ".keepone"
    remote.mkdir(parents=True)
    outside.mkdir()
    keepone_dir.mkdir()

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(remote))
    removed = store.prune_empty_dirs(["../outside"], moved_trees=["a/../.keepone"])
    assert removed == 0
    assert outside.is_dir()
    assert keepone_dir.is_dir()


# --- B2 S7: carry_empty_dirs updates _BatchSnapshot, rejects POSIX backslash, ancestor -


def test_carry_empty_dirs_updates_active_snapshot_and_blocks_nesting(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    root.mkdir()
    store_rec = catalog.add_store("gd", str(root), provider="gdrive", priority=100)
    id_head = _seed(catalog, store_rec.id, root, "ssd/repo/.git/HEAD", b"ref: refs/heads/main\n")
    (root / "ssd/repo/.git/refs/heads").mkdir(parents=True)
    id_other = _seed(catalog, store_rec.id, root, "ssd/z_other.txt", b"payload")

    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_head, "gd", "ssd/repo/.git/HEAD", "Code/repo/.git/HEAD"),
            _plan_row("move", id_other, "gd", "ssd/z_other.txt", "Code/repo/.git/refs/heads"),
        ],
        prune=False,
    )
    assert (root / "Code/repo/.git/refs/heads").is_dir()
    assert not (root / "Code/repo/.git/refs/heads/z_other.txt").exists()
    assert any(p == "ssd/z_other.txt" for p, _ in res.skipped + res.failed)


def test_batch_snapshot_refuses_move_under_existing_file_ancestor(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    write(root, "blocker", b"i am a file")
    write(root, "src.txt", b"move me")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    calls = record_rclone_calls(fake_rclone)
    with store.batch_listing(), pytest.raises(FileExistsError):
        store.move("src.txt", "blocker/child.txt")
    assert [c for c in calls if c and c[0] == "moveto"] == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash directory test")
def test_cloud_carry_empty_dirs_rejects_posix_backslash_dirname(
    tmp_path: Path, fake_rclone
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "proj" / "a\\b").mkdir(parents=True)
    dst.mkdir()
    src_store = SSDStore(id=1, name="src", provider="ssd", root=str(src))
    dst_store = GoogleDriveStore(id=2, name="dst", provider="gdrive", root=str(dst))
    with pytest.raises(EmptyDirError, match="backslash"):
        dst_store.carry_empty_dirs("proj", "out", src_store=src_store)
    assert not (dst / "out/a/b").exists()


# --- S6: _stat_path fails closed on rc=0 with empty or null stdout ---------------------


@pytest.mark.parametrize("payload", ["", "   \n", "null\n"])
def test_stat_path_fails_closed_on_empty_or_null_with_rc0(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch, payload: str
) -> None:
    root = tmp_path / "gd"
    write(root, "src.txt", b"new")
    write(root, "dst.txt", b"old")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    prev_run = subprocess.run

    def null_stat(args: Any, *pos: Any, **kw: Any) -> Any:
        if (
            isinstance(args, (list, tuple))
            and "lsjson" in args
            and "--stat" in args
            and str(args[-1]).endswith("/dst.txt")
        ):
            return subprocess.CompletedProcess(args, 0, payload, "")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", null_stat)
    with pytest.raises(RuntimeError, match="no entry"):
        store.exists("dst.txt")
    with pytest.raises(RuntimeError, match="no entry"):
        store.move("src.txt", "dst.txt")
    assert (root / "dst.txt").read_bytes() == b"old"


# --- A3: cloud -> local consolidation carries empty dirs -------------------------------


def test_consolidate_cloud_to_local_carries_empty_dirs(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    cloud_root = tmp_path / "gd"
    local_root = tmp_path / "ssd"
    write(cloud_root, "repo/.git/HEAD", b"ref: refs/heads/main\n")
    write(cloud_root, "repo/README.md", b"# Repo\n")
    (cloud_root / "repo/.git/refs/heads").mkdir(parents=True)
    (cloud_root / "repo/.git/refs/tags").mkdir(parents=True)
    local_root.mkdir()

    src = catalog.add_store("gd", str(cloud_root), provider="gdrive")
    dst = catalog.add_store("ssd", str(local_root), provider="ssd")
    scan_store(catalog, src)

    res = Transfer(catalog).consolidate(src, dst)
    assert res.complete is True
    assert not res.failed
    assert (local_root / "gd/repo/.git/HEAD").is_file()
    assert (local_root / "gd/repo/.git/refs/heads").is_dir()
    assert (local_root / "gd/repo/.git/refs/tags").is_dir()


# --- A4 B4: restore() and consolidate() handle source duplicate paths ------------------


def test_restore_warns_and_fails_duplicate_cloud_source_files(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    gd_root = tmp_path / "gd"
    local_root = tmp_path / "ssd"
    write(gd_root, "dup.txt", b"first")
    write(gd_root, "ok.txt", b"clean")
    (gd_root / ".fake-rclone-duplicates").write_text("dup.txt\n")
    local_root.mkdir()

    src = catalog.add_store("gd", str(gd_root), provider="gdrive")
    dst = catalog.add_store("ssd", str(local_root), provider="ssd")
    res = Transfer(catalog).restore(src, dst)
    assert res.verified == 1
    assert any("rclone dedupe" in w for w in res.warnings)
    assert any(p == "dup.txt" and "rclone dedupe" in why for p, why in res.failed)
    assert not (local_root / "dup.txt").exists()


def test_consolidate_refuses_already_known_cloud_source_duplicates(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    src_root = tmp_path / "src_gd"
    dst_root = tmp_path / "dst_gd"
    write(src_root, "dup.txt", b"first")
    write(src_root, "ok.txt", b"clean")
    (src_root / ".fake-rclone-duplicates").write_text("dup.txt\n")
    dst_root.mkdir()

    src_rec = catalog.add_store("src_gd", str(src_root), provider="gdrive")
    dst_rec = catalog.add_store("dst_gd", str(dst_root), provider="gdrive")
    src_store = catalog.open_store(src_rec.name)
    scan_store(catalog, src_store)
    scan_store(catalog, dst_rec)

    res = Transfer(catalog).consolidate(src_store, dst_rec, refresh=False)
    assert res.complete is False
    assert any("rclone dedupe" in w for w in res.warnings)
    assert any(p == "src_gd/dup.txt" and "rclone dedupe" in why for p, why in res.failed)
    assert res.verified == ["src_gd/ok.txt"]


# --- C1 S5: OneDrive casefold, NFC, and leading-slash normalization --------------------


def test_onedrive_duplicate_detection_normalizes_case_nfc_and_slashes(
    catalog: Catalog, tmp_path: Path
) -> None:
    od_rec = catalog.add_store("od", "od:", provider="onedrive")
    entries = [
        {"Path": "Docs/Report.pdf", "Size": 10, "Hashes": {"quickxor": "a" * 40}},
        {"Path": "docs/report.pdf", "Size": 20, "Hashes": {"quickxor": "b" * 40}},
        {"Path": "/slash.txt", "Size": 5, "Hashes": {"quickxor": "c" * 40}},
        {"Path": "slash.txt", "Size": 6, "Hashes": {"quickxor": "d" * 40}},
        {"Path": "caf\u00e9.txt", "Size": 7, "Hashes": {"quickxor": "e" * 40}},
        {"Path": "cafe\u0301.txt", "Size": 8, "Hashes": {"quickxor": "f" * 40}},
    ]
    st = import_entries(catalog, od_rec, entries)
    assert st.files == 3
    assert len(st.errors) == 3

    od_store = catalog.open_store(od_rec.name)
    assert isinstance(od_store, OneDriveStore)
    errs: list[str] = []
    out = list(od_store._iter_raw_entries(entries, prefixes=[], on_skip=None, on_error=errs.append))
    assert len(out) == 3
    assert len(errs) == 3


def test_onedrive_batch_snapshot_folds_unicode_nfc_and_nfd(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    od_store = OneDriveStore(id=1, name="od", provider="onedrive", root=str(tmp_path / "od"))
    listing = lsjson([{"Path": "caf\u00e9.txt", "Size": 3, "IsDir": False}])

    class _StaticPopen:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.returncode = 0
            self.stdout = io.StringIO(listing)
            self.stderr = io.StringIO("")

        def wait(self) -> int:
            return 0

    fake_rclone.setattr(subprocess, "Popen", _StaticPopen)
    with od_store.batch_listing():
        assert od_store.exists("cafe\u0301.txt") is True


# --- A5: OneDrive non-snapshot case-only rename & _move_with_snapshot ordering/cleanup -


def test_onedrive_move_without_snapshot_allows_case_only_rename(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    od_root = tmp_path / "od"
    write(od_root, "A.txt", b"hello")
    od = OneDriveStore(id=1, name="od", provider="onedrive", root=str(od_root))
    prev_run = subprocess.run

    def case_insensitive_stat(args: Any, *pos: Any, **kw: Any) -> Any:
        if (
            isinstance(args, (list, tuple))
            and "lsjson" in args
            and "--stat" in args
            and str(args[-1]).endswith("/a.txt")
        ):
            return subprocess.CompletedProcess(
                args, 0, '{"Path":"A.txt","Name":"A.txt","Size":5,"IsDir":false}\n', ""
            )
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", case_insensitive_stat)
    assert od.move("A.txt", "a.txt") == "a.txt"


def test_batch_snapshot_record_move_clears_uncertain(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    write(root, "src.txt", b"data")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    prev_run = subprocess.run
    stat_calls: list[list[str]] = []
    fail_once = True

    def spy_run(args: Any, *pos: Any, **kw: Any) -> Any:
        nonlocal fail_once
        if isinstance(args, (list, tuple)) and args and args[0] == "rclone":
            argv = [str(a) for a in args[1:]]
            if argv[0] == "lsjson" and "--stat" in argv:
                stat_calls.append(argv)
            if argv[0] == "moveto" and fail_once:
                fail_once = False
                return subprocess.CompletedProcess(args, 7, "", "transient timeout")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", spy_run)
    with store.batch_listing():
        with pytest.raises(RuntimeError, match="transient timeout"):
            store.move("src.txt", "dst.txt")
        assert store.move("src.txt", "dst.txt") == "dst.txt"
        stat_calls.clear()
        assert store.exists("src.txt") is False
        assert store.exists("dst.txt") is True
        assert stat_calls == []


# --- A6 B6: undo_organize_run checks is_duplicate() for now_at and origin --------------


def test_undo_blocks_duplicate_now_at_before_moving_sidecar_and_names_duplicate_origin(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    root.mkdir()
    store_rec = catalog.add_store("gd", str(root), provider="gdrive", priority=100)
    id_img = _seed(catalog, store_rec.id, root, "img.jpg", b"jpg")
    id_xmp = _seed(catalog, store_rec.id, root, "img.jpg.xmp", b"xmp")
    id_a = _seed(catalog, store_rec.id, root, "a.txt", b"aaa")

    xmp_row = _plan_row("move", id_xmp, "gd", "img.jpg.xmp", "Photos/img.jpg.xmp")
    xmp_row["rule"] = "sidecar"
    xmp_row["reason"] = "sidecar of img.jpg"
    res = apply_organize_plan(
        catalog,
        [
            _plan_row("move", id_img, "gd", "img.jpg", "Photos/img.jpg"),
            xmp_row,
            _plan_row("move", id_a, "gd", "a.txt", "moved/a.txt"),
        ],
        prune=False,
    )
    assert res.run_id is not None

    write(root, "a.txt", b"new-at-origin")
    (root / ".fake-rclone-duplicates").write_text("Photos/img.jpg\na.txt\n")
    calls = record_rclone_calls(fake_rclone)
    undo = undo_organize_run(catalog, res.run_id, prune=False)
    assert [c for c in calls if c and c[0] == "moveto"] == []
    assert any(p == "Photos/img.jpg" and "rclone dedupe" in msg for p, msg in undo.conflicts)
    assert any(p == "a.txt" and "rclone dedupe" in msg for p, msg in undo.conflicts)


# --- B5: 0-byte verify with remote hash after hashless scan ----------------------------


def test_verify_zero_byte_scanned_without_hash_verified_with_hash(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    root = tmp_path / "gd"
    write(root, "empty.txt", b"")
    rec = catalog.add_store("gd", str(root), provider="gdrive")
    catalog.upsert_file(rec.id, "empty.txt", 0, None)
    catalog.commit()

    store = catalog.open_store(rec.name)
    res = store.verify(catalog)
    assert res.ok == 1
    assert res.not_hashed == 0
    assert res.corrupted == []


# --- B7: carry_empty_dirs attempts all empty leaf dirs before raising ------------------


def test_cloud_carry_empty_dirs_attempts_all_leaves_before_raising(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "repo/.git/refs/heads").mkdir(parents=True)
    (src / "repo/other_empty").mkdir(parents=True)
    dst.mkdir()
    src_store = SSDStore(id=1, name="src", provider="ssd", root=str(src))
    dst_store = GoogleDriveStore(id=2, name="dst", provider="gdrive", root=str(dst))

    prev_run = subprocess.run
    mkdir_targets: list[str] = []

    def fail_first_mkdir(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and len(args) >= 2 and args[1] == "mkdir":
            mkdir_targets.append(str(args[2]))
            if "refs/heads" in str(args[2]):
                return subprocess.CompletedProcess(args, 1, "", "simulated error")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", fail_first_mkdir)
    with pytest.raises(EmptyDirError, match="refs/heads"):
        dst_store.carry_empty_dirs("repo", "out", src_store=src_store)
    assert len(mkdir_targets) == 2
    assert (dst / "out/other_empty").is_dir()


# --- S8: control-char sanitization in diagnostic messages ------------------------------


def test_duplicate_path_message_escapes_control_chars() -> None:
    msg = duplicate_path_message("a\x1b[31m\nb")
    assert "\x1b" not in msg
    assert "\n" not in msg
    assert "\\x1b" in msg and "\\n" in msg
    assert "'dup.txt'" in duplicate_path_message("dup.txt")


# --- Verify CLI helper test still catches independent warnings/unreadable (T8) ---------


def test_cli_verify_exit_2_independent_branches(tmp_path: Path, capsys, monkeypatch) -> None:
    from keepone.stores.base import VerifyResult
    from keepone.stores.local import SSDStore as _SSD

    db = str(tmp_path / "cat.db")
    local_root = tmp_path / "ssd"
    local_root.mkdir()
    assert main(["--catalog", db, "add-store", "ssd", str(local_root), "--provider", "ssd"]) == 0
    assert main(["--catalog", db, "add-store", "gd", "gd:", "--provider", "gdrive"]) == 0
    capsys.readouterr()

    # Non-local unreadable only
    monkeypatch.setattr(
        GoogleDriveStore, "verify", lambda self, c: VerifyResult(unreadable=["a.txt"])
    )
    assert main(["--catalog", db, "verify", "gd"]) == 2
    assert "UNREADABLE a.txt" in capsys.readouterr().out

    # Non-local warnings only
    monkeypatch.setattr(
        GoogleDriveStore, "verify", lambda self, c: VerifyResult(warnings=["dup warning"])
    )
    assert main(["--catalog", db, "verify", "gd"]) == 2
    assert "warning: dup warning" in capsys.readouterr().out

    # Local warnings only
    monkeypatch.setattr(_SSD, "verify", lambda self, c: VerifyResult(warnings=["local warning"]))
    assert main(["--catalog", db, "verify", "ssd"]) == 2
    assert "warning: local warning" in capsys.readouterr().out


# --- Independent review round 1 regressions (V2, V3, V4, V5, V6, V9) -------------------


def test_onedrive_consolidate_case_folded_dst_duplicate_fails_closed(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    src_root = tmp_path / "src"
    dst_root = tmp_path / "od"
    payload = b"same-payload"
    write(src_root, "Photo.jpg", payload)
    dst_root.mkdir()
    src = catalog.add_store("src", str(src_root), provider="ssd")
    dst = catalog.add_store("od", str(dst_root), provider="onedrive")
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    write(src_root, "repo/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo/File.txt", payload)
    scan_store(catalog, src)
    hash_store(catalog, src, all_files=True)

    from keepone.quickxor import QuickXorHash

    qxh = QuickXorHash(payload).hexdigest()
    listing = lsjson(
        [
            {"Path": "src/Photo.jpg", "Size": len(payload), "Hashes": {"quickxor": qxh}},
            {"Path": "src/photo.jpg", "Size": len(payload), "Hashes": {"quickxor": qxh}},
            {
                "Path": "src/repo/.git/HEAD",
                "Size": 21,
                "Hashes": {"quickxor": QuickXorHash(b"ref: refs/heads/main\n").hexdigest()},
            },
            {"Path": "src/repo/File.txt", "Size": len(payload), "Hashes": {"quickxor": qxh}},
            {"Path": "src/repo/file.txt", "Size": len(payload), "Hashes": {"quickxor": qxh}},
        ]
    )

    class _ListingPopen:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.returncode = 0
            self.stdout = io.StringIO(listing)
            self.stderr = io.StringIO("")

        def wait(self) -> int:
            return 0

    fake_rclone.setattr(subprocess, "Popen", _ListingPopen)
    res = Transfer(catalog).consolidate(src, dst, refresh=True, dry_run=True)
    assert res.complete is False
    assert any("rclone dedupe" in w for w in res.warnings)
    assert any("src/repo/File.txt" in p and "rclone dedupe" in why for p, why in res.failed)


def test_cloud_prune_empty_dirs_rejects_posix_backslash_and_parent_prefix(
    tmp_path: Path, fake_rclone
) -> None:
    root = tmp_path / "gd"
    (root / "a/b").mkdir(parents=True)
    (root / "valid_empty").mkdir(parents=True)
    if os.name != "nt":
        (root / "a\\b").mkdir(parents=True)
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    removed = store.prune_empty_dirs(["a/../b", "a\\b", "valid_empty"])
    assert removed == 1
    assert (root / "a").is_dir()
    assert (root / "a/b").is_dir()
    assert not (root / "valid_empty").exists()


def test_consolidate_source_duplicate_keeps_atomic_folder_and_sidecar_whole(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    src_root = tmp_path / "src_gd"
    dst_root = tmp_path / "dst_gd"
    write(src_root, "repo/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo/dup.py", b"x = 1\n")
    (src_root / "repo/.git/refs/heads").mkdir(parents=True)
    write(src_root, "photos/img.jpg", b"photo")
    write(src_root, "photos/img.jpg.xmp", b"xmp")
    (src_root / ".fake-rclone-duplicates").write_text("repo/dup.py\nphotos/img.jpg\n")
    dst_root.mkdir()

    src_rec = catalog.add_store("src_gd", str(src_root), provider="gdrive")
    dst_rec = catalog.add_store("dst_gd", str(dst_root), provider="gdrive")
    src_store = catalog.open_store(src_rec.name)
    scan_store(catalog, src_store)
    scan_store(catalog, dst_rec)

    res = Transfer(catalog).consolidate(src_store, dst_rec, refresh=False)
    assert res.complete is False
    assert res.verified == []
    assert not (dst_root / "src_gd/repo/.git/HEAD").exists()
    assert not (dst_root / "src_gd/repo/.git/refs/heads").exists()
    assert not (dst_root / "src_gd/photos/img.jpg.xmp").exists()


def test_restore_with_duplicate_and_newline_filename_uses_copyto(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    gd_root = tmp_path / "gd"
    local_root = tmp_path / "ssd"
    write(gd_root, "dup.txt", b"dup")
    write(gd_root, "ok.txt", b"ok")
    write(gd_root, "bad\nname.txt", b"newline")
    (gd_root / ".fake-rclone-duplicates").write_text("dup.txt\n")
    local_root.mkdir()

    src = catalog.add_store("gd", str(gd_root), provider="gdrive")
    dst = catalog.add_store("ssd", str(local_root), provider="ssd")
    res = Transfer(catalog).restore(src, dst)
    assert res.verified == 2
    assert any(p == "dup.txt" for p, _ in res.failed)
    assert all("does not count as copied" not in w for w in res.warnings)
    assert any("it will not be restored" in w for w in res.warnings)
    assert (local_root / "ok.txt").read_bytes() == b"ok"
    assert (local_root / "bad\nname.txt").read_bytes() == b"newline"
    assert not (local_root / "dup.txt").exists()


def test_batch_snapshot_uncertain_file_ancestor_and_onedrive_nfc_rename(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    write(root, "x.txt", b"x")
    write(root, "y.txt", b"y")
    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    prev_run = subprocess.run

    def move_then_rc7(args: Any, *pos: Any, **kw: Any) -> Any:
        if (
            isinstance(args, (list, tuple))
            and len(args) >= 2
            and args[1] == "moveto"
            and str(args[2]).endswith("/x.txt")
        ):
            real = prev_run(args, *pos, **kw)
            assert real.returncode == 0
            return subprocess.CompletedProcess(args, 7, "", "connection reset")
        return prev_run(args, *pos, **kw)

    fake_rclone.setattr(subprocess, "run", move_then_rc7)
    with store.batch_listing():
        with pytest.raises(RuntimeError, match="connection reset"):
            store.move("x.txt", "newfile")
        with pytest.raises(FileExistsError):
            store.move("y.txt", "newfile/child.txt")

    # OneDrive NFC -> NFD case-equivalent rename succeeds inside batch_listing().
    od_root = tmp_path / "od"
    write(od_root, "caf\u00e9.txt", b"coffee")
    od = OneDriveStore(id=2, name="od", provider="onedrive", root=str(od_root))
    fake_rclone.setattr(subprocess, "run", prev_run)
    with od.batch_listing():
        assert od.move("caf\u00e9.txt", "cafe\u0301.txt") == "cafe\u0301.txt"


def test_verify_zero_byte_tampered_catalog_hash_reports_corrupted(
    catalog: Catalog, tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "gd"
    write(root, "empty.bin", b"")
    rec = catalog.add_store("gd", str(root), provider="gdrive")
    catalog.upsert_file(rec.id, "empty.bin", 0, None, hashes={"sha256": "f" * 64})
    catalog.commit()
    store = catalog.open_store(rec.name)

    fake_rclone.setenv("FAKE_RCLONE_OMIT_EMPTY_HASHES", "1")
    res = store.verify(catalog)
    assert res.ok == 0
    assert res.corrupted == ["empty.bin"]


# --- Independent review round 2 regressions (R2-1, R2-2, R2-3, R2-4) -------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash directory test")
def test_remove_empty_tree_rejects_posix_backslash_children(
    tmp_path: Path, fake_rclone
) -> None:
    root = tmp_path / "gd"
    (root / "tree1/sub\\dir").mkdir(parents=True)
    (root / "tree1/sub/dir").mkdir(parents=True)
    (root / "tree2/a\\..\\b").mkdir(parents=True)

    store = GoogleDriveStore(id=1, name="gd", provider="gdrive", root=str(root))
    assert store._remove_empty_tree("tree1") == 0
    assert (root / "tree1/sub/dir").is_dir()
    assert (root / "tree1/sub\\dir").is_dir()
    assert store._remove_empty_tree("tree2") == 0
    assert (root / "tree2/a\\..\\b").is_dir()


def test_consolidate_unhashed_source_duplicate_keeps_units_whole(
    catalog: Catalog, tmp_path: Path, fake_rclone
) -> None:
    src_root = tmp_path / "src_gd"
    dst_root = tmp_path / "dst_gd"
    write(src_root, "repo/.git/HEAD", b"ref: refs/heads/main\n")
    write(src_root, "repo/dup.py", b"x = 1\n")
    (src_root / "repo/.git/refs/heads").mkdir(parents=True)
    write(src_root, "pics/img.jpg", b"photo")
    write(src_root, "pics/img.jpg.xmp", b"xmp")
    (src_root / ".fake-rclone-duplicates").write_text("repo/dup.py\npics/img.jpg.xmp\n")
    dst_root.mkdir()

    src_rec = catalog.add_store("src_gd", str(src_root), provider="gdrive")
    dst_rec = catalog.add_store("dst_gd", str(dst_root), provider="gdrive")
    src_store = catalog.open_store(src_rec.name)
    scan_store(catalog, src_store)
    scan_store(catalog, dst_rec)
    # Clear hashes on the duplicated members so they hit not_hashed unless dup check runs first.
    catalog.db.execute(
        "UPDATE files SET sha256=NULL, md5=NULL, sha1=NULL, quickxor=NULL"
        " WHERE store_id = ? AND rel_path IN ('repo/dup.py', 'pics/img.jpg.xmp')",
        (src_rec.id,),
    )
    catalog.commit()

    res = Transfer(catalog).consolidate(src_store, dst_rec, refresh=False)
    assert res.complete is False
    assert res.verified == []
    assert any("repo/dup.py" in p and "rclone dedupe" in why for p, why in res.failed)
    assert any("pics/img.jpg.xmp" in p and "rclone dedupe" in why for p, why in res.failed)
    assert any("it will not be copied" in w for w in res.warnings)
    assert not (dst_root / "src_gd/repo/.git/HEAD").exists()
    assert not (dst_root / "src_gd/repo/.git/refs/heads").exists()
    assert not (dst_root / "src_gd/pics/img.jpg").exists()
