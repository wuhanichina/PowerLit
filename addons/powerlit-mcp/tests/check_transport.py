import asyncio
import json
import secrets
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import check_local
import httpx
import pytest
import uvicorn
from check_local import DOI, HIT
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from powerlit_mcp.indexing import build
from powerlit_mcp.retrieval import Library
from powerlit_mcp.server import loopback_app, make_server

TOOLS = {
    "search",
    "fetch",
    "get_paper",
    "evidence",
    "context",
    "analysis",
    "examples",
    "library_status",
    "list_papers",
    "read_papers",
}
config_fixture = check_local.cfg


async def call(session, name, **kwargs):
    reply = await session.call_tool(name, kwargs)
    assert not reply.isError, name
    assert json.loads(reply.content[0].text) == reply.structuredContent
    return reply.structuredContent


async def exercise(s):
    await s.initialize()
    tools = (await s.list_tools()).tools
    assert {x.name for x in tools} == TOOLS
    assert all(x.annotations.readOnlyHint and x.outputSchema for x in tools)
    assert (await call(s, "library_status"))["counts"]["original"] == 2
    catalog = await call(s, "list_papers")
    assert catalog["readable_total"] == 2
    refs = [{k: item[k] for k in ("paper_id", "version")} for item in catalog["items"]]
    args = {"papers": refs, "snapshot": catalog["snapshot"]}
    result = await call(s, "read_papers", **args)
    assert result["done"] and {i["text"] for i in result["items"]} == {
        check_local.TEXT,
        "NoDoiMarker and some text",
    }
    assert (await s.call_tool("read_papers", args | {"kind": "analysis"})).isError
    assert (await s.call_tool("list_papers", {"limit": True})).isError
    title = await call(s, "get_paper", identifier=DOI)
    assert title["materials"][0]["kind"] == "original"
    hit = (await call(s, "search", query=HIT))["results"][0]
    result = await call(s, "fetch", id=hit["id"])
    assert HIT in result["text"]
    assert (await call(s, "evidence", phrase="无功备用"))["items"] == [result]
    assert len((await call(s, "context", id=hit["id"]))["items"]) == 3
    for name, q in [("analysis", "CardOnlyMethod"), ("examples", "StyleOnlyMarker")]:
        item = (await call(s, name, phrase=q))["items"][0]
        assert (await s.call_tool("fetch", {"id": item["id"]})).isError
    assert (await s.call_tool("context", {"id": "invalid"})).isError


@asynccontextmanager
async def local_server(lib, token):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    app = loopback_app(make_server(lib), token)
    config = uvicorn.Config(
        app, host="127.0.0.1", access_log=False, log_level="critical", proxy_headers=False
    )
    srv = uvicorn.Server(config)
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    try:
        for _ in range(250):
            if srv.started:
                break
            if task.done():
                await task
            await asyncio.sleep(0.02)
        assert srv.started
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    finally:
        srv.should_exit = True
        await task
        sock.close()


async def roundtrip(config):
    token = secrets.token_urlsafe(32)
    async with (
        local_server(Library(config), token) as url,
        httpx.AsyncClient(trust_env=False) as http,
    ):
        for headers in [{}, {"Authorization": "Bearer bad"}]:
            assert (await http.post(url, json={}, headers=headers)).status_code == 401
        http.headers["Authorization"] = "Bearer " + token
        async with (
            streamable_http_client(url, http_client=http) as (r, w, _),
            ClientSession(r, w) as s,
        ):
            await exercise(s)


def test_http(config_fixture):
    cfg = config_fixture
    build(cfg)
    with pytest.raises(ValueError):
        loopback_app(make_server(Library(cfg)), "")
    asyncio.run(roundtrip(cfg))


def test_stdio(config_fixture, tmp_path):
    cfg = config_fixture
    build(cfg)
    path = tmp_path / "local.toml"
    path.write_text(f"library='{cfg.library}'\nstate='{cfg.state}'\n", encoding="utf8")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "powerlit_mcp", "--config", str(path), "serve"],
        env={
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await exercise(s)

    asyncio.run(run())
