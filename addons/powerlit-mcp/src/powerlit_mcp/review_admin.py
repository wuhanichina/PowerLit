"""Operator-only provisioning and time-limited grant lifecycle."""

import json
import os
import secrets
import sys
import time
from pathlib import Path

from .config import Config
from .permissions import paper_key
from .replica import publish
from .review import Review, ReviewPlan, stamp
from .source import canonical, digest
from .transport import atomic, store


def provision(root: Path, plan_path: Path, objects: Path):
    root = root.resolve(strict=True)
    if any(root.iterdir()):
        raise ValueError("a new empty review directory is required")
    plan = ReviewPlan.load(plan_path)
    raw = (objects / plan.object_sha256).read_bytes()
    if digest(raw) != plan.object_sha256:
        raise ValueError("wrong source hash")
    record = json.loads(raw)
    (mat,) = record["materials"]
    if (
        mat["version"] != plan.version
        or mat["kind"] != "original"
        or record["id"] != paper_key(plan.doi)
        or record["metadata"]["doi"] != plan.doi
        or mat["info"]["licence"] != "https://creativecommons.org/licenses/by/4.0/"
        or not record["metadata"].get("authors")
        or digest(mat["text"].encode()) != mat["info"]["text_sha256"]
    ):
        raise ValueError("unapproved or altered object")
    state = root / "index"
    state.mkdir(mode=0o750)
    (state / "objects").mkdir(mode=0o700)
    put = {record["id"]: store(state, raw)}
    batch = {
        "owner": plan.project,
        "format": 1,
        "seq": 1,
        "previous": None,
        "put": put,
        "delete": [],
        "root": digest(canonical(put)),
        "issues": {},
    }
    result = publish(
        Config(root / "unused", state), batch, digest(canonical(batch)), on_step=lambda _: None
    )
    (state / (result["generation"] + ".sqlite")).chmod(0o440)
    atomic(root / "plan.json", canonical(plan.model_dump(mode="json")))
    atomic(root / "pinned", result["generation"].encode())
    atomic(root / "grants.json", b"{}")
    edition = Review(root)
    return {**stamp(plan, edition.generation), "parts": result["chunks"], "sections": plan.sections}


def manage(root, action, names):
    edition = Review(root) if action == "issue" else None
    plan = edition.plan if edition else ReviewPlan.load(root / "plan.json")
    if not set(names) <= set(plan.reviewers + plan.probes) or len(names) != len(set(names)):
        raise ValueError("invalid role")
    path = root / "grants.json"
    grants = json.loads(path.read_bytes())
    if action == "list":
        return {k: {a: b for a, b in v.items() if a != "key"} for k, v in grants.items()}
    if not names or action not in ("issue", "revoke"):
        raise ValueError("use issue or revoke with named roles")
    if action == "issue" and sys.stdout.isatty():
        raise ValueError("use a private enrollment pipe")
    response = {}
    for name in names:
        if action == "issue":
            if grants.get(name, {}).get("enabled") and grants[name]["expires"] > time.time():
                raise ValueError("active ticket exists")
            token = secrets.token_urlsafe(48)
            grant = {
                **stamp(plan, edition.generation),
                "key": digest(token.encode()),
                "enabled": True,
                "expires": int(time.time()) + plan.ttl_seconds,
                "grant_id": secrets.token_hex(10),
            }
            grants[name] = grant
            response[name] = {
                **{k: v for k, v in grant.items() if k != "key"},
                "token": token,
                "sections": plan.sections,
            }
        elif name in grants:
            grants[name]["enabled"] = False
            response[name] = "revoked"
    atomic(path, canonical(grants))
    return response


def main():
    import argparse

    parser = argparse.ArgumentParser(prog="powerlit-review")
    parser.add_argument("--root", required=True, type=Path, help="dedicated review directory")
    sub = parser.add_subparsers(dest="cmd", required=True)
    init = sub.add_parser("prepare")
    init.add_argument("--plan", type=Path, required=True)
    init.add_argument("--objects", type=Path, required=True)
    sub.add_parser("serve").add_argument("--port", type=int, required=True)
    sub.add_parser("list")
    for cmd in ("issue", "revoke"):
        sub.add_parser(cmd).add_argument("names", nargs="+")
    args = parser.parse_args()
    try:
        if args.cmd == "serve":
            from .review_server import serve

            return serve(args.root, args.port)
        if args.cmd == "prepare":
            result = provision(args.root, args.plan, args.objects)
        else:
            import fcntl

            with (args.root / "admin.lock").open("a") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                result = manage(args.root, args.cmd, getattr(args, "names", []))
        print(json.dumps(result))
    except (ValueError, OSError) as exc:
        print(f"powerlit-review: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    os.umask(0o027)
    raise SystemExit(main())
