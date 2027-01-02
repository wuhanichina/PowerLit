"""Server-only provisioning for a fixed desktop client. No token crosses this CLI."""

import json
import re
import sqlite3
import sys
from contextlib import closing

from . import grants as g
from . import settings as cfg

HUB = cfg.STATE / "principals.db"
LINKS = cfg.STATE / "links.db"


def _owner():
    with closing(sqlite3.connect(HUB.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)) as db:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("SELECT id FROM users WHERE login='owner' AND enabled=1").fetchmany(2)
    g.require(len(rows) == 1 and rows[0][0], "owner_required")
    return rows[0][0]


def run(operation, device, stream):
    g.require(operation in ("status", "provision") and device in g.DEVICES)
    cid = g.DEVICES[device]
    resource = g.DEVICE_RESOURCES[cid]
    scope = " ".join(g.SCOPES)
    create = operation == "provision"
    if create:
        g.require(not stream.isatty())
        line = stream.read(67)
        g.require(re.fullmatch(rb"[a-f0-9]{64}(?:\r?\n)?", line))
        verifier = line[:64].decode("ascii")
    g.require(LINKS.is_file(), "unavailable")
    # BEGIN IMMEDIATE serializes check and insert with revocation and rotation.
    with g.connect(LINKS, create) as db:
        who, stamp = _owner(), g.now()
        rows = db.execute(
            """SELECT id, owner, resource, scope, deadline FROM grants
                             WHERE client=? AND revoked IS NULL AND deadline>?""",
            (cid, stamp),
        ).fetchmany(2)
        status = {
            "ok": True,
            "active": bool(rows),
            "client_id": cid,
            "resource": resource,
            "scope": scope,
        }
        if rows:
            row = rows[0]
            g.require(
                len(rows) == 1
                and row["owner"] == who
                and row["resource"] == resource
                and row["scope"] == scope,
                "inconsistent_grant",
            )
            status.update(grant_id=row["id"], expires_at=row["deadline"])
            if create:
                status.update(ok=False, error="already_active")
        elif create:
            gid, deadline = g.secret("link"), stamp + g.IDLE_SECONDS
            db.execute(
                """INSERT INTO grants(id,client,owner,resource,scope,issued,deadline)
                          VALUES(?,?,?,?,?,?,?)""",
                (gid, cid, who, resource, scope, stamp, deadline),
            )
            db.execute(
                "INSERT INTO tokens(digest,kind,grant_id,expires) VALUES(?, 'refresh', ?, ?)",
                (verifier, gid, deadline),
            )
            g.owner(HUB, subject=who)
            status.update(active=True, grant_id=gid, expires_at=deadline)
        return status


def main():
    # No argument reflection, tracebacks, input values, or credential digests on either stream.
    try:
        g.require(len(sys.argv) == 3)
        status = run(sys.argv[1], sys.argv[2], sys.stdin.buffer)
    except g.Problem as exc:
        status = {"ok": False, "error": str(exc)}
    except Exception:  # noqa: BLE001 - return only a fixed status to the operator.
        status = {"ok": False, "error": "unavailable"}
    print(json.dumps(status, separators=(",", ":")))
    return 0 if status["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
