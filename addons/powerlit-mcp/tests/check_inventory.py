"""Synthetic rclone responses and short-lived local child processes only."""

import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from powerlit_mcp.catalog import drive, inventory

PROFILE = {
    "exe": "powerlit-fixture-only",
    "drive_root_id": "root",
    "remote_display": "demo:",
    "remote": "demo,root_folder_id=root:",
}


def folder(key, name, *parents):
    return {"id": key, "name": name, "parents": list(parents), "mimeType": inventory.GOOGLE_FOLDER}


def file(key, name, *parents):
    return {
        **folder(key, name, *parents),
        "mimeType": "application/pdf",
        "size": "42",
        "md5Checksum": "a" * 32,
    }


def listing(objects):
    def reply(exe, args, timeout, **kwargs):
        subset = [
            obj for obj in objects if any(f"'{p}' in parents" in args[3] for p in obj["parents"])
        ]
        return json.dumps(subset, ensure_ascii=False).encode()

    with patch.object(inventory, "run_drive", side_effect=reply):
        return inventory.drive_inventory("rclone", "demo:", "root")


class Queries(unittest.TestCase):
    def test_unicode_and_cross_batch_parents(self):
        # pad the numbers so lexicographic ordering also separates the two parents
        directories = [folder(f"d{i:02}", f"目录{i}", "root") for i in range(61)]
        shared = file("x", "潮流计算.pdf", "d60", "d00")
        objects = directories + [
            shared,
            folder("common", "共享", "d60", "d00"),
            file("nested", "电力.pdf", "common"),
        ]
        for order in (objects, objects[::-1]):
            rows = listing(order)
            self.assertEqual(
                [r["path"] for r in rows if r["id"] == "x"],
                ["目录0/潮流计算.pdf", "目录60/潮流计算.pdf"],
            )
            self.assertEqual(
                [r["path"] for r in rows if r["id"] == "nested"], ["目录0/共享/电力.pdf"]
            )
            self.assertEqual(len([r for r in rows if r["id"] == "common"]), 2)

    def test_name_collision_and_translated_directory(self):
        parents = [folder("lib", "literature", "root"), folder("j", "json", "lib")]
        for extra in (
            [file("a", "x.json", "j"), file("b", "X.json", "j")],
            [file("a", "a/b.json", "j"), file("b", "a%2Fb.json", "j")],
            [folder("f", "a/b", "j"), file("a", "x.json", "f")],
        ):
            with self.assertRaisesRegex(ValueError, "remote_duplicate_or_unreadable"):
                drive.remote_map(listing(parents + extra))
        self.assertIn(
            "literature/json/a%2Fb.json",
            drive.remote_map(listing(parents + [file("b", "a%2Fb.json", "j")])),
        )

    def test_incremental_creation_checks_siblings_only_once(self):
        backend = drive.Drive(PROFILE)
        # No nightly inventory for this incremental batch.
        names = [
            file("x", "e\u0301.json", "j"),
            folder("y", "OTHER", "j"),
            file("z", "a/b.json", "j"),
        ]
        with patch.object(backend, "run", return_value=json.dumps(names)) as run:
            for name in ("\u00e9.json", "other", "a%2Fb.json"):
                with self.assertRaisesRegex(ValueError, "remote_duplicate_or_unreadable"):
                    backend.check_new_name("j", name)
            backend.check_new_name("j", "new.json")
            with self.assertRaisesRegex(ValueError, "remote_duplicate_or_unreadable"):
                backend.check_new_name("j", "New.json")
            self.assertEqual(run.call_count, 1)
        with (
            patch.object(backend, "run", return_value=json.dumps([names[1]])),
            self.assertRaisesRegex(ValueError, "remote_duplicate_or_unreadable"),
        ):
            backend.find("j", "other")

    def test_create_alias_rejected_before_mkdir_or_copy(self):
        for name in ("chapter", "study.json"):
            backend = drive.Drive(PROFILE)
            backend.dirs.update({"literature": "lib", "literature/json": "j"})
            path = "literature/json/" + ("chapter/x.json" if name == "chapter" else name)
            with (
                patch.object(backend, "find", return_value=None),
                patch.object(
                    backend, "run", return_value=json.dumps([file("x", name.upper(), "j")])
                ) as run,
                self.assertRaisesRegex(ValueError, "remote_duplicate_or_unreadable"),
            ):
                backend.write("synthetic", path, None)
            self.assertEqual([c.args[0] for c in run.call_args_list], ["backend"])

    def test_root_chain(self):
        backend = drive.Drive(PROFILE)
        with (
            patch.object(backend, "find", return_value=None),
            self.assertRaisesRegex(ValueError, "drive_root_unavailable"),
        ):
            backend.full()
        with (
            patch.object(backend, "find", return_value=file("lib", "literature", "root")),
            self.assertRaisesRegex(ValueError, "not_directory"),
        ):
            backend.full()
        rows = listing([folder("lib", "literature", "root"), folder("md", "metadata", "lib")])
        backend.dirs.update({"literature": "lib", "literature/metadata": "md"})
        for result in ([], rows[:1], rows + rows, [rows[0], {**rows[1], "id": "replaced"}]):
            with (
                patch.object(drive, "drive_inventory", return_value=result),
                self.assertRaisesRegex(ValueError, "drive_root_mismatch"),
            ):
                backend.full()
        with patch.object(drive, "drive_inventory", return_value=rows):
            self.assertEqual(backend.full(), rows)

    def test_query_types_and_parent(self):
        for raw in (b"null", b"[]"):
            self.assertEqual(inventory.query_rows(raw), [])
            backend = drive.Drive(PROFILE)
            with patch.object(backend, "run", return_value=raw):
                self.assertIsNone(backend.find("root", "literature"))
        for raw in (b"", b"[", b"{}", b"false", b"0", b'""', b"[1]", b"[{}]", b'["\xff"]'):
            with self.subTest(raw=raw), self.assertRaisesRegex(RuntimeError, "drive_invalid_"):
                inventory.query_rows(raw)
        row = file("x", "x.json", "root")
        for key, value in (
            ("id", "/"),
            ("name", None),
            ("size", "-1"),
            ("trashed", True),
            ("parents", "root"),
            ("parents", [{}]),
            ("mimeType", None),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, "drive_invalid_entry"):
                inventory.query_rows(json.dumps([{**row, key: value}]))
        with (
            patch.object(inventory, "run_drive", return_value=json.dumps([row])),
            patch.object(drive, "run_drive", return_value=json.dumps([row])),
        ):
            with self.assertRaisesRegex(RuntimeError, "drive_unexpected_parent"):
                inventory.drive_inventory("rclone", "demo:", "other")
            with self.assertRaisesRegex(ValueError, "drive_target"):
                drive.Drive(PROFILE).find("other", "x.json")


class Commands(unittest.TestCase):
    def test_no_flag_and_no_stdin(self):
        backend = drive.Drive(PROFILE)
        run = MagicMock()
        child = run.return_value.__enter__.return_value
        child.communicate.return_value = (b"[]", b"notice")
        child.returncode = 0
        fake = SimpleNamespace(
            Popen=run,
            DEVNULL=subprocess.DEVNULL,
            PIPE=subprocess.PIPE,
            CompletedProcess=subprocess.CompletedProcess,
        )
        with patch.object(inventory, "subprocess", fake):
            self.assertEqual(inventory.call_json("rclone", ["backend", "query"]), [])
            self.assertEqual(backend.run("copyto", "src", "dest"), b"[]")
            for call in run.call_args_list:
                self.assertEqual(call.kwargs["creationflags"], 0)
                self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)

    def test_redacted_failures(self):
        for rc, err, expect in (
            (0, b"ERROR : search result INCOMPLETE", "drive_incomplete_search"),
            (0, b"incompleteSearch", "drive_incomplete_search"),
            (1, b"invalid_grant", "drive_auth"),
            (1, b"unexpected", "drive_backend_error"),
            (
                1,
                b"fields=files%28id%29%2CnextPageToken%2CincompleteSearch: dial tcp failed",
                "drive_backend_error",
            ),
        ):
            with patch.object(subprocess, "Popen") as run:
                child = run.return_value.__enter__.return_value
                child.returncode = rc
                child.communicate.return_value = (b"[]", err + b" PRIVATE")
                for call in (
                    lambda: inventory.call_json("rclone", ["backend", "query"]),
                    lambda: drive.Drive(PROFILE).find("root", "PRIVATE"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "^" + expect + "$"):
                        call()
        for failure, code in (
            (subprocess.TimeoutExpired("PRIVATE", 1), "drive_timeout"),
            (OSError("PRIVATE"), "drive_process_error"),
        ):
            with (
                patch.object(subprocess, "Popen", side_effect=failure),
                self.assertRaisesRegex(RuntimeError, "^" + code + "$"),
            ):
                inventory.call_json("rclone", ["backend", "query"])

    def test_incomplete_flag_values(self):
        with patch.object(subprocess, "Popen") as run:
            child = run.return_value.__enter__.return_value
            child.returncode = 0
            for err in (
                b'{"incompleteSearch":true}',
                b"incompleteSearch = true",
                b"incompleteSearch: TRUE",
            ):
                child.communicate.return_value = (b"null", err)
                with self.assertRaisesRegex(RuntimeError, "drive_incomplete_search"):
                    inventory.call_json(PROFILE["exe"], ["backend", "query"])
            for err in (
                b'{"incompleteSearch": false}',
                b"incompleteSearch = false",
                b"incompleteSearch: FALSE",
                b"fields=items%2CincompleteSearch",
            ):
                child.communicate.return_value = (b"null", err)
                self.assertEqual(inventory.call_json(PROFILE["exe"], ["backend", "query"]), [])

    def test_log_redirect_does_not_mask_incomplete_search(self):
        cmd = (
            "import os,sys; print('[]'); "
            "assert os.getenv('RCLONE_CONFIG')=='fixture'; "
            "print('search result INCOMPLETE' if 'RCLONE_LOG_FILE' not in os.environ "
            "and 'RCLONE_LOG_LEVEL' not in os.environ else '',file=sys.stderr)"
        )
        with patch.dict(
            os.environ, RCLONE_LOG_FILE="ignored", RCLONE_LOG_LEVEL="OFF", RCLONE_CONFIG="fixture"
        ):
            for stop in (None, threading.Event()):
                with self.assertRaisesRegex(RuntimeError, "drive_incomplete_search"):
                    inventory.call_json(sys.executable, ["-I", "-B", "-c", cmd], stop=stop)
            self.assertEqual(os.environ["RCLONE_LOG_FILE"], "ignored")

    def test_cli_interrupt(self):
        err = io.StringIO()
        args = [
            "powerlit-drive",
            "--root",
            "demo",
            "--state",
            "state",
            "--remote",
            "demo",
            "--folder",
            "root",
        ]
        with (
            patch.object(sys, "argv", args),
            patch.object(drive, "task", side_effect=KeyboardInterrupt),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(drive.main(), 130)
        self.assertEqual(json.loads(err.getvalue()), {"status": "held", "reason": "interrupted"})

    def test_cancel_running_inventory(self):
        launch = subprocess.Popen
        started = threading.Event()
        children = []

        def sleeper(cmd, **opts):
            proc = launch([sys.executable, "-I", "-B", "-c", "import time; time.sleep(15)"], **opts)
            children.append(proc)
            started.set()
            return proc

        def interrupt(*args, **kwargs):
            self.assertTrue(started.wait(5))
            raise KeyboardInterrupt

        with (
            patch.object(subprocess, "Popen", side_effect=sleeper),
            patch.object(inventory.concurrent.futures, "wait", side_effect=interrupt),
        ):
            start = time.monotonic()
            with self.assertRaises(KeyboardInterrupt):
                inventory.drive_inventory("rclone", "demo:", "root")
            self.assertLess(time.monotonic() - start, 8)
        self.assertTrue(children)
        self.assertTrue(all(child.poll() is not None for child in children))

    def test_batch_stdin_output_and_timeout(self):
        opts = ["-I", "-B", "-c"]
        cmd = "import sys,time; assert not sys.stdin.read(); print('x'*120000,flush=True); time.sleep(0.4)"
        out = inventory.run_drive(sys.executable, opts + [cmd], 10, stop=threading.Event())
        self.assertEqual(out.strip(), b"x" * 120000)
        for code, message in ((0, "search result INCOMPLETE"), (1, "invalid_grant")):
            command = (
                f"import sys; print('[]'); print('{message}', file=sys.stderr); sys.exit({code})"
            )
            reason = "drive_incomplete_search" if code == 0 else "drive_auth"
            with self.assertRaisesRegex(RuntimeError, "^" + reason + "$"):
                inventory.call_json(sys.executable, opts + [command], stop=threading.Event())
        with self.assertRaisesRegex(RuntimeError, "^drive_timeout$"):
            inventory.run_drive(
                sys.executable, opts + ["import time; time.sleep(10)"], 0.1, stop=threading.Event()
            )
