"""Synthetic integration with the same read-only engine. No network or real people."""

import contextlib
import json
import sqlite3
import unittest
from pathlib import Path

import check_catalog

from powerlit_mcp.catalog import bylines, paragraph_index, prepare
from powerlit_mcp.catalog import owner as m
from powerlit_mcp.catalog.reader import Problem
from powerlit_mcp.catalog.rounds import ReadingRound
from powerlit_mcp.source import canonical, digest


class TestOwner(unittest.TestCase):
    def setUp(self):
        self.e = check_catalog.Exercise()
        self.e.setUp()
        self.addCleanup(self.e.doCleanups)
        self.e.send(
            [self.e.record(self.e.pid, self.e.ver, "Flow " * 1900 + "\n\nPower balance 中文证据")]
        )
        self.calls = []

    def query(self, packet):
        self.calls.append(packet)
        assert not set(packet).intersection(
            {"subject", "task", "project", "agent", "v", "operation"}
        )
        req = (
            self.e.owner
            | packet
            | {"operation": "select" if packet["tool"].startswith("catalog.") else "read"}
        )
        return self.e.call(req)

    def ask(self, name, **kw):
        return m.call(name, kw, self.query)

    def test_discovery(self):
        ts = m.tools()
        self.assertEqual(len(ts), 9)
        self.assertEqual(
            {x["name"] for x in ts},
            {
                "search",
                "fetch",
                "get_paper",
                "evidence",
                "context",
                "issue_stats",
                "library_status",
                "list_papers",
                "read_papers",
            },
        )
        self.assertTrue(
            all(
                t["annotations"]["readOnlyHint"] and not t["annotations"]["openWorldHint"]
                for t in ts
            )
        )
        self.assertIn("generation", self.ask("library_status"))

    def test_full(self):
        data = self.ask("search", query="power balance")
        self.assertTrue(data["results"][0]["readable"])
        ref = data["results"][0]["id"]
        meta = self.ask("get_paper", id=ref)
        self.assertEqual(meta["paper_id"], self.e.pid)
        hit = self.ask("fetch", id=ref)
        self.assertIn("Power balance", hit["text"])
        self.assertGreater(hit["metadata"]["char_range"][0], 8000)
        self.assertEqual(hit["metadata"]["doi"], "")
        self.assertEqual(
            self.ask("evidence", id=ref, query="中文证据")["items"][0]["part"],
            hit["metadata"]["part"],
        )
        near = self.ask("context", id=ref, radius=1)
        self.assertTrue(any(r["text"] == hit["text"] for r in near["items"]))
        self.assertNotEqual(near["receipt"], hit["receipt"])

    def test_metadata(self):
        s = self.ask("search", query="Synthetic", field="metadata", limit=1)
        t = self.ask(
            "search", query="Synthetic", field="metadata", limit=1, cursor=s["next_cursor"]
        )
        self.assertNotEqual(s["results"][0]["id"], t["results"][0]["id"])
        self.assertEqual(self.ask("fetch", id=t["results"][0]["id"])["metadata"]["part"], 1)

    def test_compact_issue_query(self):
        def parse(query, **extra):
            return m.args_for("search", {"field": "metadata", "query": query, "limit": 1, **extra})

        expected = {
            "field": "issue_phrase",
            "query": "power balance",
            "limit": 1,
            "volume": "40",
            "journal": "Demo",
        }
        self.assertEqual(parse("issue:Demo|40|2|power balance"), expected | {"issue": "2"})
        self.assertEqual(parse("issue:Demo|40|*|power balance"), expected)
        self.assertEqual(parse("issue: normal title")["field"], "metadata")
        for term in ["issue:Demo|40||power balance", "issue:Demo|40|2|a", "issue:Demo|40|2"]:
            with self.assertRaises(ValueError):
                parse(term)
        with self.assertRaises(ValueError):
            parse("issue:Demo|40|2|power balance", journal="Other")

    def test_issue_phrase(self):
        def row(n, text):
            return self.e.record(str(n) * 64, str(n) * 64, text) | {"volume": "30", "issue": "02"}

        self.e.send(
            [
                row(2, "POWER  balance power balance"),
                row(3, "power balance"),
                row(4, "superpower balances"),
                row(5, "power balance") | {"issue": "3"},
                row(6, "") | {"availability": "metadata_only", "version": "", "content": ""},
            ]
        )
        args = {
            "query": "power balance",
            "field": "issue_phrase",
            "journal": "Journal",
            "volume": "30",
            "issue": "2",
            "limit": 1,
        }
        out = self.ask("search", **args)
        self.assertEqual(
            (out["indexed"], out["readable"], out["matched"], len(out["results"])), (4, 3, 2, 1)
        )
        self.assertTrue(self.ask("get_paper", id=out["results"][0]["id"])["readable"])
        with self.assertRaises(ValueError):
            self.ask("search", **(args | {"issue": ""}))

    def stats(self, **kw):
        return self.ask(
            "search",
            **(
                {
                    "query": "power balance",
                    "field": "issue_phrase",
                    "journal": "jOuRnAl",
                    "volume": "30",
                }
                | kw
            ),
        )

    def test_issue_boundaries(self):
        texts = [
            "x" * 1435 + "superpower balance " + "x" * 200,
            "x" * 1586 + " power balances",
            "x" * 1593 + " power balance power balance",
            "power " + " " * 300 + "balance",
            "Other" + chr(10) * 2 + "## References" + chr(10) * 2 + "power balance",
        ]
        rows = [
            self.e.record(str(n) * 64, self.e.ver, t) | {"volume": "030"}
            for n, t in enumerate(texts, 1)
        ]
        self.e.send(rows)
        out = self.stats()
        self.assertEqual(
            (out["indexed"], out["missing_issue_in_volume"], out["matched"]), (5, 5, 2)
        )
        self.assertEqual({r["paper_id"] for r in out["results"]}, {"3" * 64, "4" * 64})
        self.assertEqual(out["matched_fraction"], 0.4)
        # The fixture appends 储能 after the references heading in the last article.
        self.assertEqual(self.stats(query="储能")["matched"], 4)
        self.assertEqual(self.stats(query="absent")["matched_fraction"], 0)
        self.assertIsNone(self.stats(issue="1")["matched_fraction"])
        self.e.policy.write_text(json.dumps({"grants": {}, "withdrawn": ["3" * 64]}))
        self.assertEqual(self.stats()["matched"], 1)

    def test_paragraph_index_equivalence(self):
        from unittest.mock import patch

        docs = [
            "x" * 1435 + "superpower balance " + "x" * 200,
            "x" * 1586 + " power balances",
            "x" * 1593 + " power balance power balance",
            "Power " + " " * 300 + "balance",
            "other\n\n## References\n\npower balance",
            "power\n\nbalance Straße 相量测量 电力系统",
            "风电POWER BALANCE（电力）power_balance",
            "power balance2",
        ]
        self.e.send(
            [
                self.e.record(str(i) * 64, self.e.ver, t) | {"volume": "30", "issue": "1"}
                for i, t in enumerate(docs, 1)
            ]
        )

        def snapshot():
            rows = []
            for term in (
                "power balance",
                "superpower",
                "STRASSE",
                "相量",
                "power_balance",
                "风电power",
                "absent",
                "power balances",
                "测量 电力",
            ):
                out = self.stats(query=term, limit=8)
                rows.append({k: v for k, v in out.items() if k not in ("utc", "receipt")})
            return rows

        ref = snapshot()
        path = self.e.engine.path
        paragraph_index.build(path)
        with patch("powerlit_mcp.catalog.reader.unpack", side_effect=AssertionError):
            self.assertEqual(snapshot(), ref)
        self.e.policy.write_text(json.dumps({"grants": {}, "withdrawn": ["3" * 64]}))
        self.assertEqual(self.stats()["matched"], ref[0]["matched"] - 1)
        self.e.send([self.e.record("4" * 64, "a" * 64, "changed") | {"volume": "30"}])
        self.assertEqual(self.stats()["matched"], ref[0]["matched"] - 2)
        self.e.engine.legacy[("7" * 64, self.e.ver)] = {
            "meta": {"parts": [1]},
            "sections": {"Body": [1, 1]},
            "captions": [],
        }
        self.assertEqual(self.stats()["matched"], 0)
        with contextlib.closing(sqlite3.connect(paragraph_index.location(path))) as db, db:
            db.execute("UPDATE docs SET body=?", (b"power balance",))
        self.assertEqual(self.stats()["matched"], 0)
        paragraph_index.location(path).write_bytes(b"broken")
        self.assertEqual(self.stats()["matched"], 0)

    def test_index_lifecycle(self):
        import os
        from unittest.mock import patch

        from powerlit_mcp.catalog import reader
        from powerlit_mcp.catalog.util import exclusive

        path = self.e.engine.path
        target = paragraph_index.location(path)
        self.e.send([self.e.record(self.e.pid, self.e.ver, "power balance") | {"volume": "30"}])
        if os.name == "posix":
            path.chmod(0o640)
        with exclusive(path.parent / "writer.lock"), self.assertRaises(OSError):
            paragraph_index.build(path)
        paragraph_index.build(path)
        paragraph_index.build(path)
        if os.name == "posix":
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        with contextlib.closing(sqlite3.connect(target)) as db, db:
            db.execute("UPDATE docs SET body=?", (b"unrelated",))
        with patch.object(reader, "unpack", wraps=reader.unpack) as unpack:
            out = self.stats()
            self.assertEqual((out["matched"], out["readable"], unpack.call_count), (1, 1, 1))
        paragraph_index.build(path)
        if os.name == "posix":
            alias = path.parent / "alias.sqlite"
            alias.symlink_to(path)
            with paragraph_index.open_index(alias) as conn:
                self.assertIsNotNone(conn)
        with contextlib.closing(sqlite3.connect(target)) as db, db:
            db.execute("UPDATE format SET version='old'")
        for corrupt in (False, True):
            if corrupt:
                target.write_bytes(b"broken")
            with patch.object(reader, "unpack", wraps=reader.unpack) as unpack:
                out = self.stats()
                self.assertEqual((out["matched"], out["readable"], unpack.call_count), (1, 1, 1))
        tmp = Path(str(target) + ".building")
        tmp.write_bytes(b"interrupted")
        self.e.send([], removed=[self.e.pid])
        self.assertFalse(target.exists())
        self.assertFalse(tmp.exists())
        self.assertEqual(self.stats()["indexed"], 0)

    def test_batch_one_scan(self):
        from unittest.mock import patch

        from powerlit_mcp.catalog import reader

        texts = [
            "POWER balance and power balances",
            "power balances",
            "x" * 1595 + " power balance",
            "风电功率预测 Straße",
            "power\n\nbalance",
            "## References\n\npower balance",
        ]
        self.e.send(
            [
                self.e.record(str(i) * 64, self.e.ver, t)
                | {"volume": "30", "issue": "01" if i < 5 else "2"}
                for i, t in enumerate(texts, 1)
            ]
        )
        scope = {"journal": "Journal", "volume": "030"}
        scopes = [
            scope,
            scope | {"issue": "1"},
            scope | {"issue": "01", "journal": "JOURNAL"},
            scope | {"issue": "9"},
        ]
        queries = [
            "power balance",
            "power",
            "POWER  BALANCE",
            "balance",
            "风电",
            "电功率",
            "功率预测",
            "strasse",
            "power balances",
        ]
        singles = [
            [self.ask("search", field="issue_phrase", query=t, limit=8, **sc) for t in queries]
            for sc in scopes
        ]
        for indexed in (False, True):
            if indexed:
                paragraph_index.build(self.e.engine.path)
            with (
                patch.object(reader, "unpack", wraps=reader.unpack) as unpacks,
                patch.object(paragraph_index, "lookup", wraps=paragraph_index.lookup) as reads,
            ):
                ans = self.ask("issue_stats", queries=queries, scopes=scopes, limit=8)
                self.assertEqual((reads.call_count, unpacks.call_count), (6, 0 if indexed else 6))
            for row, expected in zip(ans["matrix"], singles, strict=True):
                for cell, one in zip(row, expected, strict=True):
                    self.assertEqual(cell["ids"], [r["id"] for r in one["results"]])
                    self.assertEqual(
                        {k: one[k] for k in cell if k != "ids"},
                        {k: v for k, v in cell.items() if k != "ids"},
                    )
        self.assertEqual(ans["matrix"][0][0]["matched"], 2)
        self.assertEqual(ans["matrix"][0][5]["matched"], 1)
        self.assertEqual(ans["matrix"][0][1]["matched"], 4)

    def test_multi_matcher_against_literal_search(self):
        import random
        import re

        from powerlit_mcp.catalog.reader import issue_matcher

        rng = random.Random(17)
        for terms in [
            ("power flow", "optimal power flow", "power", "power flows", "power power"),
            (
                "power balance",
                "balance",
                "power",
                "power balances",
                "功率",
                "功率预测",
                "率预",
                "a.b",
                "b+",
            ),
            ("abab", "abab abab", "abab ababab", "ab abab"),
            ("风电", "风电 功率", "风电 风电"),
        ]:
            matcher = issue_matcher({q.encode() for q in terms}, lambda: None)
            for _ in range(160):
                body = "".join(rng.choices((*terms, " ", "_", "x", "。", "\n", "电", "1"), k=12))
                expected = set()
                for term in terms:
                    left = r"(?<![a-z0-9_])" if term[0].isascii() and term[0].isalnum() else ""
                    right = r"(?![a-z0-9_])" if term[-1].isascii() and term[-1].isalnum() else ""
                    if re.search(left + re.escape(term) + right, body):
                        expected.add(term.encode())
                self.assertEqual(matcher(body.encode()), expected)

    def test_batch_reference_and_log(self):
        # Expected records written independently of the single-query adapter.
        from unittest.mock import patch

        def doc(i, journal="J", issue="2"):
            return self.e.record(str(i) * 64, self.e.ver, "power flow") | {
                "volume": "1",
                "source_title": journal,
                "issue": issue,
            }

        self.e.send(
            [doc(1), doc(2, issue=""), doc(3), doc(4, "K"), doc(5), doc(6) | {"volume": ""}]
        )
        self.e.policy.write_text(json.dumps({"grants": {}, "withdrawn": ["3" * 64]}))
        self.e.engine.legacy[("5" * 64, self.e.ver)] = {
            "meta": {"parts": [1]},
            "sections": {"Body": [1, 1]},
            "captions": [],
        }
        scope = {"journal": "J", "volume": "1"}
        packet = self.e.owner | {
            "tool": "catalog.search",
            "field": "issue_batch",
            "queries": ["power", "flow"],
            "scopes": [scope, scope | {"issue": "2"}, scope | {"journal": "K"}],
            "limit": 8,
        }
        for state in ("missing", "ready", "corrupt"):
            if state == "ready":
                paragraph_index.build(self.e.engine.path)
            if state == "corrupt":
                paragraph_index.location(self.e.engine.path).write_bytes(b"broken")
            events = []
            cells = json.loads(self.e.engine.handle(packet, self.e.auth, events.append))["cells"]
            self.assertEqual(events[0]["count"], 3)
            self.assertEqual(len(set(events[0]["editions"])), 3)
            for i, (count, missing, no_vol, no_issue, ids) in enumerate(
                [(3, 2, 1, 1, "12"), (2, 2, 1, 1, "1"), (1, 0, 0, 0, "4")]
            ):
                expected = {
                    "indexed": count,
                    "readable": count,
                    "matched": len(ids),
                    "missing_volume_or_issue": missing,
                    "missing_volume": no_vol,
                    "missing_issue_in_volume": no_issue,
                    "ids": [ch * 64 + "." + self.e.ver for ch in ids],
                }
                self.assertEqual(cells[2 * i : 2 * i + 2], [expected, expected])
        events = []
        ticks = [0]

        def clock():
            return ticks[0]

        def expire(*args):
            ticks[0] = 9
            return b"nonmatching"

        with (
            patch("powerlit_mcp.catalog.reader.time.monotonic", clock),
            patch.object(paragraph_index, "lookup", expire),
            self.assertRaisesRegex(Problem, "statistics_timeout"),
        ):
            self.e.engine.handle(packet, self.e.auth, events.append)
        self.assertFalse(events)

    def test_max_batch_log(self):
        from powerlit_mcp.catalog.reader import edition_log

        pairs = [(f"{i:064x}", self.e.ver) for i in range(768)]
        event = edition_log(pairs)
        self.assertEqual(event["editions_total"], 768)
        self.assertLess(len(canonical(event)), 20000)
        self.assertEqual(
            event["editions_sha256"], digest(canonical([digest(canonical(pair)) for pair in pairs]))
        )

    def test_compact_matrix(self):
        q = "issues:IEEE Transactions on Power Systems|40/2,33/1;Renewable Energy|256::power balance;power flow;optimal power flow"
        out = self.ask("search", field="metadata", query=q)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["field"], "issue_batch")
        self.assertEqual(out["scopes"][1]["issue"], "1")
        self.assertNotIn("issue", out["scopes"][2])
        self.assertEqual(out["queries"], ["power balance", "power flow", "optimal power flow"])
        for invalid in ("issues:J|1/::power", "issues:J::power", "issues:J|2::power;"):
            with self.assertRaises(ValueError):
                self.ask("search", field="metadata", query=invalid)
        self.assertEqual(len(self.calls), 1)

    def test_batch_validation(self):
        scope = {"journal": "Demo", "volume": "1"}
        valid = {"queries": ["energy"], "scopes": [scope]}
        for change in (
            {"queries": []},
            {"queries": ["x"]},
            {"scopes": [scope | {"project": "p"}]},
            {"scopes": [scope] * 12, "queries": ["flow"] * 9},
            {"limit": True},
            {"cursor": "bogus"},
            {"scopes": [scope | {"issue": ""}]},
        ):
            with self.assertRaises(ValueError):
                self.ask("issue_stats", **(valid | change))
        self.assertFalse(self.calls)
        packet = {"tool": "catalog.search", "field": "issue_batch", **valid}
        for who in [self.e.student, self.e.owner | {"project": "lab"}]:
            with self.assertRaises(Problem):
                self.e.call(who | packet)
        with self.assertRaises(Problem):
            self.e.call(self.e.owner | packet | {"query": "abc"})
        with self.assertRaises(Problem):
            self.e.call(self.e.owner | packet, lambda x: self.e.auth(x) | {"read": False})

    def test_trusted_reader_boundaries(self):
        e = self.e
        e.send(
            [
                e.record(e.pid, e.ver, "shared demand") | {"volume": "5", "issue": "1"},
                e.record(e.peer, e.ver, "private demand") | {"volume": "5", "issue": "1"},
            ]
        )
        e.policy.write_text(json.dumps({"grants": {}, "withdrawn": [], "private": [e.peer]}))
        auth = lambda x: e.auth(x) | {"principal_role": "trusted_reader"}
        packet = e.owner | {"tool": "catalog.search", "query": "demand", "field": "fulltext"}
        result = e.call(packet, auth)
        self.assertEqual([r["paper_id"] for r in result["items"]], [e.pid])
        self.assertEqual(
            result["items"][0]["capabilities"],
            {"read": True, "grant_read": False, "grant_agent": False},
        )
        scope = {"journal": "Journal", "volume": "5"}
        stats = packet | scope | {"field": "issue_phrase"}
        self.assertEqual(e.call(stats, auth)["counts"]["matched"], 1)
        self.assertEqual(e.call(stats)["counts"]["matched"], 2)
        batch = e.owner | {
            "tool": "catalog.search",
            "field": "issue_batch",
            "queries": ["demand"],
            "scopes": [scope],
        }
        cell = e.call(batch, auth)["cells"][0]
        self.assertEqual((cell["indexed"], cell["readable"], cell["matched"]), (1, 1, 1))
        fetch = e.owner | {
            "operation": "read",
            "tool": "fetch",
            "paper_id": e.pid,
            "version": e.ver,
            "part": 2,
        }
        self.assertIn("shared demand", e.call(fetch, auth)["items"][0]["text"])
        for denied in [
            fetch | {"paper_id": e.peer},
            packet | {"project": "alpha"},
            e.owner | {"tool": "catalog.describe", "paper_id": e.peer, "version": e.ver},
            e.owner | {"tool": "catalog.describe_many", "papers": []},
        ]:
            with self.assertRaises(Problem):
                e.call(denied, auth)
        for update in [{"read": False}, {"allow": False}, {"mode": "subset"}]:
            with self.assertRaises(Problem):
                e.call(packet, lambda x, u=update: auth(x) | u)
        e.policy.write_text(json.dumps({"grants": {}, "withdrawn": [e.pid], "private": [e.peer]}))
        self.assertEqual(e.call(batch, auth)["cells"][0]["indexed"], 0)
        e.policy.write_text(
            json.dumps(
                {
                    "grants": {e.pid + ":" + e.ver: {"read": False}},
                    "withdrawn": [],
                    "private": [e.peer],
                }
            )
        )
        self.assertEqual(e.call(batch, auth)["cells"][0]["indexed"], 0)
        self.assertEqual(e.call(packet, auth)["items"], [])
        with self.assertRaises(Problem):
            e.call(fetch, auth)
        self.assertIn("shared demand", e.call(fetch)["items"][0]["text"])

    def test_issue_permissions(self):
        packet = {
            "tool": "catalog.search",
            "query": "power balance",
            "field": "issue_phrase",
            "journal": "Journal",
            "volume": "30",
        }
        for who in [
            self.e.student,
            self.e.owner | {"project": "lab"},
            self.e.owner | {"operation": "discover", "project": "lab"},
            self.e.owner
            | {
                "operation": "agent",
                "project": "lab",
                "agent": "a_" + "a" * 32,
                "task": "t_" + "1" * 32,
            },
        ]:
            with self.assertRaises(Problem):
                self.e.call(who | packet)
        for update in [
            {"read": False},
            {"allow": False},
            {"mode": "subset"},
            {"filters": {"year": 2020}},
            {},
        ]:

            def cb(x, update=update):
                a = self.e.auth(x)
                a.pop("read")
                return a | update if not update else a | {"read": True} | update

            with self.assertRaises(Problem):
                self.e.call(self.e.owner | packet, cb)
        self.e.db.execute("DROP TABLE paper_issues")
        with self.assertRaisesRegex(Problem, "unavailable"):
            self.e.call(self.e.owner | packet)

    def test_large_journal(self):
        import time
        from unittest.mock import patch

        from powerlit_mcp.catalog import reader

        db = self.e.db
        self.e.send(
            [
                self.e.record(
                    digest(str(n).encode()), self.e.ver, "load " * 10000 + "power balance"
                )
                | {"volume": "30", "issue": "1"}
                for n in range(100)
            ]
        )
        with db:
            db.executemany(
                "INSERT INTO papers VALUES(?, '', 'metadata_only', '', '', 'Journal',2025,'','',NULL)",
                ((f"{n:064x}",) for n in range(30000)),
            )
            db.execute(
                "UPDATE paper_issues SET volume='29',issue='1' WHERE volume IS NULL OR volume=''"
            )
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT pid,volume,issue FROM paper_issues WHERE venue=? COLLATE NOCASE ORDER BY pid",
            ("Journal",),
        ).fetchall()
        self.assertTrue(any("COVERING INDEX issue_lookup" in row[3] for row in plan))
        start = time.monotonic()
        with patch.object(reader, "unpack", wraps=reader.unpack) as read:
            out = self.stats(issue="1")
            self.assertEqual(read.call_count, 100)
        self.assertEqual(out["matched"], 100)
        elapsed = time.monotonic() - start
        print(f"30002 unrelated, 100 readable: {elapsed:.3f}s")
        self.assertLess(elapsed, 12)

    def test_timeout_does_not_return_partial_counts(self):
        from unittest.mock import patch

        query = {"volume": "30", "journal": "Journal", "query": "absent"}
        self.e.send([self.e.record(self.e.pid, self.e.ver, "absent") | {"volume": "30"}])
        with (
            patch("powerlit_mcp.catalog.reader.time.monotonic", side_effect=[0, 0, 0, 0, 8]),
            self.assertRaisesRegex(Problem, "statistics_timeout"),
        ):
            self.e.engine.issue_phrase(self.e.db, query, {"withdrawn": [], "grants": {}}, 7)

    def test_example_limit(self):
        def invalid(packet):
            reply = self.query(packet)
            reply["items"] = [{}, {}]
            reply["counts"].update(indexed=2, readable=2, matched=2)
            return reply

        with self.assertRaisesRegex(ValueError, "invalid_evidence"):
            m.call(
                "search",
                {
                    "field": "issue_phrase",
                    "query": "abc",
                    "journal": "Journal",
                    "volume": "30",
                    "limit": 1,
                },
                invalid,
            )

    def test_empty(self):
        self.assertEqual(self.ask("search", query="unusedphrase")["results"], [])

    def test_input_constraints(self):
        for n, a in [
            ("search", {"query": "ok", "subject": "someone"}),
            ("fetch", {"id": "https://example.org"}),
            ("submit", {}),
            ("context", {"id": self.e.pid + "." + self.e.ver}),
            ("library_status", {"task": "any"}),
            ("search", {"query": "ok", "limit": True}),
            ("search", {"query": "ok", "limit": 90}),
        ]:
            with self.assertRaises(ValueError):
                self.ask(n, **a)
        self.assertFalse(self.calls)

    def test_integrity(self):
        ref = self.ask("search", query="power balance")["results"][0]["id"]
        for key, value in [
            ("text", "other"),
            ("paper_id", "a" * 64),
            ("version", "f" * 64),
            ("project", "alpha"),
            ("kind", "analysis"),
            ("text_sha256", "0" * 64),
            ("char_range", [0, 1]),
        ]:

            def bad(q, key=key, value=value):
                result = self.query(q)
                result["items"][0][key] = value
                return result

            with self.assertRaises(ValueError):
                m.call("fetch", {"id": ref}, bad)

    def test_scope_change(self):
        def stale(q):
            row = self.query(q)
            if q["tool"] == "search":
                row["source_rev"] = "f" * 64
            return row

        with self.assertRaisesRegex(ValueError, "stale"):
            m.call("search", {"query": "power balance"}, stale)

    def test_unavailable_version(self):
        ref = self.ask("search", query="中文证据")["results"][0]["id"]
        self.e.send([self.e.record(self.e.pid, digest(b"v2"), "replacement")])
        with self.assertRaises(check_catalog.Problem):
            self.ask("fetch", id=ref)

    def test_metadata_only(self):
        self.e.send(
            [self.e.record(self.e.pid, "", "") | {"availability": "metadata_only", "content": ""}]
        )
        x = self.ask("search", query=self.e.pid, field="metadata")["results"][0]
        self.assertFalse(x["readable"])
        with self.assertRaisesRegex(ValueError, "metadata_only"):
            self.ask("fetch", id=x["id"])

    def test_base_is_host_configuration(self):
        for invalid in ("http://localhost/", "file:///paper", "https://reader.example.org/p?q=1/"):
            with self.assertRaises(ValueError):
                m.Options(paper_base=invalid)
        opts = m.Options(paper_base="https://reader.example.org/paper/")
        item = m.call("search", {"query": "Power balance"}, self.query, options=opts)["results"][0]
        assert item["url"] == opts.paper_base + self.e.pid
        with self.assertRaises(ValueError):
            self.ask("search", query="test", paper_base=opts.paper_base)

    def test_citation_binding(self):
        e = self.e
        revision = ["start"]

        def scope():
            return revision[0]

        a, b = ReadingRound(self.query, scope), ReadingRound(self.query, scope)
        refs = []
        for pid in (e.pid, e.peer):
            result = a.read("fetch", {"id": f"{pid}.{e.ver}.2"})
            refs.append({"id": result["id"], "receipt": result["receipt"]})
        self.assertEqual(len(a.recheck(refs)), 2)
        self.assertNotEqual(refs[0]["id"], refs[1]["id"])
        with self.assertRaisesRegex(ValueError, "unknown_citation"):
            b.recheck(refs)
        with self.assertRaisesRegex(ValueError, "unknown_citation"):
            a.recheck([dict(refs[0], receipt=refs[1]["receipt"])])
        with self.assertRaisesRegex(ValueError, "unknown_citation"):
            a.recheck([refs[0]] * 2)
        e.send([e.record(digest(b"unrelated"), e.ver, "Unrelated")])
        self.assertEqual(len(a.recheck(refs)), 2)
        e.set_policy("owner-only")
        with self.assertRaisesRegex(ValueError, "citation_changed"):
            a.recheck(refs)
        revision[0] = "next"
        with self.assertRaisesRegex(ValueError, "inactive_round"):
            a.read("library_status", {})

    def test_context_only_records_actual_neighbors(self):
        a = ReadingRound(self.query, lambda: "round")
        base = self.e.pid + "." + self.e.ver
        result = a.read("context", {"id": base + ".2", "radius": 1})
        valid = [{"id": v["id"], "receipt": result["receipt"]} for v in result["items"]]
        assert len(a.recheck(valid)) == 3
        r = a.read("evidence", {"id": base, "query": "Flow"})
        for bad in [
            {"id": base + ".4", "receipt": result["receipt"]},
            {"id": r["items"][0]["id"], "receipt": r["receipt"]},
        ]:
            with self.assertRaisesRegex(ValueError, "unknown_citation"):
                a.recheck([bad])

    def test_inflight_revocation_blocks_delivery(self):
        rev = ["active"]

        def interrupted(packet):
            res = self.query(packet)
            rev[0] = None
            return res

        run = ReadingRound(interrupted, lambda: rev[0])
        with self.assertRaisesRegex(ValueError, "inactive_round"):
            run.read("fetch", {"id": self.e.pid + "." + self.e.ver + ".2"})
        assert not run._proofs

    def test_author_supplement(self):
        e = self.e
        record = self.query({"tool": "catalog.describe", "paper_id": e.pid, "version": e.ver})[
            "items"
        ][0]
        path = e.root / "names.db"
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE names(pid,version,sig,authors)")
            db.execute(
                "INSERT INTO names VALUES(?,?,?,?)",
                (e.pid, e.ver, bylines.signature(record), "作者甲, Demo Writer"),
            )

        def empty(packet):
            data = self.query(packet)
            for row in data["items"]:
                row["authors"] = ", , "
            return data

        def deny(packet):
            if packet["tool"] == "catalog.describe":
                return {"ok": False, "error": "denied"}
            return empty(packet)

        options = m.Options(authors=path)
        for term in ("作者甲", "author:Demo Writer", "作者：作者甲"):
            args = {"query": term, "field": "metadata"}
            result = m.call("search", args, empty, options=options)
            assert result["results"][0]["authors"] == "作者甲, Demo Writer"
            assert result["results"][0]["match_field"] == "author"
            assert m.call("search", args, deny, options=options)["results"] == []
            assert m.call("search", args, empty)["results"] == []
        assert m.call("search", {"query": "作者甲"}, empty, options=options)["results"] == []
        for key in ("version", "title", "doi", "year", "paper_id"):
            assert bylines.display(record | {"authors": ", ", key: "changed"}, path) == ""
        assert bylines.display(record, path) == "Demo"
        assert bylines.display(record | {"authors": ""}, e.root / "absent") == ""

    def test_legacy_projection(self):
        labels = json.dumps([{"given": "A", "family": "Smith"}, {"literal": "作者乙"}])
        before = {"title": "Sample", "authors": ", "}
        now = before | {"authors": prepare.normalize_people(labels)}
        old = {"sig": digest(canonical([before, "a"]))}
        version = digest(canonical([now, "a"]))
        assert prepare._unchanged(old, version, now, labels, "a")
        assert not prepare._unchanged(old, version, now, labels, "b")
        old["byline_sig"] = version
        assert not prepare._unchanged(old, digest(b"updated"), now, labels, "a")

    def test_names(self):
        for data, expected in [
            ([{"given": "A", "family": "Smith"}, {"literal": "作者甲"}], "A Smith, 作者甲"),
            ([{"name": "Author"}, "Second"], "Author, Second"),
            ([{"literal": "name@example.invalid"}], ""),
            (["first", {}], ""),
            ([" /// "], ""),
            (["name" * 800], ""),
            ({"other": True}, ""),
        ]:
            assert prepare.normalize_people(json.dumps(data)) == expected
        assert prepare.normalize_people("invalid") == ""

    def test_supplement_build(self):
        e = self.e
        snap = e.root / "snapshot.db"
        with contextlib.closing(sqlite3.connect(snap)) as db, db:
            db.execute(
                "create table papers(dedupe_key,title,authors_json,source_title,year,doi,parsed_json_path)"
            )
            db.execute(
                "insert into papers values('key','Sample',?,'Journal',2025,'',null)",
                (json.dumps([{"literal": "作者甲"}]),),
            )
        index = e.root / "sample.json"
        manifest = {
            "db": prepare.checksum(snap),
            "ids": {digest(b"key"): e.pid},
            "catalog": {e.pid: {"version": e.ver}},
        }
        index.write_bytes(canonical(manifest))
        target = e.root / "publications.db"
        assert bylines.build(snap, index, target)["bylines"] == 1
        with contextlib.closing(sqlite3.connect(target)) as c:
            assert c.execute("select authors from names").fetchone() == ("作者甲",)
        with self.assertRaises(ValueError):
            bylines.build(snap, index, target)
        index.write_bytes(canonical(manifest | {"db": digest(b"different")}))
        with self.assertRaises(ValueError):
            bylines.build(snap, index, e.root / "other.db")
        assert not (e.root / "other.db").exists()
