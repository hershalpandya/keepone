import hashlib
import json

from conftest import lsjson, write

from keepone.cli import main


def test_tags_cli_end_to_end_workflow(drives, tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    assert run("init") == 0
    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "hdd", str(drives["hdd"]), "--provider", "hdd", "--priority", "10") == 0
    for s in ("ssd", "hdd"):
        assert run("scan", s) == 0
        assert run("hash", s, "--all") == 0
    capsys.readouterr()

    photo_sha = f"sha256:{hashlib.sha256(drives['photo']).hexdigest()}"
    song_sha = f"sha256:{hashlib.sha256(drives['song']).hexdigest()}"
    doc_sha = f"sha256:{hashlib.sha256(drives['doc']).hexdigest()}"

    # Tag exact file
    assert run("tags", "add", "ssd:Photos/2009/IMG_0001.jpg", "person:Alice", "year:2009") == 0
    assert "Added/updated 2 tag(s) across 1 item(s)" in capsys.readouterr().out

    # Tag folder prefix (Docs has taxes.txt and unique_ssd.txt)
    assert run("tags", "add", "ssd:Docs", "kind:document") == 0
    assert "Added/updated 2 tag(s) across 2 item(s)" in capsys.readouterr().out

    # Tag raw Content Key
    assert run("tags", "add", song_sha, "kind:audio", "mood:chill") == 0
    assert "Added/updated 2 tag(s) across 1 item(s)" in capsys.readouterr().out

    # tags show on exact file confirms shared Content Key across stores
    assert run("tags", "show", "hdd:Backup 2012/Photos/IMG_0001.jpg") == 0
    out = capsys.readouterr().out
    assert photo_sha in out
    assert "copy: ssd:Photos/2009/IMG_0001.jpg" in out
    assert "copy: hdd:Backup 2012/Photos/IMG_0001.jpg" in out
    assert "copy: hdd:Backup 2012/Photos/Copy of IMG_0001.jpg" in out
    assert "person:Alice (manual)" in out
    assert "year:2009 (manual)" in out

    # tags show on folder prefix confirms both Docs files
    assert run("tags", "show", "ssd:Docs") == 0
    out = capsys.readouterr().out
    assert doc_sha in out
    assert "kind:document (manual)" in out

    # tags remove creates tombstone hiding tag from show
    assert run("tags", "remove", "ssd:Photos/2009/IMG_0001.jpg", "person:Alice") == 0
    assert "Removed 1 tag(s) across 1 item(s)" in capsys.readouterr().out
    assert run("tags", "show", photo_sha) == 0
    out = capsys.readouterr().out
    assert "person:Alice" not in out
    assert "year:2009 (manual)" in out

    # tags add restores tombstoned tag
    assert run("tags", "add", "hdd:Backup 2012/Photos/Copy of IMG_0001.jpg", "person:Alice") == 0
    assert "Added/updated 1 tag(s) across 1 item(s)" in capsys.readouterr().out
    assert run("tags", "show", "ssd:Photos/2009/IMG_0001.jpg") == 0
    out = capsys.readouterr().out
    assert "person:Alice (manual)" in out


def test_tags_cli_dry_run_previews_without_mutating(drives, tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    capsys.readouterr()

    song_sha = f"sha256:{hashlib.sha256(drives['song']).hexdigest()}"

    # dry-run add
    assert run("tags", "add", "ssd:Music/song.mp3", "kind:audio", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Would add/update 1 tag(s) across 1 item(s)" in out
    assert f"  {song_sha}: kind:audio" in out

    # Verify catalog unchanged
    assert run("tags", "show", "ssd:Music/song.mp3") == 0
    out = capsys.readouterr().out
    assert "(no tags)" in out

    # Apply tag, then dry-run remove
    assert run("tags", "add", "ssd:Music/song.mp3", "kind:audio") == 0
    capsys.readouterr()
    assert run("tags", "remove", "ssd:Music/song.mp3", "kind:audio", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Would remove 1 tag(s) across 1 item(s)" in out
    assert f"  {song_sha}: kind:audio" in out

    # Verify tag still active
    assert run("tags", "show", "ssd:Music/song.mp3") == 0
    out = capsys.readouterr().out
    assert "kind:audio (manual)" in out


def test_tags_cli_dedupe_and_single_valued_replacement(drives, tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    capsys.readouterr()

    # Case-insensitive deduplication in a single call
    assert run("tags", "add", "ssd:Photos/2009/IMG_0001.jpg", "person:Mom", "person:mom") == 0
    assert "Added/updated 1 tag(s) across 1 item(s)" in capsys.readouterr().out
    assert run("tags", "show", "ssd:Photos/2009/IMG_0001.jpg") == 0
    out = capsys.readouterr().out
    assert out.count("person:") == 1
    assert "person:Mom (manual)" in out

    # Adding same tag with different case is a no-op
    assert run("tags", "add", "ssd:Photos/2009/IMG_0001.jpg", "person:MOM") == 0
    assert "Added/updated 0 tag(s) across 1 item(s)" in capsys.readouterr().out

    # Single-valued facet replacement
    assert run("tags", "add", "ssd:Photos/2009/IMG_0001.jpg", "year:2019") == 0
    capsys.readouterr()
    assert run("tags", "add", "ssd:Photos/2009/IMG_0001.jpg", "year:2020") == 0
    capsys.readouterr()
    assert run("tags", "show", "ssd:Photos/2009/IMG_0001.jpg") == 0
    out = capsys.readouterr().out
    assert "year:2019" not in out
    assert "year:2020 (manual)" in out


def test_tags_cli_cloud_md5_promoted_on_local_hash(tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    data = b"vacation photo bytes" * 50
    md5 = hashlib.md5(data).hexdigest()
    sha = hashlib.sha256(data).hexdigest()

    local_root = tmp_path / "local"
    listing = tmp_path / "gdrive.lsjson"
    listing.write_text(lsjson([{"Path": "trip/beach.jpg", "Size": len(data), "Hashes": {"md5": md5}}]))

    assert run("add-store", "gdrive", "gdrive:", "--provider", "rclone", "--priority", "5") == 0
    assert run("scan", "gdrive", "--json", str(listing)) == 0
    capsys.readouterr()

    # Tag cloud-only file under md5
    assert run("tags", "add", "gdrive:trip/beach.jpg", "place:Beach", "kind:photo") == 0
    assert "Added/updated 2 tag(s) across 1 item(s)" in capsys.readouterr().out
    assert run("tags", "show", "gdrive:trip/beach.jpg") == 0
    out = capsys.readouterr().out
    assert f"md5:{md5}" in out
    assert "place:Beach (manual)" in out

    # Add local copy and hash it -> key promotes from md5 to sha256
    write(local_root, "beach.jpg", data)
    assert run("add-store", "ssd", str(local_root), "--provider", "ssd", "--priority", "20") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    capsys.readouterr()

    assert run("tags", "show", "ssd:beach.jpg") == 0
    out = capsys.readouterr().out
    assert f"sha256:{sha}" in out
    assert "copy: ssd:beach.jpg" in out
    assert "copy: gdrive:trip/beach.jpg" in out
    assert "place:Beach (manual)" in out
    assert "kind:photo (manual)" in out


def test_tags_cli_unhashed_warning_and_empty_show(tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    root = tmp_path / "ssd"
    write(root, "unhashed.txt", b"not hashed yet")

    assert run("add-store", "ssd", str(root), "--provider", "ssd") == 0
    assert run("scan", "ssd") == 0
    capsys.readouterr()

    assert run("tags", "add", "ssd:unhashed.txt", "kind:note") == 0
    out = capsys.readouterr().out
    assert "Added/updated 0 tag(s) across 0 item(s)" in out
    assert "skipped 1 unhashed file(s) — run 'keepone hash ssd --all'" in out

    assert run("tags", "show", "ssd:unhashed.txt") == 0
    assert "No hashed items found for ssd:unhashed.txt" in capsys.readouterr().out


def test_tags_cli_error_paths(drives, tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    capsys.readouterr()

    # Unknown store
    assert run("tags", "add", "ghost:file.txt", "kind:note") == 1
    assert "error:" in capsys.readouterr().err

    # Unknown file path
    assert run("tags", "show", "ssd:does/not/exist.jpg") == 1
    assert "error:" in capsys.readouterr().err

    # Unknown content key
    assert run("tags", "show", f"sha256:{'f' * 64}") == 1
    assert "error:" in capsys.readouterr().err

    # Malformed tag (missing colon)
    assert run("tags", "add", "ssd:Docs/taxes.txt", "notatag") == 1
    assert "error:" in capsys.readouterr().err

    # Malformed target (missing colon)
    assert run("tags", "remove", "ssd_no_colon", "kind:note") == 1
    assert "error:" in capsys.readouterr().err


def test_tags_auto_cli_end_to_end(drives, tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    # Add an empty 0-byte file, an unrecognized extension, and an unhashed file
    write(drives["ssd"], "empty.txt", b"")
    write(drives["ssd"], "misc/blob.xyz", b"opaque bytes")
    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "hdd", str(drives["hdd"]), "--provider", "hdd", "--priority", "10") == 0
    for s in ("ssd", "hdd"):
        assert run("scan", s) == 0
        assert run("hash", s, "--all") == 0
    # Add an unhashed file after hashing
    write(drives["ssd"], "later.txt", b"needs hashing")
    assert run("scan", "ssd") == 0
    capsys.readouterr()

    # Manual override on single-valued facet + tombstone before auto
    assert run("tags", "add", "ssd:Photos/2009/IMG_0001.jpg", "year:2008") == 0
    assert run("tags", "remove", "ssd:Photos/2009/IMG_0001.jpg", "found-on:hdd") == 0
    capsys.readouterr()

    assert run("tags", "auto") == 0
    out = capsys.readouterr().out
    assert "Auto-tagged" in out
    assert "skipped 3 empty (0-byte) file(s)" in out
    assert "skipped 1 unhashed file(s)" in out
    assert "keepone hash" in out

    # Re-running is idempotent
    assert run("tags", "auto") == 0
    out = capsys.readouterr().out
    assert "wrote 0, pruned 0" in out

    # Manual year:2008 supersedes auto year:2009; tombstoned found-on:hdd stays hidden
    assert run("tags", "show", "ssd:Photos/2009/IMG_0001.jpg") == 0
    out = capsys.readouterr().out
    assert "kind:photo (auto)" in out
    assert "year:2008 (manual)" in out
    assert "year:2009" not in out
    assert "found-on:ssd (auto)" in out
    assert "found-on:hdd" not in out

    # Unrecognized extension gets kind:other
    assert run("tags", "show", "ssd:misc/blob.xyz") == 0
    assert "kind:other (auto)" in capsys.readouterr().out

    # Removing a copy from hdd preserves found-on:hdd via Known Paths
    (drives["hdd"] / "old" / "song (1).mp3").unlink()
    assert run("scan", "hdd") == 0
    capsys.readouterr()
    assert run("tags", "auto") == 0
    out = capsys.readouterr().out
    assert "wrote 0, pruned 0" in out
    assert run("tags", "show", "ssd:Music/song.mp3") == 0
    out = capsys.readouterr().out
    assert "found-on:ssd (auto)" in out
    assert "found-on:hdd (auto)" in out


def test_find_where_and_summary_cli_end_to_end(drives, tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "hdd", str(drives["hdd"]), "--provider", "hdd", "--priority", "10") == 0
    for s in ("ssd", "hdd"):
        assert run("scan", s) == 0
        assert run("hash", s, "--all") == 0
    assert run("tags", "auto") == 0
    assert run("tags", "add", "ssd:Photos/2009/IMG_0001.jpg", "person:Alice") == 0
    capsys.readouterr()

    # find with facet:value + negated term + wildcard
    assert run("find", "kind:photo", "person:*", "-person:Bob") == 0
    out = capsys.readouterr().out
    assert "ssd:Photos/2009/IMG_0001.jpg" in out
    assert "3 copies" in out
    assert "person:Alice" in out

    # find with negated wildcard + bare word + --store + --json
    assert run("find", "-person:*", "taxes", "--store", "ssd", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 1
    assert data[0]["primary_copy"] == "ssd:Docs/taxes.txt"
    assert data[0]["copy_count"] == 1

    # Bulk --where with --dry-run and apply on tags add / show / remove
    assert run("tags", "add", "--where", "kind:document", "--dry-run", "topic:Paperwork") == 0
    out = capsys.readouterr().out
    assert "Would add/update 2 tag(s) across 2 item(s)" in out

    assert run("tags", "add", "--where", "kind:document", "topic:Paperwork") == 0
    assert "Added/updated 2 tag(s) across 2 item(s)" in capsys.readouterr().out

    assert run("tags", "show", "--where", "topic:paperwork") == 0
    out = capsys.readouterr().out
    assert "topic:Paperwork (manual)" in out

    assert run("tags", "remove", "--where", "topic:paperwork", "--dry-run", "topic:Paperwork") == 0
    assert "Would remove 2 tag(s) across 2 item(s)" in capsys.readouterr().out

    assert run("tags", "remove", "--where", "topic:paperwork", "topic:Paperwork") == 0
    assert "Removed 2 tag(s) across 2 item(s)" in capsys.readouterr().out

    # tags summary overall and --facet
    assert run("tags", "summary") == 0
    out = capsys.readouterr().out
    assert "Coverage:" in out
    assert "kind:" in out
    assert "photo (1)" in out

    assert run("tags", "summary", "--facet", "person") == 0
    out = capsys.readouterr().out
    assert "person:" in out
    assert "Alice (1)" in out
    assert "kind:" not in out


def test_tags_export_and_import_cli_across_catalogs(tmp_path, capsys):
    db_a = str(tmp_path / "cat_a.db")
    db_b = str(tmp_path / "cat_b.db")
    export_path = tmp_path / "snapshots" / "tags.jsonl"

    def run_a(*a):
        return main(["--catalog", db_a, *a])

    def run_b(*a):
        return main(["--catalog", db_b, *a])

    photo_bytes = b"shared family photo" * 40
    later_bytes = b"imported before scan" * 30
    photo_md5 = hashlib.md5(photo_bytes).hexdigest()
    photo_sha = hashlib.sha256(photo_bytes).hexdigest()
    later_sha = hashlib.sha256(later_bytes).hexdigest()

    # Catalog A: local ssd with both files, tagged + one tombstone
    ssd_a = tmp_path / "ssd_a"
    write(ssd_a, "trip/IMG_20220501.jpg", photo_bytes)
    write(ssd_a, "notes/plan.txt", later_bytes)
    assert run_a("add-store", "ssd", str(ssd_a), "--provider", "ssd") == 0
    assert run_a("scan", "ssd") == 0
    assert run_a("hash", "ssd", "--all") == 0
    assert run_a("tags", "auto") == 0
    assert run_a("tags", "add", "ssd:trip/IMG_20220501.jpg", "person:Mom") == 0
    assert run_a("tags", "remove", "ssd:trip/IMG_20220501.jpg", "kind:photo") == 0
    assert run_a("tags", "add", "ssd:notes/plan.txt", "topic:Future") == 0
    capsys.readouterr()

    assert run_a("tags", "export", str(export_path)) == 0
    assert "Exported" in capsys.readouterr().out
    assert export_path.exists()

    # Catalog B: cloud-only copy of photo_bytes (md5 only!) and NO copy of later_bytes yet
    listing_b = tmp_path / "gdrive_b.lsjson"
    listing_b.write_text(
        lsjson([{"Path": "Archive/beach.jpg", "Size": len(photo_bytes), "Hashes": {"md5": photo_md5}}])
    )
    assert run_b("add-store", "gdrive", "gdrive:", "--provider", "rclone") == 0
    assert run_b("scan", "gdrive", "--json", str(listing_b)) == 0
    capsys.readouterr()

    # Dry-run import previews without mutating
    assert run_b("tags", "import", str(export_path), "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Would import 2 record(s)" in out
    assert "matched 1, preserved 1" in out
    assert run_b("tags", "show", "gdrive:Archive/beach.jpg") == 0
    assert "(no tags)" in capsys.readouterr().out

    # Real import matches cloud copy via cross-hash (sha256 <-> md5) and preserves later_bytes
    assert run_b("tags", "import", str(export_path)) == 0
    out = capsys.readouterr().out
    assert "Imported 2 record(s)" in out
    assert "matched 1, preserved 1" in out

    assert run_b("tags", "show", "gdrive:Archive/beach.jpg") == 0
    out = capsys.readouterr().out
    assert "person:Mom (manual)" in out
    assert "kind:photo" not in out  # tombstone preserved!

    # Now scan + hash later_bytes locally on Catalog B -> preserved tags attach automatically
    ssd_b = tmp_path / "ssd_b"
    write(ssd_b, "restored/plan.txt", later_bytes)
    assert run_b("add-store", "local", str(ssd_b), "--provider", "ssd") == 0
    assert run_b("scan", "local") == 0
    assert run_b("hash", "local", "--all") == 0
    capsys.readouterr()

    assert run_b("tags", "show", "local:restored/plan.txt") == 0
    out = capsys.readouterr().out
    assert f"sha256:{later_sha}" in out
    assert "topic:Future (manual)" in out

    # Also verify photo_sha is valid when local copy arrives on B
    write(ssd_b, "restored/beach.jpg", photo_bytes)
    assert run_b("scan", "local") == 0
    assert run_b("hash", "local", "--all") == 0
    capsys.readouterr()
    assert run_b("tags", "show", f"sha256:{photo_sha}") == 0
    assert "person:Mom (manual)" in capsys.readouterr().out

    # Error on missing import file
    assert run_b("tags", "import", str(tmp_path / "missing.jsonl")) == 1
    assert "error:" in capsys.readouterr().err


def test_tags_auto_cli_with_rules_toml_and_errors(drives, tmp_path, capsys):
    db = str(tmp_path / "cat.db")

    def run(*a):
        return main(["--catalog", db, *a])

    write(drives["ssd"], "AI Notes/paper.txt", b"ai research paper")
    write(drives["ssd"], "Spain/trip.txt", b"vacation itinerary")
    assert run("add-store", "ssd", str(drives["ssd"]), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "hdd", str(drives["hdd"]), "--provider", "hdd", "--priority", "10") == 0
    for s in ("ssd", "hdd"):
        assert run("scan", s) == 0
        assert run("hash", s, "--all") == 0
    capsys.readouterr()

    # Missing default rules.toml succeeds silently
    assert run("tags", "auto") == 0
    assert "Auto-tagged" in capsys.readouterr().out

    # Default rules.toml next to catalog.db is picked up automatically
    default_rules = tmp_path / "rules.toml"
    default_rules.write_text(
        """
[layout]
default = "{kind}/{year}/{name}"

[tags.topic]
AI = ["ai"]
Taxes = ["taxes"]
""",
        encoding="utf-8",
    )
    assert run("tags", "auto") == 0
    capsys.readouterr()

    assert run("tags", "show", "ssd:AI Notes/paper.txt") == 0
    assert "topic:AI (rule)" in capsys.readouterr().out
    assert run("tags", "show", "ssd:Spain/trip.txt") == 0
    assert "topic:AI" not in capsys.readouterr().out
    assert run("tags", "show", "ssd:Docs/taxes.txt") == 0
    assert "topic:Taxes (rule)" in capsys.readouterr().out

    # Explicit --rules overrides default rules.toml and prunes stale rule tags
    custom_rules = tmp_path / "custom_rules.toml"
    custom_rules.write_text('[tags.project]\nAlpha = ["paper"]\n', encoding="utf-8")
    assert run("tags", "auto", "--rules", str(custom_rules)) == 0
    capsys.readouterr()

    assert run("tags", "show", "ssd:AI Notes/paper.txt") == 0
    out = capsys.readouterr().out
    assert "project:Alpha (rule)" in out
    assert "topic:AI" not in out

    # Explicit --rules pointing to missing file fails non-zero
    assert run("tags", "auto", "--rules", str(tmp_path / "nope.toml")) == 1
    assert "error:" in capsys.readouterr().err

    # Malformed TOML fails non-zero
    bad_rules = tmp_path / "bad.toml"
    bad_rules.write_text("[tags.topic\nAI = ['ai']\n", encoding="utf-8")
    assert run("tags", "auto", "--rules", str(bad_rules)) == 1
    assert "error:" in capsys.readouterr().err


def test_tags_suggest_cli_stdout_out_and_force(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    ssd = tmp_path / "ssd"

    def run(*a):
        return main(["--catalog", db, *a])

    for i in range(6):
        write(ssd, f"UCLA/{i}.pdf", f"ucla {i}".encode())
    for i in range(5):
        write(ssd, f"Italy Trip/{i}.jpg", f"italy {i}".encode())
    for i in range(3):
        write(ssd, f"ShortList/{i}.txt", f"short {i}".encode())
    for i in range(6):
        write(ssd, f"DCIM/100APPLE/{i}.jpg", f"cam {i}".encode())

    assert run("add-store", "ssd", str(ssd), "--provider", "ssd") == 0
    assert run("scan", "ssd") == 0
    capsys.readouterr()

    # Default min-files=5 prints commented TOML to stdout
    assert run("tags", "suggest") == 0
    out = capsys.readouterr().out
    assert "# [tags.school]" in out
    assert '# "UCLA" = ["ucla"]  # 6 files' in out
    assert "# [tags.event]" in out
    assert '# "Italy Trip" = ["italy trip"]  # 5 files' in out
    assert "ShortList" not in out
    assert "DCIM" not in out
    assert "100APPLE" not in out

    # Uncommenting suggested TOML produces valid rules usable by `tags auto --rules`
    uncommented = "\n".join(
        line[2:] if (line.startswith("# [tags.") or line.startswith('# "')) else line
        for line in out.splitlines()
    )
    uncommented_path = tmp_path / "uncommented.toml"
    uncommented_path.write_text(uncommented, encoding="utf-8")
    assert run("hash", "ssd", "--all") == 0
    capsys.readouterr()
    assert run("tags", "auto", "--rules", str(uncommented_path)) == 0
    capsys.readouterr()
    assert run("find", "school:UCLA") == 0
    assert "UCLA/0.pdf" in capsys.readouterr().out

    # Custom --min-files includes ShortList
    assert run("tags", "suggest", "--min-files", "3") == 0
    out = capsys.readouterr().out
    assert '# "ShortList" = ["shortlist"]  # 3 files' in out

    # Explicit --rules skips already-covered folder
    existing = tmp_path / "existing.toml"
    existing.write_text('[tags.school]\nUCLA = ["ucla"]\n', encoding="utf-8")
    assert run("tags", "suggest", "--rules", str(existing)) == 0
    out = capsys.readouterr().out
    assert "UCLA" not in out
    assert "Italy Trip" in out

    # Missing explicit --rules fails non-zero
    assert run("tags", "suggest", "--rules", str(tmp_path / "missing.toml")) == 1
    assert "error:" in capsys.readouterr().err

    # --out writes file, refuses overwrite without --force, overwrites with --force
    dest = tmp_path / "out" / "starter.toml"
    assert run("tags", "suggest", "--out", str(dest)) == 0
    assert "Wrote 2 suggested rule(s)" in capsys.readouterr().out
    assert dest.exists()

    assert run("tags", "suggest", "--out", str(dest)) == 1
    assert "error:" in capsys.readouterr().err

    assert run("tags", "suggest", "--out", str(dest), "--force") == 0
    assert "Wrote 2 suggested rule(s)" in capsys.readouterr().out


def test_tags_auto_cli_post_organize_apply_preserves_placement_memory(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    plan_csv = tmp_path / "organize.csv"
    rules = tmp_path / "rules.toml"
    rules.write_text(
        """
[layout]
photo = "Library/{kind}"

[tags.project]
Apollo = ["apollo"]
""",
        encoding="utf-8",
    )

    def run(*a):
        return main(["--catalog", db, *a])

    # File lives under Apollo/ with dated folder (no matching token or date in organized destination)
    write(master, "Apollo/2020/2020-05 Notes/pic.jpg", b"apollo pic", 1_700_000_000)

    assert run("add-store", "master", str(master), "--provider", "ssd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto", "--rules", str(rules)) == 0
    assert run("organize", "plan", "--store", "master", "--rules", str(rules), "--out", str(plan_csv)) == 0
    assert run("organize", "apply", str(plan_csv)) == 0
    capsys.readouterr()

    # Re-run tags auto after organize moved the file out of Apollo/2020/2020-05 Notes/
    assert run("tags", "auto", "--rules", str(rules)) == 0
    capsys.readouterr()

    assert run("tags", "show", "master:Library/photo/pic.jpg") == 0
    out = capsys.readouterr().out
    assert "project:Apollo (rule)" in out
    assert "kind:photo (auto)" in out
    assert "year:2020 (auto)" in out
    assert "month:05 (auto)" in out
    assert "found-on:master (auto)" in out


def test_tags_auto_cli_wipe_and_rescan_preserves_memory(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    ssd = tmp_path / "ssd"
    master = tmp_path / "master"
    rules = tmp_path / "rules.toml"
    rules.write_text('[tags.project]\nApollo = ["apollo"]\n', encoding="utf-8")

    def run(*a):
        return main(["--catalog", db, *a])

    shared_bytes = b"shared mission document" * 10
    new_bytes = b"completely different replacement file" * 10
    # ssd copy has older mtime (2018-03-15) and matching folder "Apollo/"
    older_mtime = 1_521_072_000  # 2018-03-15 UTC
    newer_mtime = 1_735_689_600  # 2025-01-01 UTC
    write(ssd, "Apollo/notes.txt", shared_bytes, older_mtime)
    write(master, "Library/notes.txt", shared_bytes, newer_mtime)

    assert run("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "20") == 0
    assert run("add-store", "master", str(master), "--provider", "ssd", "--priority", "100") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto", "--rules", str(rules)) == 0
    capsys.readouterr()

    # Wipe ssd and refill the exact same rel_path with different bytes
    write(ssd, "Apollo/notes.txt", new_bytes, newer_mtime)
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    assert run("tags", "auto", "--rules", str(rules)) == 0
    capsys.readouterr()

    assert run("tags", "show", "master:Library/notes.txt") == 0
    out = capsys.readouterr().out
    assert "project:Apollo (rule)" in out
    assert "found-on:ssd (auto)" in out
    assert "found-on:master (auto)" in out
    assert "year:2018 (auto)" in out
    assert "month:03 (auto)" in out


def test_tags_auto_cli_undo_does_not_poison_known_paths(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    master = tmp_path / "master"
    plan_csv = tmp_path / "organize.csv"
    bad_rules = tmp_path / "bad_rules.toml"
    fixed_rules = tmp_path / "fixed_rules.toml"

    # Mistaken layout rule sends the file into "SecretBucket/2019/..."
    bad_rules.write_text(
        """
[layout]
photo = "SecretBucket/2019"

[tags.flag]
Oops = ["secretbucket"]
""",
        encoding="utf-8",
    )
    fixed_rules.write_text(
        """
[layout]
photo = "Library/{kind}"

[tags.flag]
Oops = ["secretbucket"]
""",
        encoding="utf-8",
    )

    def run(*a):
        return main(["--catalog", db, *a])

    # File lives at neutral path with 2024 mtime
    write(master, "Inbox/memo.jpg", b"plain memo", 1_714_521_600)  # 2024-05-01 UTC

    assert run("add-store", "master", str(master), "--provider", "ssd", "--priority", "100") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("tags", "auto", "--rules", str(bad_rules)) == 0
    assert run("organize", "plan", "--store", "master", "--rules", str(bad_rules), "--out", str(plan_csv)) == 0
    assert run("organize", "apply", str(plan_csv)) == 0
    apply_out = capsys.readouterr().out
    assert (master / "SecretBucket" / "2019" / "memo.jpg").exists()
    run_id = [line.split("Run id: ")[1].split()[0] for line in apply_out.splitlines() if "Run id: " in line][0]

    # Undo the mistaken organize run, switch to fixed_rules, re-run tags auto
    assert run("organize", "undo", run_id) == 0
    assert run("tags", "auto", "--rules", str(fixed_rules)) == 0
    capsys.readouterr()

    assert run("tags", "show", "master:Inbox/memo.jpg") == 0
    out = capsys.readouterr().out
    assert "flag:Oops" not in out
    assert "year:2019" not in out
    assert "year:2024 (auto)" in out
    assert "month:05 (auto)" in out


def test_find_and_tags_show_cli_display_known_paths(tmp_path, capsys):
    db = str(tmp_path / "cat.db")
    ssd = tmp_path / "ssd"
    master = tmp_path / "master"
    plan_csv = tmp_path / "organize.csv"
    rules = tmp_path / "rules.toml"
    rules.write_text('[layout]\nphoto = "Library/{kind}"\n', encoding="utf-8")

    def run(*a):
        return main(["--catalog", db, *a])

    shared_bytes = b"known paths cli photo" * 10
    write(master, "OldTrips/Kyoto_2019/temple.jpg", shared_bytes, 1_700_000_000)
    write(ssd, "Z_Archive/backup_temple.jpg", shared_bytes, 1_700_000_000)

    assert run("add-store", "master", str(master), "--provider", "ssd", "--priority", "100") == 0
    assert run("add-store", "ssd", str(ssd), "--provider", "ssd", "--priority", "20") == 0
    assert run("scan", "master") == 0
    assert run("hash", "master", "--all") == 0
    assert run("scan", "ssd") == 0
    assert run("hash", "ssd", "--all") == 0
    assert run("tags", "auto", "--rules", str(rules)) == 0
    capsys.readouterr()

    # Before moving or wiping, all Known Paths match current copies -> no "Previously seen at:"
    assert run("tags", "show", "master:OldTrips/Kyoto_2019/temple.jpg") == 0
    out_before = capsys.readouterr().out
    assert "Previously seen at:" not in out_before

    # Organize moves master file; remove ssd file and rescan
    assert run("organize", "plan", "--store", "master", "--rules", str(rules), "--out", str(plan_csv)) == 0
    assert run("organize", "apply", str(plan_csv)) == 0
    (ssd / "Z_Archive" / "backup_temple.jpg").unlink()
    assert run("scan", "ssd") == 0
    capsys.readouterr()

    # find matches historical Known Path (case-insensitive)
    assert run("find", "kyoto_2019") == 0
    find_out = capsys.readouterr().out
    assert "master:Library/photo/temple.jpg" in find_out

    # find --json keeps exact schema without known_paths key
    assert run("find", "KYOTO_2019", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 1
    assert set(data[0].keys()) == {
        "content_key",
        "size",
        "copy_count",
        "primary_copy",
        "copies",
        "tags",
    }
    assert "known_paths" not in data[0]

    # tags show displays non-current Known Paths sorted deterministically under "Previously seen at:"
    assert run("tags", "show", "master:Library/photo/temple.jpg") == 0
    show_out = capsys.readouterr().out
    assert "  copy: master:Library/photo/temple.jpg" in show_out
    assert "  Previously seen at:\n" in show_out
    lines = show_out.splitlines()
    idx = lines.index("  Previously seen at:")
    assert lines[idx + 1 : idx + 3] == [
        "    master:OldTrips/Kyoto_2019/temple.jpg",
        "    ssd:Z_Archive/backup_temple.jpg",
    ]
