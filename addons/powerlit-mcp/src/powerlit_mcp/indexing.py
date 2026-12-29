"""One local builder. Readers open only closed, immutable generations."""

import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime

from .chunker import spans, terms
from .config import Config
from .source import PowerLitSourceReader, canonical, digest

VERSION = 1
KINDS = ("original", "analysis", "writing")
SCHEMA = """
CREATE TABLE papers(pid TEXT PRIMARY KEY,doi TEXT,title TEXT,year INTEGER,venue TEXT,metadata TEXT);
CREATE UNIQUE INDEX by_doi ON papers(doi) WHERE doi<>'';
CREATE TABLE materials(mid INTEGER PRIMARY KEY,pid TEXT,kind TEXT,version TEXT,token TEXT UNIQUE,
                       info TEXT,first_row INTEGER,parts INTEGER);
CREATE INDEX by_paper ON materials(pid,kind);
CREATE TABLE chunks(rowid INTEGER PRIMARY KEY,mid INTEGER,paragraph INTEGER,section TEXT,
                    page INTEGER,begin INTEGER,finish INTEGER,body TEXT);
CREATE TABLE manifest(payload TEXT);
CREATE VIRTUAL TABLE titles USING fts5(heading,content='');
"""


def ensure_original_gaps(c):
    # Optional v1 extension. Do not change VERSION: it is part of every fragment ID.
    c.execute(
        "CREATE TABLE IF NOT EXISTS original_gaps(token TEXT PRIMARY KEY,"
        "gaps TEXT NOT NULL, text_sha256 TEXT NOT NULL)"
    )


def create(c):
    c.executescript(SCHEMA)
    ensure_original_gaps(c)
    for kind in KINDS:
        c.execute(f"CREATE VIRTUAL TABLE ft_{kind} USING fts5(terms,content='')")


@contextmanager
def reader(cfg: Config, *, generation=None):
    gen = (
        generation
        if generation is not None
        else (cfg.state / "CURRENT").read_text(encoding="ascii")
    )
    if not re.fullmatch("[0-9a-f]{32}", gen):
        raise ValueError("invalid generation")
    db = (cfg.state / f"{gen}.sqlite").resolve(strict=True)
    if db.parent != cfg.state:
        raise ValueError("invalid generation path")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as c:
        c.execute("PRAGMA query_only=ON")
        c.row_factory = sqlite3.Row
        manifest = json.loads(c.execute("SELECT payload FROM manifest").fetchone()[0])
        if manifest["schema"] != VERSION or manifest["generation"] != gen:
            raise ValueError("incompatible index")
        yield c, manifest


def insert_paper(cursor, paper, counts, rowid):
    # Contiguous rowids within a material are used for bounded context reads.
    meta = paper.metadata
    cursor.execute(
        "INSERT INTO papers VALUES(?,?,?,?,?,?)",
        (
            paper.id,
            meta["doi"],
            meta["title"],
            meta["year"],
            meta["source_title"],
            canonical(meta).decode(),
        ),
    )
    cursor.execute(
        "INSERT INTO titles(rowid,heading) VALUES(?,?)",
        (cursor.lastrowid, terms(meta["title"])),
    )
    for m in paper.materials:
        if m.kind not in KINDS:
            raise ValueError("unknown kind")
        token = digest(canonical([VERSION, paper.id, m.kind, m.version]))
        first = rowid + 1
        cursor.execute(
            "INSERT INTO materials(pid,kind,version,token,info,first_row) VALUES(?,?,?,?,?,?)",
            (paper.id, m.kind, m.version, token, canonical(m.info).decode(), first),
        )
        mid = cursor.lastrowid
        rows = []
        fts = []
        gaps = []
        end = 0
        for part in spans(m):
            rowid += 1
            rows.append((rowid, mid, *part))
            fts.append((rowid, terms(part[-1])))
            if m.kind == "original":
                # Only separators and trimmed text are absent from the old chunks.
                gaps.append(m.text[end : part[3]])
                end = part[4]
            if part[2] is not None:
                counts["page_located_parts"] += 1
        if not rows:
            raise ValueError("empty artifact")
        if m.kind == "original":
            gaps.append(m.text[end:])
            # A pre-extension replica writer can remove the material but leave its
            # gaps behind. The unique materials token was already inserted above.
            cursor.execute(
                "INSERT INTO original_gaps VALUES(?,?,?) ON CONFLICT(token) DO UPDATE SET "
                "gaps=excluded.gaps, text_sha256=excluded.text_sha256",
                (token, "".join(gaps), digest(m.text.encode())),
            )
        cursor.executemany("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?)", rows)
        cursor.executemany(f"INSERT INTO ft_{m.kind}(rowid,terms) VALUES(?,?)", fts)
        cursor.execute("UPDATE materials SET parts=? WHERE mid=?", (len(rows), mid))
        counts[m.kind + "_parts"] += len(rows)
    return rowid


def validate_index(c):
    for table in ["titles", *("ft_" + k for k in KINDS)]:
        c.execute(f"INSERT INTO {table}({table}) VALUES('integrity-check')")
    if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("invalid SQLite generation")


def activate(tmp, final, marker, gen):
    with tmp.open("r+b") as f:
        os.fsync(f.fileno())
    os.replace(tmp, final)
    with marker.open("x", encoding="ascii") as f:
        f.write(gen)
        f.flush()
        os.fsync(f.fileno())
    os.replace(marker, final.parent / "CURRENT")


def _fill(c, source, progress):
    cursor = c.cursor()
    counts = source.counts
    rowid = 0
    for i, paper in enumerate(source.papers(), 1):
        rowid = insert_paper(cursor, paper, counts, rowid)
        if i % 500 == 0:
            c.commit()
            if progress:
                progress(i, rowid)
    if not counts["original"] or not rowid:
        raise ValueError("no valid originals")
    return rowid


def build(cfg: Config, *, allow_skips=False, progress=None):
    if cfg.outbox or (cfg.state / ".replica").exists():
        raise ValueError("sync target: use sync or restore, not build")
    start = time.monotonic()
    source = PowerLitSourceReader(cfg)
    cfg.state.mkdir(parents=True, exist_ok=True)
    gen = uuid.uuid4().hex
    tmp = cfg.state / f"{gen}.partial"
    final = cfg.state / f"{gen}.sqlite"
    marker = cfg.state / f"{gen}.pointer"
    try:
        with closing(sqlite3.connect(tmp)) as c:
            # Disposable scratch DB only. No writer ever opens a published file.
            c.execute("PRAGMA page_size=8192")
            c.execute("PRAGMA journal_mode=OFF")
            c.execute("PRAGMA synchronous=OFF")
            c.execute("PRAGMA cache_size=-131072")
            c.execute("PRAGMA temp_store=MEMORY")
            create(c)
            n = _fill(c, source, progress)
            if source.issues and not allow_skips:
                raise ValueError("not published: " + json.dumps(source.summary()))
            if progress:
                progress(source.counts["papers"], n)
            c.commit()
            if c.execute("SELECT count(*) FROM chunks").fetchone()[0] != n:
                raise ValueError("chunk count mismatch")
            validate_index(c)
            manifest = {
                **source.summary(),
                "schema": VERSION,
                "generation": gen,
                "built_utc": datetime.now(UTC).isoformat(),
                "chunks": n,
                "build_seconds": round(time.monotonic() - start, 3),
            }
            c.execute("INSERT INTO manifest VALUES(?)", (json.dumps(manifest),))
            c.commit()
        activate(tmp, final, marker, gen)
        return manifest
    finally:
        tmp.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
