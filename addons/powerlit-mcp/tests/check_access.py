"""OAuth and project isolation with loopback-only synthetic clients."""

import asyncio
import secrets
import sqlite3
import time
from dataclasses import replace

import pytest
from oauth_helpers import GRID, HEAT, SHARED, Login, call, denied, serve, setup
from pydantic import ValidationError

from powerlit_mcp.oauth import Provider
from powerlit_mcp.permissions import Policy, Store, fingerprint
from powerlit_mcp.retrieval import Library
from powerlit_mcp.server import make_server
from powerlit_mcp.sync import restore, sync


@pytest.fixture
def lab(tmp_path, monkeypatch):
    cfg, store, policy = setup(tmp_path)
    for client in policy.clients.values():
        monkeypatch.setenv(client.secret_env, secrets.token_urlsafe(32))
    return cfg, store, policy


def run(work, lab):
    async def scenario():
        cfg, store, policy = lab
        async with serve(cfg) as http:

            def login(name):
                return Login(http, store, policy, name)

            await work(cfg, store, policy, http, login)

    asyncio.run(scenario())


def test_resource_and_client_discovery(lab):
    async def case(cfg, store, p, http, login):
        a = login("alice-grid")
        r = await http.post("/mcp", json={})
        assert (
            r.status_code == 401 and "oauth-protected-resource/mcp" in r.headers["www-authenticate"]
        )
        meta = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert (
            meta["resource"] == a.resource
            and meta["authorization_servers"][0].rstrip("/") == a.origin
        )
        auth = (await http.get("/.well-known/oauth-authorization-server")).json()
        assert auth["code_challenge_methods_supported"] == ["S256"]
        assert (
            auth["token_endpoint"] == a.origin + "/token"
            and auth["revocation_endpoint"] == a.origin + "/revoke"
        )
        assert "registration_endpoint" not in auth
        assert (await http.post("/register", json={})).status_code == 404
        assert (await a.probe({"access_token": "invalid"})).status_code == 401
        assert (
            await http.post("/mcp", headers={"Origin": "https://example.invalid"}, json={})
        ).status_code == 400
        assert (
            await http.post(
                "/mcp",
                headers=[("Authorization", "Bearer a"), ("Authorization", "Bearer b")],
                json={},
            )
        ).status_code == 400

    run(case, lab)


def test_authorization_request_validation(lab):
    async def case(cfg, store, p, http, login):
        a = login("owner-desktop")
        for override in [
            {"resource": a.origin + "/other"},
            {"code_challenge_method": "plain"},
            {"client_id": "missing"},
            {"redirect_uri": "http://127.0.0.1:9101/wrong"},
        ]:
            r = await http.get("/authorize", params={**a.query, **override})
            assert r.status_code == 400
        r = await http.get("/authorize", params={**a.query, "scope": "admin"})
        assert r.status_code == 302 and "invalid_scope" in r.headers["location"]
        r = await a.consent(decision="deny")
        assert r.status_code == 303 and "access_denied" in r.headers["location"]
        url, csrf = await a.begin()
        assert (await http.post(url, data={"decision": "allow", "csrf": csrf})).status_code == 403
        voucher = store.issue("owner-notebook")["login_code"]
        assert (await a.consent(login_code=voucher)).status_code == 403
        g = login("owner-notebook")
        assert (await g.consent(login_code=voucher)).status_code == 303
        assert (await g.consent(login_code=voucher)).status_code == 403

    run(case, lab)


def test_pkce_code_and_resource_binding(lab):
    async def case(cfg, store, p, http, login):
        a = login("owner-desktop")
        code = await a.code()
        assert (await a.exchange(code, resource=a.origin + "/other")).status_code == 400
        assert (await a.exchange(code, client_secret="unrelated")).status_code == 401
        assert (await a.exchange(code, code_verifier=secrets.token_urlsafe(48))).status_code == 400
        assert (await login("owner-notebook").exchange(code)).status_code == 400
        assert (await a.exchange(code)).status_code == 200
        assert (await a.exchange(code)).status_code == 400
        parallel = await a.code()
        attempts = await asyncio.gather(a.exchange(parallel), a.exchange(parallel))
        assert sorted(r.status_code for r in attempts) == [200, 400]

    run(case, lab)


def test_refresh_rotation_reuse_revocation(lab):
    async def case(cfg, store, p, http, login):
        a = login("owner-desktop")
        old = await a.login()
        assert (await a.refresh(old, scope="admin")).status_code == 400
        assert (await a.refresh(old, resource="urn:other")).status_code == 400
        assert (await login("owner-notebook").refresh(old)).status_code == 400
        fresh = (await a.refresh(old)).json()
        assert fresh["refresh_token"] != old["refresh_token"]
        assert (await a.probe(old)).status_code == 401
        assert (await a.probe(fresh)).status_code == 200
        assert (await a.refresh(old)).status_code == 400
        assert (await a.probe(fresh)).status_code == 401
        assert (await a.refresh(fresh)).status_code == 400
        other = await a.login()
        assert (await a.revoke(other)).status_code == 200
        assert (await a.probe(other)).status_code == 401 and (
            await a.refresh(other)
        ).status_code == 400
        data = cfg.access_db.read_bytes()
        for tokens in (old, fresh, other):
            for field in ("access_token", "refresh_token"):
                assert tokens[field].encode() not in data
        assert a.auth["client_secret"].encode() not in data

    run(case, lab)


def test_student_scope_before_ranking_and_direct_reads(lab):
    async def case(cfg, store, p, http, login):
        a, b = login("alice-grid"), login("bob-heat")
        one, two = await a.login(), await b.login()
        async with a.client(one) as s, b.client(two) as t:
            grid = await call(s, "get_paper", identifier=GRID)
            assert [m["kind"] for m in grid["materials"]] == ["original"]
            assert not (await call(t, "search", query=GRID))["results"]
            assert not (await call(t, "search", query="GridOnlyTitle"))["results"]
            assert not (await call(t, "evidence", phrase="PowerProbe", doi=GRID))["items"]
            assert not (await call(s, "search", query="HeatOnlyMarker"))["results"]
            assert not (await call(s, "search", query="HiddenMarker"))["results"]
            assert (await call(s, "evidence", phrase="PowerProbe", limit=1))["items"][0][
                "metadata"
            ]["doi"] in [GRID, SHARED]
            h = (await call(s, "evidence", phrase="GridOnlyMarker"))["items"][0]
            assert h["metadata"]["char_range"][0] > 8000
            assert len((await call(s, "context", id=h["id"]))["items"]) == 3
            for name in ("fetch", "context"):
                error = await denied(t, name, id=h["id"])
                assert "GridOnly" not in error
            for identifier in [GRID, grid["paper_id"]]:
                assert await denied(t, "get_paper", identifier=identifier) == await denied(
                    t, "get_paper", identifier="10.0000/absent"
                )
            for name in ("analysis", "examples"):
                await denied(s, name, phrase="GridOnly")
            assert (await call(t, "get_paper", identifier=SHARED))["materials"][0][
                "kind"
            ] == "writing"
            assert not (await call(t, "search", query="CommonMarker"))["results"]
            sample = (await call(t, "examples", phrase="CommonStyle"))["items"][0]
            assert sample["metadata"]["role"] == "style_only"
            await denied(t, "fetch", id=sample["id"])
            assert not (await call(t, "examples", phrase="HeatOnlyStyle"))["items"]
            state = await call(s, "library_status")
            assert state["project"] == "grid" and state["counts"]["papers"] == 2
            assert "analysis" not in state["counts"] and "issues" not in state

    run(case, lab)


def test_connection_revocation_survives_sync_and_restore(lab):
    async def case(cfg, store, p, http, login):
        a, b = login("owner-desktop"), login("owner-notebook")
        one, two = await a.login(), await b.login()
        async with a.client(one) as s, b.client(two) as t:
            assert (await call(s, "examples", phrase="GridOnlyStyle"))["items"]
            await denied(t, "examples", phrase="GridOnlyStyle")
            assert (await call(t, "analysis", phrase="GridOnlyAnalysis"))["items"]
            store.enable(a.name, False)
            assert (await a.probe(one)).status_code == 401
            assert (await a.refresh(one)).status_code == 400
            assert not store.apply(p)["changed"]
            with pytest.raises(ValueError):
                store.issue(a.name)
            with sqlite3.connect(cfg.database) as c:
                c.execute("UPDATE papers SET title='UpdatedMarker' WHERE doi=?", (GRID,))
            assert sync(cfg)["seq"] == 2
            assert (await call(t, "get_paper", identifier=GRID))["title"] == "UpdatedMarker"
            assert restore(cfg)["seq"] == 2
            assert (await a.probe(one)).status_code == 401
            store.enable(a.name, True)
            assert (await a.probe(one)).status_code == 401
            assert (await b.probe(two)).status_code == 200

    run(case, lab)


def test_membership_changes_and_expiration(lab):
    async def case(cfg, store, p, http, login):
        a, b = login("alice-grid"), login("bob-heat")
        one, two = await a.login(), await b.login()
        obj = p.model_dump(mode="json")
        obj["projects"]["grid"]["members"]["alice"]["expires"] = int(time.time()) - 1
        assert store.apply(Policy.model_validate(obj))["changed"] == [a.name]
        assert (await a.probe(one)).status_code == 401
        with pytest.raises(ValueError):
            store.issue(a.name)
        assert (await b.probe(two)).status_code == 200
        with store.db(write=True) as c:
            c.execute(
                "UPDATE sessions SET access_expiry=0 WHERE access_key=?",
                (fingerprint(two["access_token"]),),
            )
        assert (await b.probe(two)).status_code == 401
        rotated = await b.refresh(two)
        assert rotated.status_code == 200
        obj["projects"]["heat"]["papers"].pop(SHARED)
        store.apply(Policy.model_validate(obj))
        assert (await b.probe(rotated.json())).status_code == 401

    run(case, lab)


def test_parallel_projects_and_same_issuer(lab):
    async def case(cfg, store, p, http, login):
        a, b = login("owner-desktop"), login("owner-heat")
        one, two = await a.login(), await b.login()
        async with a.client(one) as s, b.client(two) as t:

            async def check(session, project, doi):
                for _ in range(5):
                    assert (await call(session, "library_status"))["project"] == project
                    hits = (await call(session, "evidence", phrase="PowerProbe"))["items"]
                    assert hits and all(x["metadata"]["doi"] in doi for x in hits)

            await asyncio.gather(check(s, "grid", {GRID, SHARED}), check(t, "heat", {HEAT}))
        assert (await Provider(store, 9999).load_access_token(one["access_token"])) is None

    run(case, lab)


def test_invalid_policy_and_no_downgrade(lab):
    cfg, store, p = lab
    with pytest.raises(ValueError, match="OAuth"):
        make_server(Library(cfg))
    with pytest.raises(ValueError):
        replace(cfg, access_db=cfg.state / "access.db")
    obj = p.model_dump(mode="json")
    obj["clients"]["desktop"]["redirect_uri"] = "https://example.invalid"
    with pytest.raises(ValidationError):
        Policy.model_validate(obj)
    with pytest.raises(ValueError):
        Store(None)
    obj = p.model_dump(mode="json")
    obj["connections"]["bob-heat"]["subject"] = "missing"
    with pytest.raises(ValueError):
        Policy.model_validate(obj)
    assert len(store.listing()) == 5
