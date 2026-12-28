from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
import unittest
from peer_wait import route, wait_all, watch

class Inbox(unittest.TestCase):
    def test_flow(self):
        with TemporaryDirectory() as tmp:
            def run(action,value=None,binding="A"):
                return route(Path(tmp).resolve(),action,binding,"m1",value,5)
            run("request","question")
            with self.assertRaises(ValueError):run("claim",binding="B")
            with ThreadPoolExecutor(3) as pool:
                waiting=pool.submit(run,"wait")
                both=[pool.submit(run,"claim") for _ in range(2)]
                self.assertEqual(sum(t.exception() is None for t in both),1)
                run("reply","result")
                self.assertIn("result",waiting.result())
            run("ack")
            self.assertEqual(run("status"),"ack")
            with self.assertRaises(FileExistsError):run("request","again")

    def test_other_turn_does_not_complete_pending_request(self):
        with TemporaryDirectory() as tmp:
            box = Path(tmp).resolve()
            def run(mid, op, value=None, timeout=1):
                return route(box, op, "same-thread-v1", mid, value, timeout)

            a, b = "AS-REVERSE-48Q", "BR-9041"
            run(a, "request", "first")
            run(b, "request", "second")
            run(b, "claim")
            run(b, "reply", "answer B")
            run(b, "ack")
            self.assertEqual(run(a, "status"), "request")
            self.assertEqual(run(a, "claim"), "first")
            with self.assertRaises(TimeoutError):
                run(a, "wait", timeout=0)
            self.assertEqual(run(a, "status"), "claim")
            with self.assertRaises(FileExistsError):
                run(a, "claim")
            run(a, "reply", "answer A")
            self.assertIn("answer A", run(a, "wait"))
            run(a, "ack")
            self.assertEqual(run(b, "status"), "ack")

    def test_late_batch_recovery(self):
        with TemporaryDirectory() as tmp:
            box = Path(tmp).resolve()
            for mid in ("A", "B"):
                route(box, "request", "session", mid, mid)
                route(box, "claim", "session", mid)
            route(box, "reply", "session", "B", "second")
            with self.assertRaisesRegex(TimeoutError, "Pending IDs: A$"):
                wait_all(box, "session", ["A", "B"], 0)
            route(box, "reply", "session", "A", "first")
            self.assertEqual(wait_all(box, "session", ["A", "B", "A"], 1),
                             {"A":"first", "B":"second"})

    def test_renew_and_partial_delivery(self):
        import time
        with TemporaryDirectory() as tmp, ThreadPoolExecutor(1) as pool:
            box = Path(tmp).resolve()
            for mid in ("A","B"):
                route(box,"request","s",mid,mid)
                route(box,"claim","s",mid)
            f=pool.submit(watch,box,"s",["A","B"],0.02,poll=0.005,until=time.monotonic()+3)
            time.sleep(0.08)
            route(box,"reply","s","B","late")
            self.assertEqual(f.result(),{"ready":{"B":"late"},"pending":["A"]})
            route(box,"ack","s","B")
            (box/"paused").touch()
            with self.assertRaises(InterruptedError):
                watch(box,"s",["A"],1)
            self.assertEqual(route(box,"status","s","A"),"claim")

    def test_claude_supervisor_restarts_child_after_hard_deadline(self):
        import subprocess
        import time
        from unittest.mock import patch
        from peer_claude import supervise
        with TemporaryDirectory() as tmp, ThreadPoolExecutor(1) as pool:
            root = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
            (root / ".gitignore").write_text("/.local/peers/\n", encoding="utf8")
            box = root / ".local/peers"
            route(box, "request", "s", "A", "question")
            route(box, "claim", "s", "A")
            original = subprocess.run
            def run(*args, **kwargs):
                return original(*args, **kwargs, cwd=root)
            with patch("peer_claude.subprocess.run", side_effect=run):
                result = pool.submit(supervise, box, "s", "A", 1, 8)
                time.sleep(2.4)
                route(box, "reply", "s", "A", "late")
                data = result.result()
            self.assertGreaterEqual(data["restarts"], 1)
            self.assertIn("late", data["result"])
            self.assertEqual(route(box, "status", "s", "A"), "reply")

    def test_windows_exit_one_is_retried(self):
        from unittest.mock import patch
        from subprocess import CompletedProcess
        from peer_claude import supervise
        with TemporaryDirectory() as tmp:
            box = Path(tmp).resolve()
            route(box, "request", "s", "A", "q")
            route(box, "claim", "s", "A")
            def run(*args, **kwargs):
                if child.call_count == 1:
                    return CompletedProcess([], 1, b"", b"")
                route(box, "reply", "s", "A", "ok")
                return CompletedProcess([], 0, b"", b"")
            with patch("peer_claude.subprocess.run", side_effect=run) as child:
                self.assertEqual(supervise(box, "s", "A", 1, 4)["restarts"], 1)
                self.assertEqual(child.call_count, 2)

if __name__=="__main__":unittest.main()
