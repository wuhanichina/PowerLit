"""Synthetic HTTP frames, peer and startup fixtures. No network or library required."""

import io
import json
import struct
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from powerlit_mcp.catalog import swarm_http as http

OPAQUE = "synthetic-private-value"


def headers(length="2"):
    hdr = Message()
    hdr["Content-Type"] = "application/json"
    hdr["Content-Length"] = length
    hdr[http.HEADER] = OPAQUE
    return hdr


class Split(io.BytesIO):
    def read(self, size):
        return super().read(min(size, 1))


class Transport(unittest.TestCase):
    def setUp(self):
        self.engine = Mock()
        self.engine.handle.return_value = b'{"ok":true}'
        self.events = []

    def request(self, hdr, stream, path="status"):
        return http.dispatch(self.engine, http.PREFIX + path, hdr, stream, self.events.append)

    def check_event(self, op, category):
        event = self.events[-1]
        self.assertEqual(set(event), {"operation", "error", "event_id"})
        self.assertEqual((event["operation"], event["error"]), (op, category))
        self.assertRegex(event["event_id"], r"^[a-f0-9]{32}$")
        self.assertNotIn(OPAQUE, str(self.events))

    def test_split_body_consumed_before_rejection(self):
        for name in ("missing", http.HEADER, "authorization", "COOKIE", "unknown"):
            hdr = headers()
            if name == "missing":
                del hdr[http.HEADER]
            elif name != "unknown":
                hdr[name] = OPAQUE
            stream = Split(b"{}next")
            unknown = name == "unknown"
            code, body = self.request(hdr, stream, OPAQUE if unknown else "status")
            self.assertEqual((code, stream.tell()), (404 if unknown else 401, 2))
            self.assertNotIn(OPAQUE.encode(), body)
            self.check_event(
                "unknown" if unknown else "status", "unavailable" if unknown else "denied"
            )
        self.engine.handle.assert_not_called()

    def test_body_framing(self):
        duplicate = headers()
        duplicate["Content-Length"] = "2"
        transfer = headers()
        transfer["Transfer-Encoding"] = "chunked"
        missing = headers()
        del missing["Content-Length"]
        for hdr in (duplicate, transfer, missing, headers("4097"), headers("-2"), headers("2,2")):
            stream = io.BytesIO(b"{}")
            self.assertEqual(self.request(hdr, stream)[0], 400)
            self.assertEqual(stream.tell(), 0)
        self.assertEqual(self.request(headers("3"), Split(b"{}"))[0], 400)
        self.engine.handle.assert_not_called()
        self.assertEqual(self.request(headers("4096"), Split(b"{}" + b" " * 4094))[0], 200)
        self.engine.handle.assert_called_once()

    def test_failures_hide_inputs_and_exception_details(self):
        raw = json.dumps({"private": OPAQUE}).encode()
        for error, code, category in (
            (ValueError(OPAQUE), 503, "internal"),
            (http.Problem(OPAQUE), 401, "denied"),
            (http.Problem("stale_snapshot"), 409, "stale_snapshot"),
        ):
            self.engine.handle.side_effect = error
            status, body = self.request(headers(str(len(raw))), io.BytesIO(raw), "read")
            self.assertEqual(status, code)
            self.assertNotIn(OPAQUE.encode(), body)
            self.check_event("read", category)
        self.assertEqual(len({e["event_id"] for e in self.events}), 3)

    def test_catalog_and_missing_article_have_distinct_responses(self):
        for op, reason, status in (
            ("status", "catalog_unavailable", 503),
            ("read", "unavailable", 404),
        ):
            self.engine.handle.side_effect = http.Problem(reason)
            code, body = self.request(headers(), io.BytesIO(b"{}"), op)
            self.assertEqual((code, json.loads(body)), (status, {"ok": False, "error": reason}))
            self.check_event(op, reason)

    def test_concurrent_records_remain_separate_json_lines(self):
        class YieldingSink(io.StringIO):
            def write(self, data):
                result = super().write(data)
                time.sleep(0)
                return result

        sink = YieldingSink()
        events = [{"operation": "read", "start": n} for n in range(40)]
        with patch.object(sys, "stdout", sink), ThreadPoolExecutor(4) as pool:
            list(pool.map(http.record, events))
        rows = sink.getvalue().splitlines()
        self.assertTrue(all(line.startswith("SWARM ") for line in rows))
        self.assertCountEqual([json.loads(line[6:]) for line in rows], events)

    def test_non_post(self):
        request = object.__new__(http.Request)
        request.rfile = io.BytesIO(
            f"PUT {http.PREFIX}papers HTTP/1.1\r\nContent-Length: 2\r\n\r\n{{}}".encode()
        )
        request.wfile = io.BytesIO()
        with patch.object(http, "record", self.events.append):
            request.handle_one_request()
        self.assertIn(b"405 Method Not Allowed", request.wfile.getvalue())
        self.assertEqual(request.rfile.read(), b"")
        self.check_event("papers", "method")

    def test_busy_is_bounded_and_does_not_start_a_worker(self):
        server = object.__new__(http.LocalServer)
        server.slots = Mock()
        server.slots.acquire.return_value = False
        server.shutdown_request = Mock()
        conn = Mock()
        conn.recv.side_effect = BlockingIOError()
        with patch.object(http, "record", self.events.append):
            server.process_request(conn, None)
        server.slots.acquire.assert_called_once_with(timeout=2)
        server.slots.release.assert_not_called()
        conn.recv.assert_called_once_with(4096)
        self.assertLessEqual(conn.settimeout.call_args.args[0], 1)
        head, data = conn.sendall.call_args.args[0].split(b"\r\n\r\n")
        self.assertIn(b"503 Service Unavailable", head)
        self.assertEqual(json.loads(data), {"ok": False, "error": "unavailable"})
        self.check_event("unknown", "busy")
        server.shutdown_request.assert_called_once_with(conn)

    def test_linux_peer(self):
        server = object.__new__(http.LocalServer)
        server.peer = 123
        conn = Mock()
        conn.getsockopt.side_effect = [struct.pack("3i", 7, uid, 8) for uid in (123, 345)]
        with (
            patch.object(http.socket, "SO_PEERCRED", 17, create=True),
            patch.object(http, "record", self.events.append),
        ):
            self.assertTrue(server.verify_request(conn, None))
            self.assertFalse(server.verify_request(conn, None))
        self.check_event("unknown", "peer")

    def test_inventory_retries_one_generation_change(self):
        first = (1, "one", "a" * 32, 10)
        next_rev = (2, "two", "b" * 32, 11)
        rules = {"grants": {}, "withdrawn": ["hidden"]}
        db = Mock()
        with patch.object(http, "edition", side_effect=[first, next_rev, next_rev, next_rev]):
            http.warm_inventory(self.engine, db, rules, "policy")
        self.assertEqual(self.engine.inventory.call_count, 2)
        self.engine.inventory.assert_called_with(db, next_rev, "policy", ({"hidden"}, set()))

        for reason, attempts in (("stale_snapshot", 2), ("catalog_unavailable", 1)):
            self.engine.inventory.reset_mock()
            self.engine.inventory.side_effect = http.Problem(reason)
            with (
                patch.object(http, "edition", return_value=first),
                self.assertRaisesRegex(http.Problem, reason),
            ):
                http.warm_inventory(self.engine, db, rules, "policy")
            self.assertEqual(self.engine.inventory.call_count, attempts)

    def test_preflight_before_bind_and_preserve_occupied_socket(self):
        args = SimpleNamespace(
            peer="fake",
            socket="endpoint",
            database="db",
            policy="rules",
            grant="grant",
            signer="key",
        )
        pwd = Mock()
        pwd.getpwnam.return_value.pw_uid = 123
        with (
            patch.dict(sys.modules, {"pwd": pwd}),
            patch.object(http.socket, "SO_PEERCRED", 17, create=True),
            patch.object(http.os.path, "lexists", return_value=False) as occupied,
            patch.object(http, "Project") as project,
            patch.object(http, "edition", return_value=(1, "", "a" * 32, 42)) as revision,
            patch.object(Path, "read_bytes") as read,
            patch.object(http.argparse.ArgumentParser, "parse_args", return_value=args),
            patch.object(http, "LocalServer") as bind,
            patch.object(http, "record", self.events.append),
        ):
            files = [b'{"enabled":false}', b'{"grants":{},"withdrawn":[]}', b"x" * 32]
            read.side_effect = files
            self.assertEqual(http.configure(args), (project.return_value, 123))
            project.return_value.connect.return_value.close.assert_called_once()
            project.return_value.inventory.assert_called_once()
            revision.return_value = (2, "", "b" * 32, OPAQUE)
            read.side_effect = files
            with self.assertRaises(SystemExit):
                http.main()
            project.return_value.inventory.assert_called_once()
            read.side_effect = [b'{"enabled":true}']
            with self.assertRaises(SystemExit):
                http.main()
            occupied.return_value = True
            with self.assertRaises(SystemExit):
                http.main()
            pwd.getpwnam.side_effect = KeyError(OPAQUE)
            with self.assertRaises(SystemExit):
                http.main()
            bind.assert_not_called()
            self.check_event("unknown", "service")


if __name__ == "__main__":
    unittest.main()
