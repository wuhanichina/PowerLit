"""Seal one receiver-side generation, updating only changed documents and FTS entries."""

import json
import shutil
import sqlite3
import time
import uuid
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime

from .chunker import terms
from .indexing import (
    KINDS,
    VERSION,
    activate,
    create,
    ensure_original_gaps,
    insert_paper,
    reader,
    validate_index,
)
from .source import Material, Paper, canonical, digest
from .transport import HEX, read_verified


def current(cfg):
    if not (cfg.state / "CURRENT").exists():
        return None
    with reader(cfg) as (_, manifest):
        if "sync" not in manifest:
            raise ValueError("expected a sync generation")
        return manifest


def _forget(c, pid):
    row = c.execute("SELECT rowid,title FROM papers WHERE pid=?", (pid,)).fetchone()
    if not row:
        return
    # M03 uses contentless FTS5. Its delete command must receive the original indexed tokens.
    c.execute(
        "INSERT INTO titles(titles,rowid,heading) VALUES('delete',?,?)", (row[0], terms(row[1]))
    )
    for kind, start, n in c.execute(
        "SELECT kind,first_row,parts FROM materials WHERE pid=?", (pid,)
    ):
        if kind not in KINDS:
            raise ValueError("invalid material type")
        bounds = (start, start + n - 1)
        entries = c.execute(
            "SELECT rowid,body FROM chunks WHERE rowid BETWEEN ? AND ?", bounds
        ).fetchall()
        if len(entries) != n:
            raise ValueError("inconsistent material range")
        c.executemany(
            f"INSERT INTO ft_{kind}(ft_{kind},rowid,terms) VALUES('delete',?,?)",
            [(i, terms(t)) for i, t in entries],
        )
        c.execute("DELETE FROM chunks WHERE rowid BETWEEN ? AND ?", bounds)
    c.execute(
        "DELETE FROM original_gaps WHERE token IN (SELECT token FROM materials WHERE pid=?)",
        (pid,),
    )
    for table in ("materials", "papers", "catalog"):
        c.execute(f"DELETE FROM {table} WHERE pid=?", (pid,))


def _apply(c, root, batch):
    for pid in [*batch["delete"], *batch["put"]]:
        _forget(c, pid)
    last = c.execute("SELECT coalesce(max(rowid),0) FROM chunks").fetchone()[0]
    for pid, key in batch["put"].items():
        if not HEX.fullmatch(pid) or not HEX.fullmatch(key):
            raise ValueError("invalid identity")
        data = read_verified(root / "objects" / key, key)
        if data["id"] != pid:
            raise ValueError("incorrect object identity")
        paper = Paper(pid, data["metadata"], [Material(**m) for m in data["materials"]])
        counts = Counter(papers=1)
        for mat in paper.materials:
            if mat.kind == "original":
                counts["original"] += 1
                counts["over_8000"] += int(len(mat.text) > 8000)
                counts["without_doi"] += int(not paper.metadata["doi"])
                counts["characters"] += len(mat.text)
                counts["with_page_data"] += int(bool(mat.pages))
            else:
                counts[mat.info.get("artifact", mat.kind)] += 1
        last = insert_paper(c.cursor(), paper, counts, last)
        c.execute("INSERT INTO catalog VALUES(?,?,?)", (pid, key, json.dumps(counts)))
    counts = Counter()
    entries = {}
    for pid, key, payload in c.execute("SELECT pid,object_key,stats FROM catalog"):
        counts.update(json.loads(payload))
        entries[pid] = key
    if digest(canonical(entries)) != batch["root"]:
        raise ValueError("receiver catalogue mismatch")
    n = sum(counts[k + "_parts"] for k in KINDS)
    if c.execute("SELECT count(*) FROM chunks").fetchone()[0] != n:
        raise ValueError("receiver chunk count mismatch")
    if c.execute("SELECT count(*) FROM papers").fetchone()[0] != len(entries):
        raise ValueError("receiver paper count mismatch")
    return counts, n


def publish(cfg, batch, head, *, on_step, restore=False):
    start = time.monotonic()
    state = cfg.state
    old = None if restore else current(cfg)
    prior = old["sync"] if old else {"seq": 0, "head": None}
    if not restore:
        if digest(canonical(batch)) != head:
            raise ValueError("batch checksum mismatch")
        if old and prior["owner"] != batch["owner"]:
            raise ValueError("different producer")
        if prior["head"] == head and old:
            return old
        if batch["seq"] != prior["seq"] + 1 or batch["previous"] != prior["head"]:
            raise ValueError("sequence gap, conflict or stale batch")
    if batch["format"] != 1 or set(batch["put"]) & set(batch["delete"]):
        raise ValueError("invalid operations")
    gen = uuid.uuid4().hex
    if not HEX.fullmatch(head):
        raise ValueError("invalid batch key")
    scratch = state / (head + ".partial")
    final = state / (gen + ".sqlite")
    marker = state / (gen + ".pointer")
    try:
        # A killed builder can leave scratch pages for this same unacknowledged batch.
        # Only discard the unsealed file for this head while holding the replica lock.
        scratch.unlink(missing_ok=True)
        scratch.with_name(scratch.name + "-journal").unlink(missing_ok=True)
        if old:
            # Source is a sealed standalone SQLite file, never the live PowerLit database.
            shutil.copyfile(state / (old["generation"] + ".sqlite"), scratch)
        with closing(sqlite3.connect(scratch)) as c:
            if not old:
                create(c)
                c.execute("CREATE TABLE catalog(pid TEXT PRIMARY KEY,object_key TEXT,stats TEXT)")
            else:
                # Only updated originals gain gaps; restoring a replica also fills older rows.
                ensure_original_gaps(c)
            with c:
                counts, n = _apply(c, state, batch)
                validate_index(c)
                result = {
                    "generation": gen,
                    "schema": VERSION,
                    "built_utc": datetime.now(UTC).isoformat(),
                    "counts": dict(counts),
                    "chunks": n,
                    "issues": batch["issues"],
                    "build_seconds": round(time.monotonic() - start, 4),
                    "sync": {
                        "owner": batch["owner"],
                        "seq": batch["seq"],
                        "head": head,
                        "root": batch["root"],
                        "restored": restore,
                        "reindexed": len(batch["put"]),
                        "deleted": len(batch["delete"]),
                    },
                }
                c.execute("DELETE FROM manifest")
                c.execute("INSERT INTO manifest VALUES(?)", (json.dumps(result),))
        on_step("before_switch")
        activate(scratch, final, marker, gen)
        on_step("after_switch")
        return result
    finally:
        scratch.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
