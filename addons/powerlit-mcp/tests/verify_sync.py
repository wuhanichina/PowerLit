"""Reproducible two-directory M04 exercise. Creates a NEW directory with synthetic data."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
from check_transport import call, local_server
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from powerlit_mcp.config import Config
from powerlit_mcp.indexing import build, reader
from powerlit_mcp.retrieval import Library
from powerlit_mcp.source import canonical
from powerlit_mcp.transport import BLOCK

CRASH_CODE = 73
CRASH_WORKER = """import os,sys
from pathlib import Path
from powerlit_mcp.config import Config
from powerlit_mcp.sync import sync
n=0
def terminate(step):
    global n
    if step==sys.argv[2]:
        n+=1
        if step!='block_written' or n==3:
            os._exit(73)
sync(Config.load(Path(sys.argv[1])),on_step=terminate)
"""


def execute(config, *args, crash=None):
    command = [sys.executable, "-m", "powerlit_mcp", "--config", str(config), *args]
    if crash:
        command = [sys.executable, "-c", CRASH_WORKER, str(config), crash]
    start = time.perf_counter()
    run = subprocess.run(
        command,
        capture_output=True,
        encoding="utf8",
        check=False,
        env={**os.environ, "PYTHONUTF8": "1"},
        timeout=180,
    )
    if run.returncode != (CRASH_CODE if crash else 0):
        raise RuntimeError((run.returncode, run.stderr[-500:]))
    if crash:
        return
    result = json.loads(run.stdout)
    if isinstance(result, dict):
        result["process_ms"] = round(1000 * (time.perf_counter() - start), 2)
    return result


def paper(cfg, i, probe, *, large=False):
    path = cfg.corpus / f"{i}.json"
    body = "# Synthetic test\n\n" + (
        "A synthetic feeder includes controllable injections at the receiving bus. " * 14 + "\n\n"
    ) * (350 if large else 10)
    body += "## 运行约束\n\n无功功率和电压控制。\n\n" + probe + "\n\nAfter change."
    payload = {
        "doi": f"10.0000/m04.{i}",
        "title": f"Synthetic {i}",
        "content": body,
        "content_format": "markdown_transcription",
    }
    path.write_bytes(canonical(payload))


def setup(root, count):
    root.mkdir(parents=True, exist_ok=False)
    publisher = root / "publisher"
    cfg = Config(publisher / "literature", root / "replica", outbox=publisher / "outbox")
    cfg.database.parent.mkdir(parents=True)
    cfg.corpus.mkdir()
    config = publisher / "sync.toml"
    config.write_text(
        "\n".join(
            f"{k} = {json.dumps(str(getattr(cfg, k)))}" for k in ("library", "state", "outbox")
        ),
        encoding="utf8",
    )
    with closing(sqlite3.connect(cfg.database)) as c, c:
        c.execute("CREATE TABLE papers(dedupe_key PRIMARY KEY,doi,title,parsed_json_path,year)")
        for i in range(count):
            paper(cfg, i, f"TestProbe{i}")
            insert(c, i)
    return config, cfg


def insert(c, i):
    c.execute(
        "INSERT INTO papers VALUES(?,?,?,?,?)",
        (str(i), f"10.0000/m04.{i}", f"Synthetic {i}", f"{i}.json", 2026),
    )


def fingerprint(cfg):
    """Compare logical records and postings including positions, independent of SQLite rowid."""
    result = {}
    with reader(cfg) as (c, manifest):
        for name, sql in {
            "papers": "SELECT * FROM papers ORDER BY pid",
            "materials": "SELECT pid,kind,version,token,info,parts FROM materials ORDER BY token",
            "chunks": """SELECT token,c.rowid-first_row,paragraph,section,page,begin,finish,body
                FROM chunks c JOIN materials m ON m.mid=c.mid ORDER BY token,c.rowid""",
        }.items():
            h = hashlib.sha256()
            for row in c.execute(sql):
                h.update(canonical(tuple(row)))
            result[name] = h.hexdigest()
    # Temporary virtual tables live in memory. The sealed main DB stays immutable.
    path = cfg.state / (manifest["generation"] + ".sqlite")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as c:
        c.execute("PRAGMA temp_store=MEMORY")
        for name in ("titles", "ft_original", "ft_analysis", "ft_writing"):
            c.execute(f"CREATE VIRTUAL TABLE temp.v USING fts5vocab(main,{name},'instance')")
            if name == "titles":
                sql = "SELECT term,pid,offset FROM v JOIN papers p ON p.rowid=v.doc ORDER BY term,pid,offset"
            else:
                sql = """SELECT term,token,c.rowid-first_row,offset FROM v
                     JOIN chunks c ON c.rowid=v.doc JOIN materials m ON m.mid=c.mid
                     ORDER BY term,token,c.rowid,offset"""
            h = hashlib.sha256()
            for row in c.execute(sql):
                h.update(repr(row).encode())
            result[name] = h.hexdigest()
            c.execute("DROP TABLE temp.v")
    return result


async def verify(root, count):
    config, cfg = setup(root, count)
    stats = {"synthetic_papers": count, "events": {}}
    events = stats["events"]
    lib = Library(cfg)

    def run(name, *extra):
        result = execute(config, "sync", *extra)
        events[name] = result
        return result

    boot = run("bootstrap")
    assert boot["reindexed"] == count
    assert run("unchanged")["action"] == "unchanged"
    stats["initial_bytes"] = (cfg.state / (boot["generation"] + ".sqlite")).stat().st_size
    token = secrets.token_urlsafe(32)
    async with (
        local_server(lib, token) as url,
        httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as http,
        streamable_http_client(url, http_client=http) as (r, w, _),
        ClientSession(r, w) as s,
    ):
        await s.initialize()

        async def find(term):
            return (await call(s, "search", query=term))["results"]

        assert await find("无功功率")
        stable = (await find("TestProbe0"))[0]["id"]
        paper(cfg, count, "AddedProbe")
        with closing(sqlite3.connect(cfg.database)) as c, c:
            insert(c, count)
        started = time.perf_counter()
        assert run("added")["reindexed"] == 1
        new = (await find("AddedProbe"))[0]["id"]
        assert (await call(s, "fetch", id=new))["metadata"]["char_range"][0] > 8000
        stats["ready_to_fetch_ms"] = round((time.perf_counter() - started) * 1000, 2)
        path = cfg.corpus / f"{count}.json"
        path.write_bytes(b'{"content":')
        assert run("partial_json")["scan"]["held"] == 1 and await find("AddedProbe")
        paper(cfg, count, "ChangedProbe")
        with reader(cfg) as (old, old_manifest):
            assert run("updated")["reindexed"] == 1
            assert (
                old.execute(
                    "SELECT count(*) FROM ft_original WHERE ft_original MATCH 'AddedProbe'"
                ).fetchone()[0]
                == 1
            )
            assert not await find("AddedProbe") and await find("ChangedProbe")
            assert (await s.call_tool("fetch", {"id": new})).isError
            stats["reader_pinned"] = old_manifest["generation"] != lib.status()["generation"]
            assert stats["reader_pinned"]
        paper(cfg, count, "ResumedProbe", large=True)
        execute(config, crash="block_written")
        part = next((cfg.state / "objects").glob("*.part"))
        stats["checkpoint_bytes"] = part.stat().st_size
        assert part.stat().st_size == 3 * BLOCK and await find("ChangedProbe")
        stats["large_object_bytes"] = (cfg.outbox / "objects" / part.stem).stat().st_size
        resumed = run("interrupt_resume")
        tx = resumed["transfer"]
        assert (
            tx["resumed_bytes"] == 3 * BLOCK
            and tx["sent_bytes"] + 3 * BLOCK == stats["large_object_bytes"]
        )
        assert await find("ResumedProbe") and not part.exists()
        paper(cfg, count, "BeforeSwitchProbe")
        execute(config, crash="before_switch")
        assert await find("ResumedProbe") and not await find("BeforeSwitchProbe")
        retry = run("retry_before_switch")
        assert retry["transfer"]["sent_bytes"] == 0 and await find("BeforeSwitchProbe")
        assert not list(cfg.state.glob("*.partial"))
        paper(cfg, count, "AfterSwitchProbe")
        execute(config, crash="after_switch")
        published = lib.status()
        assert await find("AfterSwitchProbe")
        receipt = run("lost_ack")
        assert receipt["generation"] == published["generation"]
        assert receipt["transfer"]["sent_bytes"] == 0
        old_id = (await find("AfterSwitchProbe"))[0]["id"]
        with closing(sqlite3.connect(cfg.database)) as c, c:
            c.execute("DELETE FROM papers WHERE dedupe_key=?", (str(count),))
        assert run("delete_pending")["scan"]["awaiting_delete"] == 1 and await find(
            "AfterSwitchProbe"
        )
        assert run("delete", "--confirm-deletes")["scan"]["deleted"] == 1
        assert not await find("AfterSwitchProbe")
        assert (await s.call_tool("fetch", {"id": old_id})).isError
        assert (await call(s, "fetch", id=stable))["metadata"]["doi"] == "10.0000/m04.0"
        assert run("final_noop")["action"] == "unchanged"
        delta = fingerprint(cfg)
        # Make the final state distinct from the initial snapshot.
        paper(cfg, 1, "FinalDeltaProbe")
        assert run("final_delta")["reindexed"] == 1
        final = fingerprint(cfg)
        assert delta != final
        (cfg.state / "CURRENT").write_text("broken", encoding="ascii")
        events["restore"] = execute(config, "restore")
        assert await find("FinalDeltaProbe") and not await find("AfterSwitchProbe")
        assert fingerprint(cfg) == final
        ref = replace(cfg, outbox=None, state=root / "publisher" / "reference")
        build(ref)
        assert fingerprint(ref) == final
        stats["reference_match"] = list(final)
        stats["final_status"] = await call(s, "library_status")
    versions = execute(config, "history")
    assert sum(x["active"] for x in versions) == 1
    stats["sealed_generations"] = len(versions)
    stats["crash_points"] = ["block_written", "before_switch", "after_switch"]
    stats["verified"] = True
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--count", type=int, default=100)
    args = parser.parse_args()
    if not __debug__ or args.count < 2:
        parser.error("use count >= 2, no -O")
    root = args.root.resolve()
    report = asyncio.run(verify(root, args.count))
    (root / "publisher" / "results.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps(report, indent=2))
