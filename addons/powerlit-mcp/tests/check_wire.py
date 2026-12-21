"""Local wire recovery checks. Temporary synthetic records, no network."""

import base64
import json
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

from powerlit_mcp.source import canonical, digest


def test_wire_recovery():
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        payload = canonical({"text": "Demonstration wind load flow" * 2000, "pages": {}})
        pid = digest(b"test-pid")
        record = canonical(
            {
                "paper_id": pid,
                "version": digest(payload),
                "availability": "ready",
                "title": "Example",
                "year": 2026,
                "authors": "Synthetic",
                "source_title": "Test",
                "doi": "",
                "content": base64.b64encode(zlib.compress(payload)).decode(),
            }
        )
        key = digest(record)
        packet = record + b"\n"
        batch = {
            "seq": 1,
            "prev": "",
            "packs": [digest(packet)],
            "total": 1,
            "drop": [],
            "root": digest(canonical({pid: key})),
        }

        def invoke(body):
            p = subprocess.run(
                [sys.executable, "-B", "-m", "powerlit_mcp.catalog.ingest", "--state", str(root)],
                input=canonical(batch) + b"\n" + body,
                capture_output=True,
                check=False,
            )
            return p.returncode, [json.loads(x) for x in p.stdout.splitlines()]

        code, part = invoke(f"{len(packet)} 0\n".encode() + packet[:177])
        assert code and part[0]["seq"] == 0 and part[1]["offset"] == 0
        code, done = invoke(f"{len(packet)} 177\n".encode() + packet[177:])
        assert (
            not code
            and done[1]["offset"] == 177
            and done[1]["prefix"] == digest(packet[:177])
            and done[-1]["complete"]["seq"] == 1
        )
        code, replay = invoke(b"")
        assert (
            not code
            and replay[-1]["complete"] == done[-1]["complete"]
            and not any("need" in r for r in replay)
        )
        batch["seq"] = 3
        code, rejected = invoke(b"")
        assert code and rejected[0]["seq"] == 1
        print(
            json.dumps(
                {
                    "temporary_store": True,
                    "interrupted": True,
                    "resumed_bytes": 177,
                    "replayed_without_write": True,
                    "skipped_sequence_refused": True,
                }
            )
        )
