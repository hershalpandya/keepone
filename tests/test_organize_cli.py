import csv
import hashlib
import os
import re
import sqlite3
from pathlib import Path

from conftest import lsjson, write

from keepone.cli import main
from keepone.organize import ORGANIZE_PLAN_FIELDS


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == ORGANIZE_PLAN_FIELDS
        return list(reader)


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _snapshot_db_rows(db_path: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            table: conn.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("meta", "stores", "files", "runs", "journal", "tags")
        }
    finally:
        conn.close()


def test_organize_plan_default_master_and_store_override(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master_high = tmp_path / "master_high"
    master_low = tmp_path / "master_low"
    source = tmp_path / "source"
    out_default = tmp_path / "organize.csv"
    out_override = tmp_path / "override.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(master_low, "Photos/2020/a.jpg", b"low master photo")
    write(master_high, "Photos/2021/b.jpg", b"high master photo")
    write(source, "Photos/2019/c.jpg", b"source photo")

    assert run("add-store", "source", str(source), "--provider", "ssd", "--priority", "50") == 0
    assert (
        run("add-store", "master_low", str(master_low), "--provider", "hdd", "--priority", "100")
        == 0
    )
    assert (
        run("add-store", "master_high", str(master_high), "--provider", "hdd", "--priority", "150")
        == 0
    )
    for name in ("source", "master_low", "master_high"):
        assert run("scan", name) == 0
        assert run("hash", name, "--all") == 0
    assert run("tags", "auto") == 0
    assert run("tags", "add", "master_high:Photos/2021/b.jpg", "month:07") == 0
    capsys.readouterr()

    # Default selects highest-priority Master store (master_high, priority 150)
    assert run("organize", "plan", "--out", str(out_default)) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "master_high" in captured.out
    assert str(out_default) in captured.out
    assert "1 move" in captured.out
    rows = _read_csv(out_default)
    assert len(rows) == 1
    assert rows[0]["store"] == "master_high"
    assert rows[0]["src_path"] == "Photos/2021/b.jpg"
    assert rows[0]["dst_path"] == "Photos/2021/2021-07/b.jpg"

    # --store overrides Master selection
    assert run("organize", "plan", "--store", "source", "--out", str(out_override)) == 0
    captured = capsys.readouterr()
    assert "source" in captured.out
    rows = _read_csv(out_override)
    assert len(rows) == 1
    assert rows[0]["store"] == "source"
    assert rows[0]["src_path"] == "Photos/2019/c.jpg"


def test_organize_plan_strictly_read_only(tmp_path, capsys):
    db_path = tmp_path / "cat.db"
    db = str(db_path)
    master = tmp_path / "master"
    out_csv = tmp_path / "plan.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(master, "Photos/2022/pic.jpg", b"immutable photo bytes")
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto") == 0
    capsys.readouterr()

    db_bytes_before = db_path.read_bytes()
    db_mtime_before = db_path.stat().st_mtime_ns
    rows_before = _snapshot_db_rows(db_path)
    files_before = _snapshot_tree(master)

    assert run("organize", "plan", "--out", str(out_csv)) == 0
    capsys.readouterr()
    assert out_csv.exists()

    assert db_path.read_bytes() == db_bytes_before
    assert db_path.stat().st_mtime_ns == db_mtime_before
    assert _snapshot_db_rows(db_path) == rows_before
    assert _snapshot_tree(master) == files_before


def test_organize_plan_warns_when_catalog_has_no_tags(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    out_csv = tmp_path / "organize.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(master, "inbox/note.txt", b"untagged note")
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    capsys.readouterr()

    assert run("organize", "plan", "--out", str(out_csv)) == 0
    captured = capsys.readouterr()
    assert "warning:" in captured.err
    assert "keepone tags auto" in captured.err
    assert "1 review" in captured.out

    rows = _read_csv(out_csv)
    assert len(rows) == 1
    assert rows[0]["action"] == "review"
    assert rows[0]["dst_path"] == "_Review/inbox/note.txt"
    assert "missing tag: kind" in rows[0]["reason"]


def test_organize_plan_builtin_defaults_and_rules_toml_precedence(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    out_builtin = tmp_path / "builtin.csv"
    out_default_rules = tmp_path / "default_rules.csv"
    out_explicit_rules = tmp_path / "explicit_rules.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(master, "Code/myproj/main.py", b"print('hi')")
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "add", "master:Code/myproj/main.py", "kind:code", "project:myproj") == 0
    capsys.readouterr()

    # Built-in [layout] defaults when no rules.toml exists next to catalog.db
    assert run("organize", "plan", "--out", str(out_builtin)) == 0
    capsys.readouterr()
    rows = _read_csv(out_builtin)
    assert rows[0]["action"] == "keep"
    assert rows[0]["dst_path"] == "Code/myproj/main.py"
    assert rows[0]["rule"] == "code"

    # Default rules.toml next to catalog.db is picked up automatically
    default_rules = tmp_path / "rules.toml"
    default_rules.write_text('[layout]\ncode = "Repos/{project}"\n', encoding="utf-8")
    assert run("organize", "plan", "--out", str(out_default_rules)) == 0
    capsys.readouterr()
    rows = _read_csv(out_default_rules)
    assert rows[0]["action"] == "move"
    assert rows[0]["dst_path"] == "Repos/myproj/main.py"

    # Explicit --rules overrides default rules.toml
    explicit_rules = tmp_path / "custom.toml"
    explicit_rules.write_text('[layout]\ncode = "Src/{project}"\n', encoding="utf-8")
    assert (
        run("organize", "plan", "--rules", str(explicit_rules), "--out", str(out_explicit_rules))
        == 0
    )
    capsys.readouterr()
    rows = _read_csv(out_explicit_rules)
    assert rows[0]["action"] == "move"
    assert rows[0]["dst_path"] == "Src/myproj/main.py"


def test_organize_plan_fail_fast_errors(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    ssd = tmp_path / "ssd"

    def run(*a):
        return main(["--catalog", db, *a])

    write(ssd, "a.txt", b"hello")
    assert run("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "20") == 0
    assert run("scan", "ssd") == 0
    capsys.readouterr()

    # No Master store configured (only priority 20)
    assert run("organize", "plan", "--out", str(tmp_path / "no_master.csv")) == 1
    assert "error:" in capsys.readouterr().err

    # Unknown --store
    assert (
        run("organize", "plan", "--store", "nonexistent", "--out", str(tmp_path / "bad_store.csv"))
        == 1
    )
    assert "error:" in capsys.readouterr().err

    # Missing explicit --rules file
    assert (
        run(
            "organize",
            "plan",
            "--store",
            "ssd",
            "--rules",
            str(tmp_path / "missing.toml"),
            "--out",
            str(tmp_path / "missing_rules.csv"),
        )
        == 1
    )
    assert "error:" in capsys.readouterr().err

    # Invalid TOML syntax
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("[layout\nphoto = 'Photos/{year}'\n", encoding="utf-8")
    assert (
        run(
            "organize",
            "plan",
            "--store",
            "ssd",
            "--rules",
            str(bad_toml),
            "--out",
            str(tmp_path / "bad_toml.csv"),
        )
        == 1
    )
    assert "error:" in capsys.readouterr().err

    # Invalid [layout] template syntax
    bad_template = tmp_path / "bad_template.toml"
    bad_template.write_text('[layout]\nphoto = "Photos/{year"\n', encoding="utf-8")
    assert (
        run(
            "organize",
            "plan",
            "--store",
            "ssd",
            "--rules",
            str(bad_template),
            "--out",
            str(tmp_path / "bad_template.csv"),
        )
        == 1
    )
    assert "error:" in capsys.readouterr().err


def test_organize_plan_csv_actions_exclusions_collisions_and_review_rerun(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    out_csv = tmp_path / "organize.csv"
    out_rerun = tmp_path / "rerun.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    # Local store files: keep, move, collision (2 moving files -> same target), review, .keepone/
    write(master, "Bundles/alpha/readme.txt", b"already organized")
    write(master, "unsorted/a/item.txt", b"first moving item")
    write(master, "unsorted/b/item.txt", b"second moving item")
    write(master, "loose/unknown.bin", b"needs review")
    write(master, ".keepone/internal.db", b"should be excluded")

    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0

    # Cloud store to verify size == -1 cloud-native doc is skipped
    listing = tmp_path / "gdrive.lsjson"
    md5 = hashlib.md5(b"cloud regular").hexdigest()
    listing.write_text(
        lsjson(
            [
                {"Path": "Docs/My Google Doc.docx", "Size": -1, "Hashes": {}},
                {"Path": "Photos/cloud.jpg", "Size": 13, "Hashes": {"md5": md5}},
            ]
        ),
        encoding="utf-8",
    )
    assert run("add-store", "gdrive", "gdrive:", "--provider", "rclone", "--priority", "50") == 0
    assert run("scan", "gdrive", "--json", str(listing)) == 0

    # Tag files deterministically
    assert (
        run("tags", "add", "master:Bundles/alpha/readme.txt", "kind:bundle", "name:alpha") == 0
    )
    assert run("tags", "add", "master:unsorted/a/item.txt", "kind:bundle", "name:beta") == 0
    assert run("tags", "add", "master:unsorted/b/item.txt", "kind:bundle", "name:beta") == 0
    capsys.readouterr()

    # Check local master plan (keep + move + collision + review + .keepone excluded)
    assert run("organize", "plan", "--out", str(out_csv)) == 0
    summary_out = capsys.readouterr().out
    assert "2 move" in summary_out
    assert "1 review" in summary_out
    assert "1 keep" in summary_out
    assert "0 skip" in summary_out

    rows = _read_csv(out_csv)
    by_src = {r["src_path"]: r for r in rows}
    assert ".keepone/internal.db" not in by_src

    assert by_src["Bundles/alpha/readme.txt"]["action"] == "keep"
    assert by_src["Bundles/alpha/readme.txt"]["dst_path"] == "Bundles/alpha/readme.txt"
    assert by_src["Bundles/alpha/readme.txt"]["rule"] == "bundle"

    assert by_src["unsorted/a/item.txt"]["action"] == "move"
    assert by_src["unsorted/a/item.txt"]["dst_path"] == "Bundles/beta/item.txt"
    assert by_src["unsorted/a/item.txt"]["rule"] == "bundle"

    assert by_src["unsorted/b/item.txt"]["action"] == "move"
    assert by_src["unsorted/b/item.txt"]["dst_path"] == "Bundles/beta/item (2).txt"
    assert "collision resolved" in by_src["unsorted/b/item.txt"]["reason"]

    assert by_src["loose/unknown.bin"]["action"] == "review"
    assert by_src["loose/unknown.bin"]["dst_path"] == "_Review/loose/unknown.bin"
    assert "missing tag: kind" in by_src["loose/unknown.bin"]["reason"]

    # Verify cloud-native doc (size == -1) produces action=skip
    out_cloud = tmp_path / "cloud.csv"
    assert run("organize", "plan", "--store", "gdrive", "--out", str(out_cloud)) == 0
    cloud_out = capsys.readouterr().out
    assert "1 skip" in cloud_out
    cloud_rows = _read_csv(out_cloud)
    cloud_by_src = {r["src_path"]: r for r in cloud_rows}
    assert cloud_by_src["Docs/My Google Doc.docx"]["action"] == "skip"
    assert cloud_by_src["Docs/My Google Doc.docx"]["dst_path"] == ""
    assert cloud_by_src["Docs/My Google Doc.docx"]["reason"] == "cloud-native doc"

    # Re-running organize plan after a file is already in _Review/ keeps it without nesting
    src_file = master / "loose" / "unknown.bin"
    dst_file = master / "_Review" / "loose" / "unknown.bin"
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src_file, dst_file)
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    capsys.readouterr()

    assert run("organize", "plan", "--out", str(out_rerun)) == 0
    capsys.readouterr()
    rerun_by_src = {r["src_path"]: r for r in _read_csv(out_rerun)}
    assert "_Review/loose/unknown.bin" in rerun_by_src
    review_row = rerun_by_src["_Review/loose/unknown.bin"]
    assert review_row["action"] == "keep"
    assert review_row["dst_path"] == "_Review/loose/unknown.bin"
    assert "_Review/_Review/" not in review_row["dst_path"]


def _extract_run_id(stdout: str) -> str:
    match = re.search(r"Run id:\s+(\S+)", stdout)
    assert match is not None, f"run id not found in stdout:\n{stdout}"
    return match.group(1)


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=ORGANIZE_PLAN_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def test_organize_apply_dry_run_apply_and_undo_e2e(tmp_path, capsys):
    db_path = tmp_path / "cat.db"
    db = str(db_path)
    master = tmp_path / "master"
    plan_csv = tmp_path / "organize.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(master, "inbox/deep/pic.jpg", b"vacation photo")
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto") == 0
    assert run("tags", "add", "master:inbox/deep/pic.jpg", "year:2024", "month:05") == 0
    assert run("organize", "plan", "--out", str(plan_csv)) == 0
    capsys.readouterr()

    # 1. Dry run: zero filesystem and catalog changes.
    files_before = _snapshot_tree(master)
    rows_before = _snapshot_db_rows(db_path)
    assert run("organize", "apply", str(plan_csv), "--dry-run") == 0
    dry_out = capsys.readouterr()
    assert dry_out.err == ""
    assert "Dry run:" in dry_out.out
    assert "would move 1 file(s)" in dry_out.out
    assert _snapshot_tree(master) == files_before
    assert _snapshot_db_rows(db_path) == rows_before

    # 2. Live apply: moves file, prunes empty dirs, prints run id.
    assert run("organize", "apply", str(plan_csv)) == 0
    apply_out = capsys.readouterr()
    assert apply_out.err == ""
    assert "Moved 1 file(s)" in apply_out.out
    assert "pruned 2 empty dir(s)" in apply_out.out
    run_id = _extract_run_id(apply_out.out)
    assert f"keepone organize undo {run_id}" in apply_out.out

    assert (master / "Photos/2024/2024-05/pic.jpg").read_bytes() == b"vacation photo"
    assert not (master / "inbox").exists()

    # 3. Undo: restores file and prunes vacated destination dirs.
    assert run("organize", "undo", run_id) == 0
    undo_out = capsys.readouterr()
    assert undo_out.err == ""
    assert "Restored 1 file(s)" in undo_out.out
    assert "pruned 3 empty dir(s)" in undo_out.out
    assert (master / "inbox/deep/pic.jpg").read_bytes() == b"vacation photo"
    assert not (master / "Photos").exists()


def test_organize_apply_and_undo_no_prune(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    plan_csv = tmp_path / "organize.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(master, "old/sub/pic.jpg", b"keep empty dirs")
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto") == 0
    assert run("tags", "add", "master:old/sub/pic.jpg", "year:2023", "month:01") == 0
    assert run("organize", "plan", "--out", str(plan_csv)) == 0
    capsys.readouterr()

    assert run("organize", "apply", str(plan_csv), "--no-prune") == 0
    apply_out = capsys.readouterr()
    assert "pruned" not in apply_out.out
    run_id = _extract_run_id(apply_out.out)
    assert (master / "old/sub").is_dir()
    assert (master / "Photos/2023/2023-01/pic.jpg").read_bytes() == b"keep empty dirs"

    assert run("organize", "undo", run_id, "--no-prune") == 0
    undo_out = capsys.readouterr()
    assert "pruned" not in undo_out.out
    assert (master / "Photos/2023/2023-01").is_dir()
    assert (master / "old/sub/pic.jpg").read_bytes() == b"keep empty dirs"


def test_organize_apply_honors_user_edited_csv_and_skips_live_collision(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    plan_csv = tmp_path / "organize.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(master, "inbox/a.jpg", b"photo a")
    write(master, "inbox/b.jpg", b"photo b")
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto") == 0
    assert run("tags", "add", "master:inbox/a.jpg", "year:2024", "month:02") == 0
    assert run("tags", "add", "master:inbox/b.jpg", "year:2024", "month:03") == 0
    assert run("organize", "plan", "--out", str(plan_csv)) == 0
    capsys.readouterr()

    # User edits a.jpg destination; b.jpg encounters a live collision created after planning.
    rows = _read_csv(plan_csv)
    for row in rows:
        if row["src_path"] == "inbox/a.jpg":
            row["dst_path"] = "Custom/Trips/a.jpg"
    _write_csv(plan_csv, rows)
    write(master, "Photos/2024/2024-03/b.jpg", b"existing intruder")

    assert run("organize", "apply", str(plan_csv)) == 0
    out = capsys.readouterr().out
    assert "Moved 1 file(s)" in out
    assert "skipped 1" in out
    assert "inbox/b.jpg" in out
    assert "destination already exists" in out

    assert (master / "Custom/Trips/a.jpg").read_bytes() == b"photo a"
    assert not (master / "inbox/a.jpg").exists()
    assert (master / "inbox/b.jpg").read_bytes() == b"photo b"
    assert (master / "Photos/2024/2024-03/b.jpg").read_bytes() == b"existing intruder"


def test_organize_cloud_store_plan_apply_undo_e2e(tmp_path, capsys, fake_rclone):
    db = str(tmp_path / "cat.db")
    cloud_root = tmp_path / "gdrive-root"
    plan_csv = tmp_path / "cloud_organize.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    payload = b"cloud photo bytes"
    write(cloud_root, "unsorted/deep/sky.jpg", payload)
    assert run("add-store", "gd", str(cloud_root), "--provider", "gdrive", "--priority", "100") == 0
    assert run("scan", "gd") == 0
    assert run("tags", "auto") == 0
    assert run("tags", "add", "gd:unsorted/deep/sky.jpg", "year:2025", "month:08") == 0
    assert run("organize", "plan", "--store", "gd", "--out", str(plan_csv)) == 0
    capsys.readouterr()

    assert run("organize", "apply", str(plan_csv)) == 0
    apply_out = capsys.readouterr().out
    assert "Moved 1 file(s)" in apply_out
    run_id = _extract_run_id(apply_out)
    assert (cloud_root / "Photos/2025/2025-08/sky.jpg").read_bytes() == payload
    assert not (cloud_root / "unsorted").exists()

    assert run("organize", "undo", run_id) == 0
    undo_out = capsys.readouterr().out
    assert "Restored 1 file(s)" in undo_out
    assert (cloud_root / "unsorted/deep/sky.jpg").read_bytes() == payload
    assert not (cloud_root / "Photos").exists()


def test_organize_apply_and_undo_error_handling(tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    assert run("init") == 0
    capsys.readouterr()

    # Missing CSV on organize apply
    assert run("organize", "apply", str(tmp_path / "does-not-exist.csv")) == 1
    assert "error:" in capsys.readouterr().err

    # Invalid CSV (missing required columns)
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("col1,col2\na,b\n", encoding="utf-8")
    assert run("organize", "apply", str(bad_csv)) == 1
    assert "error:" in capsys.readouterr().err

    # Unknown run_id on organize undo
    assert run("organize", "undo", "unknown-run-id") == 1
    assert "error:" in capsys.readouterr().err


def _catalog_paths(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {r[0] for r in conn.execute("SELECT rel_path FROM files WHERE present = 1")}
    finally:
        conn.close()


def test_organize_sidecars_local_plan_apply_undo_e2e(tmp_path, capsys):
    db_path = tmp_path / "cat.db"
    db = str(db_path)
    master = tmp_path / "master"
    plan_csv = tmp_path / "organize.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    # Photo + <filename>.xmp
    write(master, "inbox/p1/shot.jpg", b"photo-1")
    write(master, "inbox/p1/shot.jpg.xmp", b"photo-1-xmp")
    # Video + <stem>.xmp
    write(master, "inbox/v1/clip.mp4", b"video-1")
    write(master, "inbox/v1/clip.xmp", b"video-1-xmp")
    # Photo without year/month -> _Review/ with its Sidecar
    write(master, "inbox/rev/nodate.jpg", b"review-photo")
    write(master, "inbox/rev/nodate.jpg.xmp", b"review-photo-xmp")
    # Collision pair
    write(master, "inbox/c1/IMG_1234.jpg", b"collision-1")
    write(master, "inbox/c1/IMG_1234.jpg.xmp", b"collision-1-xmp")
    write(master, "inbox/c2/IMG_1234.jpg", b"collision-2")
    write(master, "inbox/c2/IMG_1234.jpg.xmp", b"collision-2-xmp")
    # Orphaned .xmp -> _Review/
    write(master, "inbox/orphan/lone.xmp", b"orphan-xmp")

    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "add", "master:inbox/p1/shot.jpg", "kind:photo", "year:2024", "month:05") == 0
    assert run("tags", "add", "master:inbox/v1/clip.mp4", "kind:video", "year:2024", "month:06") == 0
    assert run("tags", "add", "master:inbox/rev/nodate.jpg", "kind:photo") == 0
    assert (
        run("tags", "add", "master:inbox/c1/IMG_1234.jpg", "kind:photo", "year:2024", "month:07")
        == 0
    )
    assert (
        run("tags", "add", "master:inbox/c2/IMG_1234.jpg", "kind:photo", "year:2024", "month:07")
        == 0
    )
    capsys.readouterr()

    original_tree = _snapshot_tree(master)
    original_paths = set(original_tree)

    assert run("organize", "plan", "--out", str(plan_csv)) == 0
    capsys.readouterr()
    by_src = {r["src_path"]: r for r in _read_csv(plan_csv)}

    assert by_src["inbox/p1/shot.jpg"]["dst_path"] == "Photos/2024/2024-05/shot.jpg"
    assert by_src["inbox/p1/shot.jpg.xmp"]["dst_path"] == "Photos/2024/2024-05/shot.jpg.xmp"
    assert by_src["inbox/p1/shot.jpg.xmp"]["rule"] == "sidecar"

    assert by_src["inbox/v1/clip.mp4"]["dst_path"] == "Videos/Home/2024/2024-06/clip.mp4"
    assert by_src["inbox/v1/clip.xmp"]["dst_path"] == "Videos/Home/2024/2024-06/clip.xmp"
    assert by_src["inbox/v1/clip.xmp"]["rule"] == "sidecar"

    assert by_src["inbox/rev/nodate.jpg"]["action"] == "review"
    assert by_src["inbox/rev/nodate.jpg"]["dst_path"] == "_Review/inbox/rev/nodate.jpg"
    assert by_src["inbox/rev/nodate.jpg.xmp"]["action"] == "review"
    assert by_src["inbox/rev/nodate.jpg.xmp"]["dst_path"] == "_Review/inbox/rev/nodate.jpg.xmp"

    assert by_src["inbox/c1/IMG_1234.jpg"]["dst_path"] == "Photos/2024/2024-07/IMG_1234.jpg"
    assert (
        by_src["inbox/c1/IMG_1234.jpg.xmp"]["dst_path"] == "Photos/2024/2024-07/IMG_1234.jpg.xmp"
    )
    assert by_src["inbox/c2/IMG_1234.jpg"]["dst_path"] == "Photos/2024/2024-07/IMG_1234 (2).jpg"
    assert (
        by_src["inbox/c2/IMG_1234.jpg.xmp"]["dst_path"]
        == "Photos/2024/2024-07/IMG_1234 (2).jpg.xmp"
    )

    assert by_src["inbox/orphan/lone.xmp"]["action"] == "review"
    assert by_src["inbox/orphan/lone.xmp"]["dst_path"] == "_Review/inbox/orphan/lone.xmp"

    # Apply moves every parent and Sidecar, prunes empty inbox/, updates catalog.
    assert run("organize", "apply", str(plan_csv)) == 0
    apply_out = capsys.readouterr().out
    assert "Moved 11 file(s)" in apply_out
    run_id = _extract_run_id(apply_out)

    expected_after_apply = {
        "Photos/2024/2024-05/shot.jpg": b"photo-1",
        "Photos/2024/2024-05/shot.jpg.xmp": b"photo-1-xmp",
        "Videos/Home/2024/2024-06/clip.mp4": b"video-1",
        "Videos/Home/2024/2024-06/clip.xmp": b"video-1-xmp",
        "_Review/inbox/rev/nodate.jpg": b"review-photo",
        "_Review/inbox/rev/nodate.jpg.xmp": b"review-photo-xmp",
        "Photos/2024/2024-07/IMG_1234.jpg": b"collision-1",
        "Photos/2024/2024-07/IMG_1234.jpg.xmp": b"collision-1-xmp",
        "Photos/2024/2024-07/IMG_1234 (2).jpg": b"collision-2",
        "Photos/2024/2024-07/IMG_1234 (2).jpg.xmp": b"collision-2-xmp",
        "_Review/inbox/orphan/lone.xmp": b"orphan-xmp",
    }
    assert _snapshot_tree(master) == expected_after_apply
    assert not (master / "inbox").exists()
    assert _catalog_paths(db_path) == set(expected_after_apply)

    # Undo restores every parent and Sidecar to its original path and prunes empty destinations.
    assert run("organize", "undo", run_id) == 0
    undo_out = capsys.readouterr().out
    assert "Restored 11 file(s)" in undo_out
    assert _snapshot_tree(master) == original_tree
    assert _catalog_paths(db_path) == original_paths
    assert not (master / "Photos").exists()
    assert not (master / "Videos").exists()
    assert not (master / "_Review").exists()


def test_organize_sidecars_csv_veto_and_edit_e2e(tmp_path, capsys):
    db_path = tmp_path / "cat.db"
    db = str(db_path)
    master = tmp_path / "master"
    plan_csv = tmp_path / "organize.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(master, "inbox/veto.jpg", b"veto-jpg")
    write(master, "inbox/veto.jpg.xmp", b"veto-xmp")
    write(master, "inbox/edit.jpg", b"edit-jpg")
    write(master, "inbox/edit.jpg.xmp", b"edit-xmp")

    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto") == 0
    assert run("tags", "add", "master:inbox/veto.jpg", "year:2024", "month:01") == 0
    assert run("tags", "add", "master:inbox/edit.jpg", "year:2024", "month:02") == 0
    assert run("organize", "plan", "--out", str(plan_csv)) == 0
    capsys.readouterr()

    # Veto veto.jpg (skip) and edit edit.jpg dst_path; leave both Sidecar rows untouched.
    rows = _read_csv(plan_csv)
    for row in rows:
        if row["src_path"] == "inbox/veto.jpg":
            row["action"] = "skip"
        elif row["src_path"] == "inbox/edit.jpg":
            row["dst_path"] = "Albums/Summer/beach.jpg"
    _write_csv(plan_csv, rows)

    assert run("organize", "apply", str(plan_csv)) == 0
    apply_out = capsys.readouterr().out
    assert "Moved 2 file(s)" in apply_out
    assert "skipped 1" in apply_out
    run_id = _extract_run_id(apply_out)

    assert _snapshot_tree(master) == {
        "inbox/veto.jpg": b"veto-jpg",
        "inbox/veto.jpg.xmp": b"veto-xmp",
        "Albums/Summer/beach.jpg": b"edit-jpg",
        "Albums/Summer/beach.jpg.xmp": b"edit-xmp",
    }
    assert _catalog_paths(db_path) == {
        "inbox/veto.jpg",
        "inbox/veto.jpg.xmp",
        "Albums/Summer/beach.jpg",
        "Albums/Summer/beach.jpg.xmp",
    }

    assert run("organize", "undo", run_id) == 0
    undo_out = capsys.readouterr().out
    assert "Restored 2 file(s)" in undo_out
    assert _snapshot_tree(master) == {
        "inbox/veto.jpg": b"veto-jpg",
        "inbox/veto.jpg.xmp": b"veto-xmp",
        "inbox/edit.jpg": b"edit-jpg",
        "inbox/edit.jpg.xmp": b"edit-xmp",
    }
    assert not (master / "Albums").exists()


def test_organize_sidecars_cloud_plan_apply_undo_e2e(tmp_path, capsys, fake_rclone):
    db_path = tmp_path / "cat.db"
    db = str(db_path)
    cloud_root = tmp_path / "gdrive-root"
    plan_csv = tmp_path / "cloud_sidecars.csv"

    def run(*a):
        return main(["--catalog", db, *a])

    write(cloud_root, "unsorted/trip/IMG_0099.jpg", b"cloud-photo")
    write(cloud_root, "unsorted/trip/IMG_0099.jpg.xmp", b"cloud-xmp")

    assert run("add-store", "gd", str(cloud_root), "--provider", "gdrive", "--priority", "100") == 0
    assert run("scan", "gd") == 0
    assert run("tags", "auto") == 0
    assert run("tags", "add", "gd:unsorted/trip/IMG_0099.jpg", "year:2025", "month:09") == 0
    assert run("organize", "plan", "--store", "gd", "--out", str(plan_csv)) == 0
    capsys.readouterr()

    by_src = {r["src_path"]: r for r in _read_csv(plan_csv)}
    assert by_src["unsorted/trip/IMG_0099.jpg"]["dst_path"] == "Photos/2025/2025-09/IMG_0099.jpg"
    assert (
        by_src["unsorted/trip/IMG_0099.jpg.xmp"]["dst_path"]
        == "Photos/2025/2025-09/IMG_0099.jpg.xmp"
    )

    assert run("organize", "apply", str(plan_csv)) == 0
    apply_out = capsys.readouterr().out
    assert "Moved 2 file(s)" in apply_out
    run_id = _extract_run_id(apply_out)

    assert _snapshot_tree(cloud_root) == {
        "Photos/2025/2025-09/IMG_0099.jpg": b"cloud-photo",
        "Photos/2025/2025-09/IMG_0099.jpg.xmp": b"cloud-xmp",
    }
    assert not (cloud_root / "unsorted").exists()

    assert run("organize", "undo", run_id) == 0
    undo_out = capsys.readouterr().out
    assert "Restored 2 file(s)" in undo_out
    assert _snapshot_tree(cloud_root) == {
        "unsorted/trip/IMG_0099.jpg": b"cloud-photo",
        "unsorted/trip/IMG_0099.jpg.xmp": b"cloud-xmp",
    }
    assert not (cloud_root / "Photos").exists()


def test_organize_twice_override_is_idempotent_via_cli(tmp_path, capsys):
    db_path = tmp_path / "cat.db"
    db = str(db_path)
    master = tmp_path / "master"
    rules = tmp_path / "rules.toml"
    plan1_csv = tmp_path / "plan1.csv"
    plan2_csv = tmp_path / "plan2.csv"

    rules.write_text(
        """
[[override]]
match = ["Tax Returns"]
to = "Archive/Taxes/{subpath?}"
""",
        encoding="utf-8",
    )

    write(master, "Drop/Tax Returns/2024/w2.pdf", b"2024 w2 bytes")

    def run(*a):
        return main(["--catalog", db, *a])

    assert run("add-store", "master", str(master), "--provider", "ssd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    capsys.readouterr()

    assert run("organize", "plan", "--rules", str(rules), "--out", str(plan1_csv)) == 0
    rows1 = {r["src_path"]: r for r in _read_csv(plan1_csv)}
    assert rows1["Drop/Tax Returns/2024/w2.pdf"]["action"] == "move"
    assert rows1["Drop/Tax Returns/2024/w2.pdf"]["dst_path"] == "Archive/Taxes/2024/w2.pdf"
    assert rows1["Drop/Tax Returns/2024/w2.pdf"]["rule"] == "override[1]"

    assert run("organize", "apply", str(plan1_csv)) == 0
    capsys.readouterr()

    # Second plan must keep the file under Archive/Taxes/2024/w2.pdf via Known Path memory
    # rather than falling back to [layout] or _Review/.
    assert run("organize", "plan", "--rules", str(rules), "--out", str(plan2_csv)) == 0
    rows2 = {r["src_path"]: r for r in _read_csv(plan2_csv)}
    assert rows2["Archive/Taxes/2024/w2.pdf"]["action"] == "keep"
    assert rows2["Archive/Taxes/2024/w2.pdf"]["dst_path"] == "Archive/Taxes/2024/w2.pdf"
    assert rows2["Archive/Taxes/2024/w2.pdf"]["rule"] == "override[1]"
