"""M14: two projects, versioned grants and simulated students. All data is synthetic."""

import json
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import check_catalog as fixtures

from powerlit_mcp.catalog import reader
from powerlit_mcp.catalog.policy import batch
from powerlit_mcp.catalog.survey import licence_hints, summary
from powerlit_mcp.source import digest


class Pilot(unittest.TestCase):
    def setUp(self):
        x = self.x = fixtures.Exercise()
        x.setUp()
        self.addCleanup(x.doCleanups)
        self.discover = dict(x.student, operation="discover", tool="catalog.search")
        self.every = {"venue": "", "year_from": 0, "year_to": 0, "query": ""}
        self.rules = [self.every]
        self.rec = dict(
            x.owner,
            operation="collection",
            tool="catalog.search",
            project="alpha",
            collection_id="s_" + "d" * 32,
        )
        self.ai = dict(
            x.student,
            agent="a_" + "a" * 32,
            task="t_" + "b" * 32,
            operation="agent",
            tool="fetch",
            paper_id=x.pid,
            version=x.ver,
            part=2,
        )
        self.db = x.root / "library.sqlite"

    def discovery(self, q):
        return self.x.auth(q) | {"mode": "all", "allow": True, "filters": self.rules}

    def change(self, pid, action="approve-read"):
        return {
            "paper_id": pid,
            "version": self.x.ver,
            "action": action,
            "reason": "Synthetic release",
            "until": int(time.time()) + 300,
        }

    def apply(self, rows):
        a = batch(self.x.policy, self.db, rows)
        assert not a["applied"]
        return batch(self.x.policy, self.db, rows, expected=a["preview"])

    def test_discovery_is_only_metadata(self):
        x = self.x
        x.set_policy("approve-ai")
        out = x.call(self.discover, self.discovery)
        self.assertGreater(out["published_at"], 0)
        self.assertEqual(len(out["items"]), 2)
        for item in out["items"]:
            self.assertNotIn("text", item)
            self.assertIsNone(item["first_part"])
            caps = item["capabilities"]
            self.assertFalse(any(caps[k] for k in ("read", "grant_agent", "grant_read")))
            self.assertEqual(caps["eligible_agent"], item["paper_id"] == x.pid)
        for change in (
            {"field": "fulltext", "query": "first"},
            {"project": ""},
            {"agent": self.ai["agent"]},
            {"tool": "fetch", "part": 2},
            {"tool": "catalog.describe_many", "papers": []},
        ):
            with self.assertRaises(reader.Problem):
                x.call(self.discover | change, self.discovery)
        with self.assertRaises(reader.Problem):
            x.call(self.discover, x.auth)

    def test_discovery_describe_and_hide(self):
        x = self.x
        q = self.discover | {"tool": "catalog.describe", "paper_id": x.pid, "version": x.ver}
        self.assertFalse(x.call(q, self.discovery)["items"][0]["capabilities"]["read"])
        self.apply([self.change(x.pid, "hide-metadata")])
        self.assertEqual(
            [r["paper_id"] for r in x.call(self.discover, self.discovery)["items"]], [x.peer]
        )
        with self.assertRaises(reader.Problem):
            x.call(q, self.discovery)
        self.assertTrue(x.read(x.owner)["text"])
        self.apply([self.change(x.pid, "restore-metadata")])
        self.assertFalse(x.call(q, self.discovery)["items"][0]["capabilities"]["eligible_read"])

    def test_unparsed_metadata_can_be_hidden_and_cannot_be_shared_as_text(self):
        x = self.x
        row = x.record(x.pid, "", "") | {"availability": "metadata_only", "content": ""}
        x.send([row])
        with self.assertRaises(ValueError):
            self.apply([self.change(x.pid) | {"version": ""}])
        self.apply([self.change(x.pid, "hide-metadata") | {"version": ""}])
        self.assertEqual(len(x.call(self.discover, self.discovery)["items"]), 1)

    def test_survey_does_not_grant_from_a_link(self):
        x = self.x
        meta = x.root / "metadata.sqlite"
        with closing(sqlite3.connect(meta)) as db, db:
            db.execute("CREATE TABLE papers(raw_json)")
            db.executemany(
                "INSERT INTO papers VALUES(?)",
                [
                    (
                        json.dumps(
                            {"license": [{"URL": "https://creativecommons.org/licenses/by/4.0/"}]}
                        ),
                    ),
                    (json.dumps({"license": "https://example.org/creativecommons.org"}),),
                    ("invalid",),
                ],
            )
        before = x.policy.read_bytes()
        self.assertEqual(
            licence_hints(meta),
            {
                "records": 3,
                "has_license_field": 2,
                "cc_link": 1,
                "unreadable": 1,
            },
        )
        self.assertEqual(summary(self.db, x.policy)["counts"]["eligible_read"], 0)
        self.assertEqual(x.policy.read_bytes(), before)
        self.apply([self.change(x.peer, "approve-ai"), self.change(x.pid, "approve-read")])
        result = summary(self.db, x.policy)["counts"]
        self.assertEqual(result["eligible_read"], 2)
        self.assertEqual(result["eligible_agent"], 1)
        x.set_policy("withdraw")
        self.assertEqual(summary(self.db, x.policy)["counts"]["discoverable"], 1)

    def test_revalidation_on_discovery(self):
        x = self.x
        cursor = x.call(self.discover | {"limit": 1}, self.discovery)["next_cursor"]
        with self.assertRaises(reader.Problem):
            x.call(self.discover | {"cursor": cursor, "project": "beta"}, self.discovery)
        n = []

        def flip(q):
            n.append(q)
            return self.discovery(q) | {"ok": len(n) == 1}

        with self.assertRaises(reader.Problem):
            x.call(self.discover, flip)
        self.assertEqual(len(n), 2)

    def test_batch_order_and_grants(self):
        x = self.x
        papers = [{"paper_id": k, "version": x.ver} for k in (x.peer, x.pid)]
        q = x.owner | {"tool": "catalog.describe_many", "papers": papers}
        calls = []

        def approve(r):
            calls.append(r)
            return x.auth(r)

        items = x.call(q, approve)["items"]
        self.assertEqual(len(calls), 2)
        self.assertEqual([r["paper_id"] for r in items], [x.peer, x.pid])
        self.assertFalse(any("text" in i for i in items))
        for change in (
            {"papers": papers * 2},
            {"papers": []},
            {"papers": [papers[1], papers[0] | {"version": ""}]},
            {"subject": x.student["subject"], "project": "alpha"},
        ):
            with self.assertRaises(reader.Problem):
                x.call(q | change)

    def test_collection_requires_named_owner_and_approved_source(self):
        x = self.x
        self.assertFalse(x.call(self.rec, self.discovery)["items"])
        self.apply([self.change(x.pid)])
        self.rules = [
            {"venue": "journal", "year_from": 2021, "year_to": 2025, "query": "Synthetic power"}
        ]
        q = self.rec | {"field": "fulltext", "query": "first"}
        (row,) = x.call(q, self.discovery)["items"]
        self.assertEqual(row["paper_id"], x.pid)
        self.assertTrue(row["capabilities"]["eligible_read"])
        self.assertFalse(row["capabilities"]["read"])
        self.rules = [self.every | {"year_from": 2026}]
        self.assertFalse(x.call(q, self.discovery)["items"])
        for change in (
            {"collection_id": ""},
            {"subject": x.student["subject"]},
            {"tool": "catalog.describe", "paper_id": x.pid},
        ):
            with self.assertRaises(reader.Problem):
                x.call(self.rec | change, self.discovery)

    def test_collection_scope_change_and_pagination(self):
        x = self.x
        self.apply([self.change(k) for k in (x.peer, x.pid)])
        cursor = x.call(self.rec | {"limit": 1}, self.discovery)["next_cursor"]
        with self.assertRaises(reader.Problem):
            x.call(self.rec | {"cursor": cursor, "collection_id": "s_" + "8" * 32}, self.discovery)
        self.rules = [self.every | {"venue": "Journal"}]
        with self.assertRaises(reader.Problem):
            x.call(self.rec | {"cursor": cursor}, self.discovery)
        for invalid in (
            [],
            [{}],
            [self.every | {"year_from": True}],
            [self.every | {"query": " "}],
        ):
            self.rules = invalid
            with self.assertRaises(reader.Problem):
                x.call(self.rec, self.discovery)

    def test_dynamic_collection_version_and_new_addition(self):
        x = self.x
        self.apply([self.change(x.pid)])
        self.assertEqual(len(x.call(self.rec, self.discovery)["items"]), 1)
        self.apply([self.change(x.peer)])
        self.assertEqual(len(x.call(self.rec, self.discovery)["items"]), 2)
        x.send([x.record(x.pid, digest(b"new"), "new text")])
        self.assertEqual(
            [i["paper_id"] for i in x.call(self.rec, self.discovery)["items"]], [x.peer]
        )

    def test_restricted_ai_no_context_or_search(self):
        x = self.x
        x.set_policy("approve-ai")

        def cb(q):
            return x.auth(q) | {"allowed_parts": [2]}

        self.assertEqual(x.call(self.ai, cb)["items"][0]["text"], "test first")
        for change in ({"part": 3}, {"tool": "context"}, {"tool": "search", "query": "test"}):
            with self.assertRaises(reader.Problem):
                x.call(self.ai | change, cb)
        parts = iter(([2], [3]))
        with self.assertRaises(reader.Problem):
            x.call(self.ai, lambda q: x.auth(q) | {"allowed_parts": next(parts)})
        x.set_policy("approve-read")
        with self.assertRaises(reader.Problem):
            x.call(self.ai, cb)
        self.assertTrue(x.read(x.student))

    def test_warm_cache_still_obeys_grants_and_log(self):
        x = self.x
        x.set_policy("approve-ai")
        logs = []
        with patch.object(reader, "parsed", wraps=reader.parsed) as parser:
            first = json.loads(x.engine.handle(self.ai, x.auth, logs.append))
            other = json.loads(x.engine.handle(self.ai, x.auth, logs.append))
            self.assertEqual(parser.call_count, 1)
        self.assertNotEqual(first["receipt"], other["receipt"])
        self.assertEqual([r["receipt"] for r in logs], [first["receipt"], other["receipt"]])
        self.assertTrue(all("test first" not in json.dumps(r) for r in logs))
        x.set_policy("withdraw")
        with self.assertRaises(reader.Problem):
            x.call(self.ai)

    def test_concurrent_proofs_and_rank_stable(self):
        x = self.x
        x.set_policy("approve-ai")
        q = self.ai | {"tool": "search", "query": "test first"}
        q.pop("part")

        def read(i):
            return x.call(q | {"query": "储能" if i % 2 else "test first"})

        with ThreadPoolExecutor(5) as pool:
            rows = list(pool.map(read, range(30)))
        self.assertEqual(len({r["receipt"] for r in rows}), 30)
        self.assertEqual([r["items"][0]["part"] for r in rows], [2, 3] * 15)

    def test_material_rebuilt_when_same_id_different_object(self):
        x = self.x
        a = x.read(x.owner)
        x.send([x.record(x.pid, x.ver, "new rendering")])
        b = x.read(x.owner)
        self.assertNotEqual(a["text_sha256"], b["text_sha256"])

    def test_transactional_preview_version_conflict(self):
        x = self.x
        initial = x.policy.read_bytes()
        rows = [self.change(x.pid), self.change(x.peer, "approve-ai")]
        preview = batch(x.policy, self.db, rows)
        self.assertEqual(x.policy.read_bytes(), initial)
        for wrong in (rows[::-1], rows * 2, [rows[0], self.change(digest(b"missing"))]):
            with self.assertRaises(ValueError):
                batch(x.policy, self.db, wrong, expected=preview["preview"])
        self.assertEqual(x.policy.read_bytes(), initial)
        x.send([x.record(x.peer, x.ver, "new rendering")])
        with self.assertRaises(ValueError):
            batch(x.policy, self.db, rows, expected=preview["preview"])
        self.assertEqual(x.policy.read_bytes(), initial)
        self.assertTrue(self.apply(rows)["applied"])
        with self.assertRaises(ValueError):
            batch(x.policy, self.db, rows, expected=preview["preview"])

    def test_source_expiry_during_call(self):
        x = self.x
        x.set_policy("approve-ai")
        count = []

        def expire(q):
            count.append(True)
            if len(count) == 2:
                doc = json.loads(x.policy.read_bytes())
                for g in doc["grants"].values():
                    g["until"] = int(time.time()) - 1
                x.policy.write_text(json.dumps(doc))
            return x.auth(q)

        with self.assertRaises(reader.Problem):
            x.call(self.ai, expire)
        self.assertFalse(x.call(self.rec, self.discovery)["items"])

    def test_same_policy_bytes_expire_while_cached(self):
        x = self.x
        x.set_policy("approve-ai")
        self.assertEqual(x.call(self.ai)["items"][0]["part"], 2)
        with (
            patch.object(time, "time", return_value=time.time() + 301),
            self.assertRaises(reader.Problem),
        ):
            x.call(self.ai)

    def test_paged_scope_requires_live_revision_and_explicit_opt_in(self):
        x = self.x
        q = x.student | {"tool": "catalog.search"}
        seen = []
        ttl = 15
        expires = int(time.time()) + 120

        def auth(packet):
            seen.append(packet["cursor"])
            second = packet["cursor"] == "more"
            return x.auth(packet) | {
                "scope_cache_seconds": ttl,
                "expires_at": expires,
                "next_cursor": "" if second else "more",
                "papers": []
                if second and x.rev == "removed"
                else [{"paper_id": x.peer if second else x.pid, "version": x.ver, "read": True}],
            }

        self.assertEqual(len(x.call(q, auth)["items"]), 2)
        self.assertEqual(seen, ["", "more", ""])
        seen.clear()
        self.assertEqual(len(x.call(q, auth)["items"]), 2)
        self.assertEqual(seen, ["", ""])
        expires -= 1
        seen.clear()
        x.call(q, auth)
        self.assertIn("more", seen)
        for change in ({"papers": []}, {"expires_at": expires + 1}, {"scope_cache_seconds": 0}):
            seen.clear()

            def edited(packet, update=change):
                snapshot = auth(packet)
                return snapshot if len(seen) == 1 else snapshot | update

            with self.assertRaises(reader.Problem):
                x.call(q, edited)
        seen.clear()
        x.call(q | {"project": "other"}, auth)
        self.assertIn("more", seen)
        seen.clear()
        x.call(q | {"subject": "u_" + "b" * 32}, auth)
        self.assertIn("more", seen)
        seen.clear()
        self.assertEqual(len(x.call(q, auth)["items"]), 2)
        self.assertEqual(seen, ["", ""])
        seen.clear()
        with patch.object(time, "time", return_value=time.time() + 16):
            x.call(q, auth)
        self.assertIn("more", seen)
        x.rev = "removed"
        self.assertEqual([r["paper_id"] for r in x.call(q, auth)["items"]], [x.pid])
        ttl = 0
        for _ in range(2):
            seen.clear()
            x.call(q, auth)
            self.assertEqual(seen, ["", "more", ""])

    def test_dense_scope_and_read_ceiling_before_page_limit(self):
        x = self.x
        self.apply([self.change(x.pid), self.change(x.peer)])
        entries = [
            {"paper_id": k, "version": x.ver, "read": k == x.pid}
            for k in [x.pid, x.peer] + [digest(str(i).encode()) for i in range(1100)]
        ]

        def page(packet):
            offset = int(packet["cursor"] or 0)
            return x.auth(packet) | {
                "papers": entries[offset : offset + 128],
                "next_cursor": str(offset + 128) if offset + 128 < len(entries) else "",
            }

        q = x.student | {"tool": "catalog.search", "field": "fulltext", "query": "test", "limit": 1}
        first = x.call(q, page)
        self.assertEqual([r["paper_id"] for r in first["items"]], [x.pid])
        self.assertFalse(first["next_cursor"])
        x.set_policy("owner-only")
        self.assertFalse(x.call(q, page)["items"])
        self.assertEqual(len(x.call(x.student | {"tool": "catalog.search"}, page)["items"]), 2)

    def test_dense_first_page_requires_an_authorized_lookahead(self):
        x = self.x
        self.apply([self.change(x.pid), self.change(x.peer)])
        ids = sorted((x.pid, x.peer))
        initial = [
            {"paper_id": digest(str(i).encode()), "version": x.ver, "read": True}
            for i in range(128)
        ]
        calls = []

        def callback(q):
            calls.append(q)
            current = ids if x.rev == "a" else ids[:1]
            papers = [{"paper_id": pid, "version": x.ver, "read": True} for pid in current]
            return x.auth(q) | {
                "expires_at": 0,
                "scope_cache_seconds": 15,
                "allow": q["paper_id"] in current,
                "papers": papers if q["cursor"] else initial,
                "next_cursor": "" if q["cursor"] else "next",
            }

        q = x.student | {"tool": "catalog.search", "limit": 1, "query": "test", "field": "fulltext"}
        first = x.call(q, callback)
        self.assertEqual(first["items"][0]["paper_id"], ids[0])
        self.assertEqual(len(calls), 4)
        calls.clear()
        self.assertEqual(x.call(q, callback)["next_cursor"], first["next_cursor"])
        self.assertEqual(len(calls), 2)
        next_page = x.call(q | {"cursor": first["next_cursor"]}, callback)
        self.assertEqual(next_page["items"][0]["paper_id"], ids[1])
        x.rev = "b"
        calls.clear()
        result = x.call(q, callback)
        self.assertTrue(any(r["cursor"] == "next" for r in calls))
        self.assertEqual(result["next_cursor"], "")
        self.assertEqual([r["paper_id"] for r in result["items"]], ids[:1])
        with self.assertRaises(reader.Problem):
            x.call(q | {"cursor": first["next_cursor"]}, callback)
