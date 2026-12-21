"""M05 synthetic authorization exercise. All HTTP traffic stays on 127.0.0.1."""

import argparse
import asyncio
import json
import os
import secrets
import sqlite3
from contextlib import AsyncExitStack, closing
from pathlib import Path

from check_sdk import sdk_login
from oauth_helpers import GRID, HEAT, SHARED, Login, call, denied, serve, setup

from powerlit_mcp.sync import restore, sync


async def verify(root):
    root.mkdir(parents=True, exist_ok=False)
    cfg, admin, policy = setup(root)
    (root / "access.toml").write_text(
        "\n".join(
            f"{key} = {json.dumps(str(getattr(cfg, key)))}"
            for key in ("library", "state", "examples", "outbox", "access_db")
        )
        + "\n",
        encoding="utf8",
    )
    (root / "policy.local.json").write_text(policy.model_dump_json(indent=2), encoding="utf8")
    for client in policy.clients.values():
        os.environ[client.secret_env] = secrets.token_urlsafe(32)
    report = {"synthetic": True, "sdk": {}, "visibility": {}}
    async with serve(cfg) as http:
        clients = {k: Login(http, admin, policy, k) for k in policy.connections}
        for name in clients:
            report["sdk"][name] = await sdk_login(http, admin, policy, name)
        tokens = {k: await a.login() for k, a in clients.items()}
        async with AsyncExitStack() as stack:
            sessions = {
                k: await stack.enter_async_context(a.client(tokens[k])) for k, a in clients.items()
            }
            for k, s in sessions.items():
                report["visibility"][k] = await call(s, "library_status")
            desktop, notebook, alice, bob = (
                sessions[k] for k in ("owner-desktop", "owner-notebook", "alice-grid", "bob-heat")
            )
            result = (await call(desktop, "evidence", phrase="GridOnlyMarker"))["items"][0]
            assert result["metadata"]["char_range"][0] > 8000
            for name in ("context", "fetch"):
                await denied(bob, name, id=result["id"])
            for value in (GRID, result["metadata"]["paper_id"]):
                await denied(bob, "get_paper", identifier=value)
            expected = {
                "owner-desktop": {GRID, SHARED},
                "owner-notebook": {GRID, SHARED},
                "owner-heat": {HEAT},
                "alice-grid": {GRID, SHARED},
                "bob-heat": {HEAT},
            }

            async def test_connection(k):
                for _ in range(20):
                    rows = (await call(sessions[k], "evidence", phrase="PowerProbe"))["items"]
                    assert {x["metadata"]["doi"] for x in rows} == expected[k]

            await asyncio.gather(*(test_connection(k) for k in sessions))
            report["concurrent_calls"] = len(sessions) * 20
            report["visible_sets_match"] = True
            assert (await call(desktop, "examples", phrase="GridOnlyStyle"))["items"]
            assert (await call(notebook, "analysis", phrase="GridOnlyAnalysis"))["items"]
            await denied(notebook, "examples", phrase="GridOnlyStyle")
            await denied(alice, "analysis", phrase="GridOnlyAnalysis")
            await denied(alice, "examples", phrase="GridOnlyStyle")
            assert not (await call(bob, "search", query="CommonMarker"))["results"]
            assert (await call(bob, "examples", phrase="CommonStyle"))["items"]
            report["shared_paper_distinct_rights"] = True
            admin.enable("owner-desktop", False)
            owner = clients["owner-desktop"]
            assert (await owner.probe(tokens[owner.name])).status_code == 401
            with closing(sqlite3.connect(cfg.database)) as c, c:
                c.execute("UPDATE papers SET title='RevisedTitle' WHERE doi=?", (GRID,))
            report["sync_seq"] = sync(cfg)["seq"]
            assert (await call(notebook, "get_paper", identifier=GRID))["title"] == "RevisedTitle"
            report["restore_seq"] = restore(cfg)["seq"]
            assert (await owner.probe(tokens[owner.name])).status_code == 401
            assert (await owner.refresh(tokens[owner.name])).status_code == 400
            assert (await call(notebook, "get_paper", identifier=GRID))["title"] == "RevisedTitle"
            report["revocation_across_restore"] = True
            admin.enable("owner-desktop", True)
            assert (await owner.probe(tokens[owner.name])).status_code == 401
        student = clients["alice-grid"]
        first = tokens[student.name]
        replacement = (await student.refresh(first)).json()
        assert (await student.probe(first)).status_code == 401
        assert (await student.probe(replacement)).status_code == 200
        assert (await student.refresh(first)).status_code == 400
        assert (await student.probe(replacement)).status_code == 401
        report["rotation_and_replay_revocation"] = True
        for k, a in clients.items():
            await a.revoke(tokens[k])
    report["remaining_sessions"] = sum(x["sessions"] for x in admin.listing())
    assert not report["remaining_sessions"]
    report["passed"] = True
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("run with Python assertions enabled")
    root = args.root.resolve()
    data = json.dumps(asyncio.run(verify(root)), ensure_ascii=False, indent=2)
    (root / "results.json").write_text(data + "\n", encoding="utf8")
    print(data)
