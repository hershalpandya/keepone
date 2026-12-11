"""A cloud folder as the consolidated Master library (via rclone).

* ``consolidate_to_remote``: upload every piece of content the Master does not
  have yet (local drive -> cloud, or cloud -> cloud), never overwriting anything,
  then re-list the Master and prove each upload is identical.
* ``restore_from_remote``: copy the library (or part of it) down onto a freshly
  wiped drive, then hash the drive and prove every file arrived intact.
* ``verify_remote``: re-list a cloud source and report files that vanished or
  changed since the catalog last saw them.

"Already in the Master" is decided by content, not by name: a file counts as
present if it is linked (same size + a shared hash, transitively) to any Master
file. Running the same command again after an interruption therefore only
uploads what is still missing.
"""

from __future__ import annotations

import posixpath
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .catalog import HASH_COLUMNS, Catalog, Source, remote_join
from .cloud import import_rclone, remote_free_bytes, run_rclone, write_files_from
from .matching import link_all
from .scanner import hash_source, scan_source

STATS = ["--stats", "1m", "--stats-one-line"]


def _free_rel(rel: str, taken: set[str]) -> str:
    if rel not in taken:
        return rel
    head, name = posixpath.split(rel)
    stem, ext = posixpath.splitext(name)
    n = 2
    while True:
        cand = posixpath.join(head, f"{stem} ({n}){ext}")
        if cand not in taken:
            return cand
        n += 1


def _default_dest(base: str, rel: str) -> str:
    return posixpath.join(base, rel) if base else rel


def _source_spec(src: Source, rel: str = "") -> str:
    if src.is_local:
        return str(Path(src.root) / rel) if rel else src.root
    return remote_join(src.root, rel) if rel else src.root


def compare_hashes(a, b) -> bool | None:
    """True/False if a and b share at least one hash type, None if they share none."""
    common = [c for c in HASH_COLUMNS if a[c] and b[c]]
    if not common:
        return None
    return all(a[c] == b[c] for c in common)


@dataclass
class UploadResult:
    planned: list[tuple[str, str]] = field(default_factory=list)  # (source rel path, master rel path)
    bytes: int = 0
    already_present: int = 0
    not_hashed: int = 0
    no_content: int = 0  # e.g. Google Docs: nothing to copy
    verified: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)
    rclone_warnings: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.failed and len(self.verified) == len(self.planned)


def plan_upload(catalog: Catalog, src: Source, master: Source, base: str) -> tuple[UploadResult, list]:
    """Decide which files of ``src`` must go to the Master, and where."""
    res = UploadResult()
    members, uf = link_all(catalog)
    master_content = {uf.find(fid) for fid, m in members.items() if m.source.id == master.id}
    taken = {r["rel_path"] for r in catalog.files(master.id)}
    todo = []
    for row in catalog.files(src.id):
        rel, size = row["rel_path"], row["size"]
        if size < 0:
            res.no_content += 1
            continue
        if size == 0:  # empty files: keep the path (e.g. __init__.py in old projects)
            dest = _default_dest(base, rel)
            if dest in taken:
                res.already_present += 1
                continue
        elif row["id"] not in members:
            if not any(row[c] for c in HASH_COLUMNS):
                res.not_hashed += 1
            else:
                res.already_present += 1  # a hard link of a file handled under another name
            continue
        else:
            content = uf.find(row["id"])
            if content in master_content:
                res.already_present += 1
                continue
            master_content.add(content)  # identical files in the same batch go up once
        dest = _free_rel(_default_dest(base, rel), taken)
        taken.add(dest)
        todo.append((row, dest))
        res.planned.append((rel, dest))
        res.bytes += size
    return res, todo


def consolidate_to_remote(
    catalog: Catalog,
    src: Source,
    master: Source,
    *,
    subdir: str | None = None,
    dry_run: bool = False,
    refresh: bool = True,
    force: bool = False,
    max_transfer: str | None = None,
) -> UploadResult:
    if master.kind != "rclone":
        raise ValueError(f"{master.name!r} is not an rclone (cloud) source")
    if src.id == master.id:
        raise ValueError("source and master are the same")
    if src.is_local and not Path(src.root).is_dir():
        raise FileNotFoundError(f"{src.root} is not available — is the drive plugged in?")
    if refresh:
        import_rclone(catalog, master)
    base = src.name if subdir is None else subdir.strip("/")
    res, todo = plan_upload(catalog, src, master, base)
    if dry_run or not todo:
        return res
    if not force:
        free = remote_free_bytes(master.root)
        if free is not None and res.bytes > free:
            raise RuntimeError(
                f"the Master has {free:,} bytes free but {res.bytes:,} are needed (use --force to try anyway)"
            )

    straight = [(row, dest) for row, dest in todo if dest == _default_dest(base, row["rel_path"])]
    renamed = [(row, dest) for row, dest in todo if dest != _default_dest(base, row["rel_path"])]
    extra = ["--max-transfer", max_transfer, "--cutoff-mode", "soft"] if max_transfer else []
    dest_base = remote_join(master.root, base) if base else master.root

    with tempfile.TemporaryDirectory(prefix="datasafe-") as tmp:
        listfile = Path(tmp) / "upload.txt"
        if straight:
            write_files_from((row["rel_path"] for row, _ in straight), listfile)
            p = run_rclone(
                ["copy", _source_spec(src), dest_base, "--files-from-raw", str(listfile),
                 "--no-traverse", "--ignore-existing", *STATS, *extra],
                check=False,
            )
            if p.returncode != 0:
                res.rclone_warnings.append(f"rclone copy exited with {p.returncode}; verification shows what is missing")
        for row, dest in renamed:
            p = run_rclone(
                ["copyto", _source_spec(src, row["rel_path"]), remote_join(master.root, dest), "--ignore-existing", *STATS],
                check=False,
            )
            if p.returncode != 0:
                res.rclone_warnings.append(f"rclone copyto {row['rel_path']} exited with {p.returncode}")

        # ---- prove it: re-list the Master and compare --------------------
        import_rclone(catalog, master)
        need_download_check = []
        for row, dest in todo:
            m = catalog.db.execute(
                "SELECT * FROM files WHERE source_id = ? AND rel_path = ? AND present = 1", (master.id, dest)
            ).fetchone()
            if m is None:
                res.failed.append((dest, "not found in the Master after upload"))
            elif m["size"] != row["size"]:
                res.failed.append((dest, f"size {m['size']} != {row['size']}"))
            else:
                same = compare_hashes(row, m)
                if same is True:
                    res.verified.append(dest)
                elif same is False:
                    res.failed.append((dest, "hash mismatch after upload"))
                else:
                    need_download_check.append((row, dest, m))
        if need_download_check:
            _download_check(catalog, src, master, base, need_download_check, Path(tmp), res)
    catalog.commit()
    return res


def _download_check(catalog, src, master, base, items, tmp: Path, res: UploadResult) -> None:
    """Source and Master share no hash type (e.g. OneDrive -> Google Drive), so let
    rclone stream both copies and compare the bytes (no local disk space used)."""
    straight = [(r, d, m) for r, d, m in items if d == _default_dest(base, r["rel_path"])]
    for r, d, _m in items:
        if d != _default_dest(base, r["rel_path"]):
            res.failed.append((d, "renamed upload with no shared hash type: check it by hand"))
    if not straight:
        return
    listfile, combined = tmp / "check.txt", tmp / "combined.txt"
    write_files_from((r["rel_path"] for r, _, _ in straight), listfile)
    dest_base = remote_join(master.root, base) if base else master.root
    run_rclone(
        ["check", _source_spec(src), dest_base, "--download", "--one-way",
         "--files-from-raw", str(listfile), "--combined", str(combined)],
        check=False,
    )
    status = {}
    if combined.exists():
        for line in combined.read_text(encoding="utf-8").splitlines():
            if len(line) > 2:
                status[line[2:]] = line[0]
    for r, d, m in straight:
        if status.get(r["rel_path"]) == "=":
            res.verified.append(d)
            # bytes are proven equal: record the source's hashes on the Master copy
            # so future runs know this content is already there
            extra = {c: r[c] for c in HASH_COLUMNS if r[c] and not m[c]}
            if extra:
                catalog.set_hashes(m["id"], **extra)
        else:
            res.failed.append((d, "byte comparison by rclone check failed"))


@dataclass
class RestoreResult:
    files: int = 0
    bytes: int = 0
    verified: int = 0
    unverifiable: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    rclone_warnings: list[str] = field(default_factory=list)


def restore_from_remote(
    catalog: Catalog,
    master: Source,
    target: Source,
    *,
    subdir: str | None = None,
    only: str | None = None,
    dry_run: bool = False,
    refresh: bool = True,
    force: bool = False,
) -> RestoreResult:
    """Copy the Master (or the ``only`` sub-folder of it) into ``target``, then verify."""
    if master.kind != "rclone" or not target.is_local:
        raise ValueError("restore copies from a cloud (rclone) source to a local drive")
    root = Path(target.root)
    if not root.is_dir():
        raise FileNotFoundError(f"{root} is not available — is the drive plugged in?")
    if refresh:
        import_rclone(catalog, master)
    only = (only or "").strip("/")
    rows = [
        r for r in catalog.files(master.id)
        if r["size"] >= 0 and (not only or r["rel_path"] == only or r["rel_path"].startswith(only + "/"))
    ]
    res = RestoreResult(files=len(rows), bytes=sum(r["size"] for r in rows))
    if dry_run:
        return res
    if not force and res.bytes > shutil.disk_usage(root).free:
        raise RuntimeError(
            f"{root} has {shutil.disk_usage(root).free:,} bytes free but {res.bytes:,} are needed; "
            "restore part of the library with --only, or use a bigger drive"
        )
    dest_root = root / subdir if subdir else root
    src_spec = remote_join(master.root, only) if only else master.root
    dst = dest_root / only if only else dest_root
    dst.mkdir(parents=True, exist_ok=True)
    p = run_rclone(["copy", src_spec, str(dst), "--drive-skip-gdocs", *STATS], check=False)
    if p.returncode != 0:
        res.rclone_warnings.append(f"rclone copy exited with {p.returncode}; verification shows what is missing")

    scan_source(catalog, target)
    hash_source(catalog, target, all_files=True)
    prefix = (subdir.strip("/") + "/") if subdir else ""
    for r in rows:
        local = catalog.db.execute(
            "SELECT * FROM files WHERE source_id = ? AND rel_path = ? AND present = 1",
            (target.id, prefix + r["rel_path"]),
        ).fetchone()
        if local is None:
            res.failed.append((r["rel_path"], "missing on the drive after restore"))
            continue
        if local["size"] != r["size"]:
            res.failed.append((r["rel_path"], "size differs"))
            continue
        same = compare_hashes(r, local)
        if same is True:
            res.verified += 1
        elif same is False:
            res.failed.append((r["rel_path"], "content differs from the Master"))
        else:
            res.unverifiable.append(r["rel_path"])
    return res


@dataclass
class RemoteVerifyResult:
    ok: int = 0
    changed: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    new: int = 0


def verify_remote(catalog: Catalog, src: Source) -> RemoteVerifyResult:
    """Compare a fresh listing of a cloud source with what the catalog knew."""
    before = {r["rel_path"]: dict(r) for r in catalog.files(src.id)}
    import_rclone(catalog, src)
    after = {r["rel_path"]: r for r in catalog.files(src.id)}
    res = RemoteVerifyResult(new=len(set(after) - set(before)))
    for rel, old in before.items():
        cur = after.get(rel)
        if cur is None:
            res.missing.append(rel)
        elif cur["size"] != old["size"] or compare_hashes(old, cur) is False:
            res.changed.append(rel)
        else:
            res.ok += 1
    return res
