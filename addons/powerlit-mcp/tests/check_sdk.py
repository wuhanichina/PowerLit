"""Pre-registered official SDK OAuth client with a local user-agent callback."""

import asyncio
import re
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx
from check_transport import TOOLS
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull
from oauth_helpers import Login, call, serve, setup


class Memory:
    def __init__(self, info):
        self.info = info
        self.tokens = None

    async def get_client_info(self):
        return self.info

    async def set_client_info(self, client_info):
        raise AssertionError("unexpected dynamic registration")

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens


async def sdk_login(browser, store, policy, name):
    login = Login(browser, store, policy, name)
    info = OAuthClientInformationFull(
        **login.auth,
        redirect_uris=[login.query["redirect_uri"]],
        token_endpoint_auth_method="client_secret_post",
        scope="powerlit.read",
    )
    memory = Memory(info)
    callback = {}

    async def approve(url):
        assert url.startswith(login.origin + "/authorize?")
        r = await browser.get(url)
        assert r.status_code == 302, r.status_code
        form = r.headers["location"]
        assert form.startswith(login.origin + "/consent?")
        page = await browser.get(form)
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
        r = await browser.post(
            form,
            headers={"Origin": login.origin},
            data={"csrf": csrf, "login_code": store.issue(name)["login_code"], "decision": "allow"},
        )
        assert r.status_code == 303
        location = r.headers["location"]
        assert location.startswith(login.query["redirect_uri"] + "?")
        callback.update(parse_qs(urlsplit(location).query))
        assert callback["iss"][0].rstrip("/") == login.origin

    async def receive():
        return callback["code"][0], callback["state"][0]

    auth = OAuthClientProvider(
        server_url=login.resource,
        client_metadata=info,
        storage=memory,
        redirect_handler=approve,
        callback_handler=receive,
    )
    async with (
        httpx.AsyncClient(auth=auth, trust_env=False, timeout=15) as http,
        streamable_http_client(login.resource, http_client=http) as (r, w, _),
        ClientSession(r, w) as session,
    ):
        protocol = (await session.initialize()).protocolVersion
        status = await call(session, "library_status")
        tools = await session.list_tools()
        assert {t.name for t in tools.tools} == TOOLS
        catalog = await call(session, "list_papers")
        ids = policy.access(name).allowed["original"]
        assert [item["paper_id"] for item in catalog["items"]] == sorted(ids)
        refs = [{k: item[k] for k in ("paper_id", "version")} for item in catalog["items"]]
        page = await call(session, "read_papers", snapshot=catalog["snapshot"], papers=refs)
        assert page["items"][0]["paper_id"] == refs[0]["paper_id"]
        assert all(i["kind"] == "original" for i in page["items"])
    assert memory.tokens and memory.tokens.refresh_token
    assert (await login.revoke(memory.tokens.model_dump())).status_code == 200
    return {"protocol": protocol, "tools": len(tools.tools), "project": status["project"]}


def test_official_sdk(tmp_path, monkeypatch):
    cfg, store, policy = setup(tmp_path)
    for client in policy.clients.values():
        monkeypatch.setenv(client.secret_env, secrets.token_urlsafe(32))

    async def scenario():
        async with serve(cfg) as browser:
            result = await sdk_login(browser, store, policy, "owner-desktop")
            assert result["project"] == "grid"

    asyncio.run(scenario())
