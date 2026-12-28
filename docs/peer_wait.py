"""Local original-session mailbox. No model calls. Run watch as a Claude background task."""
import argparse
import json
from pathlib import Path
import re
import sys
import time
import uuid


def route(box, op, binding, mid, value=None, timeout=240):
    # Binding includes project, two exact thread IDs and generation, chosen by the host.
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", mid) or not binding.strip():
        raise ValueError("Invalid message or binding")
    directory = box / "live" / mid
    if directory.resolve() != directory:
        raise ValueError("Redirected mailbox")
    directory.mkdir(parents=True, exist_ok=True)
    def read(key):
        path = directory / key
        if not path.exists():
            return None
        if path.resolve() != path:
            raise ValueError("Redirected record")
        record = json.loads(path.read_text("utf8"))
        if record["binding"] != binding:
            raise ValueError("Binding changed")
        return record["value"]
    def create(key, data):
        tmp = directory / str(uuid.uuid4())
        tmp.write_text(json.dumps(dict(binding=binding,value=data)), encoding="utf8")
        try:
            (directory / key).hardlink_to(tmp)
        finally:
            tmp.unlink()
        return key
    if op == "request":
        if not value.strip():
            raise ValueError("Empty request")
        return create(op, value)
    request = read("request")
    if request is None:
        raise ValueError("Unknown message")
    if op == "claim":
        create(op, True)
        return request
    if op == "reply":
        if not read("claim") or not value.strip():
            raise ValueError("Missing claim or reply")
        return create(op, value)
    if op == "ack":
        if read("reply") is None:
            raise ValueError("Missing reply")
        return create(op, True)
    if op == "status":
        return next(k for k in ("ack","reply","claim","request") if read(k) is not None)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if read("ack"):
            return "already acknowledged"
        reply = read("reply")
        if reply is not None:
            return json.dumps(dict(id=mid, data=reply), ensure_ascii=False)
        time.sleep(1)
    raise TimeoutError("Pending. Check status before any retry.")


def wait_all(box, binding, ids, timeout):
    """Keep late replies on disk and return only when every distinct ID is accounted for."""
    pending = dict.fromkeys(ids)
    replies = {}
    end = time.monotonic() + timeout
    while pending:
        for mid in list(pending):
            phase = route(box, "status", binding, mid)
            if phase == "ack":
                del pending[mid]
            elif phase == "reply":
                result = route(box, "wait", binding, mid, timeout=1)
                if result != "already acknowledged":
                    replies[mid] = json.loads(result)["data"]
                del pending[mid]
        if pending:
            if time.monotonic() >= end:
                raise TimeoutError("Pending IDs: " + ", ".join(pending))
            time.sleep(1)
    return replies


def watch(box, binding, ids, timeout=240, *, poll=0.25, until=None):
    """Return the first available replies. A timeout renews the local wait only."""
    if timeout <= 0 or poll <= 0:
        raise ValueError("Positive timeout and polling interval required")
    pending = dict.fromkeys(ids)
    deadline = time.monotonic() + timeout
    while pending:
        if (box / "paused").exists():
            raise InterruptedError("Paused. Requests retained.")
        ready = {}
        for mid in list(pending):
            phase = route(box, "status", binding, mid)
            if phase == "ack":
                del pending[mid]
            elif phase == "reply":
                result = route(box, "wait", binding, mid, timeout=1)
                if result != "already acknowledged":
                    ready[mid] = json.loads(result)["data"]
                del pending[mid]
        if ready or not pending:
            return {"ready": ready, "pending": list(pending)}
        now = time.monotonic()
        if until is not None and now >= until:
            raise TimeoutError("Pending IDs: " + ", ".join(pending))
        if now >= deadline:
            print("Waiting for " + ", ".join(pending), file=sys.stderr, flush=True)
            deadline = now + timeout
        time.sleep(poll)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["request","claim","reply","wait","watch","ack","status"])
    p.add_argument("binding")
    p.add_argument("mid")
    p.add_argument("--timeout",type=int,default=240)
    p.add_argument("--also", nargs="+", help="Other IDs to wait for under the same binding")
    p.add_argument("--max-wait", type=int, help="Optional hard stop for watch, in seconds")
    a=p.parse_args()
    if a.also and a.action not in ("wait", "watch"):
        p.error("--also is only for wait and watch")
    if a.max_wait is not None and (a.action != "watch" or a.max_wait <= 0):
        p.error("--max-wait requires watch and a positive value")
    import discuss
    sys.stdout.reconfigure(encoding="utf8")
    try:
        if a.action == "watch":
            result = watch(discuss.location(), a.binding, [a.mid, *(a.also or [])], a.timeout,
                           until=time.monotonic() + a.max_wait if a.max_wait else None)
            print(json.dumps(result, ensure_ascii=False))
            sys.exit(0)
        if a.also:
            print(json.dumps(wait_all(discuss.location(), a.binding, [a.mid, *a.also], a.timeout),
                             ensure_ascii=False))
            sys.exit(0)
        print(route(discuss.location(),a.action,a.binding,a.mid,
                    sys.stdin.buffer.read().decode("utf8") if a.action in ("request","reply") else None,a.timeout))
    except (ValueError,OSError) as exc:
        sys.exit(str(exc))
