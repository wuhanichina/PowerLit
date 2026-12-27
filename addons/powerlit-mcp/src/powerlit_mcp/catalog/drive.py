"""Conservative workstation -> Drive publication. Restricted literature paths only, never sync arbitrary paths.
Python 3.12+. The caller chooses the source, state directory and destination.
"""

import argparse
import collections
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from ..source import path_key
from .inventory import drive_component, drive_inventory, local_inventory, query_rows, run_drive
from .util import exclusive

DB = "literature/metadata/papers.db"
SCHEMA = 1
COLUMNS = ("parsed_json_path", "local_pdf_path", "analysis_json_path", "paper_card_json_path")


def utc():
    return datetime.now(UTC).isoformat(timespec="seconds")


def digest(p, algo="md5"):
    with p.open("rb") as f:
        return hashlib.file_digest(f, algo).hexdigest()


def load(p):
    return json.loads(p.read_bytes())


def atomic(p, data):
    tmp = p.with_name(p.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def save(p, data):
    atomic(p, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())


def require(test, why):
    if not test:
        raise ValueError(why)


def selected(k):
    x = k.lower()
    return (
        k == DB
        or (x.startswith("literature/json/") and x.endswith(".json"))
        or (x.startswith("literature/reference/") and x.endswith(".pdf"))
    )


def _managed_directory(name):
    """Only descend into ancestors of files accepted by selected()."""
    key = name.lower()
    return key in {
        "literature",
        "literature/metadata",
        "literature/json",
        "literature/reference",
    } or key.startswith(("literature/json/", "literature/reference/"))


def stamp(p):
    s = p.stat()
    return [s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino]


def stable(s, p):
    cur = stamp(p)
    return s[:3] == cur[:3] and (not s[3] or s[3] == cur[3])


def dbstamp(p):
    result = [stamp(p)]
    for suffix in ("-wal", "-journal"):
        f = p.with_name(p.name + suffix)
        result.append(stamp(f) if f.exists() and f.stat().st_size else None)
    return result


def valid_path(name):
    return selected(name) and not any(
        s in ("", ".", "..") or ":" in s or "\\" in s or "\x00" in s for s in name.split("/")
    )


def normalize(name):
    require(isinstance(name, str), "invalid_registered_path")
    fragments = name.replace("\\", "/").split("/literature/")
    path = "literature/" + fragments[-1].removeprefix("literature/")
    require(valid_path(path), "invalid_registered_path")
    return path_key(path)


def dbrefs(p, full=False):
    with contextlib.closing(
        sqlite3.connect(p.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5)
    ) as c:
        c.execute("pragma query_only=on")
        c.execute("pragma trusted_schema=off")
        if full:
            require(c.execute("pragma integrity_check").fetchall() == [("ok",)], "database_invalid")
            require(c.execute("pragma foreign_key_check").fetchone() is None, "foreign_key_error")
        refs = set()
        ids = set()
        for key, *paths in c.execute("select dedupe_key," + ",".join(COLUMNS) + " from papers"):
            require(
                isinstance(key, str)
                and key
                and hashlib.sha256(key.encode()).hexdigest() not in ids,
                "invalid_identity",
            )
            ids.add(hashlib.sha256(key.encode()).hexdigest())
            for v in paths:
                if v:
                    refs.add(normalize(v))
        require(ids, "empty_catalog")
        return refs, ids


def snapshot(path, dst):
    before = dbstamp(path)
    require(before[2] is None, "journal_active")
    with contextlib.closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    ) as c:
        c.execute("pragma query_only=on")
        c.execute("pragma trusted_schema=off")
        c.execute("BEGIN")
        c.execute("select count(*) from papers").fetchone()
        if before[1] is not None:
            with contextlib.closing(sqlite3.connect(dst)) as target:
                c.backup(target)
        else:
            shutil.copyfile(path, dst)
        c.rollback()
    require(dbstamp(path) == before, "database_busy")
    refs, ids = dbrefs(dst, True)
    return before, refs, ids


def match_checkpoint_snapshot(state, snap, latest):
    """A checkpoint can change SQLite header bytes without changing any records.

    Re-run the same SQLite backup operation used for an active WAL, on the
    isolated snapshot. Never infer equivalence by ignoring header fields.
    """
    md5 = latest["md5"]
    sha = latest.get("sha")
    if not sha or not re.fullmatch("[0-9a-f]{32}", md5):
        return None
    saved = state / "backups" / (md5 + ".db")
    if not saved.is_file() or saved.is_symlink() or saved.stat().st_size != latest["bytes"]:
        return None
    replay = snap.with_name("checkpoint.db")
    with (
        contextlib.closing(
            sqlite3.connect(snap.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as src,
        contextlib.closing(sqlite3.connect(replay)) as dst,
    ):
        src.backup(dst)
    if digest(replay) == md5 and digest(replay, "sha256") == sha and digest(saved, "sha256") == sha:
        return replay
    return None


class Drive:
    def __init__(self, p):
        self.exe = p["exe"]
        self.endpoint = p["remote"]
        self.root = p["drive_root_id"]
        self.dirs = {"": self.root}
        self.siblings = {}
        self.raw = p["remote_display"].split(":")[0] + ":"

    def run(self, *args, timeout=240):
        return run_drive(
            self.exe,
            [*args, "--retries", "1", "--low-level-retries", "2", "--tpslimit", "6"],
            timeout,
        )

    def full(self):
        # This publisher only operates on an existing, nonempty library. Verify
        # the folder chain by name independently of the batched inventory.
        parent = self.parent(DB)
        require(parent, "drive_root_unavailable")
        rows = drive_inventory(self.exe, self.raw, self.root)
        for path in ("literature", "literature/metadata"):
            matches = [r for r in rows if r["path"] == path]
            require(
                len(matches) == 1
                and matches[0]["directory"]
                and matches[0]["id"] == self.dirs[path]
                and not matches[0].get("reason"),
                "drive_root_mismatch",
            )
        return rows

    def find(self, parent, name):
        require(re.fullmatch("[A-Za-z0-9_-]+", parent), "bad_parent")
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        found = query_rows(
            self.run(
                "backend",
                "query",
                self.raw,
                f"trashed=false and '{parent}' in parents and name='{escaped}'",
            )
        )
        require(len(found) <= 1, "duplicate_drive_name")
        if not found:
            return None
        value = found[0]
        if value["name"] != name and path_key(drive_component(value["name"])) == path_key(name):
            raise ValueError("remote_duplicate_or_unreadable")
        require(value["name"] == name and parent in value["parents"], "drive_target")
        return value

    def check_new_name(self, parent, name):
        # Exact-name queries can miss another Unicode spelling. Only list the
        # immediate parent when creating an object, once per parent per run.
        if parent not in self.siblings:
            rows = query_rows(
                self.run("backend", "query", self.raw, f"trashed=false and '{parent}' in parents")
            )
            require(all(parent in row["parents"] for row in rows), "drive_target")
            self.siblings[parent] = {path_key(drive_component(row["name"])) for row in rows}
        key = path_key(name)
        require(key not in self.siblings[parent], "remote_duplicate_or_unreadable")
        self.siblings[parent].add(key)

    def parent(self, path, make=False):
        k = ""
        for part in path.split("/")[:-1]:
            last = k
            k = (k + "/" + part).lstrip("/")
            if k in self.dirs:
                continue
            v = self.find(self.dirs[last], part)
            if v is None and make:
                self.check_new_name(self.dirs[last], part)
                self.run("mkdir", self.endpoint + k, "--drive-skip-shortcuts")
                v = self.find(self.dirs[last], part)
            if v is None:
                return None
            require(v["mimeType"] == "application/vnd.google-apps.folder", "not_directory")
            self.dirs[k] = v["id"]
        return self.dirs[k]

    def info(self, path):
        require(valid_path(path), "scope")
        parent = self.parent(path)
        f = self.find(parent, path.split("/")[-1]) if parent else None
        if not f:
            return None
        require(
            not f["mimeType"].startswith("application/vnd.google-apps.")
            and f.get("md5Checksum")
            and (
                f.get("size") is not None or f["md5Checksum"] == "d41d8cd98f00b204e9800998ecf8427e"
            ),
            "invalid_destination",
        )
        return {
            "md5": f["md5Checksum"],
            "id": f["id"],
            "bytes": int(f.get("size") or 0),
            "sha": f.get("sha256Checksum"),
        }

    def write(self, file, path, expected):
        parent = self.parent(path, True)
        require(parent, "drive_target")
        if expected is None:
            self.check_new_name(parent, path.split("/")[-1])
        require(self.info(path) == expected, "concurrent_drive_change")
        flags = [
            "--drive-skip-shortcuts",
            "--drive-skip-gdocs",
            "--no-traverse",
            "--ignore-checksum",
            "--ignore-size",
            "--no-update-modtime",
            "--drive-stop-on-upload-limit",
        ]
        flags += ["--ignore-times"] if expected else ["--ignore-existing", "--immutable"]
        self.run("copyto", str(file), self.endpoint + path, *flags, timeout=1800)

    def get(self, path, dest):
        self.run(
            "copyto",
            self.endpoint + path,
            str(dest),
            "--drive-skip-shortcuts",
            "--ignore-existing",
            timeout=1800,
        )


def remote_map(rows, *, additions=()):
    counts = collections.Counter(path_key(x["path"]) for x in rows)
    blocked = {path_key(x["path"]) for x in rows if x.get("reason")}
    # Reject aliases of both the leaf and its directory components before
    # starting transfers. An exact match can be an unacknowledged upload.
    targets = {}
    for k in additions:
        parts = k.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            target = (prefix, i < len(parts))
            require(targets.setdefault(path_key(prefix), target) == target, "ambiguous_paths")
    out = {}
    for x in rows:
        if targets and (target := targets.get(path_key(x["path"]))):
            require(target == (x["path"], x["directory"]), "remote_duplicate_or_unreadable")
        if not selected(x["path"]) or x["directory"]:
            continue
        k = x["path"]
        parts = k.split("/")
        ancestors = (path_key("/".join(parts[:i])) for i in range(1, len(parts) + 1))
        require(
            x.get("md5") and all(counts[p] == 1 and p not in blocked for p in ancestors),
            "remote_duplicate_or_unreadable",
        )
        out[k] = x
    return out


def check_catalog(cloud, latest):
    # Pending files are verified separately during transfer. Even if all are
    # pending, the full scan must corroborate the independent database lookup.
    record = cloud.get(DB)
    require(
        record and latest and all(record[k] == latest[k] for k in ("id", "md5", "bytes")),
        "drive_catalog_mismatch",
    )


def save_state(state, doc):
    save(state / "baseline.json", doc)


def bootstrap(root, state, identity, local, cloud, *, latest=None):
    require(not (state / "baseline.json").exists(), "already_initialized")
    rem = remote_map(cloud)
    if latest is not None:
        check_catalog(rem, latest)
    keep = {}
    for r in local:
        k = r["path"]
        if not selected(k) or r["directory"]:
            continue
        found = rem.get(k)
        require(
            found
            and r.get("md5")
            and r["md5"] == found["md5"]
            and r["bytes"] == found["bytes"]
            and stable(r["stamp"], root / k),
            "baseline_not_equal",
        )
        keep[k] = [r["stamp"], r["md5"], found["id"]]
    require(DB in keep and not any(dbstamp(root / DB)[1:]), "no_clean_database")
    refs, ids = dbrefs(root / DB, True)
    missing = refs - {path_key(k) for k in keep}
    require(all(k.endswith(".pdf") for k in missing), "missing_registered_input")
    current = {
        "version": SCHEMA,
        "identity": identity,
        "files": keep,
        "dbstamp": dbstamp(root / DB),
        "missing": sorted(missing),
        "ids": sorted(ids),
        "rows": len(ids),
        "audit": time.time(),
        "changed": utc(),
        "db_sha256": digest(root / DB, "sha256"),
    }
    keep_backup(root / DB, state, keep[DB][1])
    save_state(state, current)
    return {
        "scope_files": len(keep),
        "catalog": len(ids),
        "legacy_missing_pdf": len(missing),
        "drive_only": len(rem.keys() - keep.keys()),
    }


def keep_backup(src, state, md5):
    path = state / "backups" / (md5 + ".db")
    path.parent.mkdir(exist_ok=True)
    if not path.exists():
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        os.close(fd)
        try:
            shutil.copyfile(src, tmp)
            require(digest(Path(tmp)) == md5, "bad_backup")
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
    require(digest(path) == md5, "bad_prior_snapshot")
    return path


def transfer(state, backend, k, src, md5, prior, commit):
    require(valid_path(k) and not src.is_symlink(), "invalid_transfer")
    original = backend.info(k)
    if original and original["md5"] == md5 and original["bytes"] == src.stat().st_size:
        require(not prior or original["id"] == prior[2], "cloud_id_changed")
        if original.get("sha"):
            require(original["sha"] == digest(src, "sha256"), "cloud_digest_conflict")
        return original["id"], "adopted"
    if prior:
        require(
            original and original["id"] == prior[2] and original["md5"] == prior[1],
            "cloud_conflict",
        )
    else:
        require(not original, "untracked_cloud_conflict")
    if not commit:
        return None, "pending"
    if prior:
        backup = state / "backups" / (prior[1] + (".db" if k == DB else ".bin"))
        backup.parent.mkdir(exist_ok=True)
        if not backup.exists():
            with tempfile.TemporaryDirectory(dir=state) as work:
                f = Path(work) / "prior"
                backend.get(k, f)
                require(digest(f) == prior[1], "bad_prior_copy")
                os.replace(f, backup)
        require(digest(backup) == prior[1], "backup_corrupt")
    backend.write(src, k, original)
    stored = backend.info(k)
    require(
        stored and stored["md5"] == md5 and stored["bytes"] == src.stat().st_size,
        "upload_unverified",
    )
    require(not prior or stored["id"] == prior[2], "id_changed_after_write")
    if stored.get("sha"):
        require(stored["sha"] == digest(src, "sha256"), "upload_sha")
    return stored["id"], "published"


def cycle(root, state, backend, identity, commit=False, audit=False, settle=60):
    doc = load(state / "baseline.json")
    require(
        isinstance(doc, dict) and doc.get("identity") == identity and doc.get("version") == SCHEMA,
        "endpoint_mismatch",
    )
    require(
        isinstance(doc.get("files"), dict)
        and DB in doc["files"]
        and isinstance(doc.get("ids"), list)
        and isinstance(doc.get("missing"), list)
        and isinstance(doc.get("dbstamp"), list)
        and isinstance(doc.get("audit"), (int, float))
        and {"rows", "db_sha256", "changed"} <= doc.keys()
        and all(
            isinstance(v, list)
            and len(v) == 3
            and isinstance(v[0], list)
            and isinstance(v[1], str)
            and re.fullmatch("[0-9a-f]{32}", v[1])
            and isinstance(v[2], str)
            and v[2]
            for v in doc["files"].values()
        ),
        "invalid_baseline",
    )
    known = doc["files"]
    db = root / DB
    trigger = dbstamp(db)
    report = {
        "utc": utc(),
        "commit": commit,
        "rows": doc["rows"],
        "upload": 0,
        "adopted": 0,
        "status": "ok",
        "legacy_missing_pdf": len(doc["missing"]),
    }
    force = audit or time.time() - doc["audit"] > 86400
    revision = trigger != doc["dbstamp"]
    # task() holds the local lock. The destination must have a single writer.
    latest = backend.info(DB)
    require(latest and latest["id"] == known[DB][2], "drive_database_identity")
    inventory = {
        r["path"]: r
        for r in local_inventory(root, False, descend=_managed_directory)
        if selected(r["path"]) and not r["directory"]
    }
    require(DB in inventory, "library_unavailable")
    norm = {path_key(k): k for k in inventory}
    require(len(norm) == len(inventory), "ambiguous_paths")
    pending = {
        k
        for k, r in inventory.items()
        if k != DB and (k not in known or r.get("stamp") != known[k][0])
    }
    require(
        all(r.get("stamp") and not r.get("reason") for r in inventory.values()), "unsafe_source"
    )
    now = time.time()
    if revision and any(t and now - t[1] / 1e9 < settle for t in trigger):
        raise ValueError("pending_database_stability")
    if any(now - inventory[k]["stamp"][1] / 1e9 < settle for k in pending):
        raise ValueError("pending_file_stability")
    with tempfile.TemporaryDirectory(dir=state) as temp:
        stage = Path(temp)
        snap = stage / "papers.db"
        if revision or force:
            fresh, refs, ids = snapshot(db, snap)
            require(fresh == trigger, "database_busy")
            require(not set(doc["ids"]) - ids, "catalog_removal_needs_review")
            require(not ((refs - set(norm)) - set(doc["missing"])), "registered_file_missing")
            newmd = digest(snap)
            # A checkpoint may predate the last scan. A new row rules out
            # equivalence to the old baseline, but not to an unacknowledged upload.
            if (
                not fresh[1]
                and latest["md5"] != newmd
                and (latest["md5"] != known[DB][1] or len(ids) == len(doc["ids"]))
            ):
                replay = match_checkpoint_snapshot(state, snap, latest)
                if replay is not None:
                    snap, newmd = replay, latest["md5"]
        else:
            newmd = known[DB][1]
            prior = state / "backups" / (newmd + ".db")
            refs, ids = dbrefs(prior) if pending else (set(), set())
        require(latest["md5"] in (known[DB][1], newmd), "database_conflict")
        if force:
            rows = backend.full()
            cloud = remote_map(
                rows, additions=(k for k in pending if k not in known and path_key(k) in refs)
            )
            check_catalog(cloud, latest)
            del rows
            for k, old in known.items():
                require(k in cloud and cloud[k]["id"] == old[2], "remote_drift")
                if k == DB:
                    continue
                # Recover a lost acknowledgement even for a same-stamp JSON
                # edit. Only a registered file can be adopted during transfer.
                local_digest = None
                if k in inventory and k.lower().endswith(".json") and k not in pending:
                    local_digest = digest(root / k)
                    if local_digest != old[1]:
                        pending.add(k)
                if cloud[k]["md5"] != old[1]:
                    require(k in pending and path_key(k) in refs, "remote_drift")
                    require(cloud[k]["md5"] == (local_digest or digest(root / k)), "cloud_conflict")
            report["audit"] = True
            report["drive_only"] = len(cloud.keys() - known.keys())
        report["removed_local_retained"] = len(known.keys() - inventory.keys())
        report["unregistered_skipped"] = sum(path_key(p) not in refs for p in pending)
        todo = sorted(p for p in pending if path_key(p) in refs)
        report["files_changed"] = len(todo)
        content_changed = False
        for k in todo:
            require(valid_path(k) and (root / k).resolve().is_relative_to(root), "unsafe_source")
            f = stage / "data"
            shutil.copyfile(root / k, f)
            require(
                stable(inventory[k]["stamp"], root / k) and f.stat().st_size > 0, "file_changing"
            )
            if k.lower().endswith(".json"):
                obj = load(f)
                require(
                    type(obj) is dict
                    and not (
                        {
                            "access_token",
                            "refresh_token",
                            "client_secret",
                            "private_key",
                            "credentials",
                        }
                        & obj.keys()
                    ),
                    "invalid_json",
                )
                require(
                    "doi" in obj or "content" in obj or "record" in obj or "analysis" in obj,
                    "unrelated_json",
                )
            else:
                with f.open("rb") as pdf:
                    require(b"%PDF-" in pdf.read(1024), "invalid_pdf")
            md = digest(f)
            prior = known.get(k)
            fid, action = transfer(state, backend, k, f, md, prior, commit)
            if action == "pending":
                report["status"] = "pending"
            else:
                known[k] = [inventory[k]["stamp"], md, fid]
                report["upload" if action == "published" else "adopted"] += 1
                if prior is None or prior[1] != md:
                    content_changed = True
        require(
            dbstamp(db) == trigger and all(stable(inventory[k]["stamp"], root / k) for k in todo),
            "changed_during_batch",
        )
        if revision or force:
            if newmd != known[DB][1]:
                # Preserve the exact WAL-consistent bytes even if acknowledgement
                # is lost and the live database changes before the next run.
                if commit:
                    keep_backup(snap, state, newmd)
                fid, action = transfer(state, backend, DB, snap, newmd, known[DB], commit)
                if action == "pending":
                    report["status"] = "pending"
                else:
                    known[DB] = [trigger[0], newmd, fid]
                    report["upload" if action == "published" else "adopted"] += 1
                    content_changed = True
            if commit:
                doc.update(
                    dbstamp=trigger,
                    missing=sorted(refs - set(norm)),
                    ids=sorted(ids),
                    rows=len(ids),
                    db_sha256=digest(snap, "sha256"),
                )
                if force:
                    doc["audit"] = now
                report["rows"] = len(ids)
        if commit and (revision or force or todo):
            # Persist the new audit time and file stamps even on a no-op. The
            # relay uses "changed" as a content revision, not a heartbeat.
            if content_changed:
                doc["changed"] = datetime.now(UTC).isoformat(timespec="microseconds")
            save_state(state, doc)
    report.update(
        db_sha256=doc["db_sha256"],
        last_published=doc["changed"],
        scope_files=len(known),
        pending_database=revision and not commit,
    )
    return report


def profile(root, remote, folder, exe):
    require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote), "invalid_remote")
    require(re.fullmatch(r"[A-Za-z0-9_-]+", folder), "invalid_folder")
    require(
        (root / DB).is_file()
        and not (root / DB).is_symlink()
        and (root / DB).resolve().is_relative_to(root),
        "invalid_database",
    )
    return {
        "local": str(root),
        "drive_root_id": folder,
        "remote_display": remote + ":",
        "remote": f"{remote},root_folder_id={folder}:",
        "exe": exe,
    }


def task(root, state, remote, folder, exe, *, init=False, apply=False, audit=False):
    root = root.resolve(strict=True)
    state = state.resolve()
    require(
        not state.is_relative_to(root) and not root.is_relative_to(state), "separate_state_required"
    )
    p = profile(root, remote, folder, exe)
    signature = hashlib.sha256(
        (os.path.normcase(str(root)) + "|" + p["remote"] + "|" + DB).encode()
    ).hexdigest()
    state.mkdir(exist_ok=True, parents=True, mode=0o700)
    backend = Drive(p)
    with exclusive(state / "drive.lock"):
        if init:
            require(not (state / "baseline.json").exists(), "already_initialized")
            require(not apply and not audit, "initialization_is_read_only")
            # Only the formal library and its actual data objects belong to the baseline.
            names = {
                r["path"]
                for r in local_inventory(root, False)
                if selected(r["path"]) and not r["directory"]
            }
            local = local_inventory(root, include_hash=names)
            check = backend.info(DB)
            require(
                check
                and check["md5"] == digest(root / DB)
                and check["sha"] == digest(root / DB, "sha256"),
                "initial_cloud_mismatch",
            )
            return bootstrap(root, state, signature, local, backend.full(), latest=check)
        require(shutil.disk_usage(state).free > 3 * 2**30, "low_disk")
        result = cycle(root, state, backend, signature, apply, audit)
        if apply:
            save(state / "latest.json", result)
        return result


def main():
    p = argparse.ArgumentParser(
        description="Verify an existing Drive library and publish an explicit incremental batch."
    )
    p.add_argument("--root", type=Path, required=True, help="Directory containing literature/")
    p.add_argument(
        "--state", type=Path, required=True, help="Private checkpoint directory outside the library"
    )
    p.add_argument("--remote", required=True, help="Configured Rclone remote name without colon")
    p.add_argument("--folder", required=True, help="Verified destination folder ID")
    p.add_argument("--rclone", default="rclone")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--init", action="store_true", help="Build baseline only if existing files match"
    )
    mode.add_argument(
        "--apply", action="store_true", help="Write verified changes and update the checkpoint"
    )
    p.add_argument(
        "--audit", action="store_true", help="Refresh remote inventory and local JSON hashes"
    )
    args = p.parse_args()
    try:
        result = task(
            args.root,
            args.state,
            args.remote,
            args.folder,
            args.rclone,
            init=args.init,
            apply=args.apply,
            audit=args.audit,
        )
    except KeyboardInterrupt:
        print(json.dumps({"status": "held", "reason": "interrupted"}), file=sys.stderr)
        return 130
    except (KeyError, IndexError, TypeError, AttributeError, OverflowError, RecursionError):
        print(json.dumps({"status": "held", "reason": "invalid_data"}), file=sys.stderr)
        return 2
    except (ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        note = str(exc)
        if not re.fullmatch("[a-z0-9_]{1,70}", note):
            note = type(exc).__name__
        print(json.dumps({"status": "held", "reason": note}), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
