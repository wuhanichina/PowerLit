"""Two synthetic readers, two rounds and multiple articles. No real accounts or network."""

import base64
import json
import tempfile
import zlib
from contextlib import closing
from pathlib import Path

from powerlit_mcp.catalog.ingest import dbopen, publish
from powerlit_mcp.catalog.reader import Catalog
from powerlit_mcp.catalog.rounds import ReadingRound
from powerlit_mcp.source import canonical, digest


def seed(root):
    packet = root / "batch"
    rows = []
    for i in range(3):
        body = (
            "A synthetic feeder. " * 460
            + f"\n\nCase {i + 1}: 电压越限 in {12 + i} of 100 scenarios."
        )
        document = canonical({"text": body, "pages": {}})
        rows.append(
            {
                "paper_id": digest(str(i).encode()),
                "version": digest(document),
                "title": f"Synthetic study {i + 1}",
                "source_title": "Example proceedings",
                "doi": "" if i == 0 else f"10.0000/demo.{i}",
                "year": 2022 + i,
                "authors": "Demo",
                "availability": "ready",
                "content": base64.b64encode(zlib.compress(document)).decode(),
            }
        )
    data = b"".join(canonical(r) + b"\n" for r in rows)
    packet.write_bytes(data)
    objects = {r["paper_id"]: digest(canonical(r)) for r in rows}
    with closing(dbopen(root)) as db:
        publish(
            db,
            {
                "seq": 1,
                "prev": "",
                "packs": [digest(data)],
                "drop": [],
                "total": len(rows),
                "root": digest(canonical(objects)),
            },
            [packet],
        )
    policy = root / "policy"
    policy.write_bytes(canonical({"withdrawn": [], "grants": {}}))
    return Catalog(root / "library.sqlite", None, policy)


def run(root):
    engine = seed(root)
    log = []

    # Only the temporary fixture is authorized. In a real host both functions
    # must validate the current account and the specific reader assignment.
    def local(_):
        return {
            "ok": True,
            "allow": True,
            "read": True,
            "mode": "all",
            "principal_role": "owner",
            "scope_rev": "simulation",
            "expires_at": 0,
        }

    def query(packet):
        q = {
            "subject": "u_" + "1" * 32,
            "project": "",
            "agent": "",
            "task": "",
            "v": 2,
            "operation": "select" if packet["tool"].startswith("catalog.") else "read",
        }
        return json.loads(engine.handle(q | packet, local, log.append))

    count = 0
    previous = None
    for phase in (1, 2):
        for reader in ("reader-a", "reader-b"):
            session = ReadingRound(query, lambda r=reader, p=phase: f"simulation/{r}/{p}")
            found = session.read("search", {"query": "电压越限"})["results"]
            assert len(found) == 3 and all("电压越限" not in r["title"] for r in found)
            refs = []
            for paper in found:
                hit = session.read("fetch", {"id": paper["id"]})
                assert hit["metadata"]["char_range"][0] > 8000
                refs.append({"id": hit["id"], "receipt": hit["receipt"]})
            if previous:
                try:
                    session.recheck(previous)
                except ValueError as exc:
                    assert str(exc) == "unknown_citation"
                else:
                    raise AssertionError("Unexpected acceptance of another round's evidence")
            result = session.recheck(refs)
            assert len({cite.part for cite, _ in result}) == 1
            assert len({cite.paper_id for cite, _ in result}) == 3
            count += len(result)
            previous = refs
    assert len({row["receipt"] for row in log}) == len(log)
    return {
        "synthetic": True,
        "rounds": 2,
        "readers": 2,
        "reread_citations": count,
        "requests": len(log),
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(run(Path(directory))))
