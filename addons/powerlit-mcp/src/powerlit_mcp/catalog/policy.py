"""Version-specific source ceilings. Application grants cannot raise these ceilings."""

import argparse
import contextlib
import json
import os
import secrets
import sqlite3
import tempfile
import time
from pathlib import Path

from powerlit_mcp.source import canonical, digest

from .ingest import HEX, require
from .util import exclusive


def plan(raw, db, changes):
    """Validate every edition in one snapshot before returning a replacement policy."""
    doc = json.loads(raw)
    hold = set(doc["withdrawn"])
    private = set(doc.get("private", []))
    seen = set()
    require(type(changes) is list and 1 <= len(changes) <= 50000, "bad batch")
    now = time.time()
    for row in changes:
        require(set(row) == {"paper_id", "version", "action", "until", "reason"}, "bad fields")
        pid, ver = row["paper_id"], row["version"]
        action, until, reason = row["action"], row["until"], row["reason"]
        meta_only = action in ("hide-metadata", "restore-metadata")
        require(
            HEX.fullmatch(pid)
            and (HEX.fullmatch(ver) or (meta_only and not ver))
            and pid not in seen,
            "bad edition",
        )
        seen.add(pid)
        require(
            action
            in (
                "approve-read",
                "approve-ai",
                "owner-only",
                "withdraw",
                "restore-owner",
                "hide-metadata",
                "restore-metadata",
            ),
            "unknown action",
        )
        require(
            isinstance(reason, str) and 5 <= len(reason.strip()) <= 300 and reason.isprintable(),
            "basis required",
        )
        require(
            type(until) is int
            and (now < until <= now + 366 * 86400 if action.startswith("approve-") else until >= 0),
            "invalid expiry",
        )
        record = db.execute(
            "SELECT version,availability FROM papers WHERE pid=?", (pid,)
        ).fetchone()
        require(
            record and record[0] == ver and (meta_only or record[1] == "ready"), "unknown edition"
        )
        if action == "withdraw":
            hold.add(pid)
        elif action == "restore-owner":
            hold.discard(pid)
        elif action == "hide-metadata":
            private.add(pid)
        elif action == "restore-metadata":
            private.discard(pid)
        else:
            require(pid not in hold and pid not in private, "restricted")
        doc["grants"][pid + ":" + ver] = {
            "grant_id": secrets.token_hex(32),
            "read": action.startswith("approve-"),
            "agent": action == "approve-ai",
            "until": until if action.startswith("approve-") else 0,
            "updated": int(now),
            "reason": reason,
        }
    doc.update(
        withdrawn=sorted(hold), private=sorted(private), revision=int(doc.get("revision", 0)) + 1
    )
    return doc


def edit(policy, database, pid, version, action, until, reason):
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return plan(
            policy.read_bytes(),
            db,
            [
                {
                    "paper_id": pid,
                    "version": version,
                    "action": action,
                    "until": until,
                    "reason": reason,
                }
            ],
        )


def batch(policy, database, changes, *, expected=None):
    """Preview by default. Applying requires a matching preview of file, batch and generation."""
    with (
        exclusive(policy.with_name(policy.name + ".lock")),
        contextlib.closing(
            sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db,
    ):
        db.execute("BEGIN")
        gen = db.execute("SELECT generation FROM publication WHERE id=1").fetchone()[0]
        raw = policy.read_bytes()
        preview = digest(canonical([digest(raw), gen, changes]))
        doc = plan(raw, db, changes)
        if expected is not None:
            require(expected == preview, "preview changed")
            # Keep the deployment's existing reader group and file mode across os.replace.
            st = policy.stat()
            fd, tmp = tempfile.mkstemp(dir=policy.parent)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(canonical(doc))
                    f.flush()
                    if os.name == "posix":
                        os.fchown(f.fileno(), st.st_uid, st.st_gid)
                        os.fchmod(f.fileno(), st.st_mode & 0o660)
                    os.fsync(f.fileno())
                require(policy.read_bytes() == raw, "policy changed")
                os.replace(tmp, policy)
            finally:
                Path(tmp).unlink(missing_ok=True)
        return {
            "count": len(changes),
            "generation": gen,
            "preview": preview,
            "applied": expected is not None,
        }


def main():
    p = argparse.ArgumentParser(
        description="Preview or apply independently reviewed source decisions"
    )
    for name in ("database", "policy", "changes"):
        p.add_argument("--" + name, required=True, type=Path)
    p.add_argument("--apply-preview")
    args = p.parse_args()
    print(
        json.dumps(
            batch(
                args.policy,
                args.database,
                json.loads(args.changes.read_bytes()),
                expected=args.apply_preview,
            )
        )
    )


if __name__ == "__main__":
    main()
