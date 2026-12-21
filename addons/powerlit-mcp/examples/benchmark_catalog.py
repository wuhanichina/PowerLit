"""Synthetic catalogue benchmark including scope callbacks. No accounts or network."""

import argparse
import contextlib
import json
import math
import statistics
import tempfile
import time
from pathlib import Path

from powerlit_mcp.catalog.ingest import dbopen
from powerlit_mcp.catalog.reader import Catalog
from powerlit_mcp.source import canonical, digest


def fixture(root, n):
    # Only catalogue operations are measured. Full paper bodies are not needed here.
    rows = []
    rules = {}
    until = int(time.time()) + 3600
    for i in range(n):
        pid = digest(str(i).encode())
        ver = digest(("v" + pid).encode())
        rows.append((pid, ver, i % 20 + 2005))
        rules[pid + ":" + ver] = {"read": True, "agent": False, "until": until, "grant_id": ver}
    with contextlib.closing(dbopen(root)) as db, db:
        db.executemany(
            """INSERT INTO papers(pid,version,year,title,venue,authors,doi,availability)
                     VALUES(?,?,?,'Wind power','Synthetic journal','Test','','ready')""",
            rows,
        )
        db.executemany(
            "INSERT INTO original(rowid,body) VALUES(?,?)",
            ((i + 1, "wind power") for i in range(n)),
        )
        db.execute("UPDATE publication SET generation=?,updated=?", ("c" * 32, time.time()))
    path = root / "policy"
    path.write_bytes(canonical({"withdrawn": [], "grants": rules}))
    return rows, Catalog(root / "library.sqlite", None, path)


def execute(rows, catalog, rounds):
    request = {
        "v": 2,
        "project": "example",
        "agent": "",
        "task": "",
        "operation": "catalog",
        "subject": "u_" + "1" * 32,
        "tool": "catalog.search",
        "field": "fulltext",
        "query": "wind power",
        "limit": 16,
    }
    report = {}
    for size in sorted({min(30, len(rows)), len(rows)}):
        scope = [{"paper_id": pid, "version": ver, "read": True} for pid, ver, _ in rows[:size]]
        wanted = [pid for pid, _, _ in sorted(rows[:size], key=lambda x: (-x[2], x[0]))[:16]]
        calls = []
        approved = {(pid, version) for pid, version, _ in rows[:size]}

        def access(q, calls=calls, size=size, scope=scope, approved=approved):
            calls.append(1)
            offset = int(q["cursor"] or 0)
            end = offset + 128
            return {
                "ok": True,
                "allow": (q["paper_id"], q["version"]) in approved,
                "read": (q["paper_id"], q["version"]) in approved,
                "mode": "subset",
                "scope_rev": str(size),
                "expires_at": 0,
                "scope_cache_seconds": 15,
                "principal_role": "student",
                "papers": scope[offset:end],
                "next_cursor": str(end) if end < size else "",
            }

        values = []
        cold = 0
        for i in range(rounds):
            calls.clear()
            start = time.perf_counter()
            result = json.loads(catalog.handle(request, access, lambda event: None))
            values.append((time.perf_counter() - start) * 1000)
            if i == 0:
                cold = len(calls)
            assert [i["paper_id"] for i in result["items"]] == wanted
        report[size] = {
            "n": rounds,
            "initial_callbacks": cold,
            "initial_ms": round(values[0], 3),
            "callbacks": len(calls),
            "p50_ms": round(statistics.median(values), 3),
            "p95_ms": round(sorted(values)[math.ceil(0.95 * rounds) - 1], 3),
            "max_ms": round(max(values), 3),
        }
    return report


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--size", type=int, default=35000)
    cli.add_argument("--rounds", type=int, default=20)
    args = cli.parse_args()
    if not 1 <= args.size <= 100000 or not 1 <= args.rounds <= 1000:
        cli.error("size 1..100000, rounds 1..1000")
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps(execute(*fixture(Path(folder), args.size), args.rounds)))


if __name__ == "__main__":
    main()
