"""Read operations shared by CLI, stdio and authenticated loopback MCP."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from urllib.parse import quote

from . import local_batch
from .chunker import terms
from .config import Config
from .indexing import KINDS, reader
from .permissions import Access
from .source import normalize_doi

ROLES = {"original": "parsed_source", "analysis": "AI_not_evidence", "writing": "style_only"}
COLUMNS = """SELECT p.pid,p.doi,p.title,p.venue,p.year,m.kind,m.version,m.token,m.info,
    m.first_row,m.parts,c.rowid AS cid,c.section,c.page,c.paragraph,c.begin,c.finish,c.body
    FROM chunks c JOIN materials m ON m.mid=c.mid JOIN papers p ON p.pid=m.pid"""
KEY = re.compile(r"([0-9a-f]{64})[.]([1-9][0-9]{0,8})")


def _item(row, generation):
    ordinal = row["cid"] - row["first_row"] + 1
    identifier = f"{row['token']}.{ordinal}"
    is_source = row["kind"] == "original"
    info = json.loads(row["info"])
    meta = dict(
        info,
        paper_id=row["pid"],
        doi=row["doi"] or None,
        source_title=row["venue"],
        year=row["year"],
        kind=row["kind"],
        role=ROLES[row["kind"]],
        version=row["version"],
        generation=generation,
        section=row["section"],
        page=row["page"],
        paragraph=row["paragraph"],
        part=ordinal,
        parts=row["parts"],
        char_range=[row["begin"], row["finish"]],
        offset_basis="content" if is_source else "derived_text",
    )
    if is_source:
        meta["source_version"] = row["version"]
    url = (
        "https://doi.org/" + quote(row["doi"], safe="/")
        if row["doi"] and is_source
        else "urn:sha256:" + row["version"]
    )
    return {
        "id": identifier,
        "title": row["title"],
        "url": url,
        "text": row["body"],
        "metadata": meta,
    }


def _phrase(text):
    text = text.strip()
    if not 2 <= len(text) <= 128 or "\0" in text or not any(t.isalnum() for t in text):
        raise ValueError("enter a phrase of 2 to 128 characters")
    return '"' + terms(text).replace('"', '""') + '"'


def _paper(c, identifier):
    if not isinstance(identifier, str) or not identifier or len(identifier) > 512:
        raise ValueError("invalid identifier")
    if re.fullmatch("[0-9a-f]{64}", identifier):
        row = c.execute("SELECT * FROM papers WHERE pid=?", (identifier,)).fetchone()
    else:
        doi = normalize_doi(identifier)
        row = c.execute("SELECT * FROM papers WHERE doi=? AND doi<>''", (doi,)).fetchone()
    if not row:
        raise ValueError("paper unavailable")
    return row


def _scope(doi, venue, year_from, year_to, section):
    if year_from and year_to and year_from > year_to:
        raise ValueError("invalid year range")
    clauses, params = [], []
    for cond, arg in [
        ("p.doi=?", normalize_doi(doi) if doi is not None else None),
        ("p.venue=? COLLATE NOCASE", venue),
        ("p.year>=?", year_from),
        ("p.year<=?", year_to),
        ("instr(lower(c.section), lower(?))>0", section),
    ]:
        if arg is not None:
            if isinstance(arg, str) and (not arg.strip() or len(arg) > 512):
                raise ValueError("invalid filter")
            clauses.append(cond)
            params.append(arg)
    return (" AND " + " AND ".join(clauses) if clauses else ""), params


class Library:
    def __init__(self, cfg: Config, access: Access | None = None, *, recheck=None):
        self.cfg = cfg
        self.access = access
        self.recheck = recheck
        self._batch_listing = None

    def list_papers(self, snapshot="", cursor="", limit=50):
        return local_batch.run(self, snapshot, cursor, limit)

    def read_papers(self, snapshot, papers, cursor="", limit=16000):
        if papers is None:
            raise ValueError("invalid_request")
        return local_batch.run(self, snapshot, cursor, limit, papers)

    def status(self):
        with reader(self.cfg) as (c, manifest):
            if self.access is not None:
                counts = {}
                for kind in sorted(self.access.kinds):
                    n, parts = c.execute(
                        "SELECT count(*),coalesce(sum(parts),0) FROM materials "
                        "WHERE kind=? AND pid IN (SELECT value FROM json_each(?))",
                        (kind, self.access.ids(kind)),
                    ).fetchone()
                    counts[kind], counts[kind + "_parts"] = n, parts
                visible = sorted({pid for pids in self.access.allowed.values() for pid in pids})
                counts["papers"] = c.execute(
                    "SELECT count(*) FROM papers WHERE pid IN (SELECT value FROM json_each(?))",
                    (json.dumps(visible),),
                ).fetchone()[0]
                return {"project": self.access.project, "counts": counts}
            return manifest

    def paper(self, identifier):
        with reader(self.cfg) as (c, manifest):
            p = _paper(c, identifier)
            if self.access is not None and not any(
                p["pid"] in ids for ids in self.access.allowed.values()
            ):
                raise ValueError("paper unavailable")
            materials = [
                {
                    "kind": m["kind"],
                    "version": m["version"],
                    "parts": m["parts"],
                    "first_id": m["token"] + ".1" if m["kind"] == "original" else None,
                }
                for m in c.execute("SELECT * FROM materials WHERE pid=? ORDER BY mid", (p["pid"],))
                if self.access is None or p["pid"] in self.access.allowed.get(m["kind"], ())
            ]
            return dict(
                json.loads(p["metadata"]),
                paper_id=p["pid"],
                materials=materials,
                generation=manifest["generation"],
            )

    def read(self, identifier, radius=0):
        match = KEY.fullmatch(identifier) if isinstance(identifier, str) else None
        if not match or not 0 <= radius <= 3:
            raise ValueError("invalid fragment or radius")
        token, number = match.groups()
        n = int(number)
        scope, params = "", []
        if self.access is not None:
            scope = " AND pid IN (SELECT value FROM json_each(?))"
            params.append(self.access.ids("original"))
        with reader(self.cfg) as (c, manifest):
            material = c.execute(
                "SELECT mid,first_row,parts FROM materials WHERE token=? AND kind='original'"
                + scope,
                (token, *params),
            ).fetchone()
            if not material or n > material["parts"]:
                raise ValueError("fragment unavailable in current version")
            target = material["first_row"] + n - 1
            rows = c.execute(
                COLUMNS + " WHERE c.mid=? AND c.rowid BETWEEN ? AND ? ORDER BY c.rowid",
                (material["mid"], target - radius, target + radius),
            )
            return [_item(row, manifest["generation"]) for row in rows]

    def lookup(
        self,
        phrase,
        kind="original",
        limit=5,
        *,
        doi=None,
        venue=None,
        year_from=None,
        year_to=None,
        section=None,
        include_titles=False,
    ):
        if kind not in KINDS or not 1 <= limit <= 20:
            raise ValueError("invalid kind or limit")
        query = _phrase(phrase)
        restriction, params = _scope(doi, venue, year_from, year_to, section)
        if self.access is not None:
            restriction += " AND p.pid IN (SELECT value FROM json_each(?))"
            params.append(self.access.ids(kind))
        table = "ft_" + kind
        matches = []
        seen = set()
        with reader(self.cfg) as (c, manifest):
            deadline = time.monotonic() + 15
            c.set_progress_handler(lambda: time.monotonic() > deadline, 10000)

            def collect(rows):
                for row in rows:
                    key = (row["token"], row["cid"])
                    if key in seen:
                        continue
                    seen.add(key)
                    matches.append(_item(row, manifest["generation"]))
                    if len(matches) >= limit:
                        break

            try:
                direct = normalize_doi(phrase)
                if re.fullmatch(r"10\.\d{4,9}/\S+", direct):
                    collect(
                        c.execute(
                            COLUMNS
                            + " WHERE p.doi=? AND m.kind=? AND c.rowid=m.first_row"
                            + restriction
                            + " LIMIT ?",
                            (direct, kind, *params, limit),
                        )
                    )
                else:
                    # The contentless FTS tables store only tokens, never returned as evidence.
                    if restriction:
                        sql = (
                            COLUMNS
                            + f" JOIN {table} ON {table}.rowid=c.rowid WHERE {table} MATCH ?"
                        )
                        sql += (
                            " AND m.kind=?"
                            + restriction
                            + f" ORDER BY bm25({table}),c.rowid LIMIT ?"
                        )
                        collect(c.execute(sql, (query, kind, *params, limit)))
                    else:
                        # The chosen FTS table already represents a single material type.
                        # Defer fetching the text and metadata until ranking has finished.
                        sql = (
                            f"WITH best AS MATERIALIZED (SELECT rowid AS rid,bm25({table}) AS score "
                            f"FROM {table} WHERE {table} MATCH ? ORDER BY score,rid LIMIT ?) "
                            + COLUMNS
                            + " JOIN best ON best.rid=c.rowid WHERE m.kind=? ORDER BY best.score,c.rowid"
                        )
                        collect(c.execute(sql, (query, limit, kind)))
                    if include_titles and len(matches) < limit:
                        sql = COLUMNS + " JOIN titles ON titles.rowid=p.rowid WHERE titles MATCH ?"
                        sql += (
                            " AND c.rowid=m.first_row AND m.kind=?"
                            + restriction
                            + " ORDER BY bm25(titles) LIMIT ?"
                        )
                        collect(c.execute(sql, (query, kind, *params, limit)))
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                    raise ValueError("search exceeded time limit; narrow the request") from exc
                raise
        return matches
