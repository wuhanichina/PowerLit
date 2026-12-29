"""Project-only enumeration and verbatim reading of an existing publication, read-only."""

from __future__ import annotations

import contextlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from powerlit_mcp.source import canonical, digest

from .continuous import MAX_CHARS, page
from .ingest import HEX, unpack
from .reader import need, source_snapshot
from .server import unique

PROJECT = "PowerLit-Swarm"
API = "1.0"
OPERATIONS = {
    "status": (set(), set()),
    "papers": ({"snapshot"}, {"limit", "cursor"}),
    "read": ({"snapshot", "paper_id", "version"}, {"limit", "cursor"}),
}
GEN = re.compile("[0-9a-f]{32}")
TOKEN = re.compile(r"pls1_[a-f0-9]{64}")


def validate(operation, request):
    need(operation in OPERATIONS and type(request) is dict, "invalid")
    required, allowed = OPERATIONS[operation]
    need(required <= request.keys() <= required | allowed, "invalid")
    for key in required:
        need(type(request[key]) is str and HEX.fullmatch(request[key]), "invalid")
    cur = request.get("cursor", "")
    need(type(cur) is str and len(cur) <= 90, "invalid")
    if "limit" in request:
        n = request["limit"]
        need(type(n) is int and 1 <= n <= (200 if operation == "papers" else MAX_CHARS), "invalid")


def cursor(key, binding, index):
    sign = hmac.digest(key, canonical(["offset", binding, index]), "sha256").hex()
    return f"{index}.{sign}"


def position(token, key, binding):
    if not token:
        return 0
    need(re.fullmatch(r"[1-9][0-9]{0,9}\.[a-f0-9]{64}", token), "stale_cursor")
    index = int(token.split(".")[0])
    need(hmac.compare_digest(cursor(key, binding, index), token), "stale_cursor")
    return index


def excluded(policy):
    hidden = set(policy["withdrawn"]) | set(policy.get("private", ()))
    restricted = {
        edition
        for edition, g in policy["grants"].items()
        if g.get("read") is not True or g.get("agent") is not True
    }
    return hidden, restricted


def allowed(pid, ver, rules):
    return pid not in rules[0] and pid + ":" + ver not in rules[1]


def edition(db):
    row = db.execute("SELECT seq,head,generation,updated FROM publication WHERE id=1").fetchone()
    need(
        row and isinstance(row[2], str) and GEN.fullmatch(row[2]) and type(row[3]) in (int, float),
        "catalog_unavailable",
    )
    return tuple(row)


def manifest(db, edition_id, rules):
    # Small autocommit reads. Never keep a shared SQLite lock for a complete inventory.
    rows, after = [], None
    while True:
        need(edition(db) == edition_id, "stale_snapshot")
        condition = "" if after is None else "WHERE rowid>?"
        batch = db.execute(
            "SELECT rowid,pid,version,doi,title,availability FROM papers "
            + condition
            + " ORDER BY rowid LIMIT 128",
            () if after is None else (after,),
        ).fetchall()
        if not batch:
            break
        for after, pid, ver, doi, title, state in batch:
            if pid in rules[0]:
                continue
            need(isinstance(pid, str) and HEX.fullmatch(pid), "catalog_unavailable")
            if not allowed(pid, ver or "", rules):
                continue
            if state == "ready":
                need(isinstance(ver, str) and HEX.fullmatch(ver), "catalog_unavailable")
            else:
                # Earlier projections can have NULL or a past edition here.
                # Such entries can be enumerated, but have no readable version.
                need(
                    state in ("metadata_only", "needs_review", "local_only"), "catalog_unavailable"
                )
                ver = ""
            rows.append(
                {
                    "paper_id": pid,
                    "version": ver,
                    "doi": doi or "",
                    "title": title,
                    "availability": state,
                }
            )
        time.sleep(0.002)
    need(edition(db) == edition_id, "stale_snapshot")
    rows.sort(key=lambda r: r["paper_id"])
    checksum = digest("".join(r["paper_id"] + "\t" + r["version"] + "\n" for r in rows).encode())
    return rows, checksum, sum(row["availability"] == "ready" for row in rows)


class Project:
    """auth(token) rechecks the active project on disk; returns its unique grant ID."""

    def __init__(self, database, policy, auth, signing_key):
        self.uri = Path(database).resolve(strict=True).as_uri() + "?mode=ro"
        self.policy = Path(policy)
        self.auth = auth
        need(type(signing_key) is bytes and len(signing_key) == 32, "unavailable")
        self.key = signing_key
        self._cache = None
        self._lock = threading.Lock()

    def connect(self):
        db = sqlite3.connect(self.uri, uri=True, timeout=3, isolation_level=None)
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA cache_size=-4096")
        return db

    def inventory(self, db, rev, policy_rev, rules):
        key = rev, policy_rev
        need(self._lock.acquire(timeout=0.2), "catalog_unavailable")
        try:
            if self._cache is None or self._cache[0] != key:
                self._cache = key, manifest(db, rev, rules)
            return self._cache[1]
        finally:
            self._lock.release()

    def handle(self, operation, request, credential, record):
        gid = self.auth(credential)
        need(type(gid) is str and GEN.fullmatch(gid))
        validate(operation, request)
        with contextlib.closing(self.connect()) as db:
            rev = edition(db)
            _, _, policy, policy_rev = source_snapshot(self.policy.read_bytes())
            rules = excluded(policy)
            snap = digest(canonical([API, PROJECT, gid, rev, policy_rev]))
            need(operation == "status" or request["snapshot"] == snap, "stale_snapshot")
            reply = {
                "ok": True,
                "api_version": API,
                "project": PROJECT,
                "generation": rev[2],
                "published_at": int(rev[3]),
                "snapshot": snap,
            }
            pid = request.get("paper_id", "")
            ver = request.get("version", "")
            binding = [operation, snap, pid, ver]
            start = position(request.get("cursor", ""), self.key, binding)
            end = 0
            if operation == "read":
                need(allowed(pid, ver, rules), "unavailable")
                row = db.execute(
                    "SELECT packed FROM papers WHERE pid=? AND version=? AND availability='ready'",
                    (pid, ver),
                ).fetchone()
                need(row and row[0], "unavailable")
                doc = unpack(row[0])
                need(start < len(doc["text"]), "stale_cursor")
                result = page(doc, pid, ver, start, request.get("limit", MAX_CHARS))
                reply.update(result, paper_id=pid, version=ver)
                end = result["char_range"][1]
                need(end > start, "unavailable")
            else:
                rows, checksum, readable = self.inventory(db, rev, policy_rev, rules)
                reply.update(
                    total=len(rows),
                    readable_total=readable,
                    manifest_sha256=checksum,
                    order="paper_id:asc",
                )
                if operation == "papers":
                    need(not start or start < len(rows), "stale_cursor")
                    items, size = [], 0
                    for row in rows[start : start + request.get("limit", 100)]:
                        size += len(canonical(row)) + 1
                        if size > 800 * 1024:
                            break
                        items.append(row)
                    end = start + len(items)
                    need(end > start or not rows, "unavailable")
                    reply.update(items=items, offset=start, done=end == len(rows))
            if operation != "status":
                reply["next_cursor"] = "" if reply["done"] else cursor(self.key, binding, end)
            reply["utc"] = datetime.now(UTC).isoformat()
            reply["receipt"] = secrets.token_hex(16)
            body = canonical(reply)
            need(len(body) <= 1024 * 1024, "unavailable")
            need(edition(db) == rev, "stale_snapshot")
            need(source_snapshot(self.policy.read_bytes())[3] == policy_rev, "stale_snapshot")
            need(self.auth(credential) == gid)
            record(
                {
                    "operation": operation,
                    "receipt": reply["receipt"],
                    "utc": reply["utc"],
                    "snapshot": snap,
                    "generation": rev[2],
                    "response_sha256": digest(body),
                    "start": start,
                    "end": end,
                }
            )
            return body


def authenticate(path, token):
    need(isinstance(token, str) and TOKEN.fullmatch(token))
    raw = json.loads(Path(path).read_bytes(), object_pairs_hook=unique)
    need(raw.get("project") == PROJECT and raw.get("scope") == "library:read")
    need(
        raw.get("enabled") is True and type(raw["expires"]) is int and raw["expires"] > time.time()
    )
    need(GEN.fullmatch(raw["id"]) and HEX.fullmatch(raw["sha256"]))
    need(hmac.compare_digest(digest(token.encode()), raw["sha256"]))
    return raw["id"]
