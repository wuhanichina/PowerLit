"""Synthetic membership and OAuth checks. No network, external users or live data."""

import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from powerlit_owner import authority, gateway, member, pair
from powerlit_owner import grants as g


class MembershipTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "principals.db"
        self.links = Path(folder.name) / "grants.db"
        with g.connect(self.db) as db:
            db.executescript("""
                CREATE TABLE users(id, login, enabled);
                INSERT INTO users VALUES('fixture', 'owner', 1);
                CREATE TABLE sessions(hash PRIMARY KEY, who, expires);
                CREATE TABLE pair(code PRIMARY KEY, binding UNIQUE, expires, approved DEFAULT 0);
            """)
        member.init(self.db)
        self.owner_channel = Mock(side_effect=AssertionError("unexpected owner read"))
        self.app = gateway.app_for(self.links, self.db, self.owner_channel)
        self.owner = self.app.test_client()
        code = self.post(self.owner, "start").json["code"]
        self.assertTrue(pair.approve(self.db, code))
        self.assertTrue(self.post(self.owner, "finish").json["ok"])

    def post(self, client, action, **fields):
        return client.post(
            g.ISSUER + "/owner",
            json=dict(action=action, **fields),
            headers={"Origin": g.ORIGIN, "X-PowerLit": "v1"},
        )

    def register(self, login="reader_one"):
        client = self.app.test_client()
        credentials = {"login": login, "password": secrets.token_hex(15)}
        response = self.post(client, "register", name="合成读者", **credentials)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["pending"])
        code = response.json["code"]
        self.assertRegex(code, r"^[A-Z]{4}$")
        rows = self.post(self.owner, "members").json["members"]
        row = next(r for r in rows if r["login"] == login)
        self.assertEqual(row["status"], "pending")
        self.assertFalse({"code", "password", "credential"} & row.keys())
        return client, credentials, row["id"], code

    def accept(self, uid, code):
        return self.post(self.owner, "accept", id=uid, code=code, confirm=True)

    def activate(self, login="reader_one"):
        client, credentials, uid, code = self.register(login)
        self.assertEqual(self.accept(uid, code.lower()).status_code, 200)
        self.assertTrue(self.post(client, "login", **credentials).json["ok"])
        self.assertEqual(self.post(client, "list").json["role"], "trusted_reader")
        return client, credentials, uid

    def policy(self, uid, **fields):
        query = {
            "v": 2,
            "subject": uid,
            "operation": "select",
            "project": "",
            "agent": "",
            "task": "",
            "cursor": "",
        }
        return authority.policy(self.db, {**query, **fields})

    def authorize(self, client):
        verifier = secrets.token_urlsafe(40)
        params = {"client_id": g.CIMD, "redirect_uri": g.CALLBACK, "resource": g.RESOURCE}
        redirect = client.get(
            g.ISSUER + "/oauth/authorize",
            query_string=dict(
                **params,
                state="fixture",
                response_type="code",
                code_challenge_method="S256",
                code_challenge=g.pkce(verifier),
            ),
        )
        handle = parse_qs(urlsplit(redirect.location).fragment)["connect"][0]
        review = self.post(client, "review", request=handle)
        self.assertEqual(review.json["role"], "trusted_reader")
        result = self.post(client, "approve", request=handle, confirm=True)
        code = parse_qs(urlsplit(result.json["redirect"]).query)["code"][0]
        return g.exchange(
            self.links,
            self.db,
            dict(**params, code=code, code_verifier=verifier, grant_type="authorization_code"),
        )

    def refresh(self, token):
        return g.exchange(
            self.links,
            self.db,
            {
                "client_id": g.CIMD,
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "resource": g.RESOURCE,
            },
        )

    def test_pending_wrong_code_and_single_approval(self):
        client, credentials, uid, code = self.register()
        self.assertTrue(self.post(client, "login", **credentials).json["pending"])
        self.assertEqual(self.post(client, "list").status_code, 403)
        self.assertFalse(self.policy(uid)["ok"])
        fields = {"id": uid, "code": code, "confirm": True}
        self.assertEqual(self.post(client, "accept", **fields).status_code, 403)
        wrong = "AAAA" if code != "AAAA" else "BBBB"
        for invalid in ("1111", wrong):
            self.assertEqual(self.accept(uid, invalid).json["error"], "bad_code")
            self.assertFalse(self.policy(uid)["ok"])
        self.assertEqual(self.accept(uid, code.lower()).status_code, 200)
        self.assertEqual(self.accept(uid, code).status_code, 409)
        self.assertTrue(self.post(client, "login", **credentials).json["ok"])
        self.assertEqual(self.policy(uid)["principal_role"], "trusted_reader")
        self.assertTrue(self.policy(uid, operation="read")["ok"])
        for field in ({"project": "demo"}, {"operation": "agent"}, {"agent": "test"}):
            self.assertFalse(self.policy(uid, **field)["ok"])

    def test_rejected_registration_cannot_be_reactivated(self):
        client, credentials, uid, code = self.register()
        self.assertEqual(self.post(self.owner, "reject", id=uid, confirm=True).status_code, 200)
        self.assertEqual(self.accept(uid, code).status_code, 409)
        self.assertEqual(self.post(client, "login", **credentials).status_code, 403)
        self.assertFalse(self.policy(uid)["ok"])

    def test_session_expires_approval_and_refresh_survive(self):
        client, credentials, uid = self.activate()
        token = self.authorize(client)
        with patch.object(g, "now", return_value=g.now() + 35 * 86400):
            self.assertEqual(self.post(client, "list").status_code, 403)
            self.assertTrue(self.policy(uid)["ok"])
            self.assertTrue(self.post(client, "login", **credentials).json["ok"])
            current = self.refresh(token)
            self.assertTrue(current["refresh_token"] != token["refresh_token"])
            self.assertEqual(g.access(self.links, self.db, current["access_token"])["owner"], uid)

    def test_members_cannot_manage_others(self):
        a, _, uid = self.activate()
        b, _, peer = self.activate("reader_two")
        for op in ("members", "accept", "reject", "withdraw"):
            self.assertEqual(self.post(a, op, id=peer, confirm=True).status_code, 403)
        token = self.authorize(b)
        grant = self.post(b, "list").json["connections"][0]["id"]
        self.assertEqual(self.post(a, "list").json["connections"], [])
        self.assertEqual(self.post(a, "revoke", id=grant, confirm=True).status_code, 404)
        self.assertEqual(g.access(self.links, self.db, token["access_token"])["owner"], peer)
        self.assertNotEqual(uid, peer)

    def test_interrupted_withdrawal_rolls_back_both_databases(self):
        client, _, uid = self.activate()
        token = self.authorize(client)
        with g.connect(self.links, True) as db:
            db.execute("""CREATE TRIGGER abort_update BEFORE UPDATE ON grants
                          BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        self.assertEqual(self.post(self.owner, "withdraw", id=uid, confirm=True).status_code, 503)
        self.assertEqual(self.post(client, "list").status_code, 200)
        self.assertTrue(self.policy(uid)["ok"])
        self.assertEqual(g.access(self.links, self.db, token["access_token"])["owner"], uid)
        with g.connect(self.links, True) as db:
            db.execute("DROP TRIGGER abort_update")
        self.assertEqual(self.post(self.owner, "withdraw", id=uid, confirm=True).status_code, 200)
        self.assertFalse(self.policy(uid)["ok"])

    def test_in_flight_withdrawal_discards_payload_and_preserves_peer(self):
        a, credentials, uid = self.activate()
        b, _, peer = self.activate("reader_two")
        token = self.authorize(a)
        other = self.authorize(b)

        def withdraw(*args, **kwargs):
            self.assertEqual(
                self.post(self.owner, "withdraw", id=uid, confirm=True).status_code, 200
            )
            return {"mock": "must-not-be-returned"}

        with patch.object(gateway.powerlit_tools, "call", side_effect=withdraw) as dispatch:
            result = a.post(
                g.RESOURCE,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "library_status", "arguments": {}},
                },
                headers={"Authorization": "Bearer " + token["access_token"]},
            )
        dispatch.assert_called_once()
        self.assertEqual(result.status_code, 401)
        self.assertNotIn(b"must-not-be-returned", result.data)
        self.assertFalse(self.policy(uid)["ok"])
        self.assertEqual(self.post(a, "list").status_code, 403)
        self.assertEqual(self.post(a, "login", **credentials).status_code, 403)
        with self.assertRaises(g.Problem):
            self.refresh(token)
        self.assertTrue(self.policy(peer)["ok"])
        self.assertEqual(self.post(b, "list").status_code, 200)
        renewed = self.refresh(other)
        self.assertEqual(g.access(self.links, self.db, renewed["access_token"])["owner"], peer)


if __name__ == "__main__":
    unittest.main()
