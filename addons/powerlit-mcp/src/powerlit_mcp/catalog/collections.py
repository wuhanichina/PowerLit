"""Compile trusted Hub collection rules into bound catalogue predicates."""

import re

from powerlit_mcp.source import normalize_doi

from .ingest import HEX


def metadata(query, args, key, glossary, quote):
    """The same title/author/venue/DOI semantics for discovery and saved filters."""
    doi = normalize_doi(query)
    if doi.startswith("10.") and "/" in doi:
        args[key] = doi
        return f"p.doi=:{key}"
    if HEX.fullmatch(query):
        args[key] = query
        return f"p.pid=:{key}"
    if re.fullmatch(r"(19|20)\d\d", query):
        args[key] = int(query)
        return f"p.year=:{key}"
    if not any(c.isalnum() for c in query):
        raise ValueError("missing search term")
    args[key] = quote(glossary.get(query, query))
    # Scan the covering year/id index in page order for frequent venue and title terms.
    return f"+p.rowid IN (SELECT rowid FROM catalog WHERE catalog MATCH :{key})"


def collection(filters, args, glossary, quote):
    """Match one named collection. Each branch is a conjunction, branches form a union."""
    if type(filters) is not list or not 1 <= len(filters) <= 16:
        raise ValueError("collection rules")
    branches = []
    for i, f in enumerate(filters):
        if type(f) is not dict or set(f) != {"venue", "year_from", "year_to", "query"}:
            raise ValueError("collection fields")
        terms = []
        for name in ("year_from", "year_to"):
            year = f[name]
            if type(year) is not int or (year and not 1000 <= year <= 9999):
                raise ValueError("invalid year")
            if year:
                key = f"{name}{i}"
                args[key] = year
                op = ">=" if name == "year_from" else "<="
                terms.append(f"p.year{op}:{key}")
        if f["year_to"] and f["year_from"] > f["year_to"]:
            raise ValueError("invalid range")
        for name in ("venue", "query"):
            text = f[name]
            if (
                type(text) is not str
                or len(text) > (200 if name == "query" else 2048)
                or not text.isprintable()
                or (text and not text.strip())
            ):
                raise ValueError("invalid text")
            if text:
                key = f"{name}{i}"
                if name == "venue":
                    args[key] = text.strip()
                    terms.append(f"p.venue=:{key} COLLATE NOCASE")
                else:
                    terms.append(metadata(text.strip(), args, key, glossary, quote))
        branches.append("(" + (" AND ".join(terms) or "1") + ")")
    return "(" + " OR ".join(branches) + ")"
