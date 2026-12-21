"""Test-only local OAuth client. Never contact an external service or follow callbacks."""

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from powerlit_mcp.config import Config
from powerlit_mcp.oauth_http import oauth_app
from powerlit_mcp.permissions import Policy, Store
from powerlit_mcp.retrieval import Library
from powerlit_mcp.source import canonical, digest
from powerlit_mcp.sync import sync

EXAMPLE = Path(__file__).resolve().parents[1] / "config/policy.example.json"
GRID = "10.0000/unit.grid"
HEAT = "10.0000/unit.heat"
SHARED = "10.0000/unit.shared"


def setup(root):
    cfg = Config(
        root / "source" / "literature",
        root / "receiver",
        examples=root / "source" / "examples.jsonl",
        outbox=root / "outbox",
        access_db=root / "control" / "access.sqlite",
    )
    cfg.database.parent.mkdir(parents=True)
    cfg.corpus.mkdir()
    examples = []
    with closing(sqlite3.connect(cfg.database)) as c, c:
        c.execute(
            "CREATE TABLE papers(dedupe_key PRIMARY KEY,doi,title,parsed_json_path,analysis_json_path,year)"
        )
        for doi, word in [
            (GRID, "GridOnly"),
            (HEAT, "HeatOnly"),
            (SHARED, "Common"),
            ("10.0000/unit.hidden", "Hidden"),
        ]:
            # Deliberately make unauthorized hits rank high in the combined index.
            text = (
                "# " + word + "\n\n" + ("PowerProbe " * 30 if word == "Hidden" else "PowerProbe ")
            )
            text += (
                "\n\n"
                + "Feeder loading. " * 550
                + "\n\n## Results\n\n"
                + word
                + "Marker 运行约束。\n\n"
                + word
                + "Context"
            )
            data = canonical({"doi": doi, "content": text, "title": word})
            (cfg.corpus / (word + ".json")).write_bytes(data)
            (cfg.corpus / (word + "-analysis.json")).write_bytes(
                canonical({"doi": doi, "analysis": {"methods": [word + "Analysis"]}})
            )
            examples.append(
                canonical(
                    {
                        "doi": doi,
                        "text": word + "Style",
                        "purpose": "discussion",
                        "provenance": "synthetic",
                        "source_version": digest(data),
                    }
                )
            )
            c.execute(
                "INSERT INTO papers VALUES(?,?,?,?,?,?)",
                (doi, doi, word + "Title", word + ".json", word + "-analysis.json", 2026),
            )
    cfg.examples.write_bytes(b"\n".join(examples))
    sync(cfg)
    store = Store(cfg.access_db)
    policy = Policy.model_validate_json(EXAMPLE.read_bytes())
    store.apply(policy)
    return cfg, store, policy


@asynccontextmanager
async def serve(cfg):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    app = oauth_app(Library(cfg), port)
    srv = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            access_log=False,
            log_level="critical",
            proxy_headers=False,
        )
    )
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    try:
        for _ in range(250):
            if srv.started:
                break
            if task.done():
                await task
            await asyncio.sleep(0.02)
        assert srv.started
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, follow_redirects=False, timeout=10
        ) as http:
            yield http
    finally:
        srv.should_exit = True
        await task
        sock.close()


class Login:
    def __init__(self, http, store, policy, name):
        self.http = http
        self.origin = str(http.base_url).rstrip("/")
        self.resource = self.origin + "/mcp"
        client = policy.connections[name].client
        reg = policy.clients[client]
        self.store, self.name = store, name
        self.verifier = secrets.token_urlsafe(48)
        self.challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        self.query = {
            "client_id": client,
            "scope": "powerlit.read",
            "response_type": "code",
            "redirect_uri": reg.redirect_uri,
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
            "resource": self.resource,
            "state": secrets.token_urlsafe(),
        }
        self.auth = {"client_id": client, "client_secret": os.environ[reg.secret_env]}

    async def begin(self):
        r = await self.http.get("/authorize", params=self.query)
        assert r.status_code == 302, r.status_code
        target = r.headers["location"]
        assert target.startswith(self.origin + "/consent?")
        r = await self.http.get(target)
        assert r.status_code == 200
        return target, re.search(r'name="csrf" value="([^"]+)"', r.text)[1]

    async def consent(self, *, decision="allow", login_code=None):
        url, csrf = await self.begin()
        if login_code is None:
            login_code = self.store.issue(self.name)["login_code"]
        return await self.http.post(
            url,
            headers={"Origin": self.origin},
            data={"csrf": csrf, "login_code": login_code, "decision": decision},
        )

    async def code(self):
        r = await self.consent()
        assert r.status_code == 303, r.status_code
        assert r.headers["location"].startswith(self.query["redirect_uri"] + "?")
        reply = parse_qs(urlsplit(r.headers["location"]).query)
        assert reply["state"] == [self.query["state"]]
        assert reply["iss"][0].rstrip("/") == self.origin
        return reply["code"][0]

    async def exchange(self, code, **overrides):
        data = dict(
            **self.auth,
            grant_type="authorization_code",
            redirect_uri=self.query["redirect_uri"],
            resource=self.resource,
            code_verifier=self.verifier,
            code=code,
        )
        return await self.http.post("/token", data={**data, **overrides})

    async def login(self):
        r = await self.exchange(await self.code())
        assert r.status_code == 200, r.status_code
        return r.json()

    async def refresh(self, tokens, **overrides):
        data = dict(
            **self.auth,
            grant_type="refresh_token",
            resource=self.resource,
            refresh_token=tokens["refresh_token"],
        )
        return await self.http.post("/token", data={**data, **overrides})

    async def revoke(self, tokens):
        return await self.http.post("/revoke", data={**self.auth, "token": tokens["access_token"]})

    async def probe(self, tokens):
        return await self.http.post(
            "/mcp",
            headers={
                "authorization": "Bearer " + tokens["access_token"],
                "accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )

    @asynccontextmanager
    async def client(self, tokens):
        async with (
            httpx.AsyncClient(
                trust_env=False,
                headers={"Authorization": "Bearer " + tokens["access_token"]},
                timeout=15,
            ) as http,
            streamable_http_client(self.resource, http_client=http) as (r, w, _),
            ClientSession(r, w) as s,
        ):
            await s.initialize()
            yield s


async def call(s, name, **arguments):
    result = await s.call_tool(name, arguments)
    assert not result.isError, name
    assert result.structuredContent == json.loads(result.content[0].text)
    return result.structuredContent


async def denied(s, name, **arguments):
    result = await s.call_tool(name, arguments)
    assert result.isError and not result.structuredContent, name
    return result.content[0].text
