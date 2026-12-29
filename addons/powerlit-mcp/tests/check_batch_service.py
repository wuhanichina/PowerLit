"""The same affirmative authorization is required for every role and every page."""

import json

import pytest
from check_batch_catalog import library, query, ref

from powerlit_mcp.catalog import owner
from powerlit_mcp.catalog.batch_service import BatchReader
from powerlit_mcp.catalog.reader import Problem

catalog_fixture = library


@pytest.fixture
def reader(catalog_fixture):
    e = catalog_fixture
    e.engine = BatchReader(e.root / "library.sqlite", None, e.policy)
    return e


def request(e, auth, who=None, logs=None):
    sender = query(e, who=who, auth=auth, logs=logs)
    page = owner.call("list_papers", {}, sender)
    return owner.call(
        "read_papers",
        {
            "snapshot": page["snapshot"],
            "papers": [ref(e.pid, e.ver)],
        },
        sender,
    )


@pytest.mark.parametrize("role", ["owner", "trusted_reader", "teacher", "student"])
@pytest.mark.parametrize("decision", ["yes", "absent", "false", "null", "nonboolean", "no_allow"])
def test_same_decision_for_every_role(reader, role, decision):
    e = reader
    e.set_policy("approve-read")
    who = e.owner if role in ("owner", "trusted_reader") else e.student

    def authorize(q):
        result = e.auth(q) | {"principal_role": role}
        if q["operation"] == "read":
            assert (q["paper_id"], q["version"]) == (e.pid, e.ver)
            if decision == "absent":
                result.pop("read")
            elif decision == "no_allow":
                result.pop("allow")
            else:
                result["read"] = {"yes": True, "false": False, "null": None, "nonboolean": 1}[
                    decision
                ]
        return result

    if decision == "yes":
        assert request(e, authorize, who)["done"]
    else:
        with pytest.raises(Problem):
            request(e, authorize, who)


@pytest.mark.parametrize(
    "tool", ["catalog.search", "catalog.describe", "fetch", "context", "submit"]
)
def test_no_other_tools(reader, tool):
    with pytest.raises(Problem):
        reader.call(
            reader.owner | {"tool": tool}, lambda _: pytest.fail("unexpected authorization query")
        )


@pytest.mark.parametrize(
    "denial",
    [
        {"allow": False},
        {"allowed_parts": [1]},
        {"principal_role": "trusted_reader"},
        {"filters": [{}]},
        {"mode": "subset"},
    ],
)
def test_restricted_access(reader, denial):
    def callback(q):
        result = reader.auth(q)
        if q["operation"] == "read":
            result.update(denial)
        return result

    with pytest.raises(Problem):
        request(reader, callback)


@pytest.mark.parametrize("revoke", ["deny", "policy", "revision", "missing"])
def test_lost_permission_stops_delivery(reader, revoke):
    e = reader
    checks = 0
    events = []

    def callback(q):
        nonlocal checks
        result = e.auth(q)
        if q["operation"] == "read":
            checks += 1
            if checks == 2:
                if revoke == "deny":
                    result["read"] = False
                elif revoke == "missing":
                    result.pop("read")
                elif revoke == "policy":
                    e.policy.write_text(json.dumps({"withdrawn": [e.pid], "grants": {}}))
                else:
                    result["scope_rev"] = "changed"
        return result

    with pytest.raises(Problem):
        request(e, callback, logs=events)
    assert checks == 2 and [event["tool"] for event in events] == ["catalog.list_papers"]


@pytest.mark.parametrize("user, peer", [(1, 1), (1, 0), (0, 1)])
def test_service_rejects_privileged_or_identical_peers(monkeypatch, user, peer, tmp_path):
    import sys
    from types import SimpleNamespace

    from powerlit_mcp.catalog import batch_service as mod

    monkeypatch.setattr(mod.sys, "platform", "linux")
    monkeypatch.setattr(mod.os, "geteuid", lambda: user, raising=False)
    account = SimpleNamespace(getpwnam=lambda name: SimpleNamespace(pw_uid=peer))
    monkeypatch.setitem(sys.modules, "pwd", account)
    argv = ["reader", "--peer-user", "demo"]
    for key in ("socket", "callback", "database", "policy"):
        argv.extend(["--" + key, str(tmp_path / key)])
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(mod, "BatchReader", lambda *_: pytest.fail("unexpected catalogue access"))
    with pytest.raises(Problem):
        mod.main()


def test_shorter_deadline_during_recheck(reader, monkeypatch):
    import time

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    events = []
    reads = []

    def callback(q):
        nonlocal now
        answer = reader.auth(q) | {"expires_at": 0}
        if q["operation"] == "read":
            reads.append(q["paper_id"])
            if len(reads) == 3:
                answer["expires_at"] = now + 1
            elif len(reads) == 4:
                now += 2
        return answer

    sender = query(reader, auth=callback, logs=events)
    snapshot = owner.call("list_papers", {}, sender)["snapshot"]
    refs = [ref(reader.pid, reader.ver), ref(reader.peer, reader.ver)]
    with pytest.raises(Problem, match="scope_changed"):
        owner.call("read_papers", {"snapshot": snapshot, "papers": refs}, sender)
    assert reads == [reader.pid, reader.peer] * 2
    assert [e["tool"] for e in events] == ["catalog.list_papers"]


@pytest.mark.parametrize("ttl", [0, 15])
def test_earliest_grant_page_deadline(reader, monkeypatch, ttl):
    import time

    from powerlit_mcp.catalog import batch_reader

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)

    def authorize(q):
        rule = reader.auth(q) | {"expires_at": 0, "scope_cache_seconds": ttl}
        if not q["cursor"]:
            return rule | {"next_cursor": "second"}
        return rule | {
            "expires_at": now + 5,
            "papers": [{"paper_id": reader.peer, "version": reader.ver, "read": False}],
        }

    events = []
    send = query(reader, who=reader.student, auth=authorize, logs=events)
    assert owner.call("list_papers", {}, send)["total"] == 2
    original = batch_reader._generation
    visits = 0

    def generation(db):
        nonlocal now, visits
        visits += 1
        if visits == 2:
            now += 5
        return original(db)

    monkeypatch.setattr(batch_reader, "_generation", generation)
    with pytest.raises(Problem, match="scope_changed"):
        owner.call("list_papers", {}, send)
    assert len(events) == 1
