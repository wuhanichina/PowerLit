"""Exercise the public adapter against a temporary publication, without a remote host."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from powerlit_owner import authority, gateway, grants, settings
from powerlit_owner.__main__ import initialize

from powerlit_mcp.catalog import owner
from powerlit_mcp.catalog.reader import Problem
from powerlit_mcp.source import canonical


class Integration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "principals.db"
        with patch.object(settings, "EXTERNAL_OWNER", False):
            initialize(self.root)
            initialize(self.root)
        with grants.connect(self.db, True) as db:
            (self.admin,) = db.execute("select id from users").fetchone()
            self.member = "u_" + "b" * 32
            db.execute(
                "insert into members(id,name,login,status) values(?,?,?,'active')",
                (self.member, "Example", "sample"),
            )
        p = patch.object(settings, "EXTERNAL_OWNER", False)
        p.start()
        self.addCleanup(p.stop)

    def test_separate_channels(self):
        packet = {"v": 2, "operation": "read", "project": "", "task": "", "agent": "", "cursor": ""}

        def lookup(subject):
            return authority.policy(self.db, dict(packet, subject=subject))

        self.assertEqual(lookup(self.admin)["principal_role"], "owner")
        self.assertEqual(lookup(self.member)["principal_role"], "trusted_reader")
        with patch.object(settings, "EXTERNAL_OWNER", True):
            self.assertFalse(lookup(self.admin)["ok"])
            self.assertTrue(lookup(self.member)["ok"])

    def test_catalog_visibility_and_revocation(self):
        with patch.object(
            sys, "path", [str(Path(__file__).resolve().parents[2] / "tests"), *sys.path]
        ):
            import check_catalog
        e = check_catalog.Exercise()
        self.addCleanup(e.doCleanups)
        e.setUp()
        e.policy.write_bytes(canonical({"grants": {}, "withdrawn": [], "private": [e.peer]}))

        def channel(packet):
            return json.loads(
                e.engine.handle(packet, lambda q: authority.policy(self.db, q), lambda row: None)
            )

        def ask(uid, name="list_papers", **kw):
            return owner.call(name, kw, lambda payload: gateway.source(channel, uid, payload))

        self.assertEqual(ask(self.admin)["total"], 2)
        page = ask(self.member)
        self.assertEqual([row["paper_id"] for row in page["items"]], [e.pid])

        def read(pid):
            return ask(
                self.member,
                "read_papers",
                snapshot=page["snapshot"],
                papers=[{"paper_id": pid, "version": e.ver}],
            )

        self.assertTrue(read(e.pid)["done"])
        with self.assertRaises(Problem):
            read(e.peer)
        with grants.connect(self.db, True) as db:
            db.execute("update members set status='revoked'")
        with self.assertRaises(Problem):
            read(e.pid)
        self.assertEqual(ask(self.admin)["total"], 2)
