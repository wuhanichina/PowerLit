"""M04: local publisher and directory receiver. No external accounts or datasets."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import check_local
import httpx
import pytest
from check_local import DOI, HIT, TEXT, TITLE, fingerprint, write
from check_transport import call, local_server
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from powerlit_mcp.config import Config
from powerlit_mcp.indexing import build, reader
from powerlit_mcp.replica import publish
from powerlit_mcp.retrieval import Library
from powerlit_mcp.source import canonical, digest
from powerlit_mcp.sync import restore, sync
from powerlit_mcp.transport import BLOCK, locked

config_fixture = check_local.cfg


@pytest.fixture
def pair(config_fixture, tmp_path):
    return replace(config_fixture, outbox=tmp_path / "outbox", state=tmp_path / "replica")


def sql(cfg, statement, *args):
    with closing(sqlite3.connect(cfg.database)) as c, c:
        c.execute(statement, args)


def modify(cfg, body):
    write(cfg.corpus / "paper.json", {"doi": DOI, "title": TITLE, "content": body})


def failed(step):
    def inject(name):
        if name == step:
            raise InterruptedError(step)

    return inject


def test_bootstrap_and_idempotence(pair):
    before = fingerprint(pair.library)
    first = sync(pair)
    assert first["seq"] == 1 and first["scan"]["added"] == first["transfer"]["objects"] == 2
    second = sync(pair)
    assert second["action"] == "unchanged" and second["generation"] == first["generation"]
    assert second["transfer"]["sent_bytes"] == 0 and second["reindexed"] == 0
    assert second["scan"]["unchanged_inputs"] == 2
    assert fingerprint(pair.library) == before
    assert len(Library(pair).lookup(HIT)) == 1
    with pytest.raises(ValueError, match="sync target"):
        build(pair)
    with pytest.raises(ValueError, match="sync target"):
        build(replace(pair, outbox=None))


def test_content_reconciliation_and_manifest_verification(pair, monkeypatch):
    from powerlit_mcp import publisher

    first = sync(pair)
    ack = json.loads((pair.outbox / "ack.json").read_bytes())
    stale = {v["stamp"] for v in ack["catalog"].values() if v["original"]}
    old_signature = publisher._signature
    stamps = {}

    def unchanged(source, row, examples):
        return stamps.setdefault(row["title"], old_signature(source, row, examples))

    monkeypatch.setattr(publisher, "_signature", unchanged)
    assert sync(pair)["action"] == "unchanged"
    assert set(stamps.values()) == stale
    modify(pair, "ReconcileProbe")
    assert sync(pair)["action"] == "unchanged"
    assert sync(pair, verify_all=True)["reindexed"] == 1
    assert Library(pair).lookup("ReconcileProbe")
    assert first["seq"] == 1


def test_corrupt_batch_is_never_published(pair):
    first = sync(pair)
    modify(pair, "ManifestProbe")

    def corrupt(step):
        if step == "manifest_ready":
            pending = json.loads((pair.outbox / "pending.json").read_bytes())
            (pair.state / "batches" / pending["next"]["head"]).write_bytes(b"invalid")

    with pytest.raises(ValueError, match="checksum"):
        sync(pair, on_step=corrupt)
    assert Library(pair).status()["generation"] == first["generation"]
    assert sync(pair)["transfer"]["sent_bytes"] == 0
    assert Library(pair).lookup("ManifestProbe")


def test_insert_rename_update_delete_and_clean_rebuild(pair):
    lib = Library(pair)
    sync(pair)
    stable = lib.lookup(HIT)[0]["id"]
    new = pair.corpus / "new.json"
    write(new, {"doi": "10.0000/extra", "title": "Extra", "content": "AddedProbe 中文功率"})
    sql(
        pair,
        "INSERT INTO papers(dedupe_key,title,doi,parsed_json_path) VALUES(?,?,?,?)",
        "extra",
        "Extra",
        "10.0000/EXTRA",
        "new.json",
    )
    assert sync(pair)["reindexed"] == 1
    added = lib.lookup("AddedProbe")[0]["id"]
    assert lib.lookup("中文功率")
    new.rename(pair.corpus / "renamed.json")
    sql(pair, "UPDATE papers SET parsed_json_path='renamed.json' WHERE dedupe_key='extra'")
    assert sync(pair)["action"] == "unchanged"
    sql(pair, "UPDATE papers SET title='UpdatedTitleProbe' WHERE dedupe_key='extra'")
    assert sync(pair)["scan"]["updated"] == 1
    assert lib.lookup("UpdatedTitleProbe", include_titles=True)
    assert lib.read(added)[0]["title"] == "UpdatedTitleProbe"
    sql(pair, "DELETE FROM papers WHERE dedupe_key='extra'")
    assert sync(pair)["scan"]["awaiting_delete"] == 1
    assert lib.read(added)
    assert sync(pair, confirm_deletes=True)["scan"]["deleted"] == 1
    assert not lib.lookup("AddedProbe") and not lib.lookup("UpdatedTitleProbe", include_titles=True)
    with pytest.raises(ValueError):
        lib.read(added)
    assert lib.read(stable)
    old = lib.status()
    assert restore(pair)["reindexed"] == 2
    assert old["counts"] == lib.status()["counts"]
    assert not lib.lookup("AddedProbe") and lib.read(stable)


def test_active_reader_and_stale_derivatives(pair):
    lib = Library(pair)
    sync(pair)
    old = lib.lookup(HIT)[0]
    assert lib.lookup("AIOnlyHypothesis", "analysis") and lib.lookup("StyleOnlyMarker", "writing")
    with reader(pair) as (old_db, manifest):
        modify(pair, "OtherMarker 线路潮流越限")
        delta = sync(pair)
        assert delta["scan"]["stale_analysis"] == 2 and delta["reindexed"] == 1
        assert (
            old_db.execute(
                "SELECT count(*) FROM ft_original WHERE ft_original MATCH ?", (HIT,)
            ).fetchone()[0]
            == 1
        )
        assert manifest["generation"] != lib.status()["generation"]
        assert lib.lookup("线路潮流") and not lib.lookup(HIT)
        with pytest.raises(ValueError):
            lib.read(old["id"])
    assert sync(pair)["action"] == "unchanged"
    for q, k in [
        ("AIOnlyHypothesis", "analysis"),
        ("CardOnlyMethod", "analysis"),
        ("StyleOnlyMarker", "writing"),
    ]:
        assert not lib.lookup(q, k)
    write(
        pair.corpus / "paper-analysis.json", {"doi": DOI, "analysis": {"methods": ["NewAIProbe"]}}
    )
    assert sync(pair)["seq"] == 3
    assert lib.lookup("NewAIProbe", "analysis")
    assert not lib.lookup("CardOnlyMethod", "analysis")


def test_partial_and_missing_are_not_tombstones(pair):
    lib = Library(pair)
    first = sync(pair)
    path = pair.corpus / "paper.json"
    path.write_text('{"content":', encoding="utf8")
    assert sync(pair, confirm_deletes=True)["scan"]["held"] == 1
    path.unlink()
    assert sync(pair, confirm_deletes=True)["generation"] == first["generation"]
    assert lib.lookup(HIT)
    modify(pair, "ReadyAfterParsing")
    assert sync(pair)["seq"] == 2
    sql(pair, "UPDATE papers SET parsed_json_path=NULL WHERE doi IS NOT NULL")
    assert sync(pair)["scan"]["awaiting_delete"] == 1
    assert sync(pair, confirm_deletes=True)["seq"] == 3
    assert not lib.lookup("ReadyAfterParsing")
    assert not lib.paper(DOI)["materials"]


@pytest.mark.parametrize("damage", [False, True])
def test_resume_and_corrupt_prefix(pair, damage):
    lib = Library(pair)
    sync(pair)
    modify(pair, TEXT + "DeltaLarge " * 25000)
    with pytest.raises(InterruptedError):
        sync(pair, on_step=failed("block_written"))
    partial = next((pair.state / "objects").glob("*.part"))
    assert partial.stat().st_size == BLOCK
    size = (pair.outbox / "objects" / partial.stem).stat().st_size
    if damage:
        with partial.open("r+b") as f:
            f.write(b"?")
    assert lib.status()["sync"]["seq"] == 1
    stats = sync(pair)["transfer"]
    assert stats["sent_bytes"] == size - (0 if damage else BLOCK)
    assert stats["restarted"] == int(damage)
    assert stats["resumed_bytes"] == (0 if damage else BLOCK)
    assert not partial.exists() and lib.lookup("DeltaLarge")


@pytest.mark.parametrize(
    "phase", ["manifest_ready", "before_switch", "after_switch", "ack_written"]
)
def test_failure_replay_exactly_once(pair, phase):
    lib = Library(pair)
    first = sync(pair)
    modify(pair, "NewVisible")
    with pytest.raises(InterruptedError):
        sync(pair, on_step=failed(phase))
    switched = phase in ("after_switch", "ack_written")
    prior = lib.status()
    assert (prior["generation"] != first["generation"]) is switched
    assert bool(lib.lookup("NewVisible")) is switched
    with pytest.raises(ValueError, match="pending"):
        restore(pair)
    modify(pair, "SecondUpdate")
    resumed = sync(pair)
    assert resumed["seq"] == 2 and resumed["action"] == "resumed"
    assert resumed["transfer"]["sent_bytes"] == 0
    assert len(lib.lookup("NewVisible")) == 1
    if switched:
        assert prior["generation"] == resumed["generation"]
    assert sync(pair)["seq"] == 3 and lib.lookup("SecondUpdate")


def test_corrupt_receiver_and_manifest(pair):
    lib = Library(pair)
    first = sync(pair)
    modify(pair, "CorruptProbe")

    def corrupt(step):
        if step == "manifest_ready":
            p = json.loads((pair.outbox / "pending.json").read_bytes())["next"]
            batch = json.loads((pair.state / "batches" / p["head"]).read_bytes())
            (pair.state / "objects" / next(iter(batch["put"].values()))).write_bytes(b"broken")

    with pytest.raises(ValueError, match="checksum"):
        sync(pair, on_step=corrupt)
    assert lib.status()["generation"] == first["generation"]
    assert sync(pair)["transfer"]["sent_bytes"] > 0
    assert lib.lookup("CorruptProbe")
    (pair.state / "CURRENT").write_text("broken", encoding="ascii")
    with pytest.raises(ValueError):
        sync(pair)
    assert restore(pair)["seq"] == 2
    assert lib.lookup("CorruptProbe") and not lib.lookup(HIT)


def test_stale_batch_conflict_gap_and_lock(pair):
    sync(pair)
    ack = json.loads((pair.outbox / "ack.json").read_bytes())
    batch = json.loads((pair.state / "batches" / ack["head"]).read_bytes())
    modify(pair, "Updated")
    sync(pair)
    for i in (1, 2, 4):
        conflict = dict(batch, seq=i)
        with pytest.raises(ValueError, match="sequence"):
            publish(pair, conflict, digest(canonical(conflict)), on_step=lambda _: None)
    with locked(pair), pytest.raises(sqlite3.OperationalError):
        sync(pair)
    assert sync(pair)["action"] == "unchanged"


def test_only_isolated_targets(pair):
    with pytest.raises(ValueError):
        Config(pair.library, pair.state, outbox=pair.library / "test")
    with pytest.raises(ValueError):
        Config(pair.library, pair.state, outbox=pair.state / "cache")
    with pytest.raises(ValueError):
        sync(replace(pair, outbox=None))
    pair.state.mkdir()
    (pair.state / "CURRENT").write_text("do not touch")
    with pytest.raises(ValueError):
        sync(pair)
    assert (pair.state / "CURRENT").read_text() == "do not touch"


def test_delete_last_row_and_readd(pair):
    sync(pair)
    sql(pair, "DELETE FROM papers")
    assert sync(pair, confirm_deletes=True)["scan"]["deleted"] == 2
    lib = Library(pair)
    assert not lib.lookup(HIT) and lib.status()["chunks"] == 0
    sql(
        pair,
        "INSERT INTO papers(dedupe_key,title,doi,parsed_json_path) VALUES(?,?,?,?)",
        "main",
        TITLE,
        DOI,
        "paper.json",
    )
    assert sync(pair)["seq"] == 3
    assert len(lib.lookup(HIT)) == 1


def test_live_mcp_switch(pair):
    sync(pair)
    token = "test-local-owner" * 3

    async def exercise():
        async with (
            local_server(Library(pair), token) as url,
            httpx.AsyncClient(
                headers={"Authorization": "Bearer " + token}, trust_env=False
            ) as http,
            streamable_http_client(url, http_client=http) as (r, w, _),
            ClientSession(r, w) as s,
        ):
            await s.initialize()
            first = (await call(s, "search", query=HIT))["results"][0]["id"]
            modify(pair, "SwitchProbe")
            delta = await asyncio.to_thread(sync, pair)
            assert (await call(s, "library_status"))["generation"] == delta["generation"]
            assert not (await call(s, "search", query=HIT))["results"]
            assert (await s.call_tool("fetch", {"id": first})).isError
            assert (await call(s, "search", query="SwitchProbe"))["results"]

    asyncio.run(exercise())
