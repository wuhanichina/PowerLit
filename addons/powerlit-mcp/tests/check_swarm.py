import contextlib
import io
import json
import secrets
import sqlite3
import time
import zlib
from email.message import Message

import pytest

from powerlit_mcp.catalog.reader import Problem
from powerlit_mcp.catalog.swarm import PROJECT, Project, authenticate
from powerlit_mcp.catalog.swarm_http import HEADER, PREFIX, dispatch
from powerlit_mcp.source import canonical, digest

BODY = "# 摘要\n\n潮流计算🧭\n\n" + "X" * 9123 + "\n\n# References\n\n1. Appendix.\r\n"
A, B, C, D, E = [str(i) * 64 for i in range(1, 6)]
V = "a" * 64


@pytest.fixture
def repo(tmp_path):
    db = tmp_path / "library.sqlite"
    rights = tmp_path / "rights"
    grant = tmp_path / "scope"
    rights.write_bytes(canonical({"withdrawn": [D], "private": [E], "grants": {}}))
    credential = "pls1_" + secrets.token_hex(32)
    grant.write_bytes(
        canonical(
            {
                "project": PROJECT,
                "scope": "library:read",
                "enabled": True,
                "expires": int(time.time()) + 1000,
                "id": secrets.token_hex(16),
                "sha256": digest(credential.encode()),
            }
        )
    )
    with contextlib.closing(sqlite3.connect(db)) as c:
        c.executescript("""
        CREATE TABLE publication(id,seq,head,generation,updated);
        CREATE TABLE papers(pid unique,version,doi,title,availability,packed);
        """)
        c.execute("INSERT INTO publication VALUES(1,1,'',?,0)", ("a" * 32,))
        for p in [C, A, D, E, B]:
            z = zlib.compress(canonical({"text": BODY, "pages": {"1": 2}})) if p != B else None
            c.execute(
                "insert into papers values(?,?,?,?,?,?)",
                (
                    p,
                    V if z else "",
                    "" if p == A else "10.9999/1",
                    "测试",
                    "ready" if z else "metadata_only",
                    z,
                ),
            )
        c.commit()
    key = secrets.token_bytes(32)
    svc = Project(db, rights, lambda t: authenticate(grant, t), key)
    return svc, credential, grant, rights, db, key


def call(repo, op="status", **kw):
    records = []
    raw = repo[0].handle(op, kw, repo[1], records.append)
    assert len(records) == 1 and records[0]["response_sha256"] == digest(raw)
    assert repo[1] not in str(records) and "潮流" not in str(records)
    return json.loads(raw)


def test_all_without_query(repo):
    snap = call(repo)
    assert snap["total"] == 3 and snap["readable_total"] == 2
    page = call(repo, "papers", snapshot=snap["snapshot"], limit=1)
    assert len(page["items"]) == 1 and not page["done"] and page["items"][0]["doi"] == ""
    svc, token, _, policy, db, key = repo
    reopened = (Project(db, policy, svc.auth, key), token)
    rest = call(reopened, "papers", snapshot=snap["snapshot"], cursor=page["next_cursor"])
    assert rest["done"] and rest["next_cursor"] == ""
    assert [r["paper_id"] for r in page["items"] + rest["items"]] == [A, B, C]
    assert snap["manifest_sha256"] == digest(f"{A}\t{V}\n{B}\t\n{C}\t{V}\n".encode())


def test_continuity(repo):
    cursor = ""
    buf = ""
    snap = call(repo)["snapshot"]
    while True:
        p = call(repo, "read", snapshot=snap, paper_id=A, version=V, cursor=cursor, limit=711)
        assert p["char_range"] == [len(buf), len(buf) + len(p["text"])]
        assert digest(p["text"].encode()) == p["chunk_sha256"]
        buf += p["text"]
        cursor = p["next_cursor"]
        if not cursor:
            assert p["done"] and buf == BODY and digest(buf.encode()) == p["text_sha256"]
            break


def test_invalid_and_denied(repo):
    snap = call(repo)["snapshot"]
    for k in [B, D, E, "f" * 64]:
        with pytest.raises(Problem):
            call(repo, "read", snapshot=snap, paper_id=k, version=V)
    for args in [
        {"limit": 0},
        {"limit": 201},
        {"limit": True},
        {"project": PROJECT},
        {"agent": "x"},
        {"query": "x"},
        {"cursor": "1.deadbeef"},
        {"offset": 1},
    ]:
        with pytest.raises(Problem):
            call(repo, "papers", snapshot=snap, **args)
    with pytest.raises(Problem):
        call(repo, "read", snapshot=snap, paper_id=A, version="e" * 64)


def test_boundaries(repo):
    snap = call(repo)["snapshot"]
    cur = call(repo, "read", snapshot=snap, paper_id=A, version=V, limit=7)["next_cursor"]
    for op, fields in [("read", {"paper_id": C, "version": V}), ("papers", {})]:
        with pytest.raises(Problem, match="stale_cursor"):
            call(repo, op, snapshot=snap, cursor=cur, **fields)
    with contextlib.closing(sqlite3.connect(repo[4])) as c:
        c.execute("UPDATE publication SET generation=?", ("b" * 32,))
        c.commit()
    with pytest.raises(Problem, match="stale_snapshot"):
        call(repo, "read", snapshot=snap, paper_id=A, version=V, cursor=cur)
    with pytest.raises(Problem, match="stale_cursor"):
        call(repo, "read", snapshot=call(repo)["snapshot"], paper_id=A, version=V, cursor=cur)


def test_source_and_project_revocation(repo):
    snap = call(repo)["snapshot"]
    _, _, grant, rights, *_ = repo
    rights.write_bytes(
        canonical(
            {
                "withdrawn": [D],
                "private": [E],
                "grants": {A + ":" + V: {"read": True, "agent": False}},
            }
        )
    )
    with pytest.raises(Problem, match="stale_snapshot"):
        call(repo, "papers", snapshot=snap)
    assert call(repo)["total"] == 2
    with pytest.raises(Problem):
        call(repo, "read", snapshot=call(repo)["snapshot"], paper_id=A, version=V)
    record = json.loads(grant.read_bytes())
    for changes in [{"project": "other"}, {"expires": 0}, {"enabled": False}, {"scope": "write"}]:
        grant.write_bytes(canonical(record | changes))
        with pytest.raises(Problem):
            call(repo)
    grant.write_bytes(canonical(record | {"id": secrets.token_hex(16)}))
    with pytest.raises(Problem):
        call(repo, "papers", snapshot=snap)


@pytest.mark.parametrize("change", ["policy", "grant", "generation"])
def test_change_during_page(repo, monkeypatch, change):
    from powerlit_mcp.catalog import swarm

    actual = swarm.page

    def modified(*args):
        data = actual(*args)
        if change == "policy":
            repo[3].write_bytes(canonical({"withdrawn": [A], "grants": {}}))
        elif change == "grant":
            repo[2].write_bytes(canonical({"enabled": False}))
        else:
            with contextlib.closing(sqlite3.connect(repo[4])) as c:
                c.execute("UPDATE publication SET seq=99")
                c.commit()
        return data

    monkeypatch.setattr(swarm, "page", modified)
    out = []
    with pytest.raises(Problem):
        repo[0].handle(
            "read",
            {"paper_id": A, "version": V, "snapshot": call(repo)["snapshot"]},
            repo[1],
            out.append,
        )
    assert not out


def test_reject_at_transport(repo):
    valid = repo[1]
    for name, tokens, payload, expected in [
        ("status", [], b"{}", 401),
        ("status", [valid], b"{}", 200),
        ("status", [valid, valid], b"{}", 401),
        ("status", ["bad"], b"{}", 401),
        ("status", [valid], b'{"x":0,"x":1}', 401),
        ("status?x", [valid], b"{}", 404),
        ("submit", [valid], b"{}", 404),
        ("status", [valid], b'{"foo":"bar"}', 400),
    ]:
        hdr = Message()
        hdr["Content-Length"] = str(len(payload))
        hdr["Content-Type"] = "application/json"
        for tok in tokens:
            hdr[HEADER] = tok
        status, body = dispatch(repo[0], PREFIX + name, hdr, io.BytesIO(payload), lambda _: None)
        assert status == expected and valid.encode() not in body


def test_legacy_metadata_is_counted_but_never_readable(repo):
    with contextlib.closing(sqlite3.connect(repo[4])) as db:
        db.execute("update papers set rowid=-1, version=NULL where pid=?", (B,))
        db.execute("update papers set version=NULL where pid=?", (D,))
        db.execute(
            "insert into papers values(?,?,?,?,?,NULL)", ("f" * 64, V, "", "legacy", "local_only")
        )
        db.commit()
    status = call(repo)
    assert (status["total"], status["readable_total"]) == (4, 2)
    rows = call(repo, "papers", snapshot=status["snapshot"])["items"]
    assert [r["version"] for r in rows] == [V, "", V, ""]
    with pytest.raises(Problem):
        call(repo, "read", snapshot=status["snapshot"], paper_id="f" * 64, version=V)


def test_incomplete_publication_is_not_a_missing_article(repo):
    snapshot = call(repo)["snapshot"]
    with contextlib.closing(sqlite3.connect(repo[4])) as db:
        db.execute("update publication set generation=NULL")
        db.commit()
    with pytest.raises(Problem, match="catalog_unavailable"):
        call(repo, "read", snapshot=snapshot, paper_id=A, version=V)


def test_do_not_cache_an_interrupted_scan(repo, monkeypatch):
    from powerlit_mcp.catalog import swarm

    invoked = 0
    original = swarm.edition

    def swap(db):
        nonlocal invoked
        invoked += 1
        old = original(db)
        if invoked == 3:
            with contextlib.closing(sqlite3.connect(repo[4])) as writer:
                writer.execute("UPDATE publication SET generation=?", ("b" * 32,))
                writer.commit()
        return old

    monkeypatch.setattr(swarm, "edition", swap)
    with pytest.raises(Problem, match="stale_snapshot"):
        call(repo)
    assert repo[0]._cache is None


def test_no_ambiguous_authorization(repo):
    grant = repo[2]
    grant.write_bytes(b'{"enabled":false,' + grant.read_bytes()[1:])
    with pytest.raises(Problem):
        call(repo)


def test_contended_catalog_allows_pinned_read(repo):
    snapshot = call(repo)["snapshot"]
    with repo[0]._lock:
        with pytest.raises(Problem, match="catalog_unavailable"):
            call(repo)
        assert call(repo, "read", snapshot=snapshot, paper_id=A, version=V)["text"] == BODY
