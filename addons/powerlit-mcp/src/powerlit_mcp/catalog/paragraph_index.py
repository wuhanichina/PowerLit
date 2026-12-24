"""Optional, rebuildable paragraph index for owner issue statistics."""

import argparse
import contextlib
import logging
import os
import sqlite3
import time
import unicodedata
from pathlib import Path

from powerlit_mcp.source import digest

from .util import exclusive

# Bump when paragraph extraction or normalization changes. Legacy section
# annotations are edition-specific, so those papers always use the live parser.
FORMAT = "paragraphs-v1-" + unicodedata.unidata_version


def location(database):
    return Path(str(database.resolve()) + ".paragraphs")


def discard(database, *, drop=False):
    # Caller holds the catalog writer lock. Clean only the known staging file.
    Path(str(location(database)) + ".building").unlink(missing_ok=True)
    if drop:
        location(database).unlink(missing_ok=True)


def build(database):
    database = database.resolve(strict=True)
    with exclusive(database.parent / "writer.lock"):
        discard(database)
        return _build(database)


def _build(database):
    from .reader import paragraphs, parsed

    target = location(database)
    tmp = Path(str(target) + ".building")
    os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with (
            contextlib.closing(
                sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
            ) as src,
            contextlib.closing(sqlite3.connect(tmp)) as out,
        ):
            src.execute("PRAGMA query_only=ON")
            src.execute("PRAGMA trusted_schema=OFF")

            out.execute("PRAGMA journal_mode=OFF")
            out.execute(
                "CREATE TABLE docs(pid TEXT PRIMARY KEY,object TEXT,checksum TEXT,body BLOB)"
            )
            out.execute("CREATE TABLE format(version TEXT)")
            out.execute("INSERT INTO format VALUES(?)", (FORMAT,))
            count = 0
            # Cluster nearby papers without sorting the compressed payloads.
            ids = src.execute(
                "SELECT pid FROM paper_issues ORDER BY venue COLLATE NOCASE,volume,issue,pid"
            ).fetchall()
            for (pid,) in ids:
                row = src.execute(
                    "SELECT version,object,packed FROM papers WHERE pid=? AND availability='ready'",
                    (pid,),
                ).fetchone()
                if row is None:
                    continue
                ver, obj, packed = row
                parts = parsed(packed, {"paper_id": pid, "version": ver}, None)
                # Queries have normalized whitespace and cannot cross LF. A final
                # LF distinguishes one whitespace-only paragraph from no text.
                body = b"".join(
                    " ".join(p.casefold().split()).encode() + b"\n" for p in paragraphs(parts)
                )
                out.execute("INSERT INTO docs VALUES(?,?,?,?)", (pid, obj, digest(body), body))
                count += 1
                if count % 5000 == 0:
                    print(count, flush=True)
            out.commit()
        with tmp.open("rb+") as stream:
            if os.name == "posix":
                st = database.stat()
                os.fchown(stream.fileno(), st.st_uid, st.st_gid)
                os.fchmod(stream.fileno(), st.st_mode & 0o640)
            os.fsync(stream.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp, target)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.2)
        return count
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def open_index(database):
    conn = None
    try:
        try:
            target = location(database)
            conn = sqlite3.connect(target.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
            conn.execute("PRAGMA trusted_schema=OFF")
            if conn.execute("SELECT version FROM format").fetchone() != (FORMAT,):
                conn.close()
                conn = None
        except (sqlite3.Error, OSError):
            if target.exists():
                logging.getLogger(__name__).warning(
                    "Paragraph index unavailable, reading source papers"
                )
            if conn is not None:
                conn.close()
            conn = None
        yield conn
    finally:
        if conn is not None:
            conn.close()


def lookup(conn, pid, obj):
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT checksum,body FROM docs WHERE pid=? AND object=?", (pid, obj)
        ).fetchone()
        if row and type(row[1]) is bytes and digest(row[1]) == row[0]:
            return row[1]
    except sqlite3.Error:
        pass
    return None


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("database", type=Path)
    print("indexed", build(cli.parse_args().database))
