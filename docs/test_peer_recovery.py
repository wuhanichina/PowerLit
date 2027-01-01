"""Offline local-provider tests. Never contact a subscription."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import discuss as d


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.box = Path(tmp.name).resolve()
        env = patch.object(d.os, "environ", dict(d.os.environ, HOME=tmp.name, USERPROFILE=tmp.name,
                           LOCALAPPDATA=tmp.name, CI="", GITHUB_ACTIONS="", STUDIO_DISCUSSION_ACTIVE=""))
        env.start()
        self.addCleanup(env.stop)
        self.calls = 0

    def run_once(self, retry=None, text="input", base="a"):
        def provider(*args):
            self.calls += 1
            if self.calls == 1:
                raise d.ProviderFailure({"reason": "idle_timeout", "phases": {"sent": 1, "secret": 2}})
            return {"model": "offline", "answer": "answer"}
        return d.exchange(self.box, "codex", ("antigravity",), text, base, text,
                          run=provider, topic="test", retry_uid=retry)

    def test_partial_pair(self):
        calls = []
        def provider(client, peer, prompt):
            calls.append(peer)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return {"answer": "reply " + peer}
        def request(uid=None):
            return d.exchange(self.box, "codex", ("claude", "antigravity"), "q", "a", "q",
                              run=provider, topic="pair", retry_uid=uid)
        with self.assertRaises(KeyboardInterrupt):
            request()
        thread, = (self.box / "rounds").iterdir()
        self.assertIn("reply claude", d.read(self.box, thread.name)[0])
        self.assertIn("--retry-unavailable", d.pending_status(thread))
        self.assertTrue(request(thread.name)[1])
        self.assertEqual(calls, ["claude", "antigravity", "antigravity"])
        with self.assertRaises(ValueError):
            request(thread.name)

    def test_body_without_receipt(self):
        uid = self.run_once()[0].splitlines()[0]
        thread = self.box / "rounds" / uid
        (thread / "done").unlink()
        (thread / "antigravity.json").unlink()
        (thread / "antigravity.md").write_text("saved answer", "utf8")
        result, ok = d.read(self.box, uid)
        self.assertFalse(ok)
        self.assertNotIn("--retry-unavailable", result)
        for phrase in ("saved answer", "回执", "模型", "校验", "--show"):
            self.assertIn(phrase, result)
        (thread / "done").touch()
        result, ok = d.read(self.box, uid)
        self.assertFalse(ok)
        self.assertIn("--show", result)
        with self.assertRaises(ValueError):
            self.run_once(uid)

    def test_empty_new_lock(self):
        with patch.object(d, "request_lock", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_once()
        slot, = (self.box / "topics").glob("*/1")
        uid = slot.read_text("ascii")
        lock = self.box / "locks" / uid
        lock.parent.mkdir()
        lock.touch()
        thread = self.box / "rounds" / uid
        self.assertFalse(thread.exists())
        self.assertIn("尚未发送", d.read(self.box, uid)[0])
        with d.request_lock(thread), self.assertRaisesRegex(ValueError, "仍在执行"):
            self.run_once(uid)
        self.run_once(uid)
        with self.assertRaises(ValueError):
            self.run_once(uid)
        self.assertEqual(self.calls, 1)

    def test_failure_before_done(self):
        uid = self.run_once()[0].splitlines()[0]
        thread = self.box / "rounds" / uid
        (thread / "done").unlink()
        original = json.loads((thread / "antigravity.json").read_text("utf8"))
        self.assertTrue(self.run_once(uid)[1])
        self.assertEqual(json.loads((thread / "manual-1/original.json").read_text("utf8")), original)
        with self.assertRaises(ValueError):
            self.run_once(uid)

    def test_pair_without_done(self):
        d.exchange(self.box, "codex", ("claude", "antigravity"), "q", "a", "q",
                   run=lambda *args: {"answer": "saved"}, topic="pair")
        thread, = (self.box / "rounds").iterdir()
        (thread / "done").unlink()
        message = d.pending_status(thread)
        self.assertIn("--show", message)
        self.assertNotIn("--retry-unavailable", message)

    def test_before_question(self):
        with patch.object(d, "publish", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_once()
        thread, = (self.box / "rounds").iterdir()
        self.assertTrue(d.interrupted(thread))
        self.run_once(thread.name)
        self.assertEqual(self.calls, 1)

    def test_manual(self):
        first, ok = self.run_once()
        uid = first.splitlines()[0]
        self.assertFalse(ok)
        self.assertIn("idle_timeout", first)
        self.run_once()
        for opts in (dict(text="changed"), dict(base="b")):
            with self.assertRaises(ValueError):
                self.run_once(uid, **opts)
        self.assertEqual(self.calls, 1)
        answer, ok = self.run_once(uid)
        self.assertTrue(ok)
        self.assertIn("answer", answer)
        saved = (self.box/"rounds"/uid/"manual-1"/"original.json").read_text("utf8")
        self.assertNotIn("secret", saved)
        self.assertIn("idle_timeout", saved)
        with self.assertRaises(ValueError):
            self.run_once(uid)
        self.assertEqual(self.calls, 2)

    def test_inflight_and_late(self):
        uid = self.run_once()[0].splitlines()[0]
        slot = self.box/"rounds"/uid
        (self.box/"paused").touch()
        with self.assertRaises(ValueError):
            self.run_once(uid)
        (self.box/"paused").unlink()
        (slot/"done").unlink()
        with d.request_lock(slot), self.assertRaisesRegex(ValueError, "仍在执行"):
            self.run_once(uid)
        (slot/"done").touch()
        (slot/"antigravity.md").write_text("late", encoding="utf8")
        with self.assertRaises(ValueError):
            self.run_once(uid)
        self.assertEqual(self.calls, 1)

    def test_legacy_or_invalid_marker(self):
        uid = self.run_once()[0].splitlines()[0]
        thread = self.box / "rounds" / uid
        (self.box / "locks" / uid).unlink()
        for name in ("done", "antigravity.json"):
            (thread / name).unlink()
        for marker in (None, "", "invalid"):
            if marker is not None:
                (thread / "request.lock").write_text(marker, "ascii")
            self.assertIn("核对原终端", d.read(self.box, uid)[0])
            with self.assertRaisesRegex(ValueError, "仍在执行"):
                self.run_once(uid)
            self.assertFalse((thread / "manual-1").exists())
        self.assertEqual(self.calls, 1)

    def test_long_and_deadline(self):
        for peer, limit in [("antigravity", 1200), ("claude", 360)]:
            val = {"peer": peer, "answer": "文"*16000}
            with patch.object(d.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, stdout=json.dumps(val))) as fake:
                self.assertEqual(d.call(Path("provider.py"), peer, "x"), val)
                self.assertEqual(fake.call_args.kwargs["timeout"], limit)

    def test_no_raw_error(self):
        with patch.object(d.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, stdout='{"reason":"secret"}', stderr="private")):
            with self.assertRaisesRegex(d.ProviderFailure, "^provider_failed$"):
                d.call(Path("provider.py"), "antigravity", "x")


if __name__ == "__main__":
    unittest.main()
