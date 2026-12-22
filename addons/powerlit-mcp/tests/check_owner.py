"""Synthetic integration with the same read-only engine. No network or real people."""

import contextlib
import json
import sqlite3
import unittest

import check_catalog

from powerlit_mcp.catalog import bylines, prepare
from powerlit_mcp.catalog import owner as m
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
        self.assertEqual(len(ts), 6)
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
