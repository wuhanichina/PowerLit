"""File inventory for a local library and an explicitly selected Drive folder."""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
from pathlib import Path

GOOGLE_FOLDER = "application/vnd.google-apps.folder"
GOOGLE_MIME_PREFIX = "application/vnd.google-apps."
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]+")
# A bare warning or explicit true, never a field set to false.
INCOMPLETE_FLAG = re.compile(
    rb'(?:^|[\s{,])"?incompletesearch"?' rb"(?:\s*[:=]\s*true\b|(?=\s|$)(?!\s*[:=]))"
)


def _process(cmd, options, timeout, stop):
    """Poll in both the main thread and workers so Ctrl+C can interrupt Windows waits."""
    if stop is not None and stop.is_set():
        raise RuntimeError("drive_cancelled")
    deadline = time.monotonic() + timeout
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as child:
        try:
            while stop is None or not stop.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise RuntimeError("drive_timeout")
                try:
                    out, err = child.communicate(timeout=min(0.25, left))
                except subprocess.TimeoutExpired:
                    continue
                return subprocess.CompletedProcess(cmd, child.returncode, out, err)
            raise RuntimeError("drive_cancelled")
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()


def run_drive(exe, args, timeout, *, stop=None):
    """Keep the command, paths, query output and provider diagnostics out of errors."""
    cmd = [exe, *args]
    # rclone reports incomplete Drive searches on stderr, even with status 0.
    # Keep remote credentials/configuration inherited, but not logging overrides.
    redirect = {"RCLONE_SYSLOG", "RCLONE_QUIET", "RCLONE_VERBOSE", "RCLONE_DUMP"}
    options = {
        "stdin": subprocess.DEVNULL,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        "env": {
            k: v
            for k, v in os.environ.items()
            if k.upper() not in redirect and not k.upper().startswith("RCLONE_LOG_")
        },
    }
    try:
        proc = _process(cmd, options, timeout, stop)
    except subprocess.TimeoutExpired:
        raise RuntimeError("drive_timeout") from None
    except (OSError, subprocess.SubprocessError, ValueError):
        raise RuntimeError("drive_process_error") from None
    diagnostics = (proc.stderr or b"").lower()
    if b"invalid_grant" in diagnostics:
        raise RuntimeError("drive_auth")
    # A failing request can include the requested field name in its URL.
    if b"search result incomplete" in diagnostics or (
        not proc.returncode and INCOMPLETE_FLAG.search(diagnostics)
    ):
        raise RuntimeError("drive_incomplete_search")
    if proc.returncode:
        op = args[0] if args and args[0] in ("backend", "copyto", "mkdir") else "command"
        raise RuntimeError(f"drive_{op}_error")
    return proc.stdout


def query_rows(raw):
    """rclone can encode a successful query with no matches as JSON null."""
    try:
        rows = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        raise RuntimeError("drive_invalid_json") from None
    if rows is None:
        return []
    if type(rows) is not list:
        raise RuntimeError("drive_invalid_listing")
    for row in rows:
        if type(row) is not dict:
            raise RuntimeError("drive_invalid_entry")
        parents = row.get("parents")
        size = row.get("size")
        if not (
            isinstance(row.get("id"), str)
            and DRIVE_ID.fullmatch(row["id"])
            and isinstance(row.get("name"), str)
            and isinstance(row.get("mimeType"), str)
            and row["mimeType"]
            and row.get("trashed", False) is False
            and isinstance(parents, list)
            and parents
            and all(isinstance(p, str) and DRIVE_ID.fullmatch(p) for p in parents)
            and (size is None or re.fullmatch("[0-9]{1,20}", str(size)))
            and isinstance(row.get("md5Checksum", ""), str)
            and isinstance(row.get("sha256Checksum", ""), str)
        ):
            raise RuntimeError("drive_invalid_entry")
    return rows


def call_json(exe, args, *, stop=None):
    return query_rows(run_drive(exe, args, 300, stop=stop))


def item(path, directory, size=None, checksum=None, object_id=None, reason=None):
    result = {"path": path, "directory": directory, "bytes": size, "md5": checksum}
    if object_id:
        result["id"] = object_id
    if reason:
        result["reason"] = reason
    return result


def local_inventory(root, include_hash=True, previous=(), exclude_hash=(), *, descend=None):
    """Scan fresh entries. Optional pruning never follows links or reparse points."""
    root = Path(root)
    if not root.is_dir():
        raise RuntimeError(f"Local directory unavailable: {root}")
    previous = {row["path"]: row for row in previous if row.get("stamp")}
    exclude_hash = set(exclude_hash)
    rows = []
    stack = [(root, "")]
    while stack:
        base, prefix = stack.pop()
        with os.scandir(base) as entries:
            for entry in entries:
                name = prefix + entry.name
                info = entry.stat(follow_symlinks=False)
                attributes = getattr(info, "st_file_attributes", 0)
                is_link = entry.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                directory = stat.S_ISDIR(info.st_mode)
                if is_link:
                    rows.append(item(name, directory, reason="reparse point or symbolic link"))
                elif directory:
                    rows.append(item(name, True))
                    if descend is None or descend(name):
                        stack.append((entry.path, name + "/"))
                elif stat.S_ISREG(info.st_mode):
                    stamp = [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino]
                    row = item(name, False, info.st_size)
                    row["stamp"] = stamp
                    cached = previous.get(name, {})
                    if cached.get("stamp") == stamp:
                        row["md5"] = cached.get("md5")
                    wants_hash = include_hash is True or (include_hash and name in include_hash)
                    if wants_hash and not row["md5"] and name not in exclude_hash:
                        try:
                            with open(entry.path, "rb") as stream:
                                checksum = hashlib.file_digest(stream, "md5").hexdigest()
                            # DirEntry.stat caches the first result. On Windows the
                            # cached inode can be zero even for a regular file.
                            fresh = os.stat(entry.path, follow_symlinks=False)
                            if (
                                stat.S_ISREG(fresh.st_mode)
                                and [fresh.st_size, fresh.st_mtime_ns, fresh.st_ctime_ns]
                                == stamp[:3]
                                and (not stamp[3] or fresh.st_ino == stamp[3])
                            ):
                                row["md5"] = checksum
                            else:
                                row["reason"] = "changed while being hashed"
                        except OSError as exc:
                            row["reason"] = f"local file read failed: errno {exc.errno}"
                    rows.append(row)
                else:
                    rows.append(item(name, False, reason="special file"))
    return rows


@contextlib.contextmanager
def _query_pool():
    stop = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        try:
            yield pool, stop
        finally:
            # Signal running queries before the executor joins its workers.
            stop.set()


def _list_level(pool, stop, exe, endpoint, ids):
    def read_batch(batch):
        parents = " or ".join(f"'{object_id}' in parents" for object_id in batch)
        return call_json(
            exe,
            [
                "backend",
                "query",
                endpoint,
                f"trashed = false and ({parents})",
                "--tpslimit",
                "3",
                "--tpslimit-burst",
                "2",
            ],
            stop=stop,
        )

    jobs = {}
    for index in range(0, len(ids), 60):
        batch = ids[index : index + 60]
        jobs[pool.submit(read_batch, batch)] = batch
    pending = set(jobs)
    while pending:
        # A bounded wait lets the main thread handle Ctrl+C on Windows.
        done, pending = concurrent.futures.wait(
            pending, timeout=0.25, return_when=concurrent.futures.FIRST_COMPLETED
        )
        for job in done:
            job.result()
    for job, batch in jobs.items():
        yield batch, job.result()


def drive_component(name):
    """Use the same rendering for inventory paths and pre-creation collision checks."""
    if not name or name in {".", ".."} or any(char in name for char in "/\\\x00"):
        name = name.replace("%", "%25").replace("/", "%2F").replace("\\", "%5C")
        name = name.replace("\x00", "%00") or "%00"
        return {"..": "%2E%2E", ".": "%2E"}.get(name, name)
    return name


def drive_inventory(exe, endpoint, root_id):
    """List literal Drive names and IDs without dereferencing shortcut targets."""
    if not DRIVE_ID.fullmatch(root_id):
        raise ValueError("Invalid Google Drive folder ID")
    rows = []
    level = {root_id: ""}
    visited = {root_id}
    with _query_pool() as (pool, stop):
        while level:
            next_level = {}
            for batch, listing in _list_level(pool, stop, exe, endpoint, sorted(level)):
                for entry in listing:
                    # A multi-parent object may also occur in another batch.
                    parents = sorted(set(entry["parents"]).intersection(batch))
                    if not parents:
                        raise RuntimeError("drive_unexpected_parent")
                    for parent in parents:
                        name = drive_component(entry["name"])
                        object_id = entry["id"]
                        prefix = level[parent]
                        name_reason = None
                        if name != entry["name"]:
                            name_reason = "Drive name requires path translation"
                        path = f"{prefix}/{name}" if prefix else name
                        mime = entry.get("mimeType", "")
                        directory = mime == GOOGLE_FOLDER
                        reason = name_reason
                        if mime.startswith(GOOGLE_MIME_PREFIX) and not directory:
                            reason = reason or "Drive native object or shortcut"
                        if directory and object_id in visited:
                            reason = reason or "Drive folder reached by multiple parents"
                        size = entry.get("size")
                        if (
                            size is None
                            and entry.get("md5Checksum") == "d41d8cd98f00b204e9800998ecf8427e"
                        ):
                            size = 0
                        row = item(
                            path,
                            directory,
                            int(size) if size is not None else None,
                            entry.get("md5Checksum"),
                            object_id,
                            reason,
                        )
                        row["parent_id"] = parent
                        row["mime_type"] = mime
                        if name_reason:
                            row["literal_name"] = entry["name"]
                            row["block_parent"] = prefix
                        rows.append(row)
                        if directory and object_id not in visited:
                            visited.add(object_id)
                            next_level[object_id] = path
            level = next_level
    return rows
