"""No live Drive, PowerLit or remote server. One independent temporary library per test."""

import contextlib
import hashlib
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from powerlit_mcp.catalog import drive as w
from powerlit_mcp.catalog import inventory


class InventoryLaunch(unittest.TestCase):
    def test_silent_query(self):
        with (
            patch.object(inventory.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
            patch.object(inventory.subprocess, "run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = "[]"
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

    def test_audit_recovers_ack_lost_on_edited_file(self):
        key = "literature/json/x1.json"
        w.save(self.root / key, {"content": "revised"})
        self.cloud.fail = key
        with self.assertRaisesRegex(RuntimeError, "ack_lost"):
            self.runonce(audit=True)
        self.cloud.fail = None
        self.assertEqual(self.runonce(audit=True)["adopted"], 1)
        self.assertEqual(self.cloud.writes, [key])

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
