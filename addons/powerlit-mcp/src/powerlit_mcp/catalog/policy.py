"""Compute a version-specific source policy change. The trusted caller persists it atomically."""

import contextlib
import json
import secrets
import sqlite3
import time

from .ingest import HEX, require


def edit(policy, database, pid, version, action, until, reason):
    require(HEX.fullmatch(pid) and HEX.fullmatch(version), "invalid version")
    require(
        action in ("approve-read", "approve-ai", "owner-only", "withdraw", "restore-owner"),
        "unknown action",
    )
    require(
        isinstance(reason, str) and 5 <= len(reason.strip()) <= 300 and reason.isprintable(),
        "basis required",
    )
    require(
        not action.startswith("approve-") or time.time() < until <= time.time() + 366 * 86400,
        "approval requires an expiry within a year",
    )
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        record = db.execute(
            "SELECT version,availability FROM papers WHERE pid=?", (pid,)
        ).fetchone()
        require(record and record[0] == version and record[1] == "ready", "unknown edition")
    doc = json.loads(policy.read_bytes())
    hold = set(doc["withdrawn"])
    if action == "withdraw":
        hold.add(pid)
    elif action == "restore-owner":
        hold.discard(pid)
    else:
        require(pid not in hold, "withdrawn")
    doc.update(withdrawn=sorted(hold), revision=int(doc.get("revision", 0)) + 1)
    doc["grants"][pid + ":" + version] = {
        "grant_id": secrets.token_hex(32),
        "read": action.startswith("approve-"),
        "agent": action == "approve-ai",
        "until": until if action.startswith("approve-") else 0,
        "updated": int(time.time()),
        "reason": reason,
    }
    return doc
