import csv
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

from conftest import write

from keepone.cli import main
from keepone.organize import ORGANIZE_PLAN_FIELDS


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == ORGANIZE_PLAN_FIELDS
        return list(reader)


def _extract_run_id(output: str) -> str:
    match = re.search(r"Run id:\s+(\S+)", output)
    assert match is not None, f"missing run id in output:\n{output}"
    return match.group(1)


def _wipe_dir(path: Path) -> None:
    for child in list(path.iterdir()):
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def test_slice_2_1_local_master_full_lifecycle(tmp_path, capsys):
    db1 = str(tmp_path / "cat1.db")
    db2 = str(tmp_path / "cat2.db")
    ssd = tmp_path / "ssd"
    master = tmp_path / "master"
    master.mkdir()
    rules = tmp_path / "rules.toml"
    plan1 = tmp_path / "plan1.csv"
    plan2 = tmp_path / "plan2.csv"
    export_jsonl = tmp_path / "tags.jsonl"

    rules.write_text(
        """
[tags.school]
UCLA = ["UCLA"]

[tags.event]
"Paris Trip" = ["Paris Trip"]

[[override]]
match = ["Federal"]
to = "Archive/Taxes/{subpath?}"

[[override]]
match = ["ClientWork"]
to = "ClientArchive"
""",
        encoding="utf-8",
    )

    write(ssd, "UCLA/CS 31/syllabus.pdf", b"cs 31 syllabus content")
    write(ssd, "Taxes/Federal/2023/w2.pdf", b"federal w2 2023 content")
    write(ssd, "Trips/Paris Trip 2014/IMG_20140715_120000.jpg", b"paris eiffel photo bytes")
    write(ssd, "ClientWork/AcmeBundle/.keepone-bundle", b"")
    write(ssd, "ClientWork/AcmeBundle/brief.txt", b"acme bundle brief text")

    def run1(*a: str) -> int:
        return main(["--catalog", db1, *a])

    assert run1("init") == 0
    assert run1("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "20") == 0
    assert run1("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run1("scan", "ssd") == 0
    assert run1("hash", "ssd", "--all") == 0
    assert run1("consolidate", "--from", "ssd", "--to", "master") == 0
    assert run1("tags", "auto", "--rules", str(rules)) == 0
    assert run1("organize", "plan", "--rules", str(rules), "--out", str(plan1)) == 0
    assert run1("organize", "apply", str(plan1)) == 0
    capsys.readouterr()

    # Verify files moved to expected organised locations on master.
    expected_paths = {
        "Documents/School/UCLA/CS 31/syllabus.pdf": b"cs 31 syllabus content",
        "Archive/Taxes/2023/w2.pdf": b"federal w2 2023 content",
        "Photos/2014/2014-07 Paris Trip/IMG_20140715_120000.jpg": b"paris eiffel photo bytes",
        "ClientArchive/AcmeBundle/.keepone-bundle": b"",
        "ClientArchive/AcmeBundle/brief.txt": b"acme bundle brief text",
    }
    for rel, content in expected_paths.items():
        dst = master / rel
        assert dst.is_file(), f"expected organised file missing: {rel}"
        assert dst.read_bytes() == content

    # Wipe & re-scan old Store (ssd) under its existing Store name, reusing one old path.
    _wipe_dir(ssd)
    write(ssd, "UCLA/CS 31/syllabus.pdf", b"completely unrelated replacement bytes")
    assert run1("scan", "ssd") == 0
    assert run1("hash", "ssd", "--all") == 0
    assert run1("tags", "export", str(export_jsonl)) == 0
    capsys.readouterr()

    # Create a fresh Catalog registering ONLY master, scan/hash it, and import tags.
    def run2(*a: str) -> int:
        return main(["--catalog", db2, *a])

    assert run2("init") == 0
    assert run2("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run2("scan", "master") == 0
    assert run2("hash", "master", "--all") == 0
    assert run2("tags", "import", str(export_jsonl)) == 0
    assert run2("tags", "auto", "--rules", str(rules)) == 0
    assert run2("organize", "plan", "--rules", str(rules), "--out", str(plan2)) == 0
    capsys.readouterr()

    # Every organised file plans as "keep" and none regresses to _Review/.
    rows2 = _read_csv(plan2)
    assert len(rows2) == len(expected_paths)
    for row in rows2:
        assert row["action"] == "keep", f"unexpected action for {row['src_path']}: {row}"
        assert row["action"] != "review"
        assert not row["dst_path"].startswith("_Review/")

    # find locates files by historical folder names from the wiped ssd.
    for term, expected_master_ref in (
        ("CS 31", "master:Documents/School/UCLA/CS 31/syllabus.pdf"),
        ("Federal", "master:Archive/Taxes/2023/w2.pdf"),
        ("Paris", "master:Photos/2014/2014-07 Paris Trip/IMG_20140715_120000.jpg"),
    ):
        assert run2("find", term) == 0
        out = capsys.readouterr().out
        assert expected_master_ref in out, f"find {term!r} missing {expected_master_ref}:\n{out}"

    # tags show on organised file in master prints "Previously seen at:" with historical ssd path.
    assert run2("tags", "show", "master:Documents/School/UCLA/CS 31/syllabus.pdf") == 0
    show_out = capsys.readouterr().out
    assert "Previously seen at:" in show_out
    assert "ssd:UCLA/CS 31/syllabus.pdf" in show_out

    assert run2("tags", "show", "master:Archive/Taxes/2023/w2.pdf") == 0
    show_tax = capsys.readouterr().out
    assert "Previously seen at:" in show_tax
    assert "ssd:Taxes/Federal/2023/w2.pdf" in show_tax

    # tags suggest on the fresh Catalog still surfaces historical folder names from Known Paths.
    assert run2("tags", "suggest", "--min-files", "1") == 0
    suggest_out = capsys.readouterr().out
    assert any(
        token in suggest_out.lower() for token in ("cs 31", "federal", "paris", "ucla")
    ), f"tags suggest missing historical folder names:\n{suggest_out}"


def test_slice_2_1_cloud_master_full_lifecycle(tmp_path, capsys, fake_rclone):
    db1 = str(tmp_path / "cat1.db")
    db2 = str(tmp_path / "cat2.db")
    ssd = tmp_path / "ssd"
    cloud_root = tmp_path / "gdrive-root"
    cloud_root.mkdir()
    # Hardening T5: emulate real Google Drive (md5 only, no sha256) so cross-hash
    # Known Path reconciliation (md5 <-> sha256) is actually exercised end-to-end.
    (cloud_root / ".fake-rclone-hashes").write_text("md5\n", encoding="utf-8")
    rules = tmp_path / "rules.toml"
    plan1 = tmp_path / "plan1.csv"
    plan2 = tmp_path / "plan2.csv"
    export_jsonl = tmp_path / "tags.jsonl"

    rules.write_text(
        """
[tags.school]
UCLA = ["UCLA"]

[[override]]
match = ["Federal"]
to = "Archive/Taxes/{subpath?}"
""",
        encoding="utf-8",
    )

    write(ssd, "UCLA/CS 31/syllabus.pdf", b"cloud cs 31 syllabus")
    write(ssd, "Taxes/Federal/2023/w2.pdf", b"cloud federal w2 2023")

    def run1(*a: str) -> int:
        return main(["--catalog", db1, *a])

    assert run1("init") == 0
    assert run1("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "20") == 0
    assert (
        run1("add-store", "master", str(cloud_root), "--provider", "gdrive", "--priority", "100")
        == 0
    )
    assert run1("scan", "ssd") == 0
    assert run1("hash", "ssd", "--all") == 0
    assert run1("consolidate", "--from", "ssd", "--to", "master") == 0
    assert run1("tags", "auto", "--rules", str(rules)) == 0
    assert run1("organize", "plan", "--rules", str(rules), "--out", str(plan1)) == 0
    assert run1("organize", "apply", str(plan1)) == 0
    capsys.readouterr()

    assert (
        cloud_root / "Documents/School/UCLA/CS 31/syllabus.pdf"
    ).read_bytes() == b"cloud cs 31 syllabus"
    assert (cloud_root / "Archive/Taxes/2023/w2.pdf").read_bytes() == b"cloud federal w2 2023"

    # Wipe ssd and rescan under its existing Store name.
    _wipe_dir(ssd)
    assert run1("scan", "ssd") == 0
    assert run1("tags", "export", str(export_jsonl)) == 0
    capsys.readouterr()

    # Fresh Catalog with only the cloud master.
    def run2(*a: str) -> int:
        return main(["--catalog", db2, *a])

    assert run2("init") == 0
    assert (
        run2("add-store", "master", str(cloud_root), "--provider", "gdrive", "--priority", "100")
        == 0
    )
    assert run2("scan", "master") == 0
    assert run2("tags", "import", str(export_jsonl)) == 0
    assert run2("tags", "auto", "--rules", str(rules)) == 0
    assert run2("organize", "plan", "--rules", str(rules), "--out", str(plan2)) == 0
    capsys.readouterr()

    rows2 = _read_csv(plan2)
    assert len(rows2) == 2
    for row in rows2:
        assert row["action"] == "keep", f"unexpected action for {row['src_path']}: {row}"
        assert row["action"] != "review"
        assert not row["dst_path"].startswith("_Review/")

    assert run2("find", "CS 31") == 0
    assert "master:Documents/School/UCLA/CS 31/syllabus.pdf" in capsys.readouterr().out

    assert run2("find", "Federal") == 0
    assert "master:Archive/Taxes/2023/w2.pdf" in capsys.readouterr().out

    assert run2("tags", "show", "master:Documents/School/UCLA/CS 31/syllabus.pdf") == 0
    show_out = capsys.readouterr().out
    assert "Previously seen at:" in show_out
    assert "ssd:UCLA/CS 31/syllabus.pdf" in show_out


def test_slice_2_1_organize_undo_does_not_poison_known_paths(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    rules = tmp_path / "rules.toml"
    plan1 = tmp_path / "plan1.csv"
    plan2 = tmp_path / "plan2.csv"

    rules.write_text(
        """
[[override]]
match = ["Inbox"]
to = "Documents/WrongFolder/2019"
""",
        encoding="utf-8",
    )

    write(master, "Inbox/note.pdf", b"plain note pdf bytes", 1_714_521_600)  # 2024-05-01 UTC

    def run(*a: str) -> int:
        return main(["--catalog", db, *a])

    assert run("init") == 0
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto", "--rules", str(rules)) == 0
    assert run("organize", "plan", "--rules", str(rules), "--out", str(plan1)) == 0
    assert run("organize", "apply", str(plan1)) == 0
    apply_out = capsys.readouterr().out
    run_id = _extract_run_id(apply_out)
    assert (master / "Documents/WrongFolder/2019/note.pdf").is_file()

    assert run("organize", "undo", run_id) == 0
    capsys.readouterr()
    assert (master / "Inbox/note.pdf").is_file()
    assert not (master / "Documents/WrongFolder").exists()

    # Remove the WrongFolder override and add a rule matching WrongFolder.
    rules.write_text(
        """
[tags.flag]
Poisoned = ["WrongFolder"]

[[override]]
match = ["WrongFolder"]
to = "Documents/Poisoned"
""",
        encoding="utf-8",
    )

    assert run("tags", "auto", "--rules", str(rules)) == 0
    assert run("organize", "plan", "--rules", str(rules), "--out", str(plan2)) == 0
    capsys.readouterr()

    rows2 = _read_csv(plan2)
    assert len(rows2) == 1
    assert rows2[0]["dst_path"] != "Documents/Poisoned/note.pdf"
    assert "WrongFolder" not in rows2[0]["dst_path"]

    assert run("find", "WrongFolder") == 0
    find_out = capsys.readouterr().out
    assert "Inbox/note.pdf" not in find_out

    # Merged from test_tags_cli.py (Hardening T9): undone folder year and name must not leak.
    assert run("tags", "show", "master:Inbox/note.pdf") == 0
    show_out = capsys.readouterr().out
    assert "flag:Poisoned" not in show_out
    assert "WrongFolder" not in show_out
    assert "Previously seen at:" not in show_out
    assert "year:2019" not in show_out
    assert "year:2024 (auto)" in show_out


def test_slice_2_1_wipe_rescan_preserves_oldest_mtime_and_found_on(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    ssd = tmp_path / "ssd"
    master = tmp_path / "master"
    master.mkdir()

    old_ts = datetime(2016, 5, 10, 12, 0, tzinfo=UTC).timestamp()
    new_ts = datetime(2025, 11, 20, 12, 0, tzinfo=UTC).timestamp()

    write(ssd, "Misc/undated_note.txt", b"old undated note bytes", mtime=old_ts)

    def run(*a: str) -> int:
        return main(["--catalog", db, *a])

    assert run("init") == 0
    assert run("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    assert run("consolidate", "--from", "ssd", "--to", "master") == 0

    # Touch the master copy to a newer mtime and re-scan master.
    master_copy = master / "ssd/Misc/undated_note.txt"
    assert master_copy.is_file()
    os.utime(master_copy, (new_ts, new_ts))
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0

    # Wipe ssd and re-scan ssd.
    _wipe_dir(ssd)
    assert run("scan", "ssd") == 0

    assert run("tags", "auto") == 0
    capsys.readouterr()

    assert run("tags", "show", "master:ssd/Misc/undated_note.txt") == 0
    show_out = capsys.readouterr().out
    assert "found-on:ssd (auto)" in show_out
    assert "year:2016 (auto)" in show_out
    assert "month:05 (auto)" in show_out
    assert "year:2025" not in show_out
