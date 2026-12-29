"""Snapshot-bound pagination shared by local MCP and hosted read-only catalogues.

The caller selects the visible catalogue and verifies every requested edition
before *and* after reading. Continuations carry positions, never permissions.
"""

import hashlib
import hmac
import re

from .catalog.continuous import MAX_CHARS, page
from .source import canonical, digest

HEX = re.compile(r"[0-9a-f]{64}")
CURSOR = re.compile(r"(0|[1-9][0-9]{0,11})_(0|[1-9][0-9]{0,11})_[0-9a-f]{64}")
MAX_BATCH = 8
MAX_PAGE = 200
MAX_BODY = 900 * 1024


def check(condition, reason="invalid_request"):
    if not condition:
        raise ValueError(reason)


def _valid_id(value):
    return type(value) is str and HEX.fullmatch(value)


def _params(snapshot, cursor, limit, maximum):
    check(type(snapshot) is str and type(cursor) is str)
    check(type(limit) is int and 1 <= limit <= maximum)
    check(not cursor or CURSOR.fullmatch(cursor), "stale_cursor")


def validate_list(snapshot, cursor, limit):
    _params(snapshot, cursor, limit, MAX_PAGE)
    check(_valid_id(snapshot) or not (snapshot or cursor))


def validate_read(snapshot, papers, cursor, limit):
    _params(snapshot, cursor, limit, MAX_CHARS)
    check(_valid_id(snapshot) and type(papers) is list and 1 <= len(papers) <= MAX_BATCH)
    seen = set()
    for row in papers:
        check(type(row) is dict and row.keys() == {"paper_id", "version"})
        pid = row["paper_id"]
        check(_valid_id(pid) and _valid_id(row["version"]) and pid not in seen)
        seen.add(pid)


def _cursor(key, binding, pos, start):
    sig = hmac.digest(key, canonical(["batch-v1", binding, pos, start]), "sha256")
    return f"{pos}_{start}_{sig.hex()}"


def _position(cursor, key, binding):
    if not cursor:
        return 0, 0
    match = CURSOR.fullmatch(cursor)
    check(match, "stale_cursor")
    pos, start = map(int, match.groups())
    check(hmac.compare_digest(cursor, _cursor(key, binding, pos, start)), "stale_cursor")
    return pos, start


def inventory(rows):
    """Fingerprint the ordered, visible edition set, including records with no text."""
    h = hashlib.sha256()
    prev = ""
    readable = 0
    for r in rows:
        pid, ver = r["paper_id"], r["version"]
        check(_valid_id(pid) and pid > prev and (ver == "" or _valid_id(ver)), "invalid_catalog")
        h.update(f"{pid}\t{ver}\n".encode())
        readable += int(r["availability"] == "ready")
        prev = pid
    return h.hexdigest(), readable


def list_page(rows, snapshot, cursor, limit, key, *, summary=None):
    validate_list(snapshot, cursor, limit)
    check(_valid_id(snapshot))
    checksum, readable = inventory(rows) if summary is None else summary
    binding = ["list", snapshot, checksum]
    offset, start = _position(cursor, key, binding)
    check(start == 0 and (not cursor or offset < len(rows)), "stale_cursor")
    items = []
    used = 0
    for row in rows[offset : offset + limit]:
        used += len(canonical(row)) + 1
        if used > MAX_BODY:
            break
        items.append(dict(row))
    end = offset + len(items)
    done = end == len(rows)
    check(done or items, "response_too_large")
    return {
        "snapshot": snapshot,
        "items": items,
        "total": len(rows),
        "readable_total": readable,
        "manifest_sha256": checksum,
        "order": "paper_id:asc",
        "offset": offset,
        "next_cursor": "" if done else _cursor(key, binding, end, 0),
        "done": done,
    }


def read_page(papers, snapshot, cursor, limit, key, load):
    """Return an ordered batch under a shared character and encoded-byte budget.

    One response contains at most one contiguous interval per paper. A new
    request can adjust its size, but cannot change the batch or its order.
    """
    validate_read(snapshot, papers, cursor, limit)
    binding = ["read", snapshot, digest(canonical(papers))]
    pos, start = _position(cursor, key, binding)
    check(pos < len(papers), "stale_cursor")
    offset = pos
    items = []
    used = 0
    while pos < len(papers) and limit:
        ref = papers[pos]
        pid, ver = ref["paper_id"], ref["version"]
        doc = load(pid, ver)
        check(0 <= start < len(doc["text"]), "version_unavailable")
        block = page(doc, pid, ver, start, limit)
        item = {**ref, **block, "kind": "original", "offset_basis": "content"}
        used += len(canonical(item)) + 1
        if used > MAX_BODY:
            break
        items.append(item)
        limit -= len(block["text"])
        if not block["done"]:
            start = block["char_range"][1]
            break
        pos += 1
        start = 0
    check(items, "response_too_large")
    done = pos == len(papers)
    return {
        "snapshot": snapshot,
        "items": items,
        "offset": offset,
        "total": len(papers),
        "next_cursor": "" if done else _cursor(key, binding, pos, start),
        "done": done,
    }
