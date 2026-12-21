"""One publisher, one local directory replica. Nothing here is exposed as an MCP tool."""

import json
from dataclasses import asdict

from .indexing import reader
from .publisher import checkpoint, object_map, stage
from .replica import current, publish
from .source import canonical, digest
from .transport import HEX, Transfer, atomic, locked, read_verified


def _root(state):
    return digest(canonical(object_map(state["catalog"])))


def _check_state(state, owner, src):
    if state["owner"] != owner or not HEX.fullmatch(state["head"]):
        raise ValueError("wrong checkpoint identity")
    key = state["head"]
    batch = read_verified(src / "batches" / key, key)
    if batch["owner"] != owner or batch["seq"] != state["seq"] or batch["root"] != _root(state):
        raise ValueError("invalid checkpoint")
    return batch


def _load(cfg, owner):
    src = cfg.outbox
    ack = checkpoint(owner)
    if (src / "ack.json").exists():
        ack = json.loads((src / "ack.json").read_bytes())
        _check_state(ack, owner, src)
    return ack


def _matches(live, ack):
    if not live:
        return ack["seq"] == 0
    return all(live["sync"][k] == ack[k] for k in ("owner", "seq", "head")) and live["sync"][
        "root"
    ] == _root(ack)


def _noop(step):
    pass


def history(cfg):
    """Inspect sealed generations without changing CURRENT or contacting the publisher."""
    versions = []
    current_path = cfg.state / "CURRENT"
    active = current_path.read_text(encoding="ascii") if current_path.exists() else None
    for path in cfg.state.glob("*.sqlite"):
        if len(path.stem) != 32:
            continue
        with reader(cfg, generation=path.stem) as (_, manifest):
            record = {k: manifest[k] for k in ("generation", "built_utc", "chunks")}
            record.update(active=path.stem == active, sync=manifest.get("sync"))
            versions.append(record)
    return sorted(versions, key=lambda v: v["built_utc"], reverse=True)


def sync(cfg, *, confirm_deletes=False, verify_all=False, on_step=_noop):
    """Deliver a pending batch first; the next invocation scans for subsequent changes."""
    with locked(cfg) as owner:
        ack = _load(cfg, owner)
        src, dst = cfg.outbox, cfg.state
        pending = src / "pending.json"
        live = current(cfg)
        transfer = Transfer()
        replay = pending.exists()
        if replay:
            job = json.loads(pending.read_bytes())
            target, scan = job["next"], job["scan"]
        else:
            if not _matches(live, ack):
                raise ValueError("out of sync: inspect replica before restoring")
            target, scan = stage(cfg, ack, confirm_deletes, verify_all)
            if target is None:
                return {
                    "action": "unchanged",
                    "seq": ack["seq"],
                    "scan": scan,
                    "generation": live["generation"] if live else None,
                    "transfer": asdict(transfer),
                    "reindexed": 0,
                }
        batch = _check_state(target, owner, src)
        head = target["head"]
        already_switched = _matches(live, target)
        if not already_switched:
            if (
                not _matches(live, ack)
                or batch["previous"] != ack["head"]
                or batch["seq"] != ack["seq"] + 1
            ):
                raise ValueError("pending batch out of order")
            for key in batch["put"].values():
                transfer.send(src, dst, key, on_step=on_step)
            # The receiver reads its own copy only after all objects have arrived.
            location = dst / "batches" / head
            atomic(location, canonical(batch))
            on_step("manifest_ready")
            accepted = read_verified(location, head)
            publish(cfg, accepted, head, on_step=on_step)
            live = current(cfg)
        if not _matches(live, target):
            raise ValueError("publication not confirmed")
        # A crash between switch and acknowledgement is a replay, not a new publication.
        atomic(src / "ack.json", canonical(target))
        on_step("ack_written")
        pending.unlink()
        return {
            "action": "resumed" if replay else "published",
            "seq": target["seq"],
            "generation": live["generation"],
            "scan": scan,
            "transfer": asdict(transfer),
            "reindexed": 0 if already_switched else live["sync"]["reindexed"],
            "ack_only": already_switched,
        }


def restore(cfg):
    """Rebuild the last confirmed catalogue, never roll back deletions to an older release."""
    with locked(cfg) as owner:
        src, dst = cfg.outbox, cfg.state
        if (src / "pending.json").exists():
            raise ValueError("finish the pending batch first")
        ack = _load(cfg, owner)
        if not ack["seq"]:
            raise ValueError("no acknowledged release")
        batch = _check_state(ack, owner, src)
        batch["put"] = object_map(ack["catalog"])
        batch["delete"] = []
        transfer = Transfer()
        for key in batch["put"].values():
            transfer.send(src, dst, key, on_step=_noop)
        result = publish(cfg, batch, ack["head"], on_step=_noop, restore=True)
        if not _matches(current(cfg), ack):
            raise ValueError("restore not confirmed")
        return {
            "action": "restored",
            "seq": ack["seq"],
            "generation": result["generation"],
            "transfer": asdict(transfer),
            "reindexed": result["sync"]["reindexed"],
        }
