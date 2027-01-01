"""Run with python -B -m unittest discover -s docs -p test_check_space.py."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from check_space import verdict


class SpaceTests(unittest.TestCase):
    def test_chinese_path_on_legacy_pipe(self):
        with tempfile.TemporaryDirectory(prefix="工作区") as tmp:
            tool = Path(__file__).with_name("check_space.py")
            run = subprocess.run(
                [sys.executable, "-B", str(tool), tmp, "--peak-mib", "0", "--reserve-mib", "1"],
                env=dict(os.environ, PYTHONIOENCODING="cp1252"),
                capture_output=True,
            )
            self.assertIn(run.returncode, (0, 2), run.stderr)
            self.assertEqual(json.loads(run.stdout.decode("ascii"))["path"], str(Path(tmp).resolve()))

    def test_capacity_boundaries(self):
        for free, expected in [(9, "preserve-now"), (10, "checkpoint-first"),
                               (14, "checkpoint-first"), (15, "ready")]:
            with self.subTest(free=free):
                self.assertEqual(verdict(free, 5, 10), expected)

    def test_file_capacity(self):
        self.assertEqual(verdict(15, 5, 10, 1, 2), "checkpoint-first")
        self.assertEqual(verdict(15, 5, 10, 2, 2), "ready")
        self.assertEqual(verdict(15, 5, 10, None, 2), "ready")

    def test_invalid_estimates(self):
        for args in [(10, -1, 1), (10, 1, 0), (10, 1, 1, None, -1)]:
            with self.assertRaises(ValueError):
                verdict(*args)
