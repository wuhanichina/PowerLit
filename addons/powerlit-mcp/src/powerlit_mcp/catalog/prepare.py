"""Build a versioned, Drive-confirmed projection of the library. No source writes."""

from __future__ import annotations

import base64
import collections
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
import zlib
from pathlib import Path

from powerlit_mcp.chunker import spans
from powerlit_mcp.source import Material, canonical, digest, normalize_doi, path_key, relative_key
from powerlit_mcp.transport import atomic

PROJECTION_SCHEMA = 4
DB = "literature/metadata/papers.db"
PRIVATE = re.compile(
    r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|(?<![a-z0-9])sk-[a-z0-9_-]{32,}|(?:ahi_|aha_|ahs_|csrf_|github_pat_)[A-Za-z0-9_-]{30,}|file:///(?:users/|[a-z]:/)|[a-z]:[\\/]+(?:users|powerlit)[\\/]|/Users/[^/\s]+/)"
)


def need(x, note):
    if not x:
        raise ValueError(note)


def md5(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "md5").hexdigest()


def checksum(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _old_byline(names):
    """Reproduce pre-upgrade signatures without republishing every unchanged paper."""
    if type(names) is not list:
        return ""
    return ", ".join(
        x.strip() if isinstance(x, str) else str(x.get("name", ""))
        for x in names
        if isinstance(x, (str, dict))
    )[:2400]


def normalize_people(text):
    """Keep author order. Omit an ambiguous byline rather than silently dropping names."""
    try:
        records = json.loads(text or "[]")
    except (TypeError, ValueError):
        return ""
    if not isinstance(records, list):
        return ""
    people = []
    for row in records:
        if isinstance(row, str):
            label = row
        elif isinstance(row, dict):
            label = row.get("name") or row.get("literal")
            if not label:
                parts = [row.get(k) for k in ("given", "family") if row.get(k)]
                if any(not isinstance(p, str) for p in parts):
                    return ""
                label = " ".join(parts)
        else:
            return ""
        if not isinstance(label, str):
            return ""
        label = " ".join(label.split()).strip(" ,;")
        if (
            not any(c.isalpha() for c in label)
            or PRIVATE.search(label)
            or re.search(r"[@/\\<>]", label)
        ):
            return ""
        people.append(label)
    result = ", ".join(people)
    return result if len(result) <= 2400 else ""


def _unchanged(old, sig, meta, authors, match):
    if old["sig"] == sig:
        return True
    if "byline_sig" in old:
        return old["byline_sig"] == sig
    # A large pre-existing library can exceed the automated batch threshold
    # on an author-format change alone. Preserve its immutable previous objects.
    try:
        legacy = _old_byline(json.loads(authors or "[]"))
    except (ValueError, TypeError):
        return False
    if legacy.strip(" ,;") or not meta["authors"]:
        return False
    return old["sig"] == digest(canonical([meta | {"authors": legacy}, match]))


def rows(path, *, include_issue=False):
    with contextlib.closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as c:
        c.execute("pragma query_only=on")
        c.execute("pragma trusted_schema=off")
        columns = {r[1] for r in c.execute("pragma table_info(papers)")}
        extra = ""
        if include_issue:
            extra = "," + ",".join(k if k in columns else "NULL" for k in ("volume", "issue"))
        yield from c.execute(
            f"select dedupe_key,title,authors_json,source_title,year,doi,parsed_json_path{extra} from papers order by dedupe_key"
        )


def article(library, pid, metadata, doi, path, proof):
    row = {
        "paper_id": pid,
        **metadata,
        "availability": "metadata_only",
        "version": "",
        "content": "",
    }
    if PRIVATE.search(canonical(metadata).decode()):
        raise ValueError("nonbibliographic metadata")
    if path is None:
        return row
    need(library.name == "literature", "expected a literature directory")
    p = library.parent / path
    need(
        (library / "json").resolve().is_relative_to(library)
        and p.resolve().is_relative_to((library / "json").resolve())
        and p.suffix.lower() == ".json",
        "invalid path",
    )
    raw = p.read_bytes()
    need(hashlib.md5(raw).hexdigest() == proof, "source not yet confirmed by Drive")
    doc = json.loads(raw)
    title = (doc.get("title") or "").strip()
    body = doc.get("content", "")
    if (
        normalize_doi(doc.get("doi")) != doi
        or (not doi and title.casefold() != metadata["title"].strip().casefold())
        or not isinstance(body, str)
        or not body.strip()
        or doc.get("content_format") not in (None, "markdown_transcription")
        or any(k in doc for k in ("analysis", "card_version", "example", "source_text_excerpt"))
        or p.name.lower().endswith(("-analysis.json", "-card.json", ".proofread.json"))
    ):
        return row | {"availability": "needs_review"}
    if PRIVATE.search(body):
        return row | {"availability": "local_only"}
    edition = digest(raw)
    pages = doc.get("pages") or doc.get("page_map") or []
    mapping = {}
    if pages:
        m = Material("original", body, edition, {}, pages)
        mapping = {str(i): n for i, (_, _, n, _, _, _) in enumerate(spans(m), 1) if n is not None}
    payload = canonical({"text": body, "pages": mapping})
    need(len(payload) < 40 * 1024 * 1024, "oversized article")
    return row | {
        "version": edition,
        "availability": "ready",
        "content": base64.b64encode(zlib.compress(payload, 4)).decode(),
    }


def project(library, drive, state):
    library, drive, state = (Path(p).resolve() for p in (library, drive, state))
    need(
        not state.is_relative_to(library) and not drive.is_relative_to(library),
        "state folders must be outside the library",
    )
    need(drive != state, "use a distinct publication directory")
    state.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    cache = state / "objects"
    cache.mkdir(exist_ok=True)
    base = json.loads((drive / "baseline.json").read_bytes())
    receipt = base["files"]
    db = drive / "backups" / (receipt[DB][1] + ".db")
    need(checksum(db) == base["db_sha256"], "invalid snapshot")
    profile = state / "projection.json"
    previous = json.loads(profile.read_bytes()) if profile.exists() else {}
    # A stable publication timestamp no longer forces a daily rebuild. Check
    # the local cache in one directory pass, without opening every article.
    with os.scandir(cache) as entries:
        present = {e.name for e in entries if e.is_file(follow_symlinks=False)}
    if (
        previous.get("schema") == PROJECTION_SCHEMA
        and previous.get("db") == base["db_sha256"]
        and previous.get("published") == base["changed"]
        and len(previous.get("catalog", {})) == base["rows"]
        and all(row["object"] in present for row in previous["catalog"].values())
    ):
        return previous
    byname = {path_key(n): n for n in receipt if n.startswith("literature/json/")}
    catalog = {}
    ids = dict(previous.get("ids", {}))
    counters = collections.Counter()
    warnings = {"invalid_volume": 0, "invalid_issue": 0, "examples": []}
    entries = list(rows(db, include_issue=True))
    for n, (key, title, authors, journal, year, doi, source, volume, issue) in enumerate(
        entries, 1
    ):
        doi = normalize_doi(doi)
        pid = ids.setdefault(digest(key.encode()), digest(("doi:" + doi if doi else key).encode()))
        need(pid not in catalog, "ambiguous identifier")
        meta = {
            "title": title or "",
            "authors": normalize_people(authors),
            "source_title": journal or "",
            "year": year if type(year) is int else None,
            "doi": doi,
        }
        for field, value in (("volume", volume), ("issue", issue)):
            if value is not None and str(value).strip():
                label = str(value).strip()
                if len(label) > 128 or not label.isprintable():
                    warnings["invalid_" + field] += 1
                    if len(warnings["examples"]) < 10:
                        warnings["examples"].append({"field": field, "paper_id": pid})
                    continue
                meta[field] = label
        ref = byname["literature/json/" + relative_key(source)] if source else None
        match = receipt[ref][1] if ref else ""
        sig = digest(canonical([meta, match]))
        old = previous.get("catalog", {}).get(pid)
        if old and old["object"] in present and _unchanged(old, sig, meta, authors, match):
            catalog[pid] = old if old["sig"] == sig else old | {"byline_sig": sig}
        else:
            doc = article(library, pid, meta, doi, ref, match)
            data = canonical(doc)
            obj = digest(data)
            if obj not in present:
                need(not (cache / obj).is_symlink(), "unexpected cache link")
                atomic(cache / obj, data)
                present.add(obj)
            catalog[pid] = {
                "sig": sig,
                "object": obj,
                "availability": doc["availability"],
                "version": doc["version"],
            }
        counters[catalog[pid]["availability"]] += 1
        if n % 2000 == 0:
            print(n, dict(counters), round(time.monotonic() - started, 2), flush=True)
    need(len(catalog) == base["rows"], "unfinished catalog")
    # An updated edition never inherits an earlier permission. The v1 reader stays pinned independently.
    # Never refer to unverified or half-written files. Update the checkpoint last.
    check = json.loads((drive / "baseline.json").read_bytes())
    need(
        (check["db_sha256"], check["changed"]) == (base["db_sha256"], base["changed"]),
        "newer checkpoint",
    )
    obj = {
        "schema": PROJECTION_SCHEMA,
        "ids": ids,
        "db": base["db_sha256"],
        "published": base["changed"],
        "counts": dict(counters),
        "issue_warnings": warnings,
        "catalog": catalog,
    }
    atomic(profile, json.dumps(obj, separators=(",", ":")).encode())
    return obj


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    for n in ["library", "drive", "state"]:
        ap.add_argument("--" + n, type=Path, required=True)
    a = ap.parse_args()
    result = project(a.library, a.drive, a.state)
    print(result["counts"], result["issue_warnings"])
