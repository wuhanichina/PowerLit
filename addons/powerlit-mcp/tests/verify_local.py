"""Explicit, read-only live check. Never collected by pytest. Outputs aggregates only."""

import argparse
import asyncio
import json
import math
import secrets
import time
from pathlib import Path

import httpx
from check_transport import TOOLS, call, local_server
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from powerlit_mcp.config import Config
from powerlit_mcp.indexing import reader
from powerlit_mcp.retrieval import Library
from powerlit_mcp.source import PowerLitSourceReader, digest, normalize_doi, readonly_rows

QUERIES = (
    "probabilistic power flow",
    "optimal power flow",
    "voltage stability",
    "reactive power",
    "voltage",
    "power",
    "power system",
    "microgrid",
    "电压",
    "电力系统",
    "风电",
    "概率潮流",
)


def summary(seq):
    samples = sorted(seq)
    return {
        k: round(samples[math.ceil(len(samples) * frac) - 1], 2)
        for k, frac in (("p50", 0.5), ("p95", 0.95), ("max", 1))
    }


async def verify(cfg, repeats):
    lib = Library(cfg)
    source = PowerLitSourceReader(cfg)
    files = {}
    paths = {}
    for row in readonly_rows(cfg):
        key = normalize_doi(row.get("doi"))
        if key and row.get("parsed_json_path"):
            files[key] = row["parsed_json_path"]
        if row.get("parsed_json_path"):
            pid = digest((("doi:" + key) if key else row["dedupe_key"]).encode())
            paths[pid] = row["parsed_json_path"]
    token = secrets.token_urlsafe(32)
    stats = {"transport": "127.0.0.1 Streamable HTTP", "timing_unit": "ms", "repeats": repeats}
    async with (
        local_server(lib, token) as url,
        httpx.AsyncClient(
            headers={"Authorization": "Bearer " + token}, trust_env=False, timeout=30
        ) as http,
        streamable_http_client(url, http_client=http) as (r, w, _),
        ClientSession(r, w) as s,
    ):
        info = await s.initialize()
        stats["protocol"] = info.protocolVersion
        tools = (await s.list_tools()).tools
        assert {t.name for t in tools} == TOOLS and all(t.annotations.readOnlyHint for t in tools)
        stats["tools"] = len(tools)
        manifest = await call(s, "library_status")
        assert manifest == lib.status()
        stats["generation"] = manifest["generation"]
        hits = []
        for q in QUERIES:
            rows = (await call(s, "evidence", phrase=q))["items"]
            for row in rows:
                assert row["metadata"]["role"] == "parsed_source"
                hits.append(row)
        stats["returned"] = len(hits)
        verified = after = with_page = 0
        for row in hits:
            meta = row["metadata"]
            name = files.get(meta["doi"])
            if not name:
                continue
            path, _ = source.path(name)
            raw = path.read_bytes()
            assert digest(raw) == meta["source_version"]
            paper = json.loads(raw)
            start, end = meta["char_range"]
            assert row["text"] == paper["content"][start:end]
            assert meta["doi"] == normalize_doi(paper["doi"])
            verified += 1
            after += int(start >= 8000)
            with_page += int(meta["page"] is not None)
        stats.update(verified_spans=verified, beyond_8000=after, verified_with_page=with_page)
        assert after and verified
        # Sample different papers with explicit page anchors. Do not infer page numbers from offsets.
        anchors = []
        with reader(cfg) as (c, _):
            for m in c.execute("SELECT * FROM materials WHERE kind='original' ORDER BY mid"):
                data = json.loads(m["info"])
                if not data.get("page_count"):
                    continue
                first = m["first_row"]
                found = c.execute(
                    "SELECT rowid FROM chunks WHERE rowid BETWEEN ? AND ? "
                    "AND page IS NOT NULL AND finish-begin >= 80 LIMIT 1",
                    (first, first + m["parts"] - 1),
                ).fetchone()
                if found:
                    anchors.append((m["pid"], m["token"] + "." + str(found[0] - first + 1)))
                if len(anchors) == 30:
                    break
        for pid, identifier in anchors:
            result = await call(s, "fetch", id=identifier)
            meta = result["metadata"]
            path, _ = source.path(paths[pid])
            raw = path.read_bytes()
            assert digest(raw) == meta["source_version"]
            rec = json.loads(raw)
            assert result["text"] == rec["content"][slice(*meta["char_range"])]
            pages = rec.get("pages") or rec.get("page_map") or []
            numbers = [
                pg.get("page", pg.get("page_number", pg.get("page_index", -1) + 1))
                for pg in pages
                if result["text"]
                in (pg.get("text") or pg.get("content") or pg.get("markdown") or "")
            ]
            assert numbers == [meta["page"]]
        stats["independent_page_checks"] = len(anchors)
        assert anchors
        found = (await call(s, "search", query="概率潮流"))["results"]
        assert found
        item = await call(s, "fetch", id=found[0]["id"])
        m = item["metadata"]
        p = await call(s, "get_paper", identifier=m["paper_id"])
        assert p["doi"] == m["doi"] and p["materials"][0]["version"] == m["version"]
        window = (await call(s, "context", id=item["id"], radius=2))["items"]
        assert item in window and all(h["metadata"]["version"] == m["version"] for h in window)
        stats["context_items"] = len(window)
        filtered = (
            await call(
                s,
                "evidence",
                phrase="概率潮流",
                doi=m["doi"],
                year_from=m["year"],
                year_to=m["year"],
            )
        )["items"]
        assert filtered and all(i["metadata"]["paper_id"] == m["paper_id"] for i in filtered)
        stats["filters_verified"] = True
        analyses = (await call(s, "analysis", phrase="methods"))["items"]
        assert analyses and all(x["metadata"]["role"] == "AI_not_evidence" for x in analyses)
        assert (await s.call_tool("fetch", {"id": analyses[0]["id"]})).isError
        stats["analysis_separation"] = True
        examples = (await call(s, "examples", phrase="methods"))["items"]
        assert all(x["metadata"]["role"] == "style_only" for x in examples)
        stats["writing_count"] = manifest["counts"].get("writing", 0)
        times = {q: [] for q in QUERIES}
        for _ in range(repeats):
            for q in QUERIES:
                start = time.perf_counter()
                got = await call(s, "evidence", phrase=q, limit=5)
                elapsed = (time.perf_counter() - start) * 1000
                assert got["items"] and all(
                    y["metadata"]["generation"] == stats["generation"] for y in got["items"]
                )
                times[q].append(elapsed)
        samples = [t for group in times.values() for t in group]
        stats["n"] = len(samples)
        stats["evidence"] = summary(samples)
        stats["by_phrase"] = {k: summary(v) for k, v in times.items()}
        stats["samples_ms"] = {k: [round(t, 3) for t in vals] for k, vals in times.items()}
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=10)
    args = parser.parse_args()
    if args.repeats < 1 or not __debug__:
        parser.error("positive repeats and assertions required")
    print(
        json.dumps(
            asyncio.run(verify(Config.load(args.config), args.repeats)),
            ensure_ascii=False,
            indent=2,
        )
    )
