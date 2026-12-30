"""Tests for tests/fake_rclone.py and the in-process dispatch shim in tests/conftest.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from keepone.cloud import rclone_available


def _write(root: Path, rel: str, data: bytes, *, mtime_ns: int | None = None) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def _make_fake_rclone_bin(tmp_path: Path, name: str = "realbin") -> Path:
    bindir = tmp_path / name
    bindir.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).with_name("fake_rclone.py")
    exe = bindir / "rclone"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S -E "{script}" "$@"\n', encoding="utf-8")
    exe.chmod(0o755)
    return bindir


# ---------------------------------------------------------------------------
# 1. Missing-path exit codes
# ---------------------------------------------------------------------------


def test_missing_path_exit_codes_default(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    missing = tmp_path / "does_not_exist.txt"
    dst = tmp_path / "dst.txt"

    assert subprocess.run(["rclone", "lsjson", str(missing)], capture_output=True).returncode == 3
    assert (
        subprocess.run(["rclone", "lsjson", "--stat", str(missing)], capture_output=True).returncode
        == 3
    )
    assert subprocess.run(["rclone", "cat", str(missing)], capture_output=True).returncode == 3
    assert (
        subprocess.run(["rclone", "moveto", str(missing), str(dst)], capture_output=True).returncode
        == 1
    )
    assert subprocess.run(["rclone", "rmdir", str(missing)], capture_output=True).returncode == 1


def test_missing_path_exit_code_override_checks_parent(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    fake_rclone.setenv("FAKE_RCLONE_MISSING_FILE_RC", "4")
    existing_parent_missing = tmp_path / "missing.txt"
    missing_parent_missing = tmp_path / "no_such_dir" / "missing.txt"

    for args in (
        ["rclone", "lsjson", str(existing_parent_missing)],
        ["rclone", "lsjson", "--stat", str(existing_parent_missing)],
        ["rclone", "cat", str(existing_parent_missing)],
    ):
        assert subprocess.run(args, capture_output=True).returncode == 4

    for args in (
        ["rclone", "lsjson", str(missing_parent_missing)],
        ["rclone", "lsjson", "--stat", str(missing_parent_missing)],
        ["rclone", "cat", str(missing_parent_missing)],
    ):
        assert subprocess.run(args, capture_output=True).returncode == 3


def test_moveto_overwrites_existing_file(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    src = _write(tmp_path, "src.txt", b"new content")
    dst = _write(tmp_path, "dst.txt", b"old content")

    proc = subprocess.run(["rclone", "moveto", str(src), str(dst)], capture_output=True)
    assert proc.returncode == 0
    assert not src.exists()
    assert dst.read_bytes() == b"new content"


# ---------------------------------------------------------------------------
# 2. lsjson / lsjson --stat shapes & flags
# ---------------------------------------------------------------------------


def test_lsjson_stat_regular_file_and_flags(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    p = _write(tmp_path, "sub/hello.txt", b"hello")

    full = subprocess.run(
        ["rclone", "lsjson", "--stat", "--hash", str(p)], capture_output=True, text=True
    )
    assert full.returncode == 0
    obj = json.loads(full.stdout)
    assert obj["Path"] == "hello.txt"
    assert obj["Name"] == "hello.txt"
    assert obj["Size"] == 5
    assert obj["IsDir"] is False
    assert obj["MimeType"] == "text/plain"
    assert "ModTime" in obj
    assert set(obj["Hashes"].keys()) == {"md5", "sha1", "sha256"}

    stripped = subprocess.run(
        ["rclone", "lsjson", "--stat", "--no-mimetype", "--no-modtime", str(p)],
        capture_output=True,
        text=True,
    )
    assert stripped.returncode == 0
    sobj = json.loads(stripped.stdout)
    assert "MimeType" not in sobj
    assert "ModTime" not in sobj
    assert "Hashes" not in sobj


def test_lsjson_stat_directories(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    non_empty_dir = tmp_path / "nonempty"
    _write(non_empty_dir, "a.txt", b"abc")

    for d in (empty_dir, non_empty_dir):
        proc = subprocess.run(
            ["rclone", "lsjson", "--stat", str(d)], capture_output=True, text=True
        )
        assert proc.returncode == 0
        obj = json.loads(proc.stdout)
        assert obj["Path"] == ""
        assert obj["Name"] == ""
        assert obj["Size"] == -1
        assert obj["IsDir"] is True
        assert obj["MimeType"] == "inode/directory"
        assert "ModTime" in obj

        stripped = subprocess.run(
            ["rclone", "lsjson", "--stat", "--no-mimetype", "--no-modtime", str(d)],
            capture_output=True,
            text=True,
        )
        sobj = json.loads(stripped.stdout)
        assert "MimeType" not in sobj
        assert "ModTime" not in sobj


def test_lsjson_list_modes_hide_markers_and_respect_flags(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    root = tmp_path / "remote"
    _write(root, "top.txt", b"top")
    _write(root, "nested/deep.txt", b"deep")
    _write(root, ".fake-rclone-hashes", b"md5")
    _write(root, ".fake-rclone-gdocs", b"")
    _write(root, ".fake-rclone-duplicates", b"")
    _write(root, "nested/.fake-rclone-custom", b"x")

    rec = subprocess.run(
        ["rclone", "lsjson", "-R", "--no-mimetype", "--no-modtime", str(root)],
        capture_output=True,
        text=True,
    )
    assert rec.returncode == 0
    rec_entries = json.loads(rec.stdout)
    assert [(e["Path"], e["IsDir"]) for e in rec_entries] == [
        ("nested", True),
        ("nested/deep.txt", False),
        ("top.txt", False),
    ]
    assert all("MimeType" not in e and "ModTime" not in e for e in rec_entries)

    rec_files_only = subprocess.run(
        ["rclone", "lsjson", "-R", "--files-only", "--no-mimetype", "--no-modtime", str(root)],
        capture_output=True,
        text=True,
    )
    assert rec_files_only.returncode == 0
    assert [e["Path"] for e in json.loads(rec_files_only.stdout)] == [
        "nested/deep.txt",
        "top.txt",
    ]

    depth1 = subprocess.run(
        ["rclone", "lsjson", "--max-depth", "1", str(root)],
        capture_output=True,
        text=True,
    )
    assert depth1.returncode == 0
    depth1_entries = json.loads(depth1.stdout)
    assert [(e["Path"], e["IsDir"]) for e in depth1_entries] == [
        ("nested", True),
        ("top.txt", False),
    ]

    files_only = subprocess.run(
        ["rclone", "lsjson", "--max-depth", "1", "--files-only", str(root)],
        capture_output=True,
        text=True,
    )
    assert files_only.returncode == 0
    assert [e["Path"] for e in json.loads(files_only.stdout)] == ["top.txt"]


def test_mkdir_creates_nested_dirs_and_honors_fail_env(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "deep" / "nested" / "empty"
    ok = subprocess.run(["rclone", "mkdir", str(target)], capture_output=True, text=True)
    assert ok.returncode == 0
    assert target.is_dir()

    fake_rclone.setenv("FAKE_RCLONE_MKDIR_FAIL", "1")
    blocked = tmp_path / "should_not_exist"
    fail = subprocess.run(["rclone", "mkdir", str(blocked)], capture_output=True, text=True)
    assert fail.returncode == 1
    assert "mkdir failed (simulated)" in fail.stderr
    assert not blocked.exists()


def test_lsjson_recursive_emits_empty_dirs_unless_files_only(
    tmp_path: Path, fake_rclone: Any
) -> None:
    del fake_rclone
    root = tmp_path / "remote"
    _write(root, "a/file.txt", b"data")
    (root / "empty").mkdir(parents=True)
    (root / "a" / "nested_empty").mkdir(parents=True)
    (root / ".fake-rclone-hidden").mkdir(parents=True)

    rec = subprocess.run(["rclone", "lsjson", "-R", str(root)], capture_output=True, text=True)
    assert rec.returncode == 0
    entries = json.loads(rec.stdout)
    assert [(e["Path"], e["IsDir"]) for e in entries] == [
        ("a", True),
        ("a/file.txt", False),
        ("a/nested_empty", True),
        ("empty", True),
    ]

    files_only = subprocess.run(
        ["rclone", "lsjson", "-R", "--files-only", str(root)],
        capture_output=True,
        text=True,
    )
    assert files_only.returncode == 0
    assert [e["Path"] for e in json.loads(files_only.stdout)] == ["a/file.txt"]


# ---------------------------------------------------------------------------
# 3. cat on directory
# ---------------------------------------------------------------------------


def test_cat_on_directories_returns_zero_empty_stdout(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    non_empty_dir = tmp_path / "nonempty"
    _write(non_empty_dir, "file.bin", b"0123456789abcdef")

    for d in (empty_dir, non_empty_dir):
        plain = subprocess.run(["rclone", "cat", str(d)], capture_output=True)
        assert plain.returncode == 0
        assert plain.stdout == b""

        head = subprocess.run(["rclone", "cat", "--head", "10", str(d)], capture_output=True)
        assert head.returncode == 0
        assert head.stdout == b""

        tail = subprocess.run(["rclone", "cat", "--tail", "10", str(d)], capture_output=True)
        assert tail.returncode == 0
        assert tail.stdout == b""


def test_cat_tail_slices_empty_and_missing(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    sample = _write(tmp_path, "sample.bin", b"0123456789abcdef")
    empty = _write(tmp_path, "empty.bin", b"")
    missing = tmp_path / "missing.bin"

    for n, expected in (
        ("5", b"bcdef"),
        ("16", b"0123456789abcdef"),
        ("100", b"0123456789abcdef"),
    ):
        proc = subprocess.run(["rclone", "cat", "--tail", n, str(sample)], capture_output=True)
        assert proc.returncode == 0
        assert proc.stdout == expected

    empty_proc = subprocess.run(["rclone", "cat", "--tail", "10", str(empty)], capture_output=True)
    assert empty_proc.returncode == 0
    assert empty_proc.stdout == b""

    default_missing = subprocess.run(
        ["rclone", "cat", "--tail", "10", str(missing)], capture_output=True
    )
    assert default_missing.returncode == 3

    fake_rclone.setenv("FAKE_RCLONE_MISSING_FILE_RC", "4")
    override_missing = subprocess.run(
        ["rclone", "cat", "--tail", "10", str(missing)], capture_output=True
    )
    assert override_missing.returncode == 4


# ---------------------------------------------------------------------------
# 4. Google Docs fixture
# ---------------------------------------------------------------------------


def test_gdocs_marker_and_env_emit_minus_one_and_empty_hashes(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "drive"
    nested_doc = _write(root, "docs/sheet.gdoc", b"placeholder")
    _write(root, "docs/regular.txt", b"normal")
    _write(root, ".fake-rclone-gdocs", b"docs/sheet.gdoc\n")

    # List from remote root
    rec = subprocess.run(
        ["rclone", "lsjson", "-R", "--hash", str(root)], capture_output=True, text=True
    )
    assert rec.returncode == 0
    by_path = {e["Path"]: e for e in json.loads(rec.stdout)}
    assert by_path["docs/sheet.gdoc"]["Size"] == -1
    assert by_path["docs/sheet.gdoc"]["Hashes"] == {}
    assert by_path["docs/regular.txt"]["Size"] == 6
    assert by_path["docs/regular.txt"]["Hashes"]

    # List from nested subdir (rel resolved against marker parent)
    sub = subprocess.run(
        ["rclone", "lsjson", "-R", "--hash", str(root / "docs")], capture_output=True, text=True
    )
    assert sub.returncode == 0
    sub_by_path = {e["Path"]: e for e in json.loads(sub.stdout)}
    assert sub_by_path["sheet.gdoc"]["Size"] == -1
    assert sub_by_path["sheet.gdoc"]["Hashes"] == {}

    # --stat on nested marker match
    stat = subprocess.run(
        ["rclone", "lsjson", "--stat", "--hash", str(nested_doc)], capture_output=True, text=True
    )
    assert stat.returncode == 0
    sobj = json.loads(stat.stdout)
    assert sobj["Size"] == -1
    assert sobj["Hashes"] == {}

    # Env var FAKE_RCLONE_GDOCS
    env_root = tmp_path / "env_drive"
    env_doc = _write(env_root, "notes/plan.doc", b"body")
    fake_rclone.setenv("FAKE_RCLONE_GDOCS", "plan.doc")

    env_list = subprocess.run(
        ["rclone", "lsjson", "-R", "--hash", str(env_root)], capture_output=True, text=True
    )
    env_entry = {e["Path"]: e for e in json.loads(env_list.stdout)}["notes/plan.doc"]
    assert env_entry["Size"] == -1
    assert env_entry["Hashes"] == {}

    env_stat = subprocess.run(
        ["rclone", "lsjson", "--stat", "--hash", str(env_doc)], capture_output=True, text=True
    )
    env_stat_obj = json.loads(env_stat.stdout)
    assert env_stat_obj["Size"] == -1
    assert env_stat_obj["Hashes"] == {}


# ---------------------------------------------------------------------------
# 5. 0-byte hash omission
# ---------------------------------------------------------------------------


def test_empty_file_hashes_default_and_omitted(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "remote"
    empty = _write(root, "zero.txt", b"")

    default_list = json.loads(
        subprocess.run(
            ["rclone", "lsjson", "-R", "--hash", str(root)], capture_output=True, text=True
        ).stdout
    )
    assert "Hashes" in default_list[0]
    assert default_list[0]["Hashes"]["md5"] == "d41d8cd98f00b204e9800998ecf8427e"

    default_stat = json.loads(
        subprocess.run(
            ["rclone", "lsjson", "--stat", "--hash", str(empty)], capture_output=True, text=True
        ).stdout
    )
    assert "Hashes" in default_stat

    fake_rclone.setenv("FAKE_RCLONE_OMIT_EMPTY_HASHES", "1")
    omitted_list = json.loads(
        subprocess.run(
            ["rclone", "lsjson", "-R", "--hash", str(root)], capture_output=True, text=True
        ).stdout
    )
    assert "Hashes" not in omitted_list[0]

    omitted_stat = json.loads(
        subprocess.run(
            ["rclone", "lsjson", "--stat", "--hash", str(empty)], capture_output=True, text=True
        ).stdout
    )
    assert "Hashes" not in omitted_stat


# ---------------------------------------------------------------------------
# 6. check --download --combined & --one-way
# ---------------------------------------------------------------------------


def test_check_combined_status_lines_and_one_way(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    _write(src, "same.txt", b"same")
    _write(dst, "same.txt", b"same")
    _write(src, "only_src.txt", b"src")
    _write(dst, "only_dst.txt", b"dst")
    _write(src, "diff.txt", b"aaa")
    _write(dst, "diff.txt", b"bbb")
    _write(src, "boom.txt", b"err")
    _write(dst, "boom.txt", b"err")

    fake_rclone.setenv("FAKE_RCLONE_CHECK_ERROR", "boom.txt")

    combined = tmp_path / "combined.txt"
    proc = subprocess.run(
        [
            "rclone",
            "check",
            str(src),
            str(dst),
            "--download",
            "--combined",
            str(combined),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    lines = set(combined.read_text(encoding="utf-8").splitlines())
    assert lines == {
        "= same.txt",
        "+ only_src.txt",
        "- only_dst.txt",
        "* diff.txt",
        "! boom.txt",
    }

    # --one-way omits `-`
    combined_ow = tmp_path / "combined_ow.txt"
    proc_ow = subprocess.run(
        [
            "rclone",
            "check",
            str(src),
            str(dst),
            "--download",
            "--one-way",
            "--combined",
            str(combined_ow),
        ],
        capture_output=True,
        text=True,
    )
    assert proc_ow.returncode == 1
    assert set(combined_ow.read_text(encoding="utf-8").splitlines()) == {
        "= same.txt",
        "+ only_src.txt",
        "* diff.txt",
        "! boom.txt",
    }

    # With --files-from-raw
    listing = tmp_path / "files.txt"
    listing.write_text("same.txt\nonly_src.txt\ndiff.txt\nboom.txt\n", encoding="utf-8")
    combined_ff = tmp_path / "combined_ff.txt"
    proc_ff = subprocess.run(
        [
            "rclone",
            "check",
            str(src),
            str(dst),
            "--download",
            "--files-from-raw",
            str(listing),
            "--combined",
            str(combined_ff),
        ],
        capture_output=True,
        text=True,
    )
    assert proc_ff.returncode == 1
    assert set(combined_ff.read_text(encoding="utf-8").splitlines()) == {
        "= same.txt",
        "+ only_src.txt",
        "- only_dst.txt",
        "* diff.txt",
        "! boom.txt",
    }

    # Without --combined (should not crash)
    no_comb = subprocess.run(
        ["rclone", "check", str(src), str(dst), "--download"], capture_output=True
    )
    assert no_comb.returncode == 1


def test_check_one_way_exits_zero_with_only_extra_dst_files(
    tmp_path: Path, fake_rclone: Any
) -> None:
    del fake_rclone
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    _write(src, "same.txt", b"ok")
    _write(dst, "same.txt", b"ok")
    _write(dst, "extra.txt", b"extra")

    combined = tmp_path / "combined.txt"
    proc = subprocess.run(
        [
            "rclone",
            "check",
            str(src),
            str(dst),
            "--download",
            "--one-way",
            "--combined",
            str(combined),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert combined.read_text(encoding="utf-8").splitlines() == ["= same.txt"]


# ---------------------------------------------------------------------------
# 7. --max-transfer soft-cutoff exit code 8
# ---------------------------------------------------------------------------


def test_max_transfer_soft_cutoff_copy(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    for name in ("a.bin", "b.bin", "c.bin"):
        _write(src, name, b"x" * 2048)

    proc = subprocess.run(
        [
            "rclone",
            "copy",
            str(src),
            str(dst),
            "--transfers",
            "1",
            "--max-transfer",
            "1K",
            "--cutoff-mode",
            "soft",
        ],
        capture_output=True,
    )
    assert proc.returncode == 8
    copied = sorted(p.name for p in dst.iterdir())
    assert copied == ["a.bin"]


def test_max_transfer_cutoff_copyto_and_identical_skip(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    src = _write(tmp_path, "src.bin", b"z" * 1024)
    dst_new = tmp_path / "dst_new.bin"
    dst_same = _write(tmp_path, "dst_same.bin", b"z" * 1024)

    blocked = subprocess.run(
        [
            "rclone",
            "copyto",
            str(src),
            str(dst_new),
            "--max-transfer",
            "0",
            "--cutoff-mode",
            "soft",
        ],
        capture_output=True,
    )
    assert blocked.returncode == 8
    assert not dst_new.exists()

    skipped = subprocess.run(
        [
            "rclone",
            "copyto",
            str(src),
            str(dst_same),
            "--max-transfer",
            "0",
            "--cutoff-mode",
            "soft",
        ],
        capture_output=True,
    )
    assert skipped.returncode == 0


def test_fail_after_stops_with_exit_code_8(tmp_path: Path, fake_rclone: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    for name in ("1.txt", "2.txt", "3.txt"):
        _write(src, name, b"payload")
    fake_rclone.setenv("FAKE_RCLONE_FAIL_AFTER", "1")

    proc = subprocess.run(["rclone", "copy", str(src), str(dst)], capture_output=True)
    assert proc.returncode == 8
    assert sorted(p.name for p in dst.iterdir()) == ["1.txt"]


# ---------------------------------------------------------------------------
# 8. Timestamp truncation
# ---------------------------------------------------------------------------


def test_timestamp_truncation_units_and_invalid(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    p = _write(tmp_path, "stamp.txt", b"t", mtime_ns=1_700_000_000_123_456_789)

    def modtime(trunc: str | None) -> str:
        if trunc is None:
            fake_rclone.delenv("FAKE_RCLONE_TIME_TRUNC", raising=False)
        else:
            fake_rclone.setenv("FAKE_RCLONE_TIME_TRUNC", trunc)
        proc = subprocess.run(
            ["rclone", "lsjson", "--stat", str(p)], capture_output=True, text=True
        )
        assert proc.returncode == 0
        return str(json.loads(proc.stdout)["ModTime"])

    assert modtime(None) == "2023-11-14T22:13:20.123456789Z"
    assert modtime("ns") == "2023-11-14T22:13:20.123456789Z"
    assert modtime("us") == "2023-11-14T22:13:20.123456Z"
    assert modtime("ms") == "2023-11-14T22:13:20.123Z"
    assert modtime("s") == "2023-11-14T22:13:20Z"

    fake_rclone.setenv("FAKE_RCLONE_TIME_TRUNC", "bogus")
    with pytest.raises(ValueError, match="invalid FAKE_RCLONE_TIME_TRUNC"):
        subprocess.run(["rclone", "lsjson", "--stat", str(p)], capture_output=True, text=True)


# ---------------------------------------------------------------------------
# 9. Duplicate Drive Path emission
# ---------------------------------------------------------------------------


def test_duplicate_path_emission_marker_and_env(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "drive"
    dup_file = _write(root, "dup.txt", b"dup")
    _write(root, "unique.txt", b"uniq")
    _write(root, ".fake-rclone-duplicates", b"dup.txt\n")

    for cmd in (
        ["rclone", "lsjson", "-R", str(root)],
        ["rclone", "lsjson", "--max-depth", "1", str(root)],
    ):
        entries = json.loads(subprocess.run(cmd, capture_output=True, text=True).stdout)
        dups = [e for e in entries if e["Path"] == "dup.txt"]
        assert len(dups) == 2
        assert len({e["ID"] for e in dups}) == 2
        assert sum(1 for e in entries if e["Path"] == "unique.txt") == 1

    # --stat returns only one object
    stat_obj = json.loads(
        subprocess.run(
            ["rclone", "lsjson", "--stat", str(dup_file)], capture_output=True, text=True
        ).stdout
    )
    assert isinstance(stat_obj, dict)
    assert stat_obj["Path"] == "dup.txt"

    # Env var FAKE_RCLONE_DUPLICATES
    env_root = tmp_path / "env_drive"
    _write(env_root, "twin.txt", b"twin")
    fake_rclone.setenv("FAKE_RCLONE_DUPLICATES", "twin.txt")
    env_entries = json.loads(
        subprocess.run(
            ["rclone", "lsjson", "-R", str(env_root)], capture_output=True, text=True
        ).stdout
    )
    assert len(env_entries) == 2
    assert {e["Path"] for e in env_entries} == {"twin.txt"}
    assert len({e["ID"] for e in env_entries}) == 2


# ---------------------------------------------------------------------------
# 10. In-process dispatch & isolation
# ---------------------------------------------------------------------------


def test_in_process_dispatch_preserves_env_and_argv(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    p = _write(tmp_path, "item.txt", b"data")
    orig_argv = list(sys.argv)
    orig_env = dict(os.environ)

    custom_env = dict(os.environ)
    custom_env["FAKE_RCLONE_MISSING_FILE_RC"] = "4"
    custom_env["TEST_ISOLATION_MARKER"] = "should_not_leak"

    ok = subprocess.run(
        ["rclone", "lsjson", "--stat", str(p)], capture_output=True, env=custom_env
    )
    assert ok.returncode == 0
    assert sys.argv == orig_argv
    assert dict(os.environ) == orig_env

    fail = subprocess.run(
        ["rclone", "cat", str(tmp_path / "missing.txt")], capture_output=True, env=custom_env
    )
    assert fail.returncode == 4
    assert sys.argv == orig_argv
    assert dict(os.environ) == orig_env


def test_in_process_dispatch_per_call_counter_isolation(
    tmp_path: Path, fake_rclone: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    for name in ("a.txt", "b.txt", "c.txt"):
        _write(src, name, b"data")
    dst1 = tmp_path / "dst1"
    dst2 = tmp_path / "dst2"
    fake_rclone.setenv("FAKE_RCLONE_FAIL_AFTER", "1")

    proc1 = subprocess.run(["rclone", "copy", str(src), str(dst1)], capture_output=True)
    proc2 = subprocess.run(["rclone", "copy", str(src), str(dst2)], capture_output=True)

    assert proc1.returncode == 8
    assert proc2.returncode == 8
    assert sorted(p.name for p in dst1.iterdir()) == ["a.txt"]
    assert sorted(p.name for p in dst2.iterdir()) == ["a.txt"]


def test_non_rclone_and_shell_calls_bypass_shim(fake_rclone: Any) -> None:
    del fake_rclone
    py_proc = subprocess.run(
        [sys.executable, "-c", "print('ok')"], capture_output=True, text=True, check=True
    )
    assert py_proc.stdout.strip() == "ok"

    shell_proc = subprocess.run("echo from-shell", shell=True, capture_output=True, text=True)
    assert shell_proc.returncode == 0
    assert shell_proc.stdout.strip() == "from-shell"


def test_subprocess_run_modes(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    p = _write(tmp_path, "bytes.bin", b"\x00\x01abc")
    missing = tmp_path / "missing.bin"

    # capture_output binary bytes
    bin_proc = subprocess.run(["rclone", "cat", str(p)], capture_output=True)
    assert bin_proc.returncode == 0
    assert isinstance(bin_proc.stdout, bytes)
    assert bin_proc.stdout == b"\x00\x01abc"

    # text=True
    txt_proc = subprocess.run(
        ["rclone", "lsjson", "--stat", str(p)], capture_output=True, text=True
    )
    assert isinstance(txt_proc.stdout, str)
    assert json.loads(txt_proc.stdout)["Name"] == "bytes.bin"

    # check=True raising CalledProcessError
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        subprocess.run(["rclone", "cat", str(missing)], capture_output=True, check=True)
    assert exc_info.value.returncode == 3

    # stderr=subprocess.STDOUT
    merged = subprocess.run(
        ["rclone", "cat", str(missing)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    assert merged.returncode == 3
    assert b"object not found" in merged.stdout
    assert merged.stderr is None

    # DEVNULL
    devnull = subprocess.run(
        ["rclone", "cat", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    assert devnull.returncode == 0
    assert devnull.stdout is None
    assert devnull.stderr is None

    # None (unowned streams)
    unowned = subprocess.run(["rclone", "cat", str(missing)])
    assert unowned.returncode == 3
    assert unowned.stdout is None
    assert unowned.stderr is None


def test_subprocess_popen_modes(tmp_path: Path, fake_rclone: Any) -> None:
    del fake_rclone
    root = tmp_path / "remote"
    _write(root, "a.txt", b"a")
    _write(root, "b.txt", b"b")
    missing = tmp_path / "missing.txt"

    # stdout=PIPE line iteration + poll + wait after stdout.close()
    proc = subprocess.Popen(
        ["rclone", "lsjson", "-R", str(root)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    lines = list(proc.stdout)
    assert proc.poll() == 0
    proc.stdout.close()
    assert proc.wait() == 0
    assert len(json.loads("".join(lines))) == 2

    # stderr=caller_file must not be closed
    with tempfile.TemporaryFile() as err_file:
        with subprocess.Popen(["rclone", "cat", str(missing)], stderr=err_file) as p_err:
            assert p_err.wait() == 3
        assert not err_file.closed
        err_file.seek(0)
        assert b"object not found" in err_file.read()

    # communicate() + context manager
    with subprocess.Popen(
        ["rclone", "cat", str(missing)], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as p_comm:
        out, err = p_comm.communicate()
        assert out == b""
        assert b"object not found" in err
        assert p_comm.returncode == 3


# ---------------------------------------------------------------------------
# 11. Dedicated real-subprocess tests (unpatched subprocess.run)
# ---------------------------------------------------------------------------


def test_real_subprocess_path_lookup_and_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = _make_fake_rclone_bin(tmp_path)
    monkeypatch.setenv("PATH", "")
    assert rclone_available() is False

    monkeypatch.setenv("PATH", str(bindir))
    assert rclone_available() is True

    sample = _write(tmp_path, "sample.txt", b"real process")
    proc = subprocess.run(
        ["rclone", "lsjson", "--stat", str(sample)], capture_output=True, text=True
    )
    assert proc.returncode == 0
    obj = json.loads(proc.stdout)
    assert obj["Name"] == "sample.txt"
    assert obj["Size"] == len(b"real process")


def test_subprocess_matches_in_process_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    bindir = _make_fake_rclone_bin(tmp_path)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")

    root = tmp_path / "data"
    sample = _write(root, "file.txt", b"hello world")
    empty_dir = root / "empty"
    empty_dir.mkdir()

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    _write(src, "same.txt", b"same")
    _write(dst, "same.txt", b"same")
    _write(src, "only_src.txt", b"src")
    _write(dst, "only_dst.txt", b"dst")

    cut_src = tmp_path / "cut_src"
    for name in ("a.bin", "b.bin", "c.bin"):
        _write(cut_src, name, b"x" * 2048)

    def run_suite(tag: str) -> dict[str, tuple[int, str, str, str]]:
        results: dict[str, tuple[int, str, str, str]] = {}
        comb_two = tmp_path / f"comb_two_{tag}.txt"
        comb_one = tmp_path / f"comb_one_{tag}.txt"
        cut_dst = tmp_path / f"cut_dst_{tag}"
        commands: dict[str, list[str]] = {
            "stat_file": ["rclone", "lsjson", "--stat", str(sample)],
            "stat_empty_dir": ["rclone", "lsjson", "--stat", str(empty_dir)],
            "list_hash": ["rclone", "lsjson", "-R", "--hash", str(root)],
            "cat_head_file": ["rclone", "cat", "--head", "5", str(sample)],
            "cat_head_dir": ["rclone", "cat", "--head", "5", str(empty_dir)],
            "cat_tail_file": ["rclone", "cat", "--tail", "5", str(sample)],
            "cat_tail_dir": ["rclone", "cat", "--tail", "5", str(empty_dir)],
            "check_two_way": [
                "rclone",
                "check",
                str(src),
                str(dst),
                "--download",
                "--combined",
                str(comb_two),
            ],
            "check_one_way": [
                "rclone",
                "check",
                str(src),
                str(dst),
                "--download",
                "--one-way",
                "--combined",
                str(comb_one),
            ],
            "max_transfer": [
                "rclone",
                "copy",
                str(cut_src),
                str(cut_dst),
                "--transfers",
                "1",
                "--max-transfer",
                "1K",
                "--cutoff-mode",
                "soft",
            ],
        }
        for key, cmd in commands.items():
            proc = subprocess.run(cmd, capture_output=True, text=True)
            extra = ""
            if key == "check_two_way":
                extra = comb_two.read_text(encoding="utf-8")
            elif key == "check_one_way":
                extra = comb_one.read_text(encoding="utf-8")
            elif key == "max_transfer":
                extra = ",".join(sorted(p.name for p in cut_dst.iterdir()))
            results[key] = (proc.returncode, proc.stdout, proc.stderr, extra)
        return results

    assert subprocess.run.__module__ == "subprocess"
    real_results = run_suite("real")

    request.getfixturevalue("fake_rclone")
    assert subprocess.run.__module__ != "subprocess"
    inproc_results = run_suite("inproc")

    assert inproc_results == real_results
    assert real_results["max_transfer"][0] == 8


def test_rmdir_on_regular_file_returns_nonzero(tmp_path: Path, fake_rclone) -> None:
    del fake_rclone
    plain = _write(tmp_path, "plain.txt", b"data")
    proc = subprocess.run(["rclone", "rmdir", str(plain)], capture_output=True, text=True)
    assert proc.returncode == 1
    assert "not a directory" in proc.stderr
    assert plain.read_bytes() == b"data"
