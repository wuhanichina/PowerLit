"""Run with python -I -S -B test_gem_stdio.py. No HTTP client or secrets involved."""

import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("gem_stdio", Path(__file__).with_name("gem_stdio.py"))
gem = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gem)

MARK = "private-failure-sentinel"


def request(method, identifier=0, **params):
    return {"jsonrpc": "2.0", "method": method, "id": identifier, "params": params}


def reply(q, **result):
    return {"jsonrpc": "2.0", "id": q["id"], "result": result}


def tool(name):
    return {
        "name": name,
        "inputSchema": {"type": "object", "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
        "securitySchemes": [{"type": "oauth2"}],
        "_meta": {"securitySchemes": [MARK]},
    }


class Adapter(unittest.TestCase):
    def run_lines(self, post, *requests):
        lines = [
            q if type(q) is bytes else json.dumps(q, ensure_ascii=False).encode() for q in requests
        ]
        source = SimpleNamespace(buffer=io.BytesIO(b"\r\n".join(lines) + b"\r\n"))
        sink = SimpleNamespace(buffer=io.BytesIO())
        errors = io.StringIO()
        with patch.multiple(sys, stdin=source, stdout=sink, stderr=errors):
            gem.main(post)
        self.assertEqual(errors.getvalue(), "")
        wire = sink.buffer.getvalue()
        self.assertNotIn(MARK.encode(), wire)
        return [json.loads(line) for line in wire.split(b"\n") if line]

    def test_discovery_initialize_then_nine_tools(self):
        sent = []
        version = "2025-11-25"
        article = "潮流\n功率 🌍"
        items = {
            "list_papers": {"limit": 20},
            "read_papers": {
                "snapshot": "f" * 64,
                "papers": [{"paper_id": "a" * 64, "version": "c" * 64}],
            },
            "library_status": {},
            "issue_stats": {"scopes": [{"journal": "Demo", "volume": "1"}], "queries": ["储能"]},
            "search": {"query": "潮流"},
            "get_paper": {"id": "synthetic"},
            "fetch": {"id": "synthetic"},
            "evidence": {"id": "synthetic", "query": "power"},
            "context": {"id": "synthetic", "radius": 1},
        }
        init = request(
            "initialize",
            protocolVersion=version,
            capabilities={"roots": {}},
            clientInfo={"name": "Antigravity", "version": "demo"},
        )
        notice = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        calls = [
            request("tools/call", name, name=name, arguments=args) for name, args in items.items()
        ]

        def post(q):
            sent.append(q)
            if q == init:
                return reply(q, protocolVersion=version, capabilities={"tools": {}})
            if q == notice:
                return None
            if q["method"] == "tools/list":
                return reply(q, tools=[tool(n) for n in items] + [tool("unexpected")])
            if q["method"] == "ping":
                return reply(q)
            return reply(q, content=[{"type": "text", "text": article}])

        seq = [init, notice, request("ping", "ping"), request("tools/list", 2), *calls]
        result = self.run_lines(post, request("server/discover", 9), *seq)
        self.assertEqual(sent, seq)
        self.assertEqual(result[0]["error"]["code"], -32601)
        self.assertEqual(result[1]["result"]["protocolVersion"], version)
        self.assertEqual(result[2]["result"], {})
        tools = result[3]["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], list(items))
        for entry in tools:
            self.assertEqual(entry["inputSchema"], tool("x")["inputSchema"])
            self.assertTrue(entry["annotations"]["readOnlyHint"])
            self.assertNotIn("securitySchemes", entry)
            self.assertNotIn("_meta", entry)
        self.assertEqual([r["id"] for r in result[4:]], list(items))
        self.assertTrue(all(r["result"]["content"][0]["text"] == article for r in result[4:]))

    def test_rejections_never_post(self):
        calls = []
        invalid = [
            request("resources/read"),
            request("shutdown"),
            request("tools/call", name="other"),
            request("tools/call", name="fetch", arguments=[]),
            request("tools/call", name="fetch", arguments={"id": 7}),
            request("tools/call", name="list_papers", arguments={"limit": True}),
            request("tools/call", name="search", arguments={"query": "x", "auth": MARK}),
            request("tools/call", name="read_papers", arguments={"snapshot": "s", "papers": [{}]}),
            request("tools/call", name="issue_stats", arguments={"queries": [2], "scopes": []}),
            *[request("ping", ident) for ident in (None, True, 1.0, [], {})],
            request("notifications/initialized", 12),
            [],
            b'{"id":1,"id":2}',
            b'{"id":NaN}',
            b"\xff",
            b'{"id":"\\ud800"}',
        ]
        out = self.run_lines(calls.append, *invalid, {"jsonrpc": "2.0", "method": "tools/call"})
        self.assertEqual(calls, [])
        self.assertEqual(len(out), len(invalid))
        self.assertTrue(all("error" in r for r in out))

    def test_exception_redaction_and_remote_error(self):
        remote = {"code": -32001, "message": "Unavailable", "data": {"retry": False}}

        def fail(q):
            if q["id"] == 1:
                raise RuntimeError(MARK)
            if q["id"] == 2:
                return {"jsonrpc": "2.0", "id": 2, "error": remote}
            if q["id"] == 3:
                return reply({"id": "3"}, data=MARK)
            if q["id"] == 4:
                return reply(q, text=float("inf"))
            return None

        result = self.run_lines(fail, *(request("ping", n) for n in range(1, 6)))
        self.assertEqual(result[1]["error"], remote)
        self.assertEqual(
            [r["error"]["code"] for r in result], [-32603, -32001, -32603, -32603, -32603]
        )

    def test_oversize_drain_and_next_line(self):
        line = json.dumps(request("ping")).encode()
        result = self.run_lines(reply, line.ljust(2 * gem.MAX_LINE + 20), line.ljust(gem.MAX_LINE))
        self.assertEqual(
            result,
            [
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                reply(request("ping")),
            ],
        )


if __name__ == "__main__":
    unittest.main()
