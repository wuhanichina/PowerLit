"""Enumerate the visible library and verify ordered multi-paper reads.

The demo builds a private temporary index with synthetic originals. Replace
the demo's call function with your authenticated MCP client's structuredContent
adapter to run the same loop with an existing connection.
"""

import hashlib
import json
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory

import synthetic_library as demo

from powerlit_mcp.config import Config
from powerlit_mcp.retrieval import Library


def require(ok):
    if not ok:
        raise ValueError("incomplete or inconsistent reading")


def verify(call, *, per_page=50, group=8, characters=16000):
    """Stop on the first inconsistency. Never treat a failed read as a completed paper."""
    page = call("list_papers", limit=per_page)
    snapshot = page["snapshot"]
    total = page["total"]
    expected = page["readable_total"]
    manifest = page["manifest_sha256"]
    seen = 0
    checksum = hashlib.sha256()
    ready = []
    last = ""
    while True:
        require(page["snapshot"] == snapshot and page["offset"] == seen)
        require(page["total"] == total and page["manifest_sha256"] == manifest)
        for row in page["items"]:
            pid, version = row["paper_id"], row["version"]
            require(pid > last)
            checksum.update(f"{pid}\t{version}\n".encode())
            last = pid
            seen += 1
            if row["availability"] == "ready":
                ready.append({"paper_id": pid, "version": version})
        if page["done"]:
            break
        require(page["items"] and page["next_cursor"])
        page = call("list_papers", snapshot=snapshot, cursor=page["next_cursor"], limit=per_page)
    require(seen == total and checksum.hexdigest() == manifest and len(ready) == expected)

    pages = complete = 0
    for group_refs in batched(ready, group):
        refs = list(group_refs)
        index = offset = 0
        cursor = ""
        body = hashlib.sha256()
        while True:
            page = call(
                "read_papers", snapshot=snapshot, papers=refs, cursor=cursor, limit=characters
            )
            pages += 1
            require(page["snapshot"] == snapshot and page["offset"] == index)
            require(page["receipt"] and page["items"])
            for block in page["items"]:
                require(all(block[k] == v for k, v in refs[index].items()))
                start, stop = block["char_range"]
                require(start == offset and stop - start == len(block["text"]) > 0)
                chunk = block["text"].encode()
                require(hashlib.sha256(chunk).hexdigest() == block["chunk_sha256"])
                body.update(chunk)
                offset = stop
                if block["done"]:
                    require(
                        stop == block["total_chars"] and body.hexdigest() == block["text_sha256"]
                    )
                    complete += 1
                    index += 1
                    body = hashlib.sha256()
                    offset = 0
            cursor = page["next_cursor"]
            if page["done"]:
                require(not cursor and index == len(refs))
                break
            require(cursor and index < len(refs))
    require(complete == expected)
    return {"visible": seen, "readable": expected, "verified": complete, "read_calls": pages}


if __name__ == "__main__":
    with TemporaryDirectory(prefix="batch-demo-") as tmp:
        demo.ROOT = Path(tmp).resolve() / "sample"
        demo.CONFIG = Config(demo.ROOT / "source", demo.ROOT / "index", demo.ROOT / "style.jsonl")
        demo.seed()
        library = Library(demo.CONFIG)
        tools = {"list_papers": library.list_papers, "read_papers": library.read_papers}
        result = verify(lambda name, **args: tools[name](**args), per_page=2, characters=24000)
        print(json.dumps(result))
