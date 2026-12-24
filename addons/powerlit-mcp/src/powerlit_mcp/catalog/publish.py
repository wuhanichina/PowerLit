"""Idempotent single-writer publication over an operator-provisioned restricted SSH identity."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

from powerlit_mcp.source import canonical, digest
from powerlit_mcp.transport import atomic

from .prepare import need, project
from .util import destination, exclusive

BLOCK = 10 * 1024 * 1024


def frame(state, target, old):
    packs = state / "packs"
    packs.mkdir(exist_ok=True)
    files = []
    data = bytearray()

    def seal():
        if data:
            key = digest(data)
            atomic(packs / key, data)
            files.append(key)
            data.clear()

    updates = sorted((p, k) for p, k in target.items() if old["objects"].get(p) != k)
    for pid, key in updates:
        payload = (state / "objects" / key).read_bytes()
        need(digest(payload) == key and json.loads(payload)["paper_id"] == pid, "object integrity")
        if len(data) + len(payload) + 1 > BLOCK:
            seal()
        need(len(payload) < 31 * 1024**2, "oversize packet")
        data.extend(payload)
        data.extend(b"\n")
    seal()
    drop = sorted(old["objects"].keys() - target.keys())
    need(not drop, "review removal explicitly")
    return {
        "seq": old["seq"] + 1,
        "prev": old["head"],
        "root": digest(canonical(target)),
        "packs": files,
        "total": len(target),
        "drop": drop,
    }


def transmit(state, identity, host, pending):
    batch = pending["batch"]
    checkpoint = digest(canonical(batch))
    args = [
        "ssh",
        "-T",
        "-o",
        "ConnectTimeout=16",
        "-o",
        "ServerAliveInterval=20",
        "-o",
        "ServerAliveCountMax=8",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-i",
        str(identity),
        destination(host),
    ]
    sent = 0
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    ) as proc:

        def get():
            msg = proc.stdout.readline(4096)
            need(msg and msg.endswith(b"\n"), "publisher unavailable")
            return json.loads(msg)

        try:
            status = get()
            need(status["head"] in (batch["prev"], checkpoint), "receiver differs")
            proc.stdin.write(canonical(batch) + b"\n")
            proc.stdin.flush()
            while True:
                reply = get()
                if "complete" in reply:
                    ack = reply["complete"]
                    need(
                        ack["seq"] == batch["seq"] and ack["head"] == checkpoint,
                        "bad acknowledgement",
                    )
                    break
                if "applying" in reply:
                    print("applying", reply["applying"], "packets", flush=True)
                    continue
                key = reply["need"]
                need(key in batch["packs"], "unknown packet requested")
                data = (state / "packs" / key).read_bytes()
                need(digest(data) == key, "outbox damaged")
                n = reply["offset"]
                offset = n if 0 < n < len(data) and digest(data[:n]) == reply["prefix"] else 0
                proc.stdin.write(f"{len(data)} {offset}\n".encode() + data[offset:])
                proc.stdin.flush()
                sent += len(data) - offset
                if len(batch["packs"]) > 1:
                    print("sent", sent // (1024 * 1024), "MiB", flush=True)
        finally:
            proc.stdin.close()
            proc.wait(timeout=60)
    need(proc.returncode == 0, "receiver failed")
    return ack | {"bytes_sent": sent, "objects": pending["objects"]}


def publish(state, target, identity, host):
    queued = state / "pending.json"
    pointer = state / "ack.json"
    old = (
        json.loads(pointer.read_bytes())
        if pointer.exists()
        else {"seq": 0, "head": "", "objects": {}}
    )
    if queued.exists():
        pending = json.loads(queued.read_bytes())
    else:
        if target == old["objects"]:
            return {
                "seq": old["seq"],
                "generation": old["generation"],
                "count": len(target),
                "bytes_sent": 0,
                "noop": True,
            }
        pending = {"objects": target, "batch": frame(state, target, old)}
        atomic(queued, canonical(pending))
    ack = transmit(state, identity, host, pending)
    atomic(pointer, canonical(ack))
    queued.unlink()
    for key in pending["batch"]["packs"]:
        (state / "packs" / key).unlink(missing_ok=True)
    return {k: v for k, v in ack.items() if k != "objects"} | {"count": len(ack["objects"])}


def run(args):
    begin = time.time()
    state = args.state.resolve()
    need(not state.is_relative_to(args.library.resolve()), "state must be separate")
    state.mkdir(parents=True, exist_ok=True)
    with exclusive(state / "publish.lock"):
        projection = None
        if (state / "pending.json").exists():
            target = {}
        else:
            projection = project(args.library, args.drive, state)
            target = {k: v["object"] for k, v in projection["catalog"].items()}
        output = publish(state, target, args.identity, args.host)
        if projection is not None:
            output["issue_warnings"] = projection["issue_warnings"]
        output.update(started=round(begin), elapsed=round(time.time() - begin, 2))
        atomic(state / "last.json", canonical(output))
        print(json.dumps(output), flush=True)


def main():
    p = argparse.ArgumentParser()
    for name in ["state", "drive", "library", "identity"]:
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument(
        "--host", type=destination, required=True, help="SSH destination or configured host alias"
    )
    run(p.parse_args())


if __name__ == "__main__":
    main()
