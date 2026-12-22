"""Optional bibliographic supplement for existing catalogues. Never stores original text."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from powerlit_mcp.source import canonical, digest, normalize_doi

from .ingest import HEX
from .prepare import checksum, need, normalize_people, rows


def signature(record):
    return digest(canonical([record["title"] or "", normalize_doi(record["doi"]), record["year"]]))


def build(snapshot: Path, projection: Path, destination: Path):
    """Build a new file from an immutable publication checkpoint. Never overwrite a database."""
    snapshot = snapshot.resolve(strict=True)
    projection = projection.resolve(strict=True)
    target = destination.resolve()
    need(not target.exists() and not destination.is_symlink(), "destination must be new")
    raw = projection.read_bytes()
    manifest = json.loads(raw)
    need(checksum(snapshot) == manifest["db"], "snapshot changed")
    count = 0
    seen = set()
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        stage = Path(folder) / "bylines.db"
        with closing(sqlite3.connect(stage)) as db, db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("""CREATE TABLE names(
                pid TEXT,version TEXT,sig TEXT NOT NULL,authors TEXT NOT NULL,
                PRIMARY KEY(pid,version)) WITHOUT ROWID""")
            for key, title, names, _, year, doi, _ in rows(snapshot):
                ident = manifest["ids"][digest(key.encode())]
                version = manifest["catalog"][ident]["version"]
                need(
                    HEX.fullmatch(ident)
                    and (not version or HEX.fullmatch(version))
                    and ident not in seen,
                    "invalid edition",
                )
                seen.add(ident)
                label = normalize_people(names)
                if not label:
                    continue
                record = {"title": title, "doi": doi, "year": year if type(year) is int else None}
                db.execute(
                    "INSERT INTO names VALUES(?,?,?,?)", (ident, version, signature(record), label)
                )
                count += 1
            need(seen == manifest["catalog"].keys(), "incomplete catalogue")
            need(db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "invalid supplement")
        need(
            checksum(snapshot) == manifest["db"] and projection.read_bytes() == raw,
            "checkpoint changed",
        )
        # Hard-link once within the same directory tree, failing if a file appeared meanwhile.
        stage.chmod(0o600)
        os.link(stage, target)
    return {"papers": len(seen), "bylines": count, "omitted": len(seen) - count}


def _db(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    return db


def display(record, path=None):
    """Call after checking the reader's access to the exact edition."""
    current = record["authors"].strip(" ,;")
    if any(c.isalpha() for c in current):
        return current
    if path is None:
        return ""
    try:
        with closing(_db(path)) as db:
            x = db.execute(
                "SELECT authors FROM names WHERE pid=? AND version=? AND sig=?",
                (record["paper_id"], record["version"], signature(record)),
            ).fetchone()
            return x[0] if x else ""
    except (OSError, sqlite3.Error):
        return ""


def candidates(path, word, limit):
    """Internal IDs only. Require a live catalogue authorization for each before disclosure."""
    if path is None or len(word) < 2 or not any(c.isalpha() for c in word):
        return []
    try:
        with closing(_db(path)) as db:
            db.create_function("name_hit", 1, lambda label: int(word in label.casefold()))
            return db.execute(
                "SELECT pid,version FROM names WHERE name_hit(authors) ORDER BY pid LIMIT ?",
                (limit,),
            ).fetchall()
    except (OSError, sqlite3.Error):
        return []


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("snapshot", "projection", "destination"):
        parser.add_argument("--" + arg, type=Path, required=True)
    print(json.dumps(build(**vars(parser.parse_args()))))


if __name__ == "__main__":
    main()
