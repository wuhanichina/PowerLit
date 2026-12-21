import asyncio
import secrets

import pytest
from oauth_helpers import Login, serve, setup

from powerlit_mcp.permissions import Policy


def test_apply_does_not_reactivate_suspended_connection(tmp_path):
    _, store, policy = setup(tmp_path)
    store.enable("owner-desktop", False)
    obj = policy.model_dump(mode="json")
    obj["projects"]["grid"]["papers"].pop("10.0000/unit.shared")
    store.apply(Policy.model_validate(obj))
    with pytest.raises(ValueError, match="not available"):
        store.issue("owner-desktop")
    assert store.issue("owner-notebook")["project"] == "grid"


def test_inflight_revocation_and_untrusted_arguments(tmp_path, monkeypatch):
    cfg, admin, policy = setup(tmp_path)
    for value in policy.clients.values():
        monkeypatch.setenv(value.secret_env, secrets.token_urlsafe(32))

    async def exercise():
        async with serve(cfg) as http:
            student = Login(http, admin, policy, "alice-grid")
            expired = admin.issue(student.name)["login_code"]
            with admin.db(write=True) as c:
                c.execute("UPDATE logins SET expiry=0")
            assert (await student.consent(login_code=expired)).status_code == 403
            pending = await student.code()
            admin.enable(student.name, False)
            admin.enable(student.name, True)
            assert (await student.exchange(pending)).status_code == 400
            tokens = await student.login()
            async with student.client(tokens) as s:
                r = await s.call_tool(
                    "search", {"query": "HeatOnlyMarker", "project": "heat", "subject": "owner"}
                )
                assert r.isError or r.structuredContent == {"results": []}
                r = await s.call_tool(
                    "analysis", {"phrase": "GridOnlyAnalysis", "subject": "owner"}
                )
                assert r.isError and not r.structuredContent

    asyncio.run(exercise())
