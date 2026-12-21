"""M07 behind a path-preserving discovery route and an exact-match local proxy."""

import asyncio
import secrets

import httpx
import pytest
from oauth_helpers import setup

from powerlit_mcp.oauth import Provider
from powerlit_mcp.oauth_http import oauth_app
from powerlit_mcp.retrieval import Library

ISSUER = "https://literature.example.org/example-reader"


@pytest.mark.parametrize(
    "base",
    [
        "http://literature.example.org/mcp",
        "https://example.org",
        "https://example.org/a?x=1",
        "https://user@example.org/a",
    ],
)
def test_refuse_untrusted_issuer(base, tmp_path):
    _, store, _ = setup(tmp_path)
    with pytest.raises(ValueError, match="HTTPS issuer"):
        Provider(store, 8843, issuer=base)


def test_external_discovery_and_cookie(tmp_path, monkeypatch):
    cfg, _, policy = setup(tmp_path)
    for client in policy.clients.values():
        monkeypatch.setenv(client.secret_env, secrets.token_urlsafe(32))
    app = oauth_app(Library(cfg), 8843, issuer=ISSUER)

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://127.0.0.1:8843"
        ) as client:
            r = await client.post("/mcp", json={}, headers={"x-forwarded-host": "bad.invalid"})
            assert r.status_code == 401
            assert "bad.invalid" not in r.headers["www-authenticate"]
            assert (
                "https://literature.example.org/.well-known/oauth-protected-resource/example-reader/mcp"
                in r.headers["www-authenticate"]
            )
            protected = (
                await client.get("/.well-known/oauth-protected-resource/example-reader/mcp")
            ).json()
            assert protected["resource"] == ISSUER + "/mcp" and protected[
                "authorization_servers"
            ] == [ISSUER]
            meta = (await client.get("/.well-known/oauth-authorization-server")).json()
            for endpoint, slug in [
                ("authorization_endpoint", "authorize"),
                ("token_endpoint", "token"),
                ("revocation_endpoint", "revoke"),
            ]:
                assert meta[endpoint] == ISSUER + "/" + slug
            req = {
                "client_id": "desktop",
                "state": "synthetic-state",
                "redirect_uri": policy.clients["desktop"].redirect_uri,
                "response_type": "code",
                "code_challenge": "A" * 43,
                "code_challenge_method": "S256",
                "resource": ISSUER + "/mcp",
            }
            r = await client.get("/authorize", params=req)
            assert r.status_code == 302 and r.headers["location"].startswith(ISSUER + "/consent?")
            page = await client.get(r.headers["location"].removeprefix(ISSUER))
            header = page.headers["set-cookie"].lower()
            assert all(
                x in header
                for x in ["secure", "httponly", "samesite=strict", "path=/example-reader/consent"]
            )
            assert (
                await client.get(
                    "/authorize",
                    params={**req, "resource": "https://literature.example.org/other/mcp"},
                )
            ).status_code == 400

    asyncio.run(scenario())
