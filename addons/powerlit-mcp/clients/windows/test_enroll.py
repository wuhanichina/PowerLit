"""Exercise provisioning with one synthetic administrator and disposable local state."""

import hashlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import enroll

d = enroll.device


class Enrollment(unittest.TestCase):
    def test_public_copy_cannot_provision(self):
        callback = Mock()
        with self.assertRaises(d.Unavailable):
            enroll.enroll("claude", callback)
        callback.assert_not_called()


@unittest.skipUnless(os.name == "nt", "requires Windows DPAPI")
class WindowsEnrollment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        client = d.Device
        for override in (
            patch.object(d, "require_host"),
            patch.object(d, "Device", side_effect=lambda role: client(role, self.folder)),
        ):
            override.start()
            self.addCleanup(override.stop)

    def fake_admin(self, name, proof):
        state = d.Device(name).load()
        self.assertEqual(state["state"], "provisioning")
        expected = hashlib.sha256(state["refresh"].encode()).hexdigest().encode() + b"\n"
        self.assertTrue(proof == expected)
        return {
            "ok": True,
            "active": True,
            "client_id": d.client_id(name),
            "resource": d.resource(name),
            "scope": d.SCOPE,
            "grant_id": "demo-" + name,
            "expires_at": int(time.time()) + 300,
        }

    def test_independent(self):
        for role in d.NAMES:
            enroll.enroll(role, self.fake_admin)
            local = d.Device(role).load()
            self.assertEqual(local["state"], "active")
            self.assertEqual(local["id"], "demo-" + role)
            with self.assertRaises(d.Unavailable):
                enroll.enroll(role, self.fake_admin)
        self.assertTrue(
            d.Device("claude").load()["refresh"] != d.Device("gemini").load()["refresh"]
        )

    def test_mismatched_service_and_interruption(self):
        def wrong(name, proof):
            return self.fake_admin(name, proof) | {"resource": d.resource("gemini")}

        with self.assertRaises(d.Unavailable):
            enroll.enroll("claude", wrong)
        with self.assertRaises(TimeoutError):
            enroll.enroll("gemini", Mock(side_effect=TimeoutError))
        for role in d.NAMES:
            self.assertEqual(d.Device(role).load()["state"], "provisioning")
            with self.assertRaises(d.Unavailable):
                d.Device(role).access()

    def test_checkout_rejected_before_state_creation(self):
        (self.folder / ".git").mkdir()
        with self.assertRaises(d.Unavailable):
            enroll.enroll("claude", self.fake_admin)
        self.assertFalse(d.Device("claude").file.exists())


if __name__ == "__main__":
    unittest.main()
