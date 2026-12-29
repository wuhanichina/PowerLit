"""Offline tests with synthetic credentials in an isolated temporary directory."""

import importlib.util
import os
import secrets
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

spec = importlib.util.spec_from_file_location(
    "powerlit_device", Path(__file__).with_name("powerlit_device.py")
)
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)


def val(p):
    return p + "_" + secrets.token_urlsafe(32)


def grant(n):
    return {
        "state": "active",
        "refresh": val("plrefresh"),
        "resource": d.resource(n),
        "client_id": d.client_id(n),
        "scope": d.SCOPE,
    }


class Example(unittest.TestCase):
    def test_example_never_connects(self):
        self.assertEqual(d.HOST, "powerlit.example.invalid")
        self.assertEqual(d.BASE, "https://" + d.HOST + "/research/powerlit")
        with (
            patch.object(d.ssl, "create_default_context") as tls,
            patch.object(d.http.client, "HTTPSConnection") as transport,
        ):
            for name in d.NAMES:
                self.assertEqual(d.client_id(name), f"powerlit-{name}-device")
                with self.assertRaises(d.Unavailable):
                    d.post(d.resource(name), b"", {})
            with self.assertRaises(d.Unavailable):
                d.post(d.BASE + "/oauth/token", b"", {})
            tls.assert_not_called()
            transport.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
class Test(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.dir = Path(td.name)
        self.addCleanup(td.cleanup)
        self.a, self.b = grant("claude"), grant("gemini")
        self.t, self.r = val("placcess"), val("plrefresh")
        self.n = 0
        self.c = d.Device("claude", self.dir, self.post)
        self.g = d.Device("gemini", self.dir, self.post)
        self.c.save(self.a)
        self.g.save(self.b)

    def post(self, url, payload, h, **k):
        assert url == d.BASE + "/oauth/token" and "Authorization" not in h
        form = parse_qs(payload.decode())
        obj = self.g if form["client_id"] == [self.g.cid] else self.c
        assert form["resource"] == [obj.url] and obj.load()["state"] == "pending"
        self.n += 1
        return 200, {
            "token_type": "Bearer",
            "scope": d.SCOPE,
            "resource": obj.url,
            "expires_in": 3600,
            "access_token": self.t,
            "refresh_token": self.r,
        }

    def test_parallel(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            values = list(pool.map(lambda _: self.c.access(), range(12)))
        assert values == [self.t] * 12 and self.n == 1
        assert d.Device("claude", self.dir, self.post).access() == self.t and self.n == 1
        assert self.c.load()["refresh"] == self.r and self.g.load() == self.b
        for f in self.dir.iterdir():
            assert all(
                x.encode() not in f.read_bytes()
                for x in [self.a["refresh"], self.b["refresh"], self.t, self.r]
            )

    def test_isolation(self):
        self.g.file.write_bytes(self.c.file.read_bytes())
        with self.assertRaises(d.Unavailable):
            self.g.access()
        self.c.save(self.b)
        with self.assertRaises(d.Unavailable):
            self.c.access()
        assert not self.n

    def test_disconnect(self):
        def disconnect(*args, **kw):
            self.n += 1
            raise TimeoutError()

        self.c.send = disconnect
        with self.assertRaises(TimeoutError):
            self.c.access()
        assert self.c.load()["state"] == "pending"
        with self.assertRaises(d.Unavailable):
            self.c.access()
        assert self.n == 1 and self.g.access() == self.t

    def test_deadline(self):
        with self.assertRaises(d.Unavailable):
            self.c.access(deadline=time.monotonic() + 0.2)
        self.assertEqual(self.c.load()["state"], "active")
        self.assertEqual(self.n, 0)

    def test_ambiguous_reply(self):
        self.c.send = lambda *a, **k: (403, None)
        with self.assertRaises(d.Unavailable):
            self.c.access()
        assert self.c.load()["state"] == "pending" and self.c.load()["refresh"] == self.a["refresh"]
        with self.assertRaises(d.Unavailable):
            self.c.access()

    def test_denied(self):
        self.c.send = lambda *a, **k: (400, {"error": "invalid_grant"})
        with self.assertRaises(d.Unavailable):
            self.c.access()
        assert self.c.load()["state"] == "denied" and self.g.access() == self.t

    def test_restrict(self):
        for change in [
            {"scope": "not-read"},
            {"resource": self.g.url},
            {"expires_in": -5},
            {"token_type": "unknown"},
            {"refresh_token": self.a["refresh"]},
        ]:
            self.c.save(self.a)
            self.c.send = lambda *a, change=change, **k: (200, self.post(*a, **k)[1] | change)
            with self.assertRaises(d.Unavailable):
                self.c.access()
            assert self.c.load()["state"] == "pending"

    def test_401(self):
        old = val("placcess")
        self.g.save(self.b | {"access": old, "until": time.time() + 3600})

        def retry(url, body, h, **k):
            if url == d.BASE + "/oauth/token":
                return self.post(url, body, h, **k)
            assert url == self.g.url
            if h["Authorization"] == "Bearer " + old:
                return 401, None
            assert h["Authorization"] == "Bearer " + self.t
            return 200, {"jsonrpc": "2.0", "id": 5, "result": {}}

        self.g.send = retry
        assert self.g.exchange({"id": 5})["id"] == 5 and self.n == 1

    def test_authorized_header_only_for_its_registered_resource(self):
        import json
        from io import StringIO

        with (
            patch.dict(
                d.os.environ,
                {"CLAUDE_CODE_MCP_SERVER_NAME": d.NAME, "CLAUDE_CODE_MCP_SERVER_URL": self.c.url},
            ),
            patch.object(d, "Device", return_value=self.c),
            patch.object(d.sys, "stdout", new_callable=StringIO) as stream,
        ):
            d.headers()
            assert json.loads(stream.getvalue()) == {"Authorization": "Bearer " + self.t}
            with (
                patch.dict(d.os.environ, {"CLAUDE_CODE_MCP_SERVER_URL": self.g.url}),
                self.assertRaises(d.Unavailable),
            ):
                d.headers()

    def test_503_stops_without_replay(self):
        self.c.send = d.post
        with (
            patch.object(d.http.client, "HTTPSConnection") as connection,
            patch.object(d.ssl, "create_default_context"),
            patch.object(d, "require_host"),
        ):
            connection.return_value.getresponse.return_value.status = 503
            for _ in range(2):
                with self.assertRaises(d.Unavailable):
                    self.c.access()
            self.assertEqual(connection.return_value.request.call_count, 1)
            self.assertEqual(self.c.load()["state"], "pending")

    def test_no_external(self):
        with (
            patch.object(d, "require_host"),
            patch.object(d.ssl, "create_default_context"),
            patch.object(d.http.client, "HTTPSConnection") as transport,
        ):
            for addr in (d.BASE + "/mcp", "untrusted", d.resource("gemini") + "?other"):
                with self.assertRaises(d.Unavailable):
                    d.post(addr, b"", {})
            transport.assert_not_called()
        with self.assertRaises(d.Unavailable):
            d.Device("other", self.dir)
        with (
            patch.object(
                d.os,
                "environ",
                {"CLAUDE_CODE_MCP_SERVER_NAME": "wrong", "CLAUDE_CODE_MCP_SERVER_URL": self.c.url},
            ),
            self.assertRaises(d.Unavailable),
        ):
            d.headers()

    def test_connect_failure(self):
        self.c.send = d.post
        with (
            patch.object(d.http.client, "HTTPSConnection") as transport,
            patch.object(d.ssl, "create_default_context"),
            patch.object(d, "require_host"),
        ):
            transport.return_value.connect.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                self.c.access()
            transport.return_value.request.assert_not_called()
        assert self.c.load()["state"] == "active"

    def test_corrupted(self):
        b = self.c.file.read_bytes()
        self.c.file.write_bytes(b[:15] + bytes([b[15] ^ 1]) + b[16:])
        with self.assertRaises(d.Unavailable):
            self.c.load()


if __name__ == "__main__":
    unittest.main()
