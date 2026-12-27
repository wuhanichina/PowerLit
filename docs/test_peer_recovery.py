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
        self.calls = 0

    def run_once(self, retry=None, text="input", base="a"):
        def provider(*args):
            self.calls += 1
            if self.calls == 1:
                raise d.ProviderFailure({"reason": "idle_timeout", "phases": {"sent": 1, "secret": 2}})
            return {"model": "offline", "answer": "answer"}
        return d.exchange(self.box, "codex", ("antigravity",), text, base, text,
                          run=provider, topic="test", retry_uid=retry)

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
        with self.assertRaises(ValueError):
            self.run_once(uid)
        (slot/"done").touch()
        (slot/"antigravity.md").write_text("late", encoding="utf8")
        with self.assertRaises(ValueError):
            self.run_once(uid)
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
