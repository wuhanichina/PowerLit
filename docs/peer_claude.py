"""Run inside the original Claude session as a background task, one per request."""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from peer_wait import route


def supervise(box, binding, mid, seconds, limit=None):
    if seconds < 1 or (limit is not None and limit < 1):
        raise ValueError("Positive interval required")
    end = time.monotonic() + limit if limit else None
    restarts = failures = 0
    while True:
        if (box / "paused").exists():
            raise InterruptedError("Paused")
        phase = route(box, "status", binding, mid)
        if phase in ("reply", "ack"):
            result = route(box, "wait", binding, mid, timeout=1)
            return {"message": mid, "restarts": restarts, "result": result}
        if end and time.monotonic() >= end:
            raise TimeoutError("Supervisor limit reached")
        duration = min(seconds, max(1, int(end - time.monotonic()))) if end else seconds
        # A child can time out or be killed. Its owner retains the original
        # background task, whose completion notifies the same Claude session.
        cmd = [sys.executable, "-B", str(Path(__file__).with_name("peer_wait.py")),
               "watch", binding, mid, "--max-wait", str(duration)]
        try:
            child = subprocess.run(cmd, timeout=duration+5, capture_output=True)
            failed = child.returncode != 0 and b"Pending IDs:" not in child.stderr
        except subprocess.TimeoutExpired:
            failed = False
        except OSError:
            failed = True
        failures = failures + 1 if failed else 0
        if route(box, "status", binding, mid) not in ("reply", "ack"):
            restarts += 1
            if failures >= 5:
                raise RuntimeError("Repeated child failure. Check local watcher configuration.")
            time.sleep(0.25 * 2**failures)


if __name__ == "__main__":
    import discuss
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binding")
    parser.add_argument("mid")
    parser.add_argument("--interval", type=int, default=240)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--request", action="store_true", help="Read a new approved question from stdin")
    args = parser.parse_args()
    mailbox = discuss.location()
    if args.request:
        route(mailbox, "request", args.binding, args.mid, sys.stdin.buffer.read().decode("utf8"))
    sys.stdout.reconfigure(encoding="utf8")
    print(json.dumps(supervise(mailbox, args.binding, args.mid, args.interval, args.limit),
                     ensure_ascii=False))
