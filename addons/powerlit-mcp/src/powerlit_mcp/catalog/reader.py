"""Pinned single-article evidence and permission-first catalogue queries. No bearer credentials."""

from __future__ import annotations

import base64
import contextlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from powerlit_mcp.chunker import spans, terms
from powerlit_mcp.phrases import search
from powerlit_mcp.source import Material, canonical, digest, normalize_doi

from .ingest import HEX, unpack

KEYS = ("v", "subject", "project", "agent", "task", "operation")
MAX_PAYLOAD = 1024 * 1024


class Problem(Exception):
    pass


def need(value, reason="denied"):
    if not value:
        raise Problem(reason)


def clean(value, n=128):
    need(isinstance(value, str) and len(value) <= n and value.isprintable())
    return value.strip()


def positive(x, a, b):
    need(type(x) is int and a <= x <= b)
    return x


def literal(query):
    return '"' + terms(query).replace('"', '""') + '"'


def label(s):
    match = re.search(
        r"(?i)\b(abstract|introduction|results|discussion|methods|conclusion|references|bibliography|acknowledg[e]?ments)\b|摘要|引言|方法|结果|结论|参考文献",
        s,
    )
    if not match:
        return ""
    raw = match[0].casefold()
    return {
        "摘要": "abstract",
        "引言": "introduction",
        "方法": "methods",
        "结果": "results",
        "结论": "conclusion",
        "参考文献": "references",
    }.get(raw, raw)


def parsed(packed, meta, legacy):
    doc = unpack(packed)
    pages = doc["pages"]
    pid = meta["paper_id"]
    ver = meta["version"]
    token = digest(canonical([1, pid, "original", ver]))
    boundaries = legacy.get("sections") if legacy else None
    blocked = False
    for i, (par, heading, _, a, b, txt) in enumerate(
        spans(Material("original", doc["text"], ver, {})), 1
    ):
        if boundaries:
            sec = next((k for k, (lo, hi) in boundaries.items() if lo <= par <= hi), None)
            if not sec:
                continue
            caption = par in legacy["captions"]
        else:
            if re.fullmatch(
                r"(?i)(?:\d+\.?\s*)?(references|bibliography|参考文献)", heading.strip()
            ):
                blocked = True
            if blocked:
                continue
            sec = heading or "Body"
            caption = bool(re.match(r"(?i)^(?:fig(?:ure)?\.?|table|图|表)\s*\d+", txt))
        yield {
            "id": f"{token}.{i}",
            "fragment_id": f"{token}.{i}",
            "part": i,
            "paragraph": par,
            "section": sec,
            "page": pages.get(str(i)),
            "caption": caption,
            "char_range": [a, b],
            "text": txt,
            "text_sha256": digest(txt.encode()),
            "role": "parsed_source",
            "kind": "original",
            "offset_basis": "content",
        }


def lookup_article(items, query, area, limit, doi, glossary):
    need(
        area
        in (
            "Body",
            "Captions",
            "Abstract",
            "Introduction",
            "Results",
            "Discussion",
            "Methods",
            "Conclusion",
        )
    )
    need(len(query) >= 2 and any(c.isalnum() for c in query))
    with contextlib.closing(sqlite3.connect(":memory:")) as c:
        c.execute("CREATE VIRTUAL TABLE f USING fts5(t,content='')")
        c.executemany(
            "INSERT INTO f(rowid,t) VALUES(?,?)",
            [(r["part"], terms(r["text"].replace("\0", " "))) for r in items.values()],
        )
        visible = {
            n
            for n, r in items.items()
            if area == "Body"
            or area == "Captions"
            and r["caption"]
            or label(r["section"]) == area.lower()
        }

        def ranked(word):
            return [
                v[0]
                for v in c.execute(
                    "SELECT rowid FROM f WHERE f MATCH ? ORDER BY bm25(f),rowid", (literal(word),)
                )
                if v[0] in visible
            ]

        return search(doi, query, glossary, ranked, limit)


def context(q):
    identity = {k: q[k] for k in KEYS}
    need(q["v"] == 2 and all(isinstance(q[k], str) for k in KEYS[1:]))
    need(re.fullmatch("u_[0-9a-f]{32}", q["subject"]))
    need(not q["project"] or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", q["project"]))
    if q["operation"] == "agent":
        need(
            q["project"]
            and re.fullmatch("a_[a-f0-9]{32}", q["agent"])
            and re.fullmatch("t_[a-f0-9]{32}", q["task"])
        )
    else:
        need(not q["agent"] and not q["task"])
    return identity


def current_policy(path):
    raw = json.loads(path.read_bytes())
    need(isinstance(raw["grants"], dict) and type(raw["withdrawn"]) is list, "unavailable")
    now = time.time()
    for key, grant in raw["grants"].items():
        if grant.get("until", 0) and grant["until"] <= now:
            raw["grants"][key] = {
                "read": False,
                "agent": False,
                "grant_id": digest(canonical(["expired", grant])),
            }
    return raw


class Catalog:
    def __init__(self, path, legacy, policy):
        self.path = Path(path)
        self.policy = Path(policy)
        doc = json.loads(Path(legacy).read_bytes()) if legacy else {"papers": {}, "glossary": {}}
        self.legacy = {
            (digest(("doi:" + p["meta"]["doi"]).encode()), p["meta"]["version"]): p
            for p in doc["papers"].values()
        }
        self.glossary = doc["glossary"]
        self.key = secrets.token_bytes(32)

    def open(self):
        c = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=8)
        c.execute("pragma query_only=on")
        c.execute("pragma trusted_schema=off")
        c.execute("pragma cache_size=-12000")
        c.row_factory = sqlite3.Row
        deadline = time.monotonic() + 12
        c.set_progress_handler(lambda: int(time.monotonic() > deadline), 20000)
        return c

    def cursor(self, binding, pos):
        data = canonical([binding, pos])
        return base64.urlsafe_b64encode(data + hmac.digest(self.key, data, "sha256")).decode()

    def offset(self, cursor, binding):
        if not cursor:
            return 0
        try:
            b = base64.urlsafe_b64decode(cursor)
            need(
                hmac.compare_digest(b[-32:], hmac.digest(self.key, b[:-32], "sha256")),
                "stale_cursor",
            )
            saved, pos = json.loads(b[:-32])
            need(binding == saved and type(pos) is int and 0 <= pos <= 10**7, "stale_cursor")
            return pos
        except (ValueError, TypeError):
            raise Problem("stale_cursor") from None

    def authorize(self, callback, identity, pid="", ver="", cursor=""):
        a = callback({**identity, "paper_id": pid, "version": ver, "cursor": cursor})
        need(isinstance(a, dict) and a.get("ok") is True)
        need(
            a["mode"] in ("all", "subset", "none")
            and a["principal_role"] in ("owner", "teacher", "student")
        )
        need(isinstance(a["scope_rev"], str) and a["scope_rev"])
        need(
            type(a["expires_at"]) is int and (a["expires_at"] == 0 or a["expires_at"] > time.time())
        )
        if not identity["project"] or a["mode"] == "all":
            need(
                a["principal_role"] == "owner"
                and identity["operation"] != "agent"
                and (identity["operation"] == "select" or not identity["project"])
            )
        if pid:
            need(a.get("allow") is True and a["mode"] != "none")
        return a

    def grants(self, callback, ident, a):
        if a["mode"] == "all":
            return None
        if a["mode"] == "none":
            return {}
        keep = {}
        page = a
        seen = set()
        while True:
            need(type(page.get("papers")) is list and len(page["papers"]) <= 128)
            for entry in page["papers"]:
                key = entry["paper_id"]
                ver = entry["version"]
                need(
                    HEX.fullmatch(key)
                    and (not ver or HEX.fullmatch(ver))
                    and (key, ver) not in keep
                )
                keep[(key, ver)] = entry.get("read") is True or ident["operation"] == "select"
            cursor = page["next_cursor"]
            if not cursor:
                break
            need(cursor not in seen and len(seen) < 1000 and len(cursor) <= 256)
            seen.add(cursor)
            page = self.authorize(callback, ident, cursor=cursor)
            need(
                page["scope_rev"] == a["scope_rev"]
                and page["principal_role"] == a["principal_role"]
                and page["mode"] == a["mode"],
                "scope_changed",
            )
        return keep

    def visible(self, r, role, read, policy):
        k = (r["pid"], r["version"])
        entry = policy["grants"].get(":".join(k), {})
        allowed = entry.get("read", k in self.legacy) is True
        grant_agent = allowed and entry.get("agent", k in self.legacy) is True
        state = r["availability"]
        can = bool(read and state == "ready" and (role == "owner" or allowed))
        if state == "ready" and not can:
            state = "local_only"
        begins = self.legacy[k]["meta"]["parts"][0] if k in self.legacy else 1
        return {
            "paper_id": r["pid"],
            "version": r["version"],
            "source_grant_id": entry.get("grant_id", r["version"] or r["pid"]),
            "title": r["title"],
            "authors": r["authors"],
            "source_title": r["venue"],
            "year": r["year"],
            "doi": r["doi"] or "",
            "credit": (r["authors"] + " · " + r["venue"])[:1200],
            "first_part": begins if can else None,
            "availability": state,
            "capabilities": {
                "read": can,
                "grant_read": bool(allowed and can),
                "grant_agent": bool(grant_agent and can),
            },
        }

    def browse(self, db, q, ident, auth, scope, gen, policy):
        query = clean(q.get("query", ""), 200)
        limit = positive(q.get("limit", 16), 1, 30)
        binding = digest(
            canonical([ident, auth["scope_rev"], gen, query, q.get("field", "metadata"), policy])
        )
        offset = self.offset(clean(q.get("cursor", ""), 4096), binding)
        params = {"lim": limit + 1, "skip": offset, "blocked": json.dumps(policy["withdrawn"])}
        joins = ""
        access = "1"
        if scope is not None:
            if not scope:
                return [], ""
            params["scope"] = json.dumps([[k[0], k[1], int(can)] for k, can in scope.items()])
            joins = " JOIN json_each(:scope) s ON p.pid=json_extract(s.value,'$[0]') AND p.version=json_extract(s.value,'$[1]')"
            access = "json_extract(s.value,'$[2]')"
        where = "p.pid NOT IN (SELECT value FROM json_each(:blocked))"
        order = "p.year DESC,p.pid"
        prefix = ""
        field = q.get("field", "metadata")
        need(field in ("metadata", "fulltext"))
        if field == "fulltext":
            need(ident["operation"] != "select" or auth["principal_role"] == "owner")
            need(len(query) >= 2 and any(w.isalnum() for w in query))
            params["query"] = literal(self.glossary.get(query, query))
            where += (
                " AND p.availability='ready' AND ("
                + access
                + ") AND p.rowid IN (SELECT rowid FROM original WHERE original MATCH :query)"
            )
            if auth["principal_role"] != "owner":
                available = [
                    p + ":" + v
                    for p, v in self.legacy
                    if policy["grants"].get(p + ":" + v, {}).get("read", True) is True
                ] + [k for k, v in policy["grants"].items() if v.get("read") is True]
                params["approved"] = json.dumps(available)
                where += " AND (p.pid||':'||p.version) IN (SELECT value FROM json_each(:approved))"
        elif query:
            doi = normalize_doi(query)
            if doi.startswith("10.") and "/" in doi:
                where += " AND p.doi=:doi"
                params["doi"] = doi
            elif HEX.fullmatch(query):
                where += " AND p.pid=:pid"
                params["pid"] = query
            elif re.fullmatch(r"(19|20)\d\d", query):
                where += " AND p.year=:yr"
                params["yr"] = int(query)
            else:
                need(any(c.isalnum() for c in query))
                phrase = self.glossary.get(query, query)
                params["query"] = literal(phrase)
                where += " AND p.rowid IN (SELECT rowid FROM catalog WHERE catalog MATCH :query)"
        sql = (
            prefix
            + f"SELECT p.pid,p.version,p.title,p.authors,p.venue,p.year,p.doi,p.availability,{access} AS allowed FROM papers p {joins} WHERE {where} ORDER BY {order} LIMIT :lim OFFSET :skip"
        )
        vals = list(db.execute(sql, params))
        results = [
            self.visible(r, auth["principal_role"], bool(r["allowed"]), policy)
            for r in vals[:limit]
        ]
        return results, self.cursor(binding, offset + limit) if len(vals) > limit else ""

    def handle(self, q, callback, log):
        who = context(q)
        tool = q["tool"]
        op = who["operation"]
        catalog = tool in ("catalog.search", "catalog.describe")
        need(op in (("select", "catalog") if catalog else ("read", "agent")))
        common = set(KEYS) | {"tool"}
        extra = {
            "catalog.search": {"cursor", "query", "limit", "field"},
            "catalog.describe": set(),
            "search": {"query", "section", "limit"},
            "fetch": {"part"},
            "context": {"part", "radius"},
        }
        need(
            tool in extra
            and set(q)
            <= common
            | extra[tool]
            | ({"paper_id", "version"} if tool != "catalog.search" else set())
        )
        pid = clean(q.get("paper_id", ""))
        ver = clean(q.get("version", ""))
        if tool != "catalog.search":
            need(
                HEX.fullmatch(pid)
                and (HEX.fullmatch(ver) or tool == "catalog.describe" and not ver)
            )
        a = self.authorize(callback, who, pid, ver)
        policy = current_policy(self.policy)
        source_rev = digest(canonical(policy))
        need(pid not in policy["withdrawn"])
        details = {}
        nxt = ""
        with contextlib.closing(self.open()) as db:
            db.execute("begin")
            gen = db.execute("SELECT generation FROM publication WHERE id=1").fetchone()[0]
            need(HEX32.fullmatch(gen), "unavailable")
            if tool == "catalog.search":
                scope = self.grants(callback, who, a)
                items, nxt = self.browse(db, q, who, a, scope, gen, policy)
                phrase = clean(q.get("query", ""), 200)
                details.update(
                    lookup=self.glossary.get(phrase, phrase), field=q.get("field", "metadata")
                )
            else:
                r = db.execute("SELECT rowid,* FROM papers WHERE pid=?", (pid,)).fetchone()
                need(r is not None)
                need(not ver or ver == r["version"], "version_unavailable")
                m = self.visible(
                    r, a["principal_role"], op != "catalog" or a.get("read") is True, policy
                )
                if catalog:
                    items = [m]
                else:
                    need(
                        m["capabilities"]["read"]
                        and (op != "agent" or m["capabilities"]["grant_agent"])
                    )
                    content = {
                        x["part"]: x for x in parsed(r["packed"], m, self.legacy.get((pid, ver)))
                    }
                    if tool == "search":
                        indices, details = lookup_article(
                            content,
                            clean(q.get("query")),
                            clean(q.get("section", "Body")),
                            positive(q.get("limit", 8), 1, 20),
                            m["doi"],
                            self.glossary,
                        )
                    else:
                        key = positive(q.get("part"), 1, 99999)
                        need(key in content)
                        radius = positive(q.get("radius", 1), 0, 3) if tool == "context" else 0
                        indices = [k for k in range(key - radius, key + radius + 1) if k in content]
                    details["credit"] = m["credit"]
                    items = [
                        {
                            **m,
                            **content[k],
                            "generation": gen,
                            "project": who["project"],
                            "lookup": details.get("lookup"),
                        }
                        for k in indices
                    ]
        for item in items:
            item["source_rev"] = source_rev
        receipt = secrets.token_hex(12)
        utc = datetime.now(UTC).isoformat()
        data = (
            canonical(
                dict(
                    ok=True,
                    receipt=receipt,
                    utc=utc,
                    source_rev=source_rev,
                    generation=gen,
                    next_cursor=nxt,
                    items=items,
                    **details,
                )
            )
            + b"\n"
        )
        need(len(data) <= MAX_PAYLOAD, "unavailable")
        z = self.authorize(callback, who, pid, ver)
        need(
            all(z.get(k) == a.get(k) for k in ("scope_rev", "mode", "principal_role", "read"))
            and current_policy(self.policy) == policy,
            "scope_changed",
        )
        with contextlib.closing(self.open()) as c:
            need(
                gen == c.execute("SELECT generation FROM publication WHERE id=1").fetchone()[0],
                "stale",
            )
        log(
            {
                "utc": utc,
                "receipt": receipt,
                "generation": gen,
                "source_rev": source_rev,
                "who": digest(canonical(who)),
                "tool": tool,
                "paper_id": pid,
                "version": ver,
                "count": len(items),
                "parts": [i["part"] for i in items if "part" in i],
                "sha": [i["text_sha256"] for i in items if "part" in i],
            }
        )
        return data


HEX32 = re.compile(r"[0-9a-f]{32}")
