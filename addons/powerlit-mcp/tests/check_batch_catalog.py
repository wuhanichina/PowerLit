"""Use the same v2 callback as the deployed-style adapter, with synthetic editions."""

import json
from unittest.mock import patch

import check_catalog
import pytest

from powerlit_mcp import batch
from powerlit_mcp.catalog import owner
from powerlit_mcp.catalog.reader import Problem
from powerlit_mcp.source import canonical, digest


@pytest.fixture
def library():
    e = check_catalog.Exercise()
    e.setUp()
    try:
        yield e
    finally:
        e.doCleanups()


def query(e, who=None, auth=None, logs=None):
    def invoke(q):
        assert not set(q) & {"project", "agent", "subject", "operation", "task"}
        ident = who or e.owner
        op = (
            ("catalog" if ident["project"] else "select")
            if q["tool"].startswith("catalog.")
            else "read"
        )
        payload = ident | q | {"operation": op}
        return json.loads(
            e.engine.handle(
                payload,
                auth or e.auth,
                lambda event: logs.append(event) if logs is not None else None,
            )
        )

    return invoke


def ref(pid, ver):
    return {"paper_id": pid, "version": ver}


def test_multi_edition_originals(library):
    e = library
    logs = []
    send = query(e, logs=logs)
    body = "电网😀\r\n" + ("传输网络 " * 2200) + "\n\n# References\n\n[1] tail"
    e.send([e.record(e.pid, e.ver, body)])
    expected = {
        e.pid: "## Results\n\n" + body + "\n\n储能负荷",
        e.peer: "## Results\n\ntest second\n\n储能负荷",
    }
    first = owner.call("list_papers", {"limit": 1}, send)
    assert first["offset"] == 0 and first["total"] == first["readable_total"] == 2
    snap = first["snapshot"]
    second = owner.call("list_papers", {"snapshot": snap, "cursor": first["next_cursor"]}, send)
    assert second["offset"] == 1 and second["done"] and not second["next_cursor"]
    items = first["items"] + second["items"]
    assert [r["paper_id"] for r in items] == sorted(expected) and all(not r["doi"] for r in items)
    assert (
        digest("".join(f"{pid}\t{e.ver}\n" for pid in sorted(expected)).encode())
        == first["manifest_sha256"]
    )
    req = {"papers": [ref(e.peer, e.ver), ref(e.pid, e.ver)], "snapshot": snap, "limit": 41}
    received = {pid: "" for pid in expected}
    results = []
    while True:
        r = owner.call("read_papers", req, send)
        results.append(r)
        assert r["receipt"] == logs[-1]["receipt"] and "text" not in logs[-1]
        for entry in r["items"]:
            pid = entry["paper_id"]
            a, b = entry["char_range"]
            assert a == len(received[pid]) and entry["text"] == expected[pid][a:b]
            assert entry["text_sha256"] == digest(expected[pid].encode())
            assert entry["locations"] or not entry["text"].strip()
            received[pid] += entry["text"]
        if r["done"]:
            assert not r["next_cursor"]
            break
        req.update(cursor=r["next_cursor"], limit=3101)
    assert [p["paper_id"] for p in results[0]["items"]] == [e.peer, e.pid]
    assert received == expected and len({r["receipt"] for r in results}) == len(results)
    assert results[-1]["items"][-1]["char_range"][0] > 8000
    assert not any("储能" in str(event) for event in logs)


def test_scoped_and_current_permissions(library):
    e = library
    student = query(e, e.student)
    meta = owner.call("list_papers", {}, student)
    assert meta["total"] == 1 and meta["readable_total"] == 0
    papers = [ref(e.pid, e.ver)]
    with pytest.raises(Problem):
        owner.call("read_papers", {"papers": papers, "snapshot": meta["snapshot"]}, student)
    e.set_policy("approve-read")
    listing = owner.call("list_papers", {}, student)
    assert listing["total"] == listing["readable_total"] == 1
    args = {"papers": papers, "snapshot": listing["snapshot"], "limit": 1}
    ok = owner.call("read_papers", args, student)
    assert ok["items"][0]["text"] == "#"
    deny = args | {"papers": [*papers, ref(e.peer, e.ver)]}
    with patch("powerlit_mcp.catalog.batch_reader.unpack") as unpack, pytest.raises(Problem):
        owner.call("read_papers", deny, student)
    unpack.assert_not_called()
    with pytest.raises(Problem):
        owner.call("read_papers", args, query(e))
    e.rev = "changed"
    with pytest.raises(Problem):
        owner.call("read_papers", args | {"cursor": ok["next_cursor"]}, student)
    for operation in ["agent", "collection", "discover", "select"]:
        identity = e.student | {"operation": operation}
        if operation == "agent":
            identity.update(agent="a_" + "1" * 32, task="t_" + "2" * 32)
        for tool in ("catalog.list_papers", "read_papers"):
            with pytest.raises((Problem, KeyError)):
                e.call(identity | {"tool": tool})


def test_trusted_and_metadata_only(library):
    e = library
    note = digest(b"note")
    e.send([e.record(note, "", "") | {"availability": "metadata_only", "content": ""}])
    e.policy.write_bytes(canonical({"grants": {}, "withdrawn": [], "private": [e.peer]}))

    def trusted(x):
        return e.auth(x) | {"principal_role": "trusted_reader"}

    send = query(e, auth=trusted)
    listing = owner.call("list_papers", {}, send)
    assert {i["paper_id"] for i in listing["items"]} == {note, e.pid}
    assert listing["readable_total"] == 1
    assert owner.call(
        "read_papers", {"papers": [ref(e.pid, e.ver)], "snapshot": listing["snapshot"]}, send
    )["done"]
    for pid in [note, e.peer]:
        with pytest.raises(Problem):
            owner.call(
                "read_papers", {"papers": [ref(pid, e.ver)], "snapshot": listing["snapshot"]}, send
            )
    e.set_policy("owner-only")
    assert owner.call("list_papers", {}, send)["readable_total"] == 0
    assert owner.call("list_papers", {}, query(e))["readable_total"] == 2


@pytest.mark.parametrize("what", ["one_read", "membership", "source", "generation"])
def test_revoked_while_generating(library, what):
    e = library
    logs = []
    revoked = False

    def auth(x):
        if revoked and what == "one_read" and x.get("paper_id") == e.peer:
            return e.auth(x) | {"allow": False}
        return e.auth(x)

    send = query(e, auth=auth, logs=logs)
    snap = owner.call("list_papers", {}, send)["snapshot"]
    original = batch.page

    def change(*args):
        nonlocal revoked
        data = original(*args)
        revoked = True
        if what == "source":
            e.set_policy("withdraw")
        if what == "membership":
            e.rev = "new"
        if what == "generation":
            e.send([e.record(e.peer, digest(b"next"), "new")])
        return data

    with patch.object(batch, "page", change), pytest.raises(Problem):
        owner.call(
            "read_papers",
            {"snapshot": snap, "papers": [ref(e.pid, e.ver), ref(e.peer, e.ver)], "limit": 1},
            send,
        )
    assert len(logs) == 1 and logs[0]["tool"] == "catalog.list_papers"


def test_cursor_arguments_and_adapter_integrity(library):
    e = library
    send = query(e)
    listing = owner.call("list_papers", {"limit": 1}, send)
    snap = listing["snapshot"]
    docs = [ref(e.pid, e.ver), ref(e.peer, e.ver)]
    args = {"papers": docs, "snapshot": snap, "limit": 5}
    part = owner.call("read_papers", args, send)
    for bad in (
        {"papers": []},
        {"papers": [docs[0]] * 2},
        {"papers": [{"paper_id": e.pid, "version": ""}]},
        {"limit": True},
        {"limit": 65537},
        {"subject": "someone"},
        {"agent": ""},
        {"project": "alpha"},
        {"papers": [ref(digest(str(i).encode()), e.ver) for i in range(9)]},
    ):
        with pytest.raises(ValueError):
            owner.call("read_papers", args | bad, send)
    for bad in (
        {"cursor": listing["next_cursor"]},
        {"cursor": part["next_cursor"], "papers": docs[::-1]},
        {"snapshot": "0" * 64},
        {"papers": [ref(e.pid, "1" * 64)]},
    ):
        with pytest.raises(Problem):
            owner.call("read_papers", args | bad, send)
    for key, value in [
        ("paper_id", e.peer),
        ("chunk_sha256", "0" * 64),
        ("text", "other"),
        ("char_range", [0, 10]),
    ]:

        def corrupted(packet, k=key, v=value):
            response = send(packet)
            response["items"][0][k] = v
            return response

        with pytest.raises(ValueError):
            owner.call("read_papers", args, corrupted)


def test_old_metadata_does_not_block_catalogue(library):
    e = library
    pid = "1" * 64
    with e.db:
        e.db.execute(
            "INSERT INTO papers(pid,version,title,doi,availability) "
            "VALUES(?,NULL,'legacy',NULL,'metadata_only')",
            (pid,),
        )
        e.db.execute("UPDATE publication SET generation=?", ("3" * 32,))

    def scope(x):
        a = e.auth(x)
        if x["project"]:
            a["papers"].append({"paper_id": pid, "version": "", "read": False})
        return a

    for who, count in [(e.owner, 3), (e.student, 2)]:
        call = query(e, who, scope)
        result = owner.call("list_papers", {"snapshot": ""}, call)
        assert result["total"] == count
        assert result["readable_total"] == (2 if who is e.owner else 0)
        row = next(x for x in result["items"] if x["paper_id"] == pid)
        assert row["version"] == "" and row["availability"] == "metadata_only"
        with pytest.raises(Problem):
            owner.call(
                "read_papers", {"papers": [ref(pid, e.ver)], "snapshot": result["snapshot"]}, call
            )


def test_optional_metadata_does_not_change_read_permissions(library):
    e = library
    with e.db:
        e.db.execute("UPDATE papers SET authors=NULL,venue=NULL WHERE pid=?", (e.pid,))
    call = query(e)
    snap = owner.call("list_papers", {}, call)["snapshot"]
    assert owner.call("read_papers", {"papers": [ref(e.pid, e.ver)], "snapshot": snap}, call)[
        "done"
    ]


def test_adapter_rejects_missing_continuation(library):
    e = library
    call = query(e)
    args = {
        "snapshot": owner.call("list_papers", {}, call)["snapshot"],
        "papers": [ref(e.pid, e.ver)],
        "limit": 2,
    }
    r = owner.call("read_papers", args, call)
    args["cursor"] = r["next_cursor"]
    later = owner.call("read_papers", args, call)
    with pytest.raises(ValueError, match="invalid_evidence"):
        owner.call(
            "read_papers", args, lambda packet: call(packet | {"cursor": later["next_cursor"]})
        )
    with pytest.raises(ValueError, match="invalid_evidence"):
        owner.call(
            "read_papers", args, lambda packet: call(packet) | {"next_cursor": args["cursor"]}
        )
    with pytest.raises(Problem, match="stale_snapshot"):
        owner.call("read_papers", args | {"snapshot": "0" * 64}, call)
    with pytest.raises(Problem, match="stale_cursor"):
        owner.call("read_papers", args | {"papers": [ref(e.peer, e.ver)]}, call)


def test_initial_snapshot_schema_and_response_errors(library):
    from jsonschema import ValidationError, validate

    schemas = {t["name"]: t["inputSchema"] for t in owner.tools()}
    for first in ({}, {"snapshot": ""}):
        validate(first, schemas["list_papers"])
        assert owner.call("list_papers", first, query(library))["total"] == 2
    with pytest.raises(ValidationError):
        validate(
            {"snapshot": "", "papers": [ref(library.pid, library.ver)]}, schemas["read_papers"]
        )
    with pytest.raises(ValueError, match="response_too_large"):
        owner.call("list_papers", {}, lambda _: {"ok": False, "error": "response_too_large"})


def test_trusted_readers_keep_existing_scope(library):
    e = library

    def trusted(x):
        return e.auth(x) | {"principal_role": "trusted_reader"}

    call = query(e, auth=trusted)
    for action, expected in [(None, 2), ("owner-only", 1), ("approve-read", 2), ("withdraw", 1)]:
        if action:
            e.set_policy(action)
        before = call({"tool": "catalog.search", "query": "", "field": "metadata"})
        after = owner.call("list_papers", {}, call)
        assert len(before["items"]) == after["total"] == expected
        assert {r["paper_id"] for r in before["items"]} == {r["paper_id"] for r in after["items"]}


@pytest.mark.parametrize("role", ["student", "teacher"])
def test_project_modes_and_limited_grants(library, role):
    e = library
    e.set_policy("approve-read")

    def send(**options):
        return query(e, e.student, lambda x: e.auth(x) | {"principal_role": role} | options)

    assert owner.call("list_papers", {}, send(mode="none"))["total"] == 0
    rows = [{"paper_id": e.pid, "version": e.ver, "read": False}]
    meta = owner.call("list_papers", {}, send(papers=rows))
    assert meta["total"] == 1 and meta["readable_total"] == 0
    with pytest.raises(Problem, match="denied"):
        owner.call(
            "read_papers",
            {"snapshot": meta["snapshot"], "papers": [ref(e.pid, e.ver)]},
            send(papers=rows),
        )
    for opts in [{"filters": [{"query": "x"}]}, {"allowed_parts": [1]}]:
        with pytest.raises(Problem, match="denied"):
            owner.call("list_papers", {}, send(**opts))


def test_many_short_paragraphs_no_holes(library):
    e = library
    body = ("x\n\n" * 2222) + "尾页"
    e.send([e.record(e.pid, e.ver, body), e.record(e.peer, e.ver, body)])
    call = query(e)
    snap = owner.call("list_papers", {}, call)["snapshot"]
    req = {"papers": [ref(e.pid, e.ver), ref(e.peer, e.ver)], "snapshot": snap, "limit": 65536}
    text = {e.pid: "", e.peer: ""}
    for _ in range(12):
        res = owner.call("read_papers", req, call)
        for part in res["items"]:
            text[part["paper_id"]] += part["text"]
        if res["done"]:
            break
        req["cursor"] = res["next_cursor"]
    assert res["done"] and set(text.values()) == {"## Results\n\n" + body + "\n\n储能负荷"}
