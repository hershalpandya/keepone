import csv
import os
from pathlib import Path

from conftest import write

from keepone.cli import main
from keepone.csv_plan import write_rows
from keepone.organize import ORGANIZE_PLAN_FIELDS
from keepone.planner import PLAN_FIELDS, read_plan


def _read_organize_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert tuple(reader.fieldnames or ()) == ORGANIZE_PLAN_FIELDS
        return list(reader)


def _rows_by_ref(rows: list[dict]) -> dict[str, dict]:
    return {f"{r['store']}:{r['path']}": r for r in rows}


def _read_list_file(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_slice_2_2_local_master_full_lifecycle(tmp_path, capsys):
    db = str(tmp_path / "catalog.db")
    ssd = tmp_path / "ssd"
    master = tmp_path / "master"
    plan_csv = tmp_path / "plan.csv"
    edited_plan_csv = tmp_path / "plan-edited.csv"
    org_plan_csv = tmp_path / "organize-plan.csv"

    license_bytes = b"MIT License\nPermission is hereby granted...\n"
    app_bytes = b"def main():\n    return 'hello from proj-a'\n"
    bundle_data = b"bundle binary payload 0123456789"
    photo_bytes = b"\xff\xd8\xff\xe0EXIF-2019-05-01-sidecar-primary-photo"
    sidecar_bytes = b"<x:xmpmeta>rating=5 for IMG_20190501_120000</x:xmpmeta>"
    loose_bytes = b"ordinary loose duplicate bytes"

    # Pre-existing primary photo on master at a different path (no sidecar there).
    write(master, "Existing/IMG_20190501_120000.jpg", photo_bytes)

    # Two code projects sharing an identical LICENSE file.
    write(ssd, "Code/proj-a/.git/HEAD", b"ref: refs/heads/main\n")
    (ssd / "Code/proj-a/.git/refs/heads").mkdir(parents=True)  # empty dir inside Atomic Folder
    write(ssd, "Code/proj-a/pyproject.toml", b'[project]\nname = "proj-a"\n')
    write(ssd, "Code/proj-a/LICENSE", license_bytes)
    write(ssd, "Code/proj-a/src/app.py", app_bytes)

    write(ssd, "Code/proj-b/pyproject.toml", b'[project]\nname = "proj-b"\n')
    write(ssd, "Code/proj-b/LICENSE", license_bytes)
    write(ssd, "Code/proj-b/lib.py", b"VALUE = 42\n")

    # A .keepone-bundle folder with its marker and member file.
    write(ssd, "Work/MyBundle/.keepone-bundle", b"")
    write(ssd, "Work/MyBundle/data.bin", bundle_data)

    # A Sidecar pair whose primary photo already lives in master.
    write(ssd, "Photos/IMG_20190501_120000.jpg", photo_bytes)
    write(ssd, "Photos/IMG_20190501_120000.jpg.xmp", sidecar_bytes)

    # Loose file sharing identical bytes with a member of proj-a.
    write(ssd, "Loose/app_copy.py", app_bytes)

    # Hard-link alias sorting alphabetically before Code/proj-a/src/app.py so matching
    # keeps the alias path as the group Member and records the project member as an alias.
    (ssd / "AA_Hardlinks").mkdir(parents=True)
    os.link(ssd / "Code/proj-a/src/app.py", ssd / "AA_Hardlinks/app_link.py")

    # Shallower twin of the .xmp sidecar so the sidecar itself is a non-keeper in plan.csv.
    write(ssd, "AAA_sidecar_twin.xmp", sidecar_bytes)

    # Ordinary loose duplicate to verify normal quarantine still works alongside protection.
    write(ssd, "Loose/note_a.txt", loose_bytes)
    write(ssd, "Loose/note_b.txt", loose_bytes)

    def run(*a: str) -> int:
        return main(["--catalog", db, *a])

    assert run("init") == 0
    assert run("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "ssd") == 0
    assert run("scan", "master") == 0
    assert run("hash", "ssd", "--all") == 0
    assert run("hash", "master", "--all") == 0
    capsys.readouterr()

    # 1. Consolidate ssd -> master.
    assert run("consolidate", "--from", "ssd", "--to", "master") == 0
    consolidate_out = capsys.readouterr().out
    assert "Skipped" not in consolidate_out or "Skipped: 0" in consolidate_out

    # Both projects arrive complete with their own LICENSE.
    for rel in (
        "ssd/Code/proj-a/.git/HEAD",
        "ssd/Code/proj-a/pyproject.toml",
        "ssd/Code/proj-a/LICENSE",
        "ssd/Code/proj-a/src/app.py",
        "ssd/Code/proj-b/pyproject.toml",
        "ssd/Code/proj-b/LICENSE",
        "ssd/Code/proj-b/lib.py",
        "ssd/Work/MyBundle/.keepone-bundle",
        "ssd/Work/MyBundle/data.bin",
        "ssd/Photos/IMG_20190501_120000.jpg",
        "ssd/Photos/IMG_20190501_120000.jpg.xmp",
    ):
        assert (master / rel).is_file(), f"expected consolidated file missing: {rel}"

    assert (master / "ssd/Code/proj-a/LICENSE").read_bytes() == license_bytes
    assert (master / "ssd/Code/proj-b/LICENSE").read_bytes() == license_bytes
    assert (master / "ssd/Photos/IMG_20190501_120000.jpg").read_bytes() == photo_bytes
    assert (master / "ssd/Photos/IMG_20190501_120000.jpg.xmp").read_bytes() == sidecar_bytes

    # Empty directory inside local Atomic Folder is carried on local -> local consolidate.
    assert (master / "ssd/Code/proj-a/.git/refs/heads").is_dir()

    # Loose file identical to a project member is deduplicated (not copied separately).
    assert not (master / "ssd/Loose/app_copy.py").exists()

    # 2. Re-run consolidate is idempotent (0 files transferred, exit 0).
    assert run("consolidate", "--from", "ssd", "--to", "master") == 0
    rerun_out = capsys.readouterr().out
    assert "0 file" in rerun_out.lower() or "nothing" in rerun_out.lower()

    # 3. plan on local stores keeps Atomic Folders, Sidecars, Sidecar primaries, and hard-link aliases.
    assert run("plan", "--out", str(plan_csv)) == 0
    capsys.readouterr()
    plan_rows = read_plan(plan_csv)
    by_ref = _rows_by_ref(plan_rows)

    # Atomic Folder members: master holds the keeper (priority 100), so both source copies are protected.
    for ref in ("ssd:Code/proj-a/LICENSE", "ssd:Code/proj-b/LICENSE"):
        assert by_ref[ref]["action"] == "keep"
        assert by_ref[ref]["reason"].startswith("Atomic Folder (")

    # Sidecar stays with its photo or video.
    sidecar_row = by_ref["ssd:Photos/IMG_20190501_120000.jpg.xmp"]
    assert sidecar_row["action"] == "keep"
    assert sidecar_row["reason"] == "Sidecar: stays with its photo or video"

    # Sidecar primary stays because it has a bound Sidecar.
    primary_row = by_ref["ssd:Photos/IMG_20190501_120000.jpg"]
    assert primary_row["action"] == "keep"
    assert primary_row["reason"] == "Sidecar primary: has bound Sidecar"

    # Hard-link alias of protected unit member is kept with the unit's protection reason.
    hardlink_row = by_ref["ssd:AA_Hardlinks/app_link.py"]
    assert hardlink_row["action"] == "keep"
    assert hardlink_row["reason"].startswith("Atomic Folder (")

    # Ordinary loose duplicates are quarantined (app_copy.py and note_b.txt).
    loose_app_row = by_ref["ssd:Loose/app_copy.py"]
    assert loose_app_row["action"] == "quarantine"
    loose_note_row = by_ref["ssd:Loose/note_b.txt"]
    assert loose_note_row["action"] == "quarantine"

    # 4. apply --dry-run and apply leave protected rows untouched and quarantine loose duplicates.
    assert run("apply", str(plan_csv), "--dry-run") == 0
    capsys.readouterr()
    assert (ssd / "Loose/app_copy.py").is_file()
    assert (ssd / "Loose/note_b.txt").is_file()

    assert run("apply", str(plan_csv)) == 0
    capsys.readouterr()
    assert not (ssd / "Loose/app_copy.py").exists()
    assert not (ssd / "Loose/note_b.txt").exists()
    assert (ssd / "Code/proj-a/LICENSE").is_file()
    assert (ssd / "Code/proj-b/LICENSE").is_file()
    assert (ssd / "Photos/IMG_20190501_120000.jpg").is_file()
    assert (ssd / "Photos/IMG_20190501_120000.jpg.xmp").is_file()
    assert (ssd / "AA_Hardlinks/app_link.py").is_file()

    # 5. Stale/edited plan refusing quarantine of protected rows.
    edited_refs = [
        "ssd:Code/proj-a/LICENSE",
        "ssd:Photos/IMG_20190501_120000.jpg.xmp",
        "ssd:Photos/IMG_20190501_120000.jpg",
        "ssd:AA_Hardlinks/app_link.py",
    ]
    edited_rows = []
    for ref in edited_refs:
        row = dict(by_ref[ref])
        row["action"] = "quarantine"
        edited_rows.append(row)
    write_rows(edited_plan_csv, PLAN_FIELDS, edited_rows)

    for extra_args in (("--dry-run",), ()):
        assert run("apply", str(edited_plan_csv), *extra_args) == 0
        out = capsys.readouterr().out
        assert "skipped 4" in out
        for ref in edited_refs:
            line = next(ln for ln in out.splitlines() if ref in ln)
            assert "protected " in line
            assert "(stale or edited plan?)" in line

    assert (ssd / "Code/proj-a/LICENSE").is_file()
    assert (ssd / "Code/proj-b/LICENSE").is_file()
    assert (ssd / "Photos/IMG_20190501_120000.jpg").is_file()
    assert (ssd / "Photos/IMG_20190501_120000.jpg.xmp").is_file()
    assert (ssd / "AA_Hardlinks/app_link.py").is_file()

    # 6. organize plan / organize apply on Master keeps units complete and Sidecars bound.
    assert run("tags", "auto") == 0
    assert run("organize", "plan", "--out", str(org_plan_csv)) == 0
    capsys.readouterr()
    org_rows = _read_organize_csv(org_plan_csv)
    assert any(r["dst_path"].startswith("Code/proj-a/") for r in org_rows)
    assert any(r["dst_path"].startswith("Code/proj-b/") for r in org_rows)
    assert any(r["dst_path"].startswith("Bundles/MyBundle/") for r in org_rows)
    sidecar_org = [r for r in org_rows if r["src_path"].endswith("IMG_20190501_120000.jpg.xmp")]
    assert len(sidecar_org) == 1
    primary_org = [
        r for r in org_rows if r["src_path"] == "ssd/Photos/IMG_20190501_120000.jpg"
    ]
    assert len(primary_org) == 1
    assert primary_org[0]["dst_path"].startswith("Photos/2019/2019-05/")
    assert sidecar_org[0]["dst_path"] == f"{primary_org[0]['dst_path']}.xmp"

    assert run("organize", "apply", str(org_plan_csv)) == 0
    capsys.readouterr()

    assert (master / "Code/proj-a/.git/HEAD").is_file()
    assert (master / "Code/proj-a/.git/refs/heads").is_dir()
    assert (master / "Code/proj-a/pyproject.toml").is_file()
    assert (master / "Code/proj-a/LICENSE").read_bytes() == license_bytes
    assert (master / "Code/proj-a/src/app.py").read_bytes() == app_bytes
    assert (master / "Code/proj-b/pyproject.toml").is_file()
    assert (master / "Code/proj-b/LICENSE").read_bytes() == license_bytes
    assert (master / "Code/proj-b/lib.py").is_file()
    assert (master / "Bundles/MyBundle/.keepone-bundle").is_file()
    assert (master / "Bundles/MyBundle/data.bin").read_bytes() == bundle_data
    assert (master / primary_org[0]["dst_path"]).read_bytes() == photo_bytes
    assert (master / sidecar_org[0]["dst_path"]).read_bytes() == sidecar_bytes


def test_slice_2_2_consolidate_refuses_unit_collision(tmp_path, capsys):
    db = str(tmp_path / "catalog.db")
    ssd = tmp_path / "ssd"
    master = tmp_path / "master"

    write(ssd, "Code/proj/pyproject.toml", b'[project]\nname = "proj"\n')
    write(ssd, "Code/proj/main.py", b"print('from ssd')\n")

    # Colliding file already exists at the exact destination inside the Atomic Folder on master.
    write(master, "ssd/Code/proj/main.py", b"print('different bytes on master')\n")

    def run(*a: str) -> int:
        return main(["--catalog", db, *a])

    assert run("init") == 0
    assert run("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "master", str(master), "--provider", "hdd", "--priority", "100") == 0
    assert run("scan", "ssd") == 0
    assert run("scan", "master") == 0
    assert run("hash", "ssd", "--all") == 0
    assert run("hash", "master", "--all") == 0
    capsys.readouterr()

    # D2/B1: --dry-run must also surface whole-unit collisions and exit 1.
    dry_rc = run("consolidate", "--from", "ssd", "--to", "master", "--dry-run")
    dry_out = capsys.readouterr().out
    assert dry_rc == 1
    assert "SKIPPED" in dry_out
    assert "ssd/Code/proj/main.py" in dry_out

    rc = run("consolidate", "--from", "ssd", "--to", "master")
    out = capsys.readouterr().out
    assert rc == 1
    assert "main (2).py" not in out
    assert not (master / "ssd/Code/proj/main (2).py").exists()
    assert not (master / "ssd/Code/proj/pyproject.toml").exists()
    assert (master / "ssd/Code/proj/main.py").read_bytes() == b"print('different bytes on master')\n"


def test_slice_2_2_cloud_master_full_lifecycle(tmp_path, capsys, fake_rclone):
    db = str(tmp_path / "catalog.db")
    ssd = tmp_path / "ssd"
    gdrive_src = tmp_path / "gdrive-src"
    onedrive_src = tmp_path / "onedrive-src"
    cloud_master = tmp_path / "gdrive-master"
    cloud_list_dir = tmp_path / "cloud-lists"
    plan_csv = tmp_path / "plan.csv"
    edited_plan_csv = tmp_path / "plan-edited.csv"
    org_plan_csv = tmp_path / "organize-plan.csv"

    for root, hash_spec in (
        (gdrive_src, "md5\n"),
        (onedrive_src, "quickxor\n"),
        (cloud_master, "md5\n"),
    ):
        root.mkdir()
        (root / ".fake-rclone-hashes").write_text(hash_spec, encoding="utf-8")

    license_bytes = b"Apache-2.0 License text for cloud projects\n"
    bundle_bytes = b"cloud bundle payload bytes"
    photo_bytes = b"\xff\xd8\xff\xe0EXIF-2020-08-15-cloud-sidecar-photo"
    sidecar_bytes = b"<x:xmpmeta>cloud sidecar edit</x:xmpmeta>"
    verified_dup_bytes = b"verified md5 loose duplicate on cloud"
    quickxor_only_bytes = b"quickxor-only loose duplicate on onedrive"

    # Pre-existing photo on Google-like cloud Master (no sidecar there).
    write(cloud_master, "Existing/IMG_20200815_090000.jpg", photo_bytes)
    write(cloud_master, "Existing/verified_dup.txt", verified_dup_bytes)

    # Local store holding the same file as onedrive_src so QuickXorHash links them into a group.
    write(ssd, "Local/quickxor_dup.txt", quickxor_only_bytes)

    # Google-like cloud store with two projects sharing LICENSE, a bundle,
    # a Sidecar pair whose primary is already on Master, a twin .xmp, and a verified loose duplicate.
    write(gdrive_src, "Code/alpha/pyproject.toml", b'[project]\nname = "alpha"\n')
    write(gdrive_src, "Code/alpha/LICENSE", license_bytes)
    write(gdrive_src, "Code/alpha/app.py", b"print('alpha')\n")

    write(gdrive_src, "Code/beta/pyproject.toml", b'[project]\nname = "beta"\n')
    write(gdrive_src, "Code/beta/LICENSE", license_bytes)
    write(gdrive_src, "Code/beta/lib.py", b"X = 1\n")

    write(gdrive_src, "Work/CloudBundle/.keepone-bundle", b"")
    write(gdrive_src, "Work/CloudBundle/notes.txt", bundle_bytes)

    write(gdrive_src, "Photos/IMG_20200815_090000.jpg", photo_bytes)
    write(gdrive_src, "Photos/IMG_20200815_090000.jpg.xmp", sidecar_bytes)
    write(gdrive_src, "AAA_sidecar_twin.xmp", sidecar_bytes)

    write(gdrive_src, "Loose/verified_dup.txt", verified_dup_bytes)

    # OneDrive-like cloud store with a QuickXor-only loose duplicate and a project sharing LICENSE.
    write(onedrive_src, "Loose/quickxor_dup.txt", quickxor_only_bytes)
    write(onedrive_src, "Code/gamma/pyproject.toml", b'[project]\nname = "gamma"\n')
    write(onedrive_src, "Code/gamma/LICENSE", license_bytes)

    def run(*a: str) -> int:
        return main(["--catalog", db, *a])

    assert run("init") == 0
    assert run("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "40") == 0
    assert run("add-store", "gsrc", str(gdrive_src), "--provider", "gdrive", "--priority", "30") == 0
    assert run("add-store", "odsrc", str(onedrive_src), "--provider", "onedrive", "--priority", "20") == 0
    assert run("add-store", "master", str(cloud_master), "--provider", "gdrive", "--priority", "100") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    assert run("scan", "gsrc") == 0
    assert run("scan", "odsrc") == 0
    assert run("scan", "master") == 0
    capsys.readouterr()

    # 1. Streaming cloud -> cloud consolidation keeps projects, bundle, and Sidecar pair whole
    #    (both Google -> Google and OneDrive -> Google).
    assert run("consolidate", "--from", "gsrc", "--to", "master") == 0
    assert run("consolidate", "--from", "odsrc", "--to", "master") == 0
    capsys.readouterr()

    for rel in (
        "gsrc/Code/alpha/pyproject.toml",
        "gsrc/Code/alpha/LICENSE",
        "gsrc/Code/alpha/app.py",
        "gsrc/Code/beta/pyproject.toml",
        "gsrc/Code/beta/LICENSE",
        "gsrc/Code/beta/lib.py",
        "gsrc/Work/CloudBundle/.keepone-bundle",
        "gsrc/Work/CloudBundle/notes.txt",
        "gsrc/Photos/IMG_20200815_090000.jpg",
        "gsrc/Photos/IMG_20200815_090000.jpg.xmp",
        "odsrc/Code/gamma/pyproject.toml",
        "odsrc/Code/gamma/LICENSE",
    ):
        assert (cloud_master / rel).is_file(), f"expected cloud consolidated file missing: {rel}"

    assert (cloud_master / "gsrc/Code/alpha/LICENSE").read_bytes() == license_bytes
    assert (cloud_master / "gsrc/Code/beta/LICENSE").read_bytes() == license_bytes
    assert (cloud_master / "odsrc/Code/gamma/LICENSE").read_bytes() == license_bytes
    assert (cloud_master / "gsrc/Photos/IMG_20200815_090000.jpg").read_bytes() == photo_bytes
    assert (cloud_master / "gsrc/Photos/IMG_20200815_090000.jpg.xmp").read_bytes() == sidecar_bytes

    # 2. plan --include-cloud protects Atomic Folders, Sidecars, Sidecar primaries, and QuickXor-only rows.
    assert run("plan", "--include-cloud", "--out", str(plan_csv)) == 0
    capsys.readouterr()
    plan_rows = read_plan(plan_csv)
    by_ref = _rows_by_ref(plan_rows)

    alpha_lic = by_ref["gsrc:Code/alpha/LICENSE"]
    beta_lic = by_ref["gsrc:Code/beta/LICENSE"]
    for lic_row in (alpha_lic, beta_lic):
        assert lic_row["action"] == "keep"
        assert lic_row["reason"].startswith("Atomic Folder (")

    sidecar_row = by_ref["gsrc:Photos/IMG_20200815_090000.jpg.xmp"]
    assert sidecar_row["action"] == "keep"
    assert sidecar_row["reason"] == "Sidecar: stays with its photo or video"

    primary_row = by_ref["gsrc:Photos/IMG_20200815_090000.jpg"]
    assert primary_row["action"] == "keep"
    assert primary_row["reason"] == "Sidecar primary: has bound Sidecar"

    # Verified MD5 loose duplicate on gsrc IS proposed for cloud-delete.
    verified_row = by_ref["gsrc:Loose/verified_dup.txt"]
    assert verified_row["action"] == "cloud-delete"

    # QuickXor-only duplicate on odsrc IS grouped (via ssd) and kept (never cloud-delete).
    qxor_row = by_ref["odsrc:Loose/quickxor_dup.txt"]
    assert qxor_row["action"] == "keep"
    assert "QuickXorHash" in qxor_row["reason"]

    # 3. apply --cloud-list-dir refuses stale/edited protected cloud-delete rows while
    #    still listing unprotected verified loose cloud duplicates.
    edited_rows = [dict(verified_row)]
    for protected_row in (alpha_lic, sidecar_row, primary_row):
        mutated = dict(protected_row)
        mutated["action"] = "cloud-delete"
        edited_rows.append(mutated)
    write_rows(edited_plan_csv, PLAN_FIELDS, edited_rows)

    assert run("apply", str(edited_plan_csv), "--cloud-list-dir", str(cloud_list_dir)) == 0
    apply_out = capsys.readouterr().out
    assert "protected " in apply_out
    assert "(stale or edited plan?)" in apply_out

    gsrc_list = _read_list_file(cloud_list_dir / "cloud-delete-gsrc.txt")
    assert gsrc_list == ["Loose/verified_dup.txt"]
    assert not (cloud_list_dir / "cloud-delete-odsrc.txt").exists()

    # 4. organize plan / organize apply on cloud Master keeps units complete and Sidecars bound.
    assert run("tags", "auto") == 0
    assert run("organize", "plan", "--out", str(org_plan_csv)) == 0
    capsys.readouterr()
    org_rows = _read_organize_csv(org_plan_csv)
    assert any(r["dst_path"].startswith("Code/alpha/") for r in org_rows)
    assert any(r["dst_path"].startswith("Code/beta/") for r in org_rows)
    assert any(r["dst_path"].startswith("Bundles/CloudBundle/") for r in org_rows)
    sidecar_org = [r for r in org_rows if r["src_path"].endswith("IMG_20200815_090000.jpg.xmp")]
    assert len(sidecar_org) == 1
    primary_org = [
        r for r in org_rows if r["src_path"] == "gsrc/Photos/IMG_20200815_090000.jpg"
    ]
    assert len(primary_org) == 1
    assert primary_org[0]["dst_path"].startswith("Photos/2020/2020-08/")
    assert sidecar_org[0]["dst_path"] == f"{primary_org[0]['dst_path']}.xmp"
    assert not any(r["dst_path"].startswith("_Review/") and "IMG_20200815_090000" in r["dst_path"] for r in org_rows)

    assert run("organize", "apply", str(org_plan_csv)) == 0
    capsys.readouterr()

    assert (cloud_master / "Code/alpha/pyproject.toml").is_file()
    assert (cloud_master / "Code/alpha/LICENSE").read_bytes() == license_bytes
    assert (cloud_master / "Code/alpha/app.py").is_file()
    assert (cloud_master / "Code/beta/pyproject.toml").is_file()
    assert (cloud_master / "Code/beta/LICENSE").read_bytes() == license_bytes
    assert (cloud_master / "Code/beta/lib.py").is_file()
    assert (cloud_master / "Bundles/CloudBundle/.keepone-bundle").is_file()
    assert (cloud_master / "Bundles/CloudBundle/notes.txt").read_bytes() == bundle_bytes
    assert (cloud_master / primary_org[0]["dst_path"]).read_bytes() == photo_bytes
    assert (cloud_master / sidecar_org[0]["dst_path"]).read_bytes() == sidecar_bytes
