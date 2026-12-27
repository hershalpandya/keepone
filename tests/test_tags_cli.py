import hashlib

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
