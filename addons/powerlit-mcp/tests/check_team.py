"""Local SDK and synthetic response checks for the restricted stdio reader. No external calls."""

import asyncio
import json
import sys
from email.message import Message
from hashlib import sha256
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from powerlit_mcp import team

USER_KEY = "aha_" + "X" * 43
TASK = "t_" + "e" * 32


@pytest.fixture(autouse=True)
def test_destination(monkeypatch):
    monkeypatch.setattr(team, "HOST", "reader.example.org")


def test_host_requires_explicit_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("POWERLIT_TEAM_HOST", raising=False)
    assert team.configured_host() is None
    monkeypatch.setattr(team, "HOST", None)
    with pytest.raises(ValueError):
        team.Agent(USER_KEY)
    p = tmp_path / ".config" / "powerlit-mcp" / "team-host"
    p.parent.mkdir(parents=True)
    p.write_text("reader.example.org\n", encoding="ascii")
    assert team.configured_host() == "reader.example.org"
    monkeypatch.setenv("POWERLIT_TEAM_HOST", "Second.Example.org")
    assert team.configured_host() == "second.example.org"
    for value in (
        "",
        "https://example.org",
        "someone@example.org",
        "example.org:80",
        "example.org/path",
        "127.0.0.1",
    ):
        monkeypatch.setenv("POWERLIT_TEAM_HOST", value)
        with pytest.raises(ValueError):
            team.configured_host()


def sample():
    text = "synthetic original 数据"
    return {
        "items": [
            {
                "page": 3,
                "paragraph": 13,
                "part": 14,
                "fragment_id": "1" * 64 + ".14",
                "text": text,
                "section": "Results",
                "version": "2" * 64,
                "generation": "3" * 32,
                "doi": "10.0000/study",
                "char_range": [100, 100 + len(text)],
                "text_sha256": sha256(text.encode()).hexdigest(),
                "unauthorized": "x",
            }
        ],
        "case": "pl-03",
        "credit": "Example",
        "receipt": "e" * 24,
        "utc": "2026-12-20T12:10:00+00:00",
    }


class Local:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        self.calls = []

    def __call__(self, host, timeout):
        assert host == "reader.example.org" and timeout > 0
        return self

    def request(self, method, path, body, headers):
        assert method == "POST" and path.startswith("/research/agent/")
        assert headers["Authorization"] == "Bearer " + USER_KEY
        self.calls.append((path, json.loads(body)))

    def getresponse(self):
        return self

    def read(self, size):
        return json.dumps(self.payload).encode()[:size]

    def close(self):
        pass


def test_normalized_fields(monkeypatch):
    local = Local(sample())
    monkeypatch.setattr(team.http.client, "HTTPSConnection", local)
    reader = team.Agent(USER_KEY)
    result = reader.read("fetch", task=TASK, part=14)
    assert result["ok"] and result["items"][0]["text"].endswith("数据")
    assert "unauthorized" not in result["items"][0]
    assert result["task"] == TASK and result["receipt"] == "e" * 24
    assert reader.read("context", task=TASK, part=14)["ok"]
    assert reader.read("search", task=TASK, query="storage", section="Body", limit=3)["ok"]
    local.payload = {
        "tasks": [
            {
                "id": TASK,
                "title": "T",
                "question": "Q",
                "case": "pl-03",
                "doi": "10.0000/study",
                "expires": 123,
                "token": USER_KEY,
            }
        ]
    }
    queue = reader.read("tasks")
    assert queue["ok"] and USER_KEY not in str(queue)
    assert len(local.calls) == 4


def test_no_write_or_passthrough(monkeypatch):
    local = Local({})
    monkeypatch.setattr(team.http.client, "HTTPSConnection", local)
    reader = team.Agent(USER_KEY)
    for args in [
        {"task": TASK, "part": 1, "url": "https://example.org"},
        {"task": TASK, "part": False},
        {"task": "wrong", "part": 1},
    ]:
        assert not reader.read("fetch", **args)["ok"]
    for tool in ["submit", "/other", "application", "issue", "send", "agent"]:
        assert not reader.read(tool)["ok"]
    assert local.calls == []
    with pytest.raises(ValueError):
        team.Agent("")


def test_v2_edition_without_doi_and_private_parts(monkeypatch):
    spec = {"paper_id": "a" * 64, "version": "2" * 64}
    task = {
        "id": TASK,
        "title": "synthetic",
        "question": "Q",
        "case": "doc_example",
        "doi": "",
        "expires": 500,
        "visibility": "private",
        "allowed_parts": [14],
        **spec,
    }
    local = Local({"tasks": [task]})
    monkeypatch.setattr(team.http.client, "HTTPSConnection", local)
    reader = team.Agent(USER_KEY)
    assert reader.read("tasks")["tasks"] == [task]
    task["allowed_parts"] = [True]
    assert not reader.read("tasks")["ok"]
    value = sample()
    value.pop("case")
    value.update(spec)
    token = sha256(
        json.dumps(
            [1, spec["paper_id"], "original", spec["version"]], separators=(",", ":")
        ).encode()
    ).hexdigest()
    row = value["items"][0]
    row.update(spec, doi="", source_grant_id="c" * 64, fragment_id=token + ".14")
    local.payload = value
    assert reader.read("fetch", task=TASK, part=14)["items"][0]["paper_id"] == spec["paper_id"]
    row["paper_id"] = "d" * 64
    assert not reader.read("fetch", task=TASK, part=14)["ok"]
    value["paper_id"] = "d" * 64
    assert not reader.read("fetch", task=TASK, part=14)["ok"]


def test_reject_wrong_locator_and_leaks(monkeypatch):
    local = Local(sample())
    monkeypatch.setattr(team.http.client, "HTTPSConnection", local)
    reader = team.Agent(USER_KEY)
    for key, value in (
        ("text", "altered"),
        ("char_range", [0, 12]),
        ("part", 1),
        ("paragraph", False),
        ("page", -1),
        ("doi", ""),
        ("fragment_id", "a" * 64 + ".15"),
        ("text_sha256", "1" * 64),
    ):
        local.payload = sample()
        local.payload["items"][0][key] = value
        assert not reader.read("fetch", task=TASK, part=14)["ok"]
    local.payload = sample()
    local.payload["credit"] = USER_KEY
    assert reader.read("fetch", task=TASK, part=14)["ok"] is False
    for status in [301, 401, 403, 404, 409, 410, 429, 500, 502]:
        local.status = status
        res = reader.read("tasks")
        assert res["ok"] is False and USER_KEY not in str(res)


def test_stdio_handshake():
    src = Path(__file__).resolve().parents[1] / "src"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "powerlit_mcp.team"],
        env={
            "PYTHONPATH": str(src),
            "PYTHONUTF8": "1",
            team.ENV: USER_KEY,
            "POWERLIT_TEAM_HOST": "reader.example.org",
        },
    )

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            available = (await session.list_tools()).tools
            assert {t.name for t in available} == {"tasks", "fetch", "search", "context"}
            assert all(
                t.annotations.readOnlyHint and not t.annotations.destructiveHint for t in available
            )
            for t in available:
                assert not set(t.inputSchema["properties"]).intersection(
                    {"url", "subject", "project", "token", "agent"}
                )
            bad = await session.call_tool("fetch", {"task": "bad", "part": 1})
            assert bad.isError
            assert USER_KEY not in str(available) + str(bad)

    asyncio.run(run())
