"""Only committed Drive checkpoints may feed the private search service. No shell or keys in logs."""

import argparse
import json
import sqlite3
import subprocess
import time
from pathlib import Path

from powerlit_mcp.source import canonical
from powerlit_mcp.transport import atomic

from .prepare import PROJECTION_SCHEMA, need, project
from .publish import publish
from .util import destination, exclusive


def cycle(root, drive, state, identity, host):
    watch = json.loads((drive / "latest.json").read_bytes())
    need(
        watch.get("status") == "ok"
        and watch.get("commit") is True
        and watch.get("pending_database") is False,
        "drive_held",
    )
    need(time.time() - (drive / "latest.json").stat().st_mtime < 420, "drive_stale")
    with exclusive(state / "publish.lock"):
        if (state / "pending.json").exists():
            return publish(state, {}, identity, host)
        cached = state / "latest-relay.json"
        if cached.is_file():
            last = json.loads(cached.read_bytes())
            if (
                last.get("ok")
                and last.get("schema") == PROJECTION_SCHEMA
                and last.get("drive_checkpoint") == watch.get("db_sha256")
                and last.get("drive_changed") == watch.get("last_published")
                and time.time() - last.get("remote_checked", 0) < 3600
            ):
                return {**last, "noop": True, "bytes_sent": 0, "changes": 0}
        projection = project(root, drive, state)
        target = {pid: entry["object"] for pid, entry in projection["catalog"].items()}
        previous = (
            json.loads((state / "ack.json").read_bytes()) if (state / "ack.json").exists() else {}
        )
        need(previous.get("objects"), "initial_manual_seed_required")
        delta = sum(previous["objects"].get(k) != v for k, v in target.items())
        need(delta <= 500, "review_large_update")
        status = publish(state, target, identity, host)
        status["schema"] = PROJECTION_SCHEMA
        status["drive_checkpoint"] = projection["db"]
        status["changes"] = delta
        status["counts"] = projection["counts"]
        status["issue_warnings"] = projection["issue_warnings"]
        status["drive_changed"] = projection["published"]
        if status.get("noop"):
            r = subprocess.run(
                [
                    "ssh",
                    "-n",
                    "-T",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=16",
                    "-o",
                    "IdentitiesOnly=yes",
                    "-i",
                    str(identity),
                    destination(host),
                ],
                capture_output=True,
                timeout=30,
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            remote = json.loads(r.stdout)
            need(
                all(remote[k] == previous[k] for k in ("seq", "head", "generation")),
                "receiver differs",
            )
        status["remote_checked"] = int(time.time())
        return status


def main():
    p = argparse.ArgumentParser()
    for key in ("library", "drive", "state", "identity"):
        p.add_argument("--" + key, type=Path, required=True)
    p.add_argument("--host", type=destination, required=True)
    args = p.parse_args()
    need(not args.state.resolve().is_relative_to(args.library.resolve()), "state must be separate")
    start = time.time()
    try:
        result = cycle(args.library, args.drive, args.state, args.identity, args.host)
        result["ok"] = True
    except (
        ValueError,
        OSError,
        sqlite3.Error,
        RuntimeError,
        KeyError,
        subprocess.SubprocessError,
        TypeError,
    ) as exc:
        result = {"ok": False, "code": type(exc).__name__}
        if str(exc) in {
            "drive_held",
            "drive_stale",
            "initial_manual_seed_required",
            "review_large_update",
            "receiver differs",
            "review removal explicitly",
            "source not yet confirmed by Drive",
            "newer checkpoint",
        }:
            result["reason"] = str(exc)
    result.update(
        started=int(start), finished=int(time.time()), seconds=round(time.time() - start, 3)
    )
    atomic(args.state / "latest-relay.json", canonical(result))
    with (args.state / "relay.jsonl").open("ab") as out:
        out.write(canonical(result) + b"\n")
    if __import__("sys").stdout:
        print(json.dumps(result))
    raise SystemExit(0 if result["ok"] else 2)


if __name__ == "__main__":
    main()
