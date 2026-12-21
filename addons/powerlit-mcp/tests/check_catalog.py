"""Isolated local synthetic integration. No network or live users."""

import base64
import json
import tempfile
import time
import unittest
import zlib
from pathlib import Path

from powerlit_mcp.catalog.ingest import current, dbopen, publish
from powerlit_mcp.catalog.policy import edit
from powerlit_mcp.catalog.reader import Catalog, Problem
from powerlit_mcp.source import canonical, digest


class Exercise(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.policy = self.root / "rules"
        self.policy.write_text('{"grants":{},"withdrawn":[]}')
        m = self.root / "legacy"
        m.write_text('{"papers":{},"glossary":{}}')
        self.db = dbopen(self.root)
        self.addCleanup(self.db.close)
        self.engine = Catalog(self.root / "library.sqlite", m, self.policy)
        self.pid = digest(b"no DOI")
        self.peer = digest(b"second")
        self.ver = digest(b"v1")
        self.owner = {
            "v": 2,
            "subject": "u_" + "1" * 32,
            "agent": "",
            "task": "",
            "project": "",
            "operation": "select",
        }
        self.student = dict(
            self.owner, subject="u_" + "2" * 32, project="lab-one", operation="catalog"
        )
        self.rev = "a"
        self.docs = {}
        self.send(
            [
                self.record(self.pid, self.ver, "test first"),
                self.record(self.peer, self.ver, "test second"),
            ]
        )

    def record(self, pid, ver, text):
        body = {"text": "## Results\n\n" + text + "\n\n储能负荷", "pages": {"2": 7}}
        return {
            "paper_id": pid,
            "version": ver,
            "doi": "",
            "title": "Synthetic power",
            "year": 2025,
            "authors": "Demo",
            "source_title": "Journal",
            "availability": "ready",
            "content": base64.b64encode(zlib.compress(canonical(body))).decode(),
        }

    def plan(self, rows, removed=()):
        prev = current(self.db)
        raw = b"".join(canonical(r) + b"\n" for r in rows)
        self.path = self.root / "packet"
        self.path.write_bytes(raw)
        self.docs.update({r["paper_id"]: digest(canonical(r)) for r in rows})
        for pid in removed:
            self.docs.pop(pid)
        return {
            "seq": prev["seq"] + 1,
            "prev": prev["head"],
            "root": digest(canonical(self.docs)),
            "total": len(self.docs),
            "drop": list(removed),
            "packs": [digest(raw)],
        }

    def send(self, rows, removed=()):
        return publish(self.db, self.plan(rows, removed), [self.path])

    def auth(self, x):
        own = x["subject"] == self.owner["subject"]
        return {
            "ok": True,
            "principal_role": "owner" if own else "student",
            "scope_rev": self.rev,
            "expires_at": int(time.time()) + 60,
            "allow": own or x["paper_id"] == self.pid,
            "mode": "all" if own else "subset",
            "papers": [{"paper_id": self.pid, "version": self.ver, "read": True}],
            "next_cursor": "",
            "read": True,
        }

    def call(self, req, cb=None):
        return json.loads(self.engine.handle(req, cb or self.auth, lambda event: None))

    def read(self, who, version=None):
        return self.call(
            who
            | {
                "tool": "fetch",
                "operation": "read",
                "paper_id": self.pid,
                "version": version or self.ver,
                "part": 2,
            }
        )["items"][0]

    def set_policy(self, action):
        rules = edit(
            self.policy,
            self.root / "library.sqlite",
            self.pid,
            self.ver,
            action,
            int(time.time()) + 100,
            "Approved synthetic exercise",
        )
        self.policy.write_bytes(canonical(rules))

    def test_increment_and_delete(self):
        prev = self.read(self.owner)
        self.send([self.record(self.peer, self.ver, "test second")])
        now = self.read(self.owner)
        self.assertNotEqual(now["generation"], prev["generation"])
        self.assertEqual(now["fragment_id"], prev["fragment_id"])
        v2 = digest(b"v2")
        self.send([self.record(self.pid, v2, "changed body")])
        with self.assertRaises(Problem):
            self.read(self.owner)
        self.assertEqual(self.read(self.owner, v2)["text"], "changed body")
        self.send([], [self.pid])
        with self.assertRaises(Problem):
            self.read(self.owner, v2)
        self.assertFalse(
            self.call(
                self.owner
                | {"tool": "catalog.search", "field": "fulltext", "query": "changed body"}
            )["items"]
        )

    def test_stale_cursor(self):
        first = self.owner | {"tool": "catalog.search", "limit": 1}
        cursor = self.call(first)["next_cursor"]
        self.assertTrue(cursor)
        self.rev = "b"
        with self.assertRaises(Problem):
            self.call(first | {"cursor": cursor})
        self.rev = "a"
        with self.assertRaises(Problem):
            self.call(first | {"cursor": cursor, "field": "fulltext", "query": "test"})
        self.set_policy("withdraw")
        with self.assertRaises(Problem):
            self.call(first | {"cursor": cursor})

    def test_read_ceiling(self):
        self.assertEqual(self.read(self.owner)["page"], 7)
        self.assertFalse(self.read(self.owner)["capabilities"]["grant_read"])
        with self.assertRaises(Problem):
            self.read(self.student)
        q = self.student | {"tool": "catalog.search", "query": "test", "field": "fulltext"}
        self.assertFalse(self.call(q)["items"])
        self.set_policy("approve-read")
        self.assertEqual(len(self.call(q)["items"]), 1)
        old = self.read(self.student)
        self.assertFalse(old["capabilities"]["grant_agent"])
        ai = self.student | {
            "agent": "a_" + "3" * 32,
            "task": "t_" + "4" * 32,
            "operation": "agent",
            "tool": "fetch",
            "paper_id": self.pid,
            "version": self.ver,
            "part": 2,
        }
        with self.assertRaises(Problem):
            self.call(ai)
        self.set_policy("approve-ai")
        self.assertTrue(self.call(ai)["items"])
        self.set_policy("owner-only")
        self.assertFalse(self.call(q)["items"])
        with self.assertRaises(Problem):
            self.call(ai)
        self.set_policy("approve-read")
        self.assertNotEqual(old["source_grant_id"], self.read(self.student)["source_grant_id"])
        self.set_policy("withdraw")
        with self.assertRaises(Problem):
            self.read(self.owner)

    def test_conflict_replay(self):
        old = current(self.db)
        batch = self.plan([self.record(self.peer, self.ver, "new body")])
        with self.assertRaises(ValueError):
            publish(self.db, batch | {"seq": 99}, [self.path])
        with self.assertRaises(ValueError):
            publish(self.db, batch | {"root": "0" * 64}, [self.path])
        self.assertEqual(old, current(self.db))
        self.path.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            publish(self.db, batch, [self.path])
        self.assertEqual(old, current(self.db))
        batch = self.plan([self.record(self.peer, digest(b"new"), "new body")])
        after = publish(self.db, batch, [self.path])
        self.assertEqual(after, publish(self.db, batch, [self.path]))
        self.assertEqual(
            len(
                self.call(
                    self.owner
                    | {"tool": "catalog.search", "query": "new body", "field": "fulltext"}
                )["items"]
            ),
            1,
        )

    def test_access_changed_midflight(self):
        def expire(request):
            self.rev += "a"
            return self.auth(request)

        with self.assertRaises(Problem):
            self.call(self.owner | {"tool": "catalog.search"}, expire)
        for update in ({"mode": "all"}, {"expires_at": 1}, {"ok": False}):
            with self.assertRaises(Problem):
                self.call(
                    self.student | {"tool": "catalog.search"}, lambda x, u=update: self.auth(x) | u
                )


if __name__ == "__main__":
    unittest.main()
