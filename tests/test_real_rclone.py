"""Real-rclone store contract tests and Slice 2.3 behavior probes.

These tests require a real ``rclone`` binary on ``PATH`` and are run in CI by
the ``real-rclone`` job with a pinned ``rclone`` release. Locally they skip
cleanly when ``rclone`` is not installed.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import write
from store_contract_checks import (
    StoreFixture,
    check_free_bytes,
    check_hash_entries,
    check_is_available,
    check_list_entries_and_exclude_prefixes,
    check_move,
    check_prune_empty_dirs,
    check_quarantine,
    check_read_bytes,
    check_read_text,
    check_verify,
)

from keepone.catalog import Catalog, remote_join
from keepone.cli import main as cli_main
from keepone.cloud import parse_modtime, run_rclone, run_rclone_bytes
from keepone.organize import ORGANIZE_PLAN_FIELDS
from keepone.organize_exec import apply_organize_plan, undo_organize_run
from keepone.stores.cloud import RcloneCloudStore
from keepone.stores.local import SSDStore

pytestmark = [
    pytest.mark.real_rclone,
    pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone is not installed on PATH"),
]


@pytest.fixture
def real_rclone_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    conf = tmp_path / "rclone.conf"
    conf.write_text("[localtest]\ntype = local\n", encoding="utf-8")
    monkeypatch.setenv("RCLONE_CONFIG", str(conf))
    monkeypatch.delenv("RCLONE_CONFIG_PASS", raising=False)
    return conf


@pytest.fixture
def real_store(catalog: Catalog, tmp_path: Path, real_rclone_config: Path) -> StoreFixture:
    del real_rclone_config
    root = tmp_path / "remote"
    root.mkdir()
    record = catalog.add_store("real-local", f"localtest:{root}", provider="rclone", priority=10)
    store = catalog.open_store(record.name)
    return StoreFixture(store=store, record=record, root=root, catalog=catalog, provider="rclone")


# --- Shared Store contract checks ---


def test_real_rclone_is_available(real_store: StoreFixture) -> None:
    check_is_available(real_store)


def test_real_rclone_list_entries_and_exclude_prefixes(real_store: StoreFixture) -> None:
    check_list_entries_and_exclude_prefixes(real_store)


def test_real_rclone_hash_entries(real_store: StoreFixture) -> None:
    check_hash_entries(real_store)


def test_real_rclone_free_bytes(real_store: StoreFixture) -> None:
    check_free_bytes(real_store)


def test_real_rclone_move(real_store: StoreFixture) -> None:
    check_move(real_store)


def test_real_rclone_quarantine(real_store: StoreFixture) -> None:
    check_quarantine(real_store)


def test_real_rclone_verify(real_store: StoreFixture) -> None:
    check_verify(real_store)


def test_real_rclone_read_bytes(real_store: StoreFixture) -> None:
    check_read_bytes(real_store)


def test_real_rclone_read_text(real_store: StoreFixture) -> None:
    check_read_text(real_store)


def test_real_rclone_prune_empty_dirs(real_store: StoreFixture) -> None:
    check_prune_empty_dirs(real_store)


# --- Additional RcloneCloudStore --stat tests ---


def test_real_rclone_exists_and_stat_move_and_holds_and_read_text_dir(
    real_store: StoreFixture,
) -> None:
    store = real_store.store
    root = real_store.root

    data = b"real rclone stat payload"
    digest = hashlib.sha256(data).hexdigest()
    wrong_digest = hashlib.sha256(b"different payload").hexdigest()

    write(root, "file.txt", data)
    (root / "empty_dir").mkdir()
    write(root, "nonempty_dir/child.txt", b"child")

    assert store.exists("file.txt") is True
    assert store.exists("empty_dir") is True
    assert store.exists("nonempty_dir") is True
    assert store.exists("missing.txt") is False

    with pytest.raises(FileNotFoundError):
        store.move("missing.txt", "dst.txt")
    with pytest.raises(FileNotFoundError):
        store.move("empty_dir", "dst_dir")
    with pytest.raises(FileNotFoundError):
        store.move("nonempty_dir", "dst_nonempty")

    write(root, "existing_dst.txt", b"already here")
    with pytest.raises(FileExistsError):
        store.move("file.txt", "existing_dst.txt")
    with pytest.raises(FileExistsError):
        store.move("file.txt", "empty_dir")
    with pytest.raises(FileExistsError):
        store.move("file.txt", "nonempty_dir")

    assert store.holds("file.txt", digest) is True
    assert store.holds("file.txt", wrong_digest) is False
    assert store.holds("missing.txt", digest) is False
    assert store.holds("empty_dir", digest) is False
    assert store.holds("nonempty_dir", digest) is False

    with pytest.raises(FileNotFoundError):
        store.read_text("empty_dir", max_bytes=0)
    with pytest.raises(FileNotFoundError):
        store.read_text("nonempty_dir", max_bytes=0)


# --- Slice 2.3 real-rclone probe matrix ---


def _remote(root: Path, rel: str = "") -> str:
    base = f"localtest:{root}"
    return remote_join(base, rel) if rel else base


def test_probe_exit_codes_missing_dir_vs_file(tmp_path: Path, real_rclone_config: Path) -> None:
    del real_rclone_config
    root = tmp_path / "remote"
    root.mkdir()
    (root / "existing_dir").mkdir()

    missing_dir = _remote(root, "no_such_dir")
    missing_file = _remote(root, "existing_dir/no_such_file.txt")
    dst_file = _remote(root, "existing_dir/dst.txt")

    # Verified against pinned rclone v1.76.1 (local backend):
    # - lsjson / lsjson --stat / cat return rc=3 ("directory not found") for missing paths;
    # - moveto / rmdir return rc=1 ("no such file or directory") after 3 retries.
    # Exit code 4 ("object not found") is not emitted by the local backend here, though
    # RcloneCloudStore still treats both 3 and 4 as absent for remote cloud providers.
    cases = [
        ("lsjson missing_dir", ["lsjson", missing_dir], 3),
        ("lsjson missing_file", ["lsjson", missing_file], 3),
        ("lsjson --stat missing_dir", ["lsjson", "--stat", missing_dir], 3),
        ("lsjson --stat missing_file", ["lsjson", "--stat", missing_file], 3),
        ("moveto missing_dir", ["moveto", missing_dir, dst_file], 1),
        ("moveto missing_file", ["moveto", missing_file, dst_file], 1),
        ("cat missing_dir", ["cat", missing_dir], 3),
        ("cat missing_file", ["cat", missing_file], 3),
        ("rmdir missing_dir", ["rmdir", missing_dir], 1),
        ("rmdir missing_file", ["rmdir", missing_file], 1),
    ]

    results: list[tuple[str, int, int]] = []
    for label, args, expected_rc in cases:
        proc = run_rclone(args, capture=True, check=False)
        print(
            f"PROBE exit_code [{label}]: rc={proc.returncode} "
            f"stdout={proc.stdout.strip()!r} stderr={proc.stderr.strip()!r}"
        )
        results.append((label, proc.returncode, expected_rc))

    for label, rc, expected_rc in results:
        assert rc == expected_rc, f"{label}: expected rc={expected_rc}, got {rc}"


def test_probe_cat_tail_contract(tmp_path: Path, real_rclone_config: Path) -> None:
    del real_rclone_config
    root = tmp_path / "remote"
    payload = bytes(range(256))
    write(root, "sample.bin", payload)
    write(root, "empty.bin", b"")
    (root / "empty_dir").mkdir()
    write(root, "nonempty_dir/child.bin", b"child")

    # Positive --tail smaller than file, equal to file, and larger than file (clamping).
    for n, expected in (
        (10, payload[-10:]),
        (len(payload), payload),
        (len(payload) + 50, payload),
    ):
        proc = run_rclone_bytes(["cat", "--tail", str(n), _remote(root, "sample.bin")], check=False)
        print(f"PROBE cat_tail [n={n}]: rc={proc.returncode} len={len(proc.stdout)}")
        assert proc.returncode == 0
        assert proc.stdout == expected

    # Positive --tail on empty file.
    empty_proc = run_rclone_bytes(["cat", "--tail", "10", _remote(root, "empty.bin")], check=False)
    print(f"PROBE cat_tail [empty]: rc={empty_proc.returncode} len={len(empty_proc.stdout)}")
    assert empty_proc.returncode == 0
    assert empty_proc.stdout == b""

    # --tail on missing file returns exit code 3.
    missing_proc = run_rclone_bytes(
        ["cat", "--tail", "10", _remote(root, "missing.bin")], check=False
    )
    print(
        f"PROBE cat_tail [missing]: rc={missing_proc.returncode} "
        f"stderr={missing_proc.stderr.strip()!r}"
    )
    assert missing_proc.returncode == 3

    # --tail on directories returns exit code 0 and empty stdout.
    for rel in ("empty_dir", "nonempty_dir"):
        dir_proc = run_rclone_bytes(["cat", "--tail", "10", _remote(root, rel)], check=False)
        print(
            f"PROBE cat_tail [dir={rel}]: rc={dir_proc.returncode} "
            f"stdout={dir_proc.stdout!r}"
        )
        assert dir_proc.returncode == 0
        assert dir_proc.stdout == b""


def test_probe_lsjson_stat_shapes(tmp_path: Path, real_rclone_config: Path) -> None:
    del real_rclone_config
    root = tmp_path / "remote"
    data = b"stat shape sample"
    write(root, "sample.txt", data)
    (root / "empty_dir").mkdir()
    write(root, "nonempty_dir/inside.txt", b"inside")

    for use_hash in (False, True):
        hash_flags = ["--hash"] if use_hash else []
        for rel, expected_is_dir in (
            ("sample.txt", False),
            ("empty_dir", True),
            ("nonempty_dir", True),
        ):
            proc = run_rclone(
                ["lsjson", "--stat", *hash_flags, _remote(root, rel)],
                capture=True,
                check=False,
            )
            print(
                f"PROBE lsjson_stat [hash={use_hash} path={rel}]: "
                f"rc={proc.returncode} stdout={proc.stdout.strip()!r} "
                f"stderr={proc.stderr.strip()!r}"
            )
            assert proc.returncode == 0
            entry = json.loads(proc.stdout)
            assert isinstance(entry, dict)
            assert entry["IsDir"] is expected_is_dir
            assert "Path" in entry and "Name" in entry and "ModTime" in entry
            if not expected_is_dir:
                assert entry["Size"] == len(data)
                if use_hash:
                    assert entry.get("Hashes")

        missing = run_rclone(
            ["lsjson", "--stat", *hash_flags, _remote(root, "does_not_exist")],
            capture=True,
            check=False,
        )
        print(
            f"PROBE lsjson_stat [hash={use_hash} path=does_not_exist]: "
            f"rc={missing.returncode} stdout={missing.stdout.strip()!r} "
            f"stderr={missing.stderr.strip()!r}"
        )
        assert missing.returncode in (3, 4)


def test_probe_moveto_overwrite_and_dir_source(tmp_path: Path, real_rclone_config: Path) -> None:
    del real_rclone_config
    root = tmp_path / "remote"

    # Case 1: moveto onto an existing file
    src1 = write(root, "c1/src.txt", b"new-content")
    dst1 = write(root, "c1/dst.txt", b"old-content")
    p1 = run_rclone(
        ["moveto", _remote(root, "c1/src.txt"), _remote(root, "c1/dst.txt")],
        capture=True,
        check=False,
    )
    print(
        f"PROBE moveto [overwrite]: rc={p1.returncode} src_exists={src1.exists()} "
        f"dst_content={dst1.read_bytes() if dst1.exists() else None!r} "
        f"stderr={p1.stderr.strip()!r}"
    )
    assert p1.returncode == 0
    assert not src1.exists()
    assert dst1.read_bytes() == b"new-content"

    # Case 2: moveto when source is a directory
    dir_src = root / "c2/src_dir"
    write(root, "c2/src_dir/a.txt", b"inside")
    dir_dst = root / "c2/dst_dir"
    p2 = run_rclone(
        ["moveto", _remote(root, "c2/src_dir"), _remote(root, "c2/dst_dir")],
        capture=True,
        check=False,
    )
    print(
        f"PROBE moveto [dir_source]: rc={p2.returncode} src_exists={dir_src.exists()} "
        f"dst_exists={dir_dst.exists()} stderr={p2.stderr.strip()!r}"
    )
    assert p2.returncode == 0
    assert not dir_src.exists() and (dir_dst / "a.txt").read_bytes() == b"inside"

    # Case 3: moveto --ignore-existing onto an existing file
    src3 = write(root, "c3/src.txt", b"src-bytes")
    dst3 = write(root, "c3/dst.txt", b"dst-bytes")
    p3 = run_rclone(
        ["moveto", "--ignore-existing", _remote(root, "c3/src.txt"), _remote(root, "c3/dst.txt")],
        capture=True,
        check=False,
    )
    print(
        f"PROBE moveto [--ignore-existing]: rc={p3.returncode} src_exists={src3.exists()} "
        f"src_content={src3.read_bytes() if src3.exists() else None!r} "
        f"dst_content={dst3.read_bytes() if dst3.exists() else None!r} "
        f"stderr={p3.stderr.strip()!r}"
    )
    assert dst3.read_bytes() == b"dst-bytes"

    # Case 4: moveto file onto an existing directory (relevant to B2 / #61 US9).
    src4 = write(root, "c4/src.txt", b"file-bytes")
    dst4 = root / "c4/existing_dir"
    dst4.mkdir(parents=True)
    p4 = run_rclone(
        ["moveto", _remote(root, "c4/src.txt"), _remote(root, "c4/existing_dir")],
        capture=True,
        check=False,
    )
    print(
        f"PROBE moveto [file_onto_dir]: rc={p4.returncode} src_exists={src4.exists()} "
        f"dst_is_dir={dst4.is_dir()} inside={sorted(p.name for p in dst4.iterdir())} "
        f"stderr={p4.stderr.strip()!r}"
    )
    # Never silently overwrite the directory with a regular file.
    assert dst4.is_dir()


def test_probe_max_transfer_soft_cutoff(tmp_path: Path, real_rclone_config: Path) -> None:
    del real_rclone_config
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    dst.mkdir()
    for name in ("a.bin", "b.bin", "c.bin"):
        write(src, name, b"x" * 2048)

    proc = run_rclone(
        [
            "copy",
            "--transfers",
            "1",
            "--max-transfer",
            "1K",
            "--cutoff-mode",
            "soft",
            _remote(src),
            _remote(dst),
        ],
        capture=True,
        check=False,
    )
    copied = sorted(p.name for p in dst.iterdir())
    print(
        f"PROBE max_transfer_soft: rc={proc.returncode} copied={copied} "
        f"stderr={proc.stderr.strip()!r}"
    )
    assert proc.returncode == 8
    assert 1 <= len(copied) < 3


def test_probe_zero_byte_file_listing_and_hashes(tmp_path: Path, real_rclone_config: Path) -> None:
    del real_rclone_config
    root = tmp_path / "remote"
    write(root, "empty.txt", b"")

    listing = run_rclone(
        ["lsjson", "-R", "--files-only", "--hash", "--no-mimetype", _remote(root)],
        capture=True,
        check=True,
    )
    stat = run_rclone(
        ["lsjson", "--stat", "--hash", _remote(root, "empty.txt")],
        capture=True,
        check=True,
    )
    list_entries = json.loads(listing.stdout)
    stat_entry = json.loads(stat.stdout)
    print(f"PROBE zero_byte [lsjson -R]: {json.dumps(list_entries)}")
    print(f"PROBE zero_byte [lsjson --stat]: {json.dumps(stat_entry)}")
    assert len(list_entries) == 1
    assert list_entries[0]["Size"] == 0
    assert stat_entry["Size"] == 0
    # Local backend emits hashes for 0-byte files.
    assert list_entries[0].get("Hashes")
    assert stat_entry.get("Hashes")


def test_probe_check_download_combined_and_one_way(
    tmp_path: Path, real_rclone_config: Path
) -> None:
    del real_rclone_config
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    write(src, "same.txt", b"same")
    write(dst, "same.txt", b"same")
    write(src, "diff.txt", b"src-diff")
    write(dst, "diff.txt", b"dst-diff")
    write(src, "only_src.txt", b"only-src")
    write(dst, "only_dst.txt", b"only-dst")

    combined_two_way = tmp_path / "combined_two_way.txt"
    p_two = run_rclone(
        ["check", "--download", "--combined", str(combined_two_way), _remote(src), _remote(dst)],
        capture=True,
        check=False,
    )
    two_lines = combined_two_way.read_text(encoding="utf-8").splitlines()
    print(f"PROBE check_combined [two-way]: rc={p_two.returncode} lines={two_lines!r}")
    # Real rclone check --combined uses '-' for missing on src (only on dst),
    # '+' for missing on dst (only on src), '*' for differs, '=' for matches.
    # --one-way omits '-' (extra files on dst).
    assert set(two_lines) == {
        "- only_dst.txt",
        "+ only_src.txt",
        "* diff.txt",
        "= same.txt",
    }

    combined_one_way = tmp_path / "combined_one_way.txt"
    p_one = run_rclone(
        [
            "check",
            "--download",
            "--one-way",
            "--combined",
            str(combined_one_way),
            _remote(src),
            _remote(dst),
        ],
        capture=True,
        check=False,
    )
    one_lines = combined_one_way.read_text(encoding="utf-8").splitlines()
    print(f"PROBE check_combined [one-way]: rc={p_one.returncode} lines={one_lines!r}")
    assert set(one_lines) == {"+ only_src.txt", "* diff.txt", "= same.txt"}
    assert p_two.returncode == 1
    assert p_one.returncode == 1

    # Also verify --files-from-raw with --one-way when dst has extra files.
    listfile = tmp_path / "list.txt"
    listfile.write_text("same.txt\ndiff.txt\nonly_src.txt\n", encoding="utf-8")
    combined_ff = tmp_path / "combined_ff.txt"
    p_ff = run_rclone(
        [
            "check",
            "--download",
            "--one-way",
            "--files-from-raw",
            str(listfile),
            "--combined",
            str(combined_ff),
            _remote(src),
            _remote(dst),
        ],
        capture=True,
        check=False,
    )
    assert p_ff.returncode == 1
    assert set(combined_ff.read_text(encoding="utf-8").splitlines()) == {
        "+ only_src.txt",
        "* diff.txt",
        "= same.txt",
    }


def test_probe_timestamp_truncation(tmp_path: Path, real_rclone_config: Path) -> None:
    del real_rclone_config
    root = tmp_path / "remote"
    src = write(root, "ts_src.txt", b"timestamp-check")
    ns = 1_700_000_000_123_456_789
    os.utime(src, ns=(ns, ns))

    src_stat = run_rclone(
        ["lsjson", "--stat", _remote(root, "ts_src.txt")], capture=True, check=True
    )
    src_modtime = json.loads(src_stat.stdout)["ModTime"]

    run_rclone(
        ["copyto", _remote(root, "ts_src.txt"), _remote(root, "ts_dst.txt")],
        capture=True,
        check=True,
    )
    dst_stat = run_rclone(
        ["lsjson", "--stat", _remote(root, "ts_dst.txt")], capture=True, check=True
    )
    dst_modtime = json.loads(dst_stat.stdout)["ModTime"]

    print(
        f"PROBE timestamp: src_modtime={src_modtime!r} parsed_src={parse_modtime(src_modtime)!r} "
        f"dst_modtime={dst_modtime!r} parsed_dst={parse_modtime(dst_modtime)!r}"
    )
    parsed_src = parse_modtime(src_modtime)
    parsed_dst = parse_modtime(dst_modtime)
    assert parsed_src is not None and parsed_dst is not None
    assert abs(parsed_src - parsed_dst) <= 1.0


def test_probe_mkdir_empty_dir(tmp_path: Path, real_rclone_config: Path) -> None:
    del real_rclone_config
    root = tmp_path / "remote"
    root.mkdir()
    target_rel = "a/b/empty"
    proc = run_rclone(["mkdir", _remote(root, target_rel)], capture=True, check=False)
    print(f"PROBE mkdir: rc={proc.returncode} stderr={proc.stderr.strip()!r}")
    assert proc.returncode == 0
    assert (root / target_rel).is_dir()

    stat = run_rclone(["lsjson", "--stat", _remote(root, target_rel)], capture=True, check=True)
    entry = json.loads(stat.stdout)
    print(f"PROBE mkdir [lsjson --stat]: {json.dumps(entry)}")
    assert entry["IsDir"] is True


def test_real_rclone_carry_empty_dirs_local_and_cloud(
    real_store: StoreFixture, tmp_path: Path, catalog: Catalog
) -> None:
    store = real_store.store
    assert isinstance(store, RcloneCloudStore)

    # Local -> real rclone cloud store (including .git/refs/heads and skipping symlinked dir).
    local_root = tmp_path / "local_src"
    outside = tmp_path / "outside"
    (local_root / "repo/.git/refs/heads").mkdir(parents=True)
    (local_root / "repo/empty/nested").mkdir(parents=True)
    write(local_root, "repo/nonempty/file.txt", b"stay")
    (outside / "secret").mkdir(parents=True)
    os.symlink(outside, local_root / "repo/escape_link")
    local_store = SSDStore(id=99, name="local-src", provider="ssd", root=str(local_root))

    store.carry_empty_dirs("repo", "from_local", src_store=local_store)
    assert (real_store.root / "from_local/.git/refs/heads").is_dir()
    assert (real_store.root / "from_local/empty/nested").is_dir()
    assert not (real_store.root / "from_local/nonempty").exists()
    assert not (real_store.root / "from_local/escape_link").exists()

    # Real rclone cloud -> another localtest: RcloneCloudStore.
    write(real_store.root, "from_local/nonempty/cloud_file.txt", b"keep")
    dst_root = tmp_path / "remote_dst"
    dst_root.mkdir()
    dst_rec = catalog.add_store("real-dst", f"localtest:{dst_root}", provider="rclone", priority=5)
    dst_store = catalog.open_store(dst_rec.name)
    assert isinstance(dst_store, RcloneCloudStore)

    dst_store.carry_empty_dirs("from_local", "from_cloud", src_store=store)
    assert (dst_root / "from_cloud/.git/refs/heads").is_dir()
    assert (dst_root / "from_cloud/empty/nested").is_dir()
    assert not (dst_root / "from_cloud/nonempty").exists()

    # Real rclone rmdir returns rc=1 ("no such file or directory") for empty_parent/missing_child,
    # which must NOT block removing empty_parent.
    (real_store.root / "empty_parent").mkdir()
    assert store.prune_empty_dirs(["empty_parent/missing_child"]) == 1
    assert not (real_store.root / "empty_parent").exists()

    # moved_trees removes empty .git/ directory skeletons, keeping trees with files.
    (dst_root / "old_repo/.git/refs/heads").mkdir(parents=True)
    assert dst_store.prune_empty_dirs(["old_repo"], moved_trees=["old_repo"]) == 4
    assert not (dst_root / "old_repo").exists()
    write(dst_root, "from_cloud/keep.txt", b"stay")
    assert dst_store.prune_empty_dirs([], moved_trees=["from_cloud"]) == 0
    assert (dst_root / "from_cloud/.git/refs/heads").is_dir()


def test_real_rclone_lsjson_recursive_includes_empty_dirs(
    tmp_path: Path, real_rclone_config: Path
) -> None:
    del real_rclone_config
    root = tmp_path / "remote"
    (root / "repo/.git/refs/heads").mkdir(parents=True)
    write(root, "repo/file.txt", b"hello")

    proc = run_rclone(
        ["lsjson", "-R", "--no-mimetype", "--no-modtime", _remote(root)],
        capture=True,
        check=True,
    )
    entries = json.loads(proc.stdout)
    by_path = {e["Path"]: e for e in entries}
    assert by_path["repo/.git/refs/heads"]["IsDir"] is True
    assert by_path["repo"]["IsDir"] is True
    assert by_path["repo/file.txt"]["IsDir"] is False


def test_real_rclone_verify_zero_byte_local_hashed_file(real_store: StoreFixture) -> None:
    write(real_store.root, "empty.txt", b"")
    real_store.catalog.upsert_file(
        real_store.record.id,
        "empty.txt",
        0,
        None,
        hashes={"sha256": hashlib.sha256(b"").hexdigest()},
    )
    real_store.catalog.commit()

    res = real_store.store.verify(real_store.catalog)
    assert res.ok == 1
    assert res.not_hashed == 0
    assert res.corrupted == []
    assert res.missing == []


def test_real_rclone_organize_batch_listing_apply_and_undo(
    real_store: StoreFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = real_store.catalog
    store = real_store.store
    root = real_store.root
    store_id = real_store.record.id
    store_name = real_store.record.name

    def seed(rel: str, data: bytes) -> int:
        write(root, rel, data)
        catalog.upsert_file(store_id, rel, len(data), 1_700_000_000.0)
        catalog.commit()
        row = catalog.db.execute(
            "SELECT id FROM files WHERE store_id = ? AND rel_path = ?", (store_id, rel)
        ).fetchone()
        assert row is not None
        return int(row["id"])

    id_a = seed("chain/a.txt", b"from-a")
    id_b = seed("chain/b.txt", b"from-b")
    id_x = seed("swap/x.txt", b"from-x")
    id_y = seed("swap/y.txt", b"from-y")

    rows = [
        {
            "action": "move",
            "file_id": id_a,
            "store": store_name,
            "src_path": "chain/a.txt",
            "dst_path": "chain/b.txt",
        },
        {
            "action": "move",
            "file_id": id_b,
            "store": store_name,
            "src_path": "chain/b.txt",
            "dst_path": "chain/c.txt",
        },
        {
            "action": "move",
            "file_id": id_x,
            "store": store_name,
            "src_path": "swap/x.txt",
            "dst_path": "swap/y.txt",
        },
        {
            "action": "move",
            "file_id": id_y,
            "store": store_name,
            "src_path": "swap/y.txt",
            "dst_path": "swap/x.txt",
        },
    ]

    calls: list[list[str]] = []
    # subprocess.run() delegates to subprocess.Popen(), so spying on Popen alone
    # records every real rclone invocation (both run_rclone and _walk_lsjson) once.
    prev_popen = subprocess.Popen

    def spy_popen(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and args[0] == "rclone":
            calls.append([str(a) for a in args[1:]])
        return prev_popen(args, *pos, **kw)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)

    res = apply_organize_plan(catalog, rows, prune=False)
    assert res.run_id is not None
    assert not res.failed
    assert not res.skipped
    assert not res.warnings
    assert not (root / "chain/a.txt").exists()
    assert (root / "chain/b.txt").read_bytes() == b"from-a"
    assert (root / "chain/c.txt").read_bytes() == b"from-b"
    assert (root / "swap/x.txt").read_bytes() == b"from-y"
    assert (root / "swap/y.txt").read_bytes() == b"from-x"

    assert (
        len([c for c in calls if c[:4] == ["lsjson", "-R", "--no-mimetype", "--no-modtime"]]) == 1
    )
    assert [c for c in calls if c and c[0] == "lsjson" and "--stat" in c] == []
    assert [c for c in calls if c and c[0] == "lsjson" and "--max-depth" in c] == []
    apply_moveto = [c for c in calls if c and c[0] == "moveto"]
    assert len(apply_moveto) == 5
    assert all("--ignore-existing" not in c for c in apply_moveto)

    calls.clear()
    undo = undo_organize_run(catalog, res.run_id, prune=False)
    assert not undo.conflicts
    assert not undo.failed
    assert not undo.warnings
    assert (root / "chain/a.txt").read_bytes() == b"from-a"
    assert (root / "chain/b.txt").read_bytes() == b"from-b"
    assert not (root / "chain/c.txt").exists()
    assert (root / "swap/x.txt").read_bytes() == b"from-x"
    assert (root / "swap/y.txt").read_bytes() == b"from-y"

    assert (
        len([c for c in calls if c[:4] == ["lsjson", "-R", "--no-mimetype", "--no-modtime"]]) == 1
    )
    assert [c for c in calls if c and c[0] == "lsjson" and "--stat" in c] == []
    assert [c for c in calls if c and c[0] == "lsjson" and "--max-depth" in c] == []
    undo_moveto = [c for c in calls if c and c[0] == "moveto"]
    assert len(undo_moveto) == 5
    assert all("--ignore-existing" not in c for c in undo_moveto)

    # Snapshot must be torn down after apply/undo so a newly written file is visible.
    write(root, "after.txt", b"fresh")
    assert store.exists("after.txt") is True


def test_real_rclone_cli_full_lifecycle(
    tmp_path: Path,
    real_rclone_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del real_rclone_config
    db = tmp_path / "catalog.db"
    ssd_root = tmp_path / "ssd"
    master_root = tmp_path / "master"
    master_root.mkdir()
    master_spec = f"localtest:{master_root}"

    def run(*argv: str) -> int:
        return cli_main(["--catalog", str(db), *argv])

    head_bytes = b"ref: refs/heads/main\n"
    pyproject_bytes = b'[project]\nname = "demo"\n'
    app_bytes = b"print('hello')\n"
    photo_bytes = b"\xff\xd8\xff\xe0photo-payload"
    sidecar_bytes = b"<x:xmpmeta>sidecar</x:xmpmeta>"
    empty_bytes = b""

    write(ssd_root, "Code/repo/.git/HEAD", head_bytes)
    (ssd_root / "Code/repo/.git/refs/heads").mkdir(parents=True)
    write(ssd_root, "Code/repo/pyproject.toml", pyproject_bytes)
    write(ssd_root, "Code/repo/src/app.py", app_bytes)
    write(ssd_root, "Photos/IMG_20210704_120000.jpg", photo_bytes)
    write(ssd_root, "Photos/IMG_20210704_120000.jpg.xmp", sidecar_bytes)
    write(ssd_root, "Notes/empty.txt", empty_bytes)

    seeded: dict[str, bytes] = {
        "Code/repo/.git/HEAD": head_bytes,
        "Code/repo/pyproject.toml": pyproject_bytes,
        "Code/repo/src/app.py": app_bytes,
        "Photos/IMG_20210704_120000.jpg": photo_bytes,
        "Photos/IMG_20210704_120000.jpg.xmp": sidecar_bytes,
        "Notes/empty.txt": empty_bytes,
    }

    assert run("init") == 0
    assert run("add-store", "ssd", str(ssd_root), "--provider", "ssd", "--priority", "20") == 0
    assert (
        run("add-store", "master", master_spec, "--provider", "rclone", "--priority", "100") == 0
    )
    assert run("scan", "ssd") == 0
    assert run("scan", "master") == 0
    assert run("hash", "ssd", "--all") == 0
    capsys.readouterr()

    assert run("consolidate", "--from", "ssd", "--to", "master") == 0
    capsys.readouterr()
    for rel, data in seeded.items():
        assert (master_root / "ssd" / rel).read_bytes() == data
    assert (master_root / "ssd/Code/repo/.git/refs/heads").is_dir()

    assert run("verify", "master") == 0
    verify_out = capsys.readouterr().out
    assert "OK 6; corrupted 0; missing 0; not hashed 0; new 0" in verify_out

    assert run("tags", "auto") == 0
    capsys.readouterr()

    org_csv = tmp_path / "organize.csv"
    assert run("organize", "plan", "--out", str(org_csv)) == 0
    capsys.readouterr()
    with org_csv.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames is not None
        assert tuple(reader.fieldnames) == ORGANIZE_PLAN_FIELDS
        org_rows = list(reader)

    by_src = {r["src_path"]: r for r in org_rows}
    assert set(by_src) == {f"ssd/{rel}" for rel in seeded}

    for rel in ("Code/repo/.git/HEAD", "Code/repo/pyproject.toml", "Code/repo/src/app.py"):
        row = by_src[f"ssd/{rel}"]
        assert row["action"] == "move"
        assert row["dst_path"] == rel

    photo_row = by_src["ssd/Photos/IMG_20210704_120000.jpg"]
    sidecar_row = by_src["ssd/Photos/IMG_20210704_120000.jpg.xmp"]
    assert photo_row["action"] == "move"
    assert photo_row["dst_path"].startswith("Photos/2021/2021-07/")
    assert sidecar_row["action"] == "move"
    assert sidecar_row["dst_path"] == f"{photo_row['dst_path']}.xmp"

    empty_row = by_src["ssd/Notes/empty.txt"]
    assert empty_row["action"] in ("move", "review", "keep")
    moved_rows = [r for r in org_rows if r["action"] in ("move", "review")]

    calls: list[list[str]] = []
    # subprocess.run() delegates to subprocess.Popen(), so spying on Popen alone
    # records every real rclone invocation (both run_rclone and _walk_lsjson) once.
    prev_popen = subprocess.Popen

    def spy_popen(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and args[0] == "rclone":
            calls.append([str(a) for a in args[1:]])
        return prev_popen(args, *pos, **kw)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)

    assert run("organize", "apply", str(org_csv)) == 0
    apply_out = capsys.readouterr().out
    match = re.search(r"Run id:\s+(\S+)", apply_out)
    assert match is not None, f"missing Run id in output: {apply_out!r}"
    run_id = match.group(1)

    for row in moved_rows:
        rel_from_ssd = row["src_path"].removeprefix("ssd/")
        assert (master_root / row["dst_path"]).read_bytes() == seeded[rel_from_ssd]
        assert not (master_root / row["src_path"]).exists()
    assert (master_root / "Code/repo/.git/refs/heads").is_dir()
    assert not (master_root / "ssd/Code/repo").exists()

    apply_root_snapshots = [
        c
        for c in calls
        if len(c) >= 5
        and c[:4] == ["lsjson", "-R", "--no-mimetype", "--no-modtime"]
        and c[4] == master_spec
    ]
    assert len(apply_root_snapshots) == 1
    assert [c for c in calls if c and c[0] == "lsjson" and "--stat" in c] == []
    # prune_empty_dirs() runs after batch_listing() exits, so its single
    # _require_available() check issues one lsjson --max-depth 1 call.
    assert [c for c in calls if c and c[0] == "lsjson" and "--max-depth" in c] == [
        ["lsjson", "--max-depth", "1", "--no-mimetype", master_spec]
    ]
    apply_moveto = [c for c in calls if c and c[0] == "moveto"]
    assert len(apply_moveto) == len(moved_rows)
    assert all("--ignore-existing" not in c for c in apply_moveto)

    calls.clear()
    assert run("organize", "undo", run_id) == 0
    capsys.readouterr()

    for rel, data in seeded.items():
        assert (master_root / "ssd" / rel).read_bytes() == data
    for row in moved_rows:
        assert not (master_root / row["dst_path"]).exists()
    # undo_organize_run() calls carry_empty_dirs() and prune_empty_dirs(moved_trees=...)
    # for moved git repositories, so the empty .git/refs/heads dir moves back too.
    assert (master_root / "ssd/Code/repo/.git/refs/heads").is_dir()
    assert not (master_root / "Code/repo").exists()

    undo_root_snapshots = [
        c
        for c in calls
        if len(c) >= 5
        and c[:4] == ["lsjson", "-R", "--no-mimetype", "--no-modtime"]
        and c[4] == master_spec
    ]
    assert len(undo_root_snapshots) == 1
    assert [c for c in calls if c and c[0] == "lsjson" and "--stat" in c] == []
    # prune_empty_dirs() runs after batch_listing() exits, so its single
    # _require_available() check issues one lsjson --max-depth 1 call.
    assert [c for c in calls if c and c[0] == "lsjson" and "--max-depth" in c] == [
        ["lsjson", "--max-depth", "1", "--no-mimetype", master_spec]
    ]
    undo_moveto = [c for c in calls if c and c[0] == "moveto"]
    assert len(undo_moveto) == len(moved_rows)
    assert all("--ignore-existing" not in c for c in undo_moveto)

    # Snapshot must be torn down after undo so a newly written file is visible.
    write(master_root, "after.txt", b"fresh")
    assert run("verify", "master") == 0
    after_out = capsys.readouterr().out
    assert "OK 6; corrupted 0; missing 0; not hashed 0; new 1" in after_out
