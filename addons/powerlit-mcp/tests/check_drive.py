"""No live Drive, PowerLit or remote server. One independent temporary library per test."""

import contextlib
import hashlib
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from powerlit_mcp.catalog import drive as w
from powerlit_mcp.catalog import inventory


class InventoryLaunch(unittest.TestCase):
    def test_silent_query(self):
        with (
            patch.object(inventory.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
            patch.object(inventory.subprocess, "Popen") as run,
        ):
            child = run.return_value.__enter__.return_value
            child.returncode = 0
            child.communicate.return_value = (b"[]", b"")
            self.assertEqual(inventory.call_json("rclone", ["backend", "query"]), [])
            self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)
            self.assertEqual(run.call_args.kwargs["stdin"], inventory.subprocess.DEVNULL)


class Cloud:
    def __init__(self, root):
        self.root = root
        self.writes = []
        self.fail = None

    def info(self, k):
        p = self.root / k
        if not p.is_file():
            return None
        return {
            "id": hashlib.sha256(k.encode()).hexdigest(),
            "md5": w.digest(p),
            "bytes": p.stat().st_size,
            "sha": w.digest(p, "sha256"),
        }

    def write(self, src, k, before):
        assert self.info(k) == before
        target = self.root / k
        target.parent.mkdir(exist_ok=True, parents=True)
        self.writes.append(k)
        shutil.copyfile(src, target)
        if self.fail == k:
            raise RuntimeError("ack_lost")

    def get(self, k, dest):
        shutil.copyfile(self.root / k, dest)

    def full(self):
        return [
            x if x["directory"] else {"path": x["path"], **self.info(x["path"]), "directory": False}
            for x in w.local_inventory(self.root, False)
        ]


class Cases(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve() / "source"
        self.state = self.root.parent / "state"
        self.state.mkdir()
        self.db = self.root / w.DB
        self.db.parent.mkdir(parents=True)
        self.addrow(1)
        self.cloud = Cloud(self.root.parent / "drive")
        shutil.copytree(self.root, self.cloud.root)
        w.bootstrap(self.root, self.state, "test", w.local_inventory(self.root), self.cloud.full())

    def addrow(self, i):
        k = f"literature/json/x{i}.json"
        f = self.root / k
        f.parent.mkdir(exist_ok=True, parents=True)
        w.save(f, {"doi": "10.0000/test", "content": "测试" + str(i)})
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute(
                "create table if not exists papers(dedupe_key text,parsed_json_path text,local_pdf_path text,analysis_json_path text,paper_card_json_path text)"
            )
            c.execute("insert into papers values (?,?,null,null,null)", (str(i), k))
        return k

    def runonce(self, apply=True, **kw):
        return w.cycle(self.root, self.state, self.cloud, "test", apply, settle=0, **kw)

    def test_unchanged(self):
        self.assertEqual(self.runonce()["upload"], 0)
        self.assertEqual(self.cloud.writes, [])

    def test_clean_audit_does_not_republish(self):
        checkpoint = self.state / "baseline.json"
        before = w.load(checkpoint)
        before.update(audit=0, changed="2020-01-01T00:00:00+00:00")
        w.save_state(self.state, before)
        result = self.runonce()
        after = w.load(checkpoint)
        self.assertGreater(after["audit"], 0)
        self.assertEqual(after["changed"], before["changed"])
        self.assertEqual(result["last_published"], before["changed"])
        self.assertNotIn("audit", self.runonce())
        self.assertFalse(self.cloud.writes)

    def test_noop_keeps_relay_cache_but_json_edit_invalidates_it(self):
        from powerlit_mcp.catalog import relay

        mirror = self.state.parent / "mirror"
        mirror.mkdir()
        mark = self.runonce()
        w.save(
            mirror / "latest-relay.json",
            {
                "ok": True,
                "schema": relay.PROJECTION_SCHEMA,
                "drive_checkpoint": mark["db_sha256"],
                "drive_changed": mark["last_published"],
                "remote_checked": time.time(),
            },
        )
        w.save(self.state / "latest.json", self.runonce(audit=True))
        with (
            patch.object(
                relay, "project", side_effect=RuntimeError("projection requested")
            ) as build,
            patch.object(relay, "publish") as send,
        ):
            result = relay.cycle(self.root, self.state, mirror, Path("unused"), "unused")
            self.assertTrue(result["noop"])
            build.assert_not_called()
            w.save(self.root / "literature/json/x1.json", {"content": "new evidence"})
            w.save(self.state / "latest.json", self.runonce())
            with self.assertRaisesRegex(RuntimeError, "projection requested"):
                relay.cycle(self.root, self.state, mirror, Path("unused"), "unused")
            build.assert_called_once()
            send.assert_not_called()

    def test_filtered_inventory_equals_complete_inventory(self):
        for name in (
            "literature/reference/电网/2024/a.PDF",
            "literature/json/电网/2024/a.JSON",
            "literature/reports/unused.json",
            "incoming_pdf/incoming.pdf",
            "literature/json/other.txt",
            "literature/json-extra/x.json",
        ):
            f = self.root / name
            f.parent.mkdir(exist_ok=True, parents=True)
            f.write_bytes(b"test")

        def selected_rows(rows):
            return {r["path"]: r for r in rows if not r["directory"] and w.selected(r["path"])}

        expected = selected_rows(w.local_inventory(self.root, False))
        self.assertEqual(len(expected), 4)
        scan = os.scandir

        def guard(base):
            self.assertNotIn(Path(base).name, {"reports", "incoming_pdf", "json-extra"})
            return scan(base)

        # Intercept only inventory calls. On POSIX shutil also calls
        # os.scandir with a file descriptor when cleaning temporary folders.
        with patch.object(inventory, "os", wraps=os) as fs:
            fs.scandir.side_effect = guard
            actual = w.local_inventory(self.root, False, descend=w._managed_directory)
            self.assertEqual(selected_rows(actual), expected)
            self.assertEqual(self.runonce()["unregistered_skipped"], 2)

    def test_mismatched_cloud_after_checkpoint_still_held(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("pragma journal_mode=wal")
            self.addrow(2)
            self.runonce()
            c.execute("pragma wal_checkpoint(TRUNCATE)")
        self.cloud.writes.clear()
        baseline = (self.state / "baseline.json").read_bytes()
        (self.cloud.root / w.DB).write_bytes(b"independent version")
        with self.assertRaisesRegex(ValueError, "database_conflict"):
            self.runonce()
        self.assertEqual((self.state / "baseline.json").read_bytes(), baseline)
        self.assertFalse(self.cloud.writes)

    def test_metadata_only_touch_then_real_edit(self):
        key = "literature/json/x1.json"
        f = self.root / key
        before = w.load(self.state / "baseline.json")["changed"]
        os.utime(f, (1000000000, 1000000000))
        with patch.object(w, "utc", return_value="2025-05-01T00:00:00+00:00"):
            first = self.runonce()
            self.assertEqual(first["last_published"], before)
            self.assertEqual(first["adopted"], 1)
            self.assertFalse(self.cloud.writes)
            self.assertEqual(self.runonce()["files_changed"], 0)
            w.save(f, {"content": "another edition"})
            self.assertNotEqual(self.runonce()["last_published"], before)
            self.assertEqual(self.cloud.writes, [key])

    def test_acknowledged_wal_checkpoint(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("pragma journal_mode=wal")
            c.execute("create table earlier_revision(i integer)")
            c.execute("create index ix_revision on earlier_revision(i)")
            self.addrow(2)
            published = self.runonce()
            self.assertEqual(published["upload"], 2)
            c.execute("pragma wal_checkpoint(TRUNCATE)")
        self.cloud.writes.clear()
        backups = set((self.state / "backups").iterdir())
        for step, audit in enumerate((False, True, False, True)):
            if step == 2:
                os.utime(self.db, (1000000010, 1000000010))
            r = self.runonce(audit=audit)
            self.assertEqual(r["upload"], 0)
            self.assertEqual(r["last_published"], published["last_published"])
            self.assertEqual(r["db_sha256"], published["db_sha256"])
        self.assertFalse(self.cloud.writes)
        self.assertEqual(backups, set((self.state / "backups").iterdir()))
        self.addrow(3)
        self.assertEqual(self.runonce()["upload"], 2)
        self.assertEqual(len(w.dbrefs(self.cloud.root / w.DB)[1]), 3)

    def test_same_row_count_after_wal_still_publishes_real_change(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("pragma journal_mode=wal")
            c.execute("create table notes(note text)")
            c.execute("insert into notes values ('before')")
            c.commit()
            before = self.runonce()
            c.execute("pragma wal_checkpoint(TRUNCATE)")
        self.cloud.writes.clear()
        self.assertEqual(self.runonce()["upload"], 0)
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("update notes set note='edited'")
        after = self.runonce()
        self.assertEqual(self.cloud.writes, [w.DB])
        self.assertNotEqual(after["last_published"], before["last_published"])
        self.assertNotEqual(after["db_sha256"], before["db_sha256"])
        with contextlib.closing(sqlite3.connect(self.cloud.root / w.DB)) as cloud:
            self.assertEqual(cloud.execute("select note from notes").fetchone()[0], "edited")

    def test_edit_between_wal_checkpoint_and_next_cycle(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("pragma journal_mode=wal")
            self.addrow(2)
            self.runonce()
            c.execute("pragma wal_checkpoint(TRUNCATE)")
        self.cloud.writes.clear()
        self.addrow(3)
        result = self.runonce()
        self.assertEqual(self.cloud.writes, ["literature/json/x3.json", w.DB])
        self.assertEqual(result["rows"], 3)

    def test_malformed_baseline_held_before_cloud_lookup(self):
        path = self.state / "baseline.json"
        baseline = w.load(path)
        for doc in (
            {},
            [],
            {k: v for k, v in baseline.items() if k != "files"},
            {**baseline, "files": {w.DB: []}},
        ):
            w.save(path, doc)
            with patch.object(self.cloud, "info") as read, self.assertRaises(ValueError):
                self.runonce()
            read.assert_not_called()
            self.assertEqual(w.load(path), doc)

    def test_modified_while_hashing(self):
        key = "literature/json/x1.json"
        original = w.hashlib.file_digest

        def append_on_read(stream, *args, **kwargs):
            result = original(stream, *args, **kwargs)
            with (self.root / key).open("ab") as f:
                f.write(b" ")
            return result

        with patch.object(w.hashlib, "file_digest", side_effect=append_on_read):
            rows = w.local_inventory(self.root, include_hash={key})
        row = next(r for r in rows if r["path"] == key)
        self.assertFalse(row.get("md5"))
        self.assertEqual(row["reason"], "changed while being hashed")

    def test_missing_or_inconsistent_inventory_with_every_file_pending(self):
        self.addrow(2)
        w.save(self.root / "literature/json/x1.json", {"content": "new"})
        before = (self.state / "baseline.json").read_bytes()
        listing = self.cloud.full()
        for key, value in ((None, None), ("id", "other"), ("md5", "other"), ("bytes", 0)):
            broken = [{**r, key: value} if r["path"] == w.DB else r for r in listing] if key else []
            with (
                self.subTest(field=key),
                patch.object(self.cloud, "full", return_value=broken),
                self.assertRaisesRegex(ValueError, "drive_catalog_mismatch"),
            ):
                self.runonce(audit=True)
            self.assertEqual(self.cloud.writes, [])
            self.assertEqual((self.state / "baseline.json").read_bytes(), before)
        partial = [r for r in listing if r["path"] != "literature/json/x1.json"]
        with (
            patch.object(self.cloud, "full", return_value=partial),
            self.assertRaisesRegex(ValueError, "remote_drift"),
        ):
            self.runonce(audit=True)
        self.assertEqual(self.cloud.writes, [])
        self.assertEqual((self.state / "baseline.json").read_bytes(), before)
        self.runonce(audit=True)
        self.assertEqual(
            self.cloud.writes, ["literature/json/x1.json", "literature/json/x2.json", w.DB]
        )
        self.assertEqual(self.runonce(audit=True)["upload"], 0)

    def test_initial_catalog_requires_matching_point_lookup(self):
        fresh = self.state.parent / "new-state"
        fresh.mkdir()
        with self.assertRaisesRegex(ValueError, "drive_catalog_mismatch"):
            w.bootstrap(
                self.root,
                fresh,
                "test",
                w.local_inventory(self.root),
                self.cloud.full(),
                latest={**self.cloud.info(w.DB), "id": "other"},
            )
        self.assertEqual(list(fresh.iterdir()), [])
        self.assertFalse(self.cloud.writes)

    def test_in_place(self):
        k = self.addrow(2)
        self.assertEqual(self.runonce(False)["status"], "pending")
        self.assertFalse(self.cloud.writes)
        self.runonce()
        self.assertEqual(self.cloud.writes, [k, w.DB])
        self.assertEqual(w.digest(self.db), w.digest(self.cloud.root / w.DB))
        self.assertEqual(self.runonce()["upload"], 0)

    def test_local_edit(self):
        k = "literature/json/x1.json"
        w.save(self.root / k, {"content": "new"})
        self.runonce()
        self.assertEqual(self.cloud.writes, [k])
        self.assertEqual(len(list((self.state / "backups").glob("*.bin"))), 1)

    def test_broken(self):
        k = self.addrow(2)
        (self.root / k).write_text("{")
        with self.assertRaises(ValueError):
            self.runonce()
        self.assertFalse(self.cloud.writes)

    def test_missing(self):
        k = self.addrow(2)
        (self.root / k).unlink()
        with self.assertRaisesRegex(ValueError, "registered_file_missing"):
            self.runonce()
        self.assertFalse(self.cloud.writes)

    def test_ack_lost(self):
        k = self.addrow(2)
        self.cloud.fail = k
        with self.assertRaisesRegex(RuntimeError, "ack_lost"):
            self.runonce()
        self.assertEqual(self.cloud.writes, [k])
        self.cloud.fail = None
        self.runonce()
        self.assertEqual(self.cloud.writes, [k, w.DB])

    def test_db_ack_lost(self):
        k = self.addrow(2)
        self.cloud.fail = w.DB
        with self.assertRaisesRegex(RuntimeError, "ack_lost"):
            self.runonce()
        self.cloud.fail = None
        self.runonce()
        self.assertEqual(self.cloud.writes, [k, w.DB])

    def test_new_revision_after_lost_ack_preserves_both_versions(self):
        self.addrow(2)
        self.cloud.fail = w.DB
        with self.assertRaisesRegex(RuntimeError, "ack_lost"):
            self.runonce()
        remote = self.cloud.root / w.DB
        before = w.digest(remote)
        backup = self.state / "backups" / (before + ".db")
        self.assertEqual(w.digest(backup, "sha256"), w.digest(remote, "sha256"))
        self.cloud.fail = None
        self.cloud.writes.clear()
        self.addrow(3)
        with self.assertRaisesRegex(ValueError, "database_conflict"):
            self.runonce(audit=True)
        self.assertEqual(self.cloud.writes, [])
        self.assertEqual(w.digest(remote), before)
        self.assertEqual(len(w.dbrefs(self.db)[1]), 3)

    def test_wal_snapshot_retained_after_interrupted_publication(self):
        # Ensure the schema cookie and change counter differ from those a
        # fresh SQLite backup assigns to the destination.
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("create table previous_schema(i integer)")
            c.execute("insert into previous_schema values(1)")
        self.runonce()
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("pragma journal_mode=wal")
            self.addrow(2)
            c.execute("create table new_schema_revision(i text)")
            c.commit()
            self.cloud.fail = w.DB
            with self.assertRaisesRegex(RuntimeError, "ack_lost"):
                self.runonce()
            remote = self.cloud.root / w.DB
            snapshot = self.state / "backups" / (w.digest(remote) + ".db")
            self.assertEqual(w.digest(snapshot, "sha256"), w.digest(remote, "sha256"))
            c.execute("pragma wal_checkpoint(TRUNCATE)")
        self.cloud.fail = None
        self.cloud.writes.clear()
        check = self.runonce(audit=True)
        self.assertEqual(check["upload"], 0)
        self.assertEqual(check["adopted"], 2)
        self.assertEqual(self.runonce(audit=True)["upload"], 0)
        self.assertFalse(self.cloud.writes)
        self.assertEqual(len(w.dbrefs(snapshot)[1]), 2)

    def test_checkpoint_replay_requires_retained_copy_and_verified_digest(self):
        latest = self.cloud.info(w.DB)
        saved = self.state / "backups" / (latest["md5"] + ".db")
        with tempfile.TemporaryDirectory() as temp:
            snap = Path(temp) / "papers.db"
            shutil.copyfile(self.db, snap)
            for field, value in (("sha", None), ("sha", "0" * 64), ("bytes", 0), ("md5", "../x")):
                self.assertIsNone(
                    w.match_checkpoint_snapshot(self.state, snap, {**latest, field: value})
                )
            saved.write_bytes(b"bad")
            self.assertIsNone(w.match_checkpoint_snapshot(self.state, snap, latest))

    def test_audit_recovers_ack_lost_on_edited_file(self):
        key = "literature/json/x1.json"
        before = self.runonce()["last_published"]
        w.save(self.root / key, {"content": "revised"})
        self.cloud.fail = key
        with self.assertRaisesRegex(RuntimeError, "ack_lost"):
            self.runonce(audit=True)
        self.cloud.fail = None
        result = self.runonce(audit=True)
        self.assertEqual(result["adopted"], 1)
        self.assertEqual(result["upload"], 0)
        self.assertNotEqual(result["last_published"], before)
        self.assertEqual(self.cloud.writes, [key])

    def test_audit_recovers_hash_only_edit_after_ack_loss(self):
        key = "literature/json/x1.json"
        f = self.root / key
        f.write_bytes(f.read_bytes().replace(b"1", b"2"))
        # Reproduce an unchanged file stamp even on systems that update ctime.
        state = w.load(self.state / "baseline.json")
        state["files"][key][0] = next(
            r["stamp"] for r in w.local_inventory(self.root, False) if r["path"] == key
        )
        w.save_state(self.state, state)
        self.cloud.fail = key
        with self.assertRaisesRegex(RuntimeError, "ack_lost"):
            self.runonce(audit=True)
        self.cloud.fail = None
        self.assertEqual(self.runonce(audit=True)["adopted"], 1)
        self.assertEqual(self.cloud.writes, [key])

    def test_new_normalized_alias_held_before_upload(self):
        original = self.addrow(2)
        local = "literature/json/\u00e9.json"
        remote = "literature/json/e\u0301.json"
        (self.root / original).rename(self.root / local)
        w.save(self.cloud.root / remote, {"content": "another paper"})
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("update papers set parsed_json_path=? where dedupe_key='2'", (local,))
        before = (self.state / "baseline.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "remote_duplicate_or_unreadable"):
            self.runonce(audit=True)
        self.assertEqual(self.cloud.writes, [])
        self.assertEqual((self.state / "baseline.json").read_bytes(), before)

    def test_unregistered_pending_does_not_hide_remote_drift(self):
        key = "literature/json/x1.json"
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("update papers set parsed_json_path=NULL")
        w.save(self.root / key, {"content": "local change"})
        w.save(self.cloud.root / key, {"content": "remote change"})
        with self.assertRaisesRegex(ValueError, "remote_drift"):
            self.runonce(audit=True)
        self.assertEqual(self.cloud.writes, [])

    def test_conflict(self):
        k = "literature/json/x1.json"
        w.save(self.root / k, {"content": "local"})
        w.save(self.cloud.root / k, {"content": "other"})
        with self.assertRaisesRegex(ValueError, "cloud_conflict"):
            self.runonce()
        self.assertFalse(self.cloud.writes)

    def test_cloud_only(self):
        p = self.cloud.root / "literature/reference/cloud.pdf"
        p.parent.mkdir()
        p.write_bytes(b"%PDF-1.4")
        self.runonce(audit=True)
        self.assertTrue(p.is_file())

    def test_cloud_db_replaced(self):
        (self.cloud.root / w.DB).write_bytes(b"not a database")
        with self.assertRaisesRegex(ValueError, "database_conflict"):
            self.runonce()
        self.assertFalse(self.cloud.writes)

    def test_delete(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("delete from papers")
        with self.assertRaisesRegex(ValueError, "empty_catalog"):
            self.runonce()
        self.assertFalse(self.cloud.writes)

    def test_wal(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("pragma journal_mode=wal")
            self.addrow(2)
            self.runonce()
            self.assertEqual(len(w.dbrefs(self.cloud.root / w.DB)[1]), 2)

    def test_new_cloud_conflict(self):
        k = self.addrow(2)
        w.save(self.cloud.root / k, {"content": "new independent version"})
        with self.assertRaisesRegex(ValueError, "untracked_cloud_conflict"):
            self.runonce()
        self.assertEqual(self.cloud.writes, [])


if __name__ == "__main__":
    unittest.main()
