"""Synthetic original-only batch reading, access changes and v1 migration."""

import json
import secrets
import sqlite3
from contextlib import closing
from dataclasses import replace

import check_local
import pytest
from check_local import DOI, TEXT, write
from oauth_helpers import GRID, HEAT, SHARED, setup

from powerlit_mcp import batch, local_batch, oauth, replica
from powerlit_mcp.indexing import build, reader
from powerlit_mcp.retrieval import Library
from powerlit_mcp.source import digest
from powerlit_mcp.sync import restore, sync

config = check_local.cfg


def refs(items):
    return [{key: row[key] for key in ("paper_id", "version")} for row in items]


def read_all(lib, expected):
    listing = lib.list_papers(limit=1)
    assert listing["total"] == listing["readable_total"] == len(expected)
    snap = listing["snapshot"]
    rest = lib.list_papers(snap, listing["next_cursor"])
    assert rest["done"] and rest["manifest_sha256"] == listing["manifest_sha256"]
    rows = listing["items"] + rest["items"]
    assert [r["paper_id"] for r in rows] == sorted(expected)
    papers = refs(rows[::-1])
    cursor = ""
    texts = {pid: "" for pid in expected}
    page_located = False
    receipts = set()
    while True:
        result = lib.read_papers(snap, papers, cursor, 317 if cursor else 1)
        assert result["snapshot"] == snap and result["generation"] == listing["generation"]
        assert result["utc"] and result["receipt"] not in receipts
        receipts.add(result["receipt"])
        for item in result["items"]:
            pid = item["paper_id"]
            a, b = item["char_range"]
            assert item["kind"] == "original" and a == len(texts[pid])
            assert expected[pid][a:b] == item["text"]
            assert item["text_sha256"] == digest(expected[pid].encode())
            assert item["chunk_sha256"] == digest(item["text"].encode())
            texts[pid] += item["text"]
            for loc in item["locations"]:
                old = lib.read(loc["fragment_id"])[0]["metadata"]
                assert old["paper_id"] == pid and old["part"] == loc["part"]
                assert old["page"] == loc["page"]
                page_located |= old["page"] is not None
        cursor = result["next_cursor"]
        if result["done"]:
            break
        assert cursor
    assert not cursor and texts == expected
    return page_located


def test_exact_text_and_metadata_only(config):
    cfg = replace(config, examples=None)
    body = " \r\n\t" + TEXT + "\n \n# 参考文献\n\n🌍e\u0301\n\n# Appendix\n\nx\x00y \r\n"
    data = json.loads((cfg.corpus / "paper.json").read_bytes())
    write(cfg.corpus / "paper.json", data | {"content": body})
    build(cfg)
    lib = Library(cfg)
    assert read_all(
        lib,
        {
            digest(("doi:" + DOI).encode()): body,
            digest(b"title:legacy:2021"): "NoDoiMarker and some text",
        },
    )
    with closing(sqlite3.connect(cfg.database)) as c, c:
        c.execute("INSERT INTO papers(dedupe_key,title) VALUES('meta','Only metadata')")
    build(cfg)
    catalog = lib.list_papers()
    assert catalog["total"] == 3 and catalog["readable_total"] == 2
    meta = next(i for i in catalog["items"] if i["title"] == "Only metadata")
    assert meta["availability"] == "metadata_only" and meta["version"] == ""
    with reader(cfg) as (c, _):
        assert c.execute("SELECT count(*) FROM original_gaps").fetchone()[0] == 2


def test_old_replica_then_incremental_and_restore(config, tmp_path):
    cfg = replace(config, outbox=tmp_path / "outbox", examples=None)
    gen = sync(cfg)["generation"]
    lib = Library(cfg)
    old = lib.lookup("NoDoiMarker")[0]
    with closing(sqlite3.connect(cfg.state / f"{gen}.sqlite")) as c, c:
        c.execute("DROP TABLE original_gaps")  # A synthetic pre-extension generation.
    catalog = lib.list_papers()
    assert {i["availability"] for i in catalog["items"]} == {"reindex_required"}
    assert lib.read(old["id"])[0] == old
    with pytest.raises(ValueError, match="reindex_required"):
        lib.read_papers(catalog["snapshot"], refs(catalog["items"]))

    changed = "\n\r\n  Revised 原文 ✨\n\n" + TEXT + "\n\n"
    write(cfg.corpus / "paper.json", {"doi": DOI, "content": changed})
    assert sync(cfg)["reindexed"] == 1
    mixed = lib.list_papers()
    assert mixed["readable_total"] == 1 and mixed["total"] == 2
    ready = [r for r in mixed["items"] if r["availability"] == "ready"]
    assert lib.read_papers(mixed["snapshot"], refs(ready))["items"][0]["text"] == changed
    restore(cfg)
    assert lib.read(old["id"])
    expected = {
        digest(("doi:" + DOI).encode()): changed,
        digest(b"title:legacy:2021"): "NoDoiMarker and some text",
    }
    read_all(lib, expected)
    write(cfg.corpus / "paper.json", {"doi": DOI, "content": "updated again"})
    sync(cfg)
    with reader(cfg) as (c, _):
        assert c.execute("SELECT count(*) FROM original_gaps").fetchone()[0] == 2


def test_readd_after_legacy_replica_left_original_gaps(config, tmp_path, monkeypatch):
    cfg = replace(config, outbox=tmp_path / "outbox", examples=None)
    sync(cfg)
    lib = Library(cfg)
    old = lib.lookup("NoDoiMarker")[0]
    with closing(sqlite3.connect(cfg.database)) as c, c:
        row = c.execute("SELECT * FROM papers WHERE doi IS NULL").fetchone()
        c.execute("DELETE FROM papers WHERE doi IS NULL")

    forget = replica._forget

    def legacy_forget(c, pid):
        # Reproduce the previous writer, which did not know about original_gaps.
        saved = c.execute(
            "SELECT * FROM original_gaps WHERE token IN (SELECT token FROM materials WHERE pid=?)",
            (pid,),
        ).fetchall()
        forget(c, pid)
        c.executemany("INSERT INTO original_gaps VALUES(?,?,?)", saved)

    with monkeypatch.context() as patch:
        patch.setattr(replica, "_forget", legacy_forget)
        assert sync(cfg, confirm_deletes=True)["scan"]["deleted"] == 1
    assert not lib.lookup("NoDoiMarker") and lib.list_papers()["total"] == 1
    with closing(sqlite3.connect(cfg.database)) as c, c:
        c.execute("INSERT INTO papers VALUES(?,?,?,?,?,?,?,?,?)", row)
    assert sync(cfg)["reindexed"] == 1
    assert lib.read(old["id"])[0]["text"] == old["text"]
    listing = lib.list_papers()
    result = lib.read_papers(listing["snapshot"], refs(listing["items"]))
    assert {item["text"] for item in result["items"]} == {TEXT, old["text"]}


def test_invalid_version_or_cursor_and_generation_change(config, monkeypatch):
    build(config)
    lib = Library(config)
    catalog = lib.list_papers()
    snap, papers = catalog["snapshot"], refs(catalog["items"])
    first = lib.read_papers(snap, papers, limit=1)
    cursor = first["next_cursor"]
    for altered in (papers[::-1], papers[:1]):
        with pytest.raises(ValueError, match="stale_cursor"):
            lib.read_papers(snap, altered, cursor)
    with pytest.raises(ValueError, match="stale_cursor"):
        lib.list_papers(snap, cursor)
    actual = local_batch._load
    with monkeypatch.context() as patch:
        patch.setattr(local_batch, "_load", lambda *_: pytest.fail("loaded before full validation"))
        with pytest.raises(ValueError, match="paper unavailable"):
            lib.read_papers(snap, [papers[0], papers[1] | {"version": "f" * 64}], limit=1)

    def switch(*args):
        doc = actual(*args)
        build(config)
        return doc

    monkeypatch.setattr(local_batch, "_load", switch)
    with pytest.raises(ValueError, match="stale_snapshot"):
        lib.read_papers(snap, papers, cursor, limit=1)
    with pytest.raises(ValueError, match="stale_snapshot"):
        lib.list_papers(snap)


def test_missing_text_cannot_be_synthesized(config):
    gen = build(config)["generation"]
    lib = Library(config)
    catalog = lib.list_papers()
    with closing(sqlite3.connect(config.state / f"{gen}.sqlite")) as c, c:
        c.execute("UPDATE original_gaps SET gaps='damaged'")
    with pytest.raises(ValueError, match="reindex_required"):
        lib.read_papers(catalog["snapshot"], refs(catalog["items"]))


def test_oauth_scope_and_inflight_revocation(tmp_path, monkeypatch):
    cfg, store, policy = setup(tmp_path)
    for client in policy.clients.values():
        monkeypatch.setenv(client.secret_env, secrets.token_urlsafe(32))
    provider = oauth.Provider(store, 12345)

    def session(name):
        with store.db(write=True) as db:
            access = oauth.resolve(db, name)
            auth = provider._mint(db, access)
        token = oauth.AccessToken(
            token=auth.access_token,
            resource=provider.resource,
            client_id=access.client,
            subject=access.subject,
            scopes=[oauth.SCOPE],
        )
        monkeypatch.setattr(oauth, "get_access_token", lambda: token)
        return Library(cfg, provider.access(), recheck=provider.access)

    alice = session("alice-grid")
    grid = alice.list_papers()
    assert {r["doi"] for r in grid["items"]} == {GRID, SHARED}
    bob = session("bob-heat")
    heat = bob.list_papers()
    assert [r["doi"] for r in heat["items"]] == [HEAT]
    with pytest.raises(ValueError, match="stale_snapshot"):
        bob.list_papers(grid["snapshot"])
    with pytest.raises(ValueError, match="paper unavailable"):
        bob.read_papers(heat["snapshot"], refs(heat["items"] + grid["items"]), limit=1)
    assert bob.read_papers(heat["snapshot"], refs(heat["items"]))["done"]
    actual = batch.read_page

    def revoke(*args):
        result = actual(*args)
        store.enable("bob-heat", False)
        return result

    monkeypatch.setattr(batch, "read_page", revoke)
    with pytest.raises(ValueError, match="authorization unavailable"):
        bob.read_papers(heat["snapshot"], refs(heat["items"]))
    monkeypatch.setattr(batch, "read_page", lambda *_: pytest.fail("read after revocation"))
    with pytest.raises(ValueError, match="authorization unavailable"):
        bob.read_papers(heat["snapshot"], refs(heat["items"]))
    assert session("alice-grid").list_papers()["total"] == 2


def test_listing_cannot_be_changed_by_the_caller(config, monkeypatch):
    from powerlit_mcp import local_batch

    build(config)
    lib = Library(config)
    result = lib.list_papers(limit=1)
    title = result["items"][0]["title"]
    result["items"][0]["title"] = "stale metadata"
    monkeypatch.setattr(local_batch, "_catalog", lambda *_: pytest.fail("rescanned same scope"))
    assert lib.list_papers(limit=1)["items"][0]["title"] == title
    assert lib.list_papers(result["snapshot"], result["next_cursor"])["done"]
