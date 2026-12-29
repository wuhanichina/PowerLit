"""Exact local originals from immutable generations. A cursor never grants access."""

import json
import secrets
import time
from datetime import UTC, datetime

from . import batch
from .indexing import reader
from .source import canonical, digest

_KEY = secrets.token_bytes(32)


def _scope(library):
    access = library.access
    if library.recheck is not None:
        fresh = library.recheck()
        if fresh is None or (access is not None and access != fresh):
            raise ValueError("authorization unavailable")
        access = fresh
    elif library.cfg.access_db:
        raise ValueError("authorization unavailable")
    if access is None:
        return None
    if "original" not in access.kinds or (
        access.expires is not None and access.expires <= time.time()
    ):
        raise ValueError("material not available")
    ids = sorted(access.allowed.get("original", ()))
    return [access.name, access.client, access.subject, access.project, access.expires, ids]


def _snapshot(generation, scope):
    return digest(canonical(["local-batch-v1", generation, scope]))


def _has_gaps(c):
    return c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='original_gaps'"
    ).fetchone()


def _catalog(c, scope):
    join = ""
    ready = "0"
    if _has_gaps(c):
        join = " LEFT JOIN original_gaps g ON g.token=m.token"
        ready = "g.token IS NOT NULL"
    restriction, params = "", ()
    if scope is not None:
        restriction = " WHERE p.pid IN (SELECT value FROM json_each(?))"
        params = (json.dumps(scope[-1]),)
    sql = (
        "SELECT p.pid AS paper_id, coalesce(m.version,'') AS version,"
        "coalesce(p.doi,'') AS doi, p.title,p.year,p.venue AS source_title,"
        "CASE WHEN m.mid IS NULL THEN 'metadata_only' WHEN "
        + ready
        + " THEN 'ready' ELSE 'reindex_required' END AS availability "
        "FROM papers p LEFT JOIN materials m ON m.pid=p.pid AND m.kind='original'"
        + join
        + restriction
        + " ORDER BY p.pid"
    )
    return [dict(row) for row in c.execute(sql, params)]


def _editions(c, scope, papers):
    allowed = set(scope[-1]) if scope is not None else None
    editions = {}
    for item in papers:
        pid, ver = item["paper_id"], item["version"]
        if allowed is not None and pid not in allowed:
            raise ValueError("paper unavailable")
        m = c.execute(
            "SELECT mid,token,first_row,parts FROM materials "
            "WHERE pid=? AND kind='original' AND version=?",
            (pid, ver),
        ).fetchone()
        if not m:
            raise ValueError("paper unavailable")
        editions[pid, ver] = m
    if not _has_gaps(c) or any(
        not c.execute("SELECT 1 FROM original_gaps WHERE token=?", (m["token"],)).fetchone()
        for m in editions.values()
    ):
        raise ValueError("reindex_required")
    return editions


def _load(c, material):
    gaps, checksum = c.execute(
        "SELECT gaps,text_sha256 FROM original_gaps WHERE token=?", (material["token"],)
    ).fetchone()
    start = material["first_row"]
    parts = material["parts"]
    rows = c.execute(
        "SELECT begin,finish,body,page FROM chunks "
        "WHERE mid=? AND rowid BETWEEN ? AND ? ORDER BY rowid",
        (material["mid"], start, start + parts - 1),
    )
    pieces, pages = [], {}
    end = used = count = 0
    for count, (lo, hi, body, number) in enumerate(rows, 1):
        if hi <= end or lo < 0 or hi - lo != len(body):
            raise ValueError("reindex_required")
        if lo < end and not pieces[-1].endswith(body[: end - lo]):
            raise ValueError("reindex_required")
        if lo > end:
            pieces.append(gaps[used : used + lo - end])
            used += lo - end
        pieces.append(body[max(0, end - lo) :])
        end = hi
        if number is not None:
            pages[str(count)] = number
    pieces.append(gaps[used:])
    text = "".join(pieces)
    if count != parts or used > len(gaps) or digest(text.encode()) != checksum:
        raise ValueError("reindex_required")
    return {"text": text, "pages": pages}


def run(library, snapshot, cursor, limit, papers=None):
    if papers is None:
        batch.validate_list(snapshot, cursor, limit)
    else:
        batch.validate_read(snapshot, papers, cursor, limit)
    scope = _scope(library)

    with reader(library.cfg) as (c, manifest):
        generation = manifest["generation"]
        current = _snapshot(generation, scope)
        if snapshot and snapshot != current:
            raise ValueError("stale_snapshot")
        if papers is None:
            # Reuse only one visible listing per Library. The snapshot binds the
            # active generation and the complete, freshly checked original scope.
            saved = library._batch_listing
            if saved is None or saved[0] != current:
                rows = _catalog(c, scope)
                saved = (current, rows, batch.inventory(rows))
                if len(rows) <= 50000:
                    library._batch_listing = saved
            result = batch.list_page(saved[1], current, cursor, limit, _KEY, summary=saved[2])
        else:
            editions = _editions(c, scope, papers)
            result = batch.read_page(
                papers, current, cursor, limit, _KEY, lambda pid, ver: _load(c, editions[pid, ver])
            )

    with reader(library.cfg) as (c, manifest):
        if manifest["generation"] != generation:
            raise ValueError("stale_snapshot")
        if papers is not None:
            _editions(c, scope, papers)
    if _scope(library) != scope:
        raise ValueError("authorization unavailable")
    result.update(
        generation=generation,
        receipt=secrets.token_hex(16),
        utc=datetime.now(UTC).isoformat(),
    )
    return result
