"""File inventory for a local library and an explicitly selected Drive folder."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

GOOGLE_FOLDER = "application/vnd.google-apps.folder"
GOOGLE_MIME_PREFIX = "application/vnd.google-apps."
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]+")


def call_json(exe, args):
    proc = subprocess.run(
        [exe, *args],
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        capture_output=True,
        timeout=300,
        check=False,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode:
        raise RuntimeError("Drive inventory unavailable")
    return json.loads(proc.stdout)


def item(path, directory, size=None, checksum=None, object_id=None, reason=None):
    result = {"path": path, "directory": directory, "bytes": size, "md5": checksum}
    if object_id:
        result["id"] = object_id
    if reason:
        result["reason"] = reason
    return result


def local_inventory(root, include_hash=True, previous=(), exclude_hash=()):
    root = Path(root)
    if not root.is_dir():
        raise RuntimeError(f"Local directory unavailable: {root}")
    previous = {row["path"]: row for row in previous if row.get("stamp")}
    exclude_hash = set(exclude_hash)
    rows = []
    stack = [root]
    while stack:
        base = stack.pop()
        with os.scandir(base) as entries:
            for entry in entries:
                name = Path(entry.path).relative_to(root).as_posix()
                info = entry.stat(follow_symlinks=False)
                attributes = getattr(info, "st_file_attributes", 0)
                is_link = entry.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                directory = stat.S_ISDIR(info.st_mode)
                if is_link:
                    rows.append(item(name, directory, reason="reparse point or symbolic link"))
                elif directory:
                    rows.append(item(name, True))
                    stack.append(Path(entry.path))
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
                            fresh = entry.stat(follow_symlinks=False)
                            if [
                                fresh.st_size,
                                fresh.st_mtime_ns,
                                fresh.st_ctime_ns,
                                fresh.st_ino,
                            ] == stamp:
                                row["md5"] = checksum
                            else:
                                row["reason"] = "changed while being hashed"
                        except OSError as exc:
                            row["reason"] = f"local file read failed: errno {exc.errno}"
                    rows.append(row)
                else:
                    rows.append(item(name, False, reason="special file"))
    return rows


def drive_inventory(exe, endpoint, root_id):
    """List literal Drive names and IDs without dereferencing shortcut targets."""
    if not DRIVE_ID.fullmatch(root_id):
        raise ValueError("Invalid Google Drive folder ID")
    rows = []
    level = {root_id: ""}
    visited = {root_id}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        while level:
            ids = list(level)
            batches = [ids[index : index + 60] for index in range(0, len(ids), 60)]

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
                )

            next_level = {}
            for listing in pool.map(read_batch, batches):
                for entry in listing or []:
                    parents = set(entry.get("parents", [])).intersection(level)
                    if not parents:
                        raise RuntimeError(
                            "Drive query returned an object without a requested parent"
                        )
                    for parent in parents:
                        name = entry["name"]
                        object_id = entry["id"]
                        if not DRIVE_ID.fullmatch(object_id):
                            raise RuntimeError("Drive query returned an unexpected ID format")
                        prefix = level[parent]
                        name_reason = None
                        if (
                            not name
                            or name in {".", ".."}
                            or any(char in name for char in "/\\\x00")
                        ):
                            name_reason = "Drive name requires path translation"
                            name = name.replace("%", "%25").replace("/", "%2F").replace("\\", "%5C")
                            name = name.replace("\x00", "%00") or "%00"
                            name = {"..": "%2E%2E", ".": "%2E"}.get(name, name)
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
