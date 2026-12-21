"""Restricted publisher protocol: file digests and verified batches. No shell or arbitrary paths."""

import base64
import contextlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
import zlib
from pathlib import Path

from powerlit_mcp.chunker import terms
from powerlit_mcp.source import canonical, digest

from .util import exclusive

HEX = re.compile(r"[a-f0-9]{64}")
FIELDS = {
    "paper_id",
    "version",
    "availability",
    "content",
    "title",
    "authors",
    "source_title",
    "year",
    "doi",
}
MAX = 32 * 1024 * 1024


def require(v, err="invalid"):
    if not v:
        raise ValueError(err)


def unpack(data):
    z = zlib.decompressobj()
    raw = z.decompress(data, 40 * 1024 * 1024)
    require(z.eof and not z.unused_data and not z.unconsumed_tail, "record_limits")
    doc = json.loads(raw)
    require(
        set(doc) == {"text", "pages"}
        and type(doc["text"]) is str
        and 0 < len(doc["text"]) <= 34000000
        and isinstance(doc["pages"], dict)
    )
    return doc


def dbopen(root):
    db = sqlite3.connect(root / "library.sqlite", timeout=40)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA cache_size=-48000")
    db.execute("PRAGMA temp_store=FILE")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS publication(id INTEGER PRIMARY KEY CHECK(id=1),seq INTEGER,head TEXT,generation TEXT,updated REAL);
    INSERT OR IGNORE INTO publication VALUES(1,0,'','',0);
    CREATE TABLE IF NOT EXISTS papers(pid TEXT UNIQUE NOT NULL,version TEXT,availability TEXT,title TEXT,authors TEXT,venue TEXT,year INTEGER,doi TEXT,object TEXT,packed BLOB);
    CREATE INDEX IF NOT EXISTS pdoi ON papers(doi);
    CREATE INDEX IF NOT EXISTS pys ON papers(year DESC,pid);
    CREATE TABLE IF NOT EXISTS archived(pid TEXT,version TEXT,object TEXT,packed BLOB,removed REAL,PRIMARY KEY(pid,version));
    CREATE VIRTUAL TABLE IF NOT EXISTS catalog USING fts5(title,authors,venue,doi,content='');
    CREATE VIRTUAL TABLE IF NOT EXISTS original USING fts5(body,content='');
    """)
    return db


def current(db):
    return dict(db.execute("select seq,head,generation from publication where id=1").fetchone())


def meta_fields(r):
    return tuple(terms(r[k] or "") for k in ("title", "authors", "venue", "doi"))


def forget(db, pid):
    old = db.execute("SELECT rowid,* FROM papers WHERE pid=?", (pid,)).fetchone()
    if not old:
        return
    rid = old["rowid"]
    db.execute(
        "INSERT INTO catalog(catalog,rowid,title,authors,venue,doi) VALUES('delete',?,?,?,?,?)",
        (rid, *meta_fields(old)),
    )
    if old["packed"]:
        db.execute(
            "INSERT INTO original(original,rowid,body) VALUES('delete',?,?)",
            (rid, terms(unpack(old["packed"])["text"].replace("\0", " "))),
        )
        db.execute(
            "INSERT OR IGNORE INTO archived VALUES(?,?,?,?,?)",
            (old["pid"], old["version"], old["object"], old["packed"], time.time()),
        )
    db.execute("DELETE FROM papers WHERE rowid=?", (rid,))


def insert(db, b):
    r = json.loads(b)
    require(set(r) == FIELDS and HEX.fullmatch(r["paper_id"]), "scope")
    pid = r["paper_id"]
    state = r["availability"]
    ver = r["version"]
    require(state in ("ready", "metadata_only", "needs_review", "local_only"))
    for key, n in (("doi", 512), ("title", 4096), ("authors", 5000), ("source_title", 2048)):
        require(isinstance(r[key], str) and len(r[key]) <= n)
    require(r["year"] is None or type(r["year"]) is int)
    packed = None
    if state == "ready":
        require(HEX.fullmatch(ver))
        packed = base64.b64decode(r["content"], validate=True)
        txt = unpack(packed)["text"]
    else:
        require(not r["content"] and not ver)
    forget(db, pid)
    obj = digest(b)
    rid = db.execute(
        "INSERT INTO papers VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            pid,
            ver,
            state,
            r["title"],
            r["authors"],
            r["source_title"],
            r["year"],
            r["doi"],
            obj,
            packed,
        ),
    ).lastrowid
    db.execute(
        "INSERT INTO catalog(rowid,title,authors,venue,doi) VALUES(?,?,?,?,?)",
        (rid, *meta_fields({**r, "venue": r["source_title"]})),
    )
    if packed:
        db.execute(
            "INSERT INTO original(rowid,body) VALUES(?,?)", (rid, terms(txt.replace("\0", " ")))
        )
        db.execute("DELETE FROM archived WHERE pid=? AND version=?", (pid, ver))
    return pid


def publish(db, batch, paths):
    prior = current(db)
    head = digest(canonical(batch))
    if head == prior["head"]:
        return prior
    require(batch["seq"] == prior["seq"] + 1 and batch["prev"] == prior["head"], "sequence")
    require(len(paths) == len(batch["packs"]) and len(set(batch["drop"])) == len(batch["drop"]))
    changed = set()
    with db:
        db.execute("begin immediate")
        require(current(db) == prior, "state_change")
        for pid in batch["drop"]:
            require(HEX.fullmatch(pid))
            forget(db, pid)
            db.execute("delete from archived where pid=?", (pid,))
        for path, sha in zip(paths, batch["packs"], strict=True):
            payload = path.read_bytes()
            require(digest(payload) == sha, "batch_corrupt")
            for line in payload.splitlines():
                pid = insert(db, line)
                require(pid not in changed and pid not in batch["drop"], "duplicate")
                changed.add(pid)
        final = dict(db.execute("select pid,object from papers"))
        require(
            len(final) == batch["total"]
            and len(final) > 0
            and digest(canonical(final)) == batch["root"],
            "root_mismatch",
        )
        db.execute(
            "update publication set seq=?,head=?,generation=?,updated=? where id=1",
            (batch["seq"], head, uuid.uuid4().hex, time.time()),
        )
    return current(db)


def send(msg):
    sys.stdout.buffer.write(canonical(msg) + b"\n")
    sys.stdout.buffer.flush()


def main(root):
    os.umask(0o027)
    with exclusive(root / "writer.lock"), contextlib.closing(dbopen(root)) as db:
        send(current(db))
        line = sys.stdin.buffer.readline(2 * 1024 * 1024)
        if not line:
            return
        require(line.endswith(b"\n"))
        batch = json.loads(line)
        require(
            set(batch) == {"seq", "prev", "root", "packs", "total", "drop"}
            and HEX.fullmatch(batch["root"])
        )
        require(type(batch["packs"]) is list and len(batch["packs"]) <= 1024)
        require(type(batch["drop"]) is list and len(batch["drop"]) <= 5000)
        prior = current(db)
        if prior["head"] == digest(canonical(batch)):
            send({"complete": prior})
            return
        require(batch["seq"] == prior["seq"] + 1 and batch["prev"] == prior["head"], "sequence")
        incoming = root / "incoming"
        incoming.mkdir(exist_ok=True, mode=0o700)
        paths = []
        for sha in batch["packs"]:
            require(HEX.fullmatch(sha))
            path = incoming / sha
            paths.append(path)
            if path.is_file() and digest(path.read_bytes()) == sha:
                continue
            require(shutil.disk_usage(root).free > 8 * 1024**3, "space")
            n = path.stat().st_size if path.exists() else 0
            send({"need": sha, "offset": n, "prefix": digest(path.read_bytes()) if n else ""})
            size, offset = map(int, sys.stdin.buffer.readline(64).split())
            require(0 <= offset < size <= MAX and offset in (0, n))
            with path.open("ab" if offset else "wb") as out:
                while offset < size:
                    data = sys.stdin.buffer.read(min(128 * 1024, size - offset))
                    require(data, "interrupted")
                    out.write(data)
                    offset += len(data)
                out.flush()
                os.fsync(out.fileno())
            if digest(path.read_bytes()) != sha:
                path.unlink()
                raise ValueError("broken_pack")
        require(shutil.disk_usage(root).free > 8 * 1024**3, "space")
        send({"applying": len(paths)})
        answer = publish(db, batch, paths)
        for p in paths:
            p.unlink(missing_ok=True)
        send({"complete": answer})


def cli():
    import argparse

    p = argparse.ArgumentParser(
        description="Read one publication from stdin and write receipts to stdout."
    )
    p.add_argument("--state", required=True, type=Path)
    args = p.parse_args()
    try:
        args.state.mkdir(parents=True, exist_ok=True, mode=0o750)
        main(args.state)
    except (OSError, ValueError, KeyError, sqlite3.Error, TypeError) as exc:
        send({"error": type(exc).__name__})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
