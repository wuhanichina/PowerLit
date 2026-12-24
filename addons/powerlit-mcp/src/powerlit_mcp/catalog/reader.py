"""Pinned single-article evidence and permission-first catalogue queries. No bearer credentials."""

from __future__ import annotations

import base64
import contextlib
import hmac
import itertools
import json
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path

from powerlit_mcp.chunker import spans, terms
from powerlit_mcp.phrases import search
from powerlit_mcp.source import Material, canonical, digest

from . import paragraph_index
from .articles import Articles
from .collections import collection, metadata
from .ingest import HEX, unpack

META = "p.pid,p.version,p.title,p.authors,p.venue,p.year,p.doi,p.availability"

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


def paragraphs(parts):
    """Restore original word boundaries across overlapping windows of a paragraph."""
    for _, group in itertools.groupby(parts, key=lambda p: p["paragraph"]):
        chunks = []
        end = 0
        for part in group:
            start, stop = part["char_range"]
            chunks.append(part["text"][max(0, end - start) :])
            end = stop
        yield "".join(chunks)


def lookup_article(article, query, area, limit, doi, glossary):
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
    items = article.items
    with article.index() as c:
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
    if q["operation"] in ("discover", "collection"):
        need(q["project"])
    if q["operation"] == "collection":
        cid = clean(q.get("collection_id"))
        need(re.fullmatch("s_[0-9a-f]{32}", cid))
        identity["collection_id"] = cid
    return identity


def source_snapshot(data):
    raw = json.loads(data)
    need(isinstance(raw["grants"], dict) and type(raw["withdrawn"]) is list, "unavailable")
    need(type(raw.get("private", [])) is list, "unavailable")
    now = time.time()
    deadline = float("inf")
    for key, grant in raw["grants"].items():
        if grant.get("until", 0) and grant["until"] <= now:
            raw["grants"][key] = {
                "read": False,
                "agent": False,
                "grant_id": digest(canonical(["expired", grant])),
            }
        elif grant.get("until", 0):
            deadline = min(deadline, grant["until"])
    return data, deadline, raw, digest(canonical(raw))


def current_policy(path):
    return source_snapshot(path.read_bytes())[2]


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
        self.articles = Articles()
        self._rules = None
        self._lock = threading.Lock()
        self._pages = OrderedDict()
        self._page_lock = threading.Lock()

    def source(self):
        # Re-read the authoritative bytes, including on the final permission check.
        # Only JSON decoding and canonicalization may be reused until the first expiry.
        with self._lock:
            data = self.policy.read_bytes()
            if self._rules is None or self._rules[0] != data or time.time() >= self._rules[1]:
                self._rules = source_snapshot(data)
            return self._rules[2:]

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

    def authorize(self, callback, identity, pid="", ver="", cursor="", *, check_only=False):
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
        if identity["operation"] in ("discover", "collection"):
            need(identity["project"] and a["mode"] == "all")
            if identity["operation"] == "collection":
                need(a["principal_role"] == "owner")
        elif not identity["project"] or a["mode"] == "all":
            need(
                a["principal_role"] == "owner"
                and identity["operation"] != "agent"
                and (identity["operation"] == "select" or not identity["project"])
            )
        if identity["operation"] == "agent" and "allowed_parts" in a:
            parts = a["allowed_parts"]
            need(
                type(parts) is list
                and 1 <= len(parts) <= 100
                and all(type(i) is int and 1 <= i <= 99999 for i in parts)
            )
        if pid:
            need(a.get("allow") is True or (check_only and a.get("allow") is False))
            need(a["mode"] != "none")
        return a

    def first_page_scope(self, db, q, ident, a, callback, policy):
        """Try a bounded number of exact ID checks, without reading any result text.

        This is a complete proof only if *every* candidate including the lookahead
        is permitted. On a gap, use the full paginated scope before returning a page.
        """
        field = q.get("field", "metadata")
        need(field in ("metadata", "fulltext"))
        query = clean(q.get("query", ""), 200)
        params = {"n": positive(q.get("limit", 16), 1, 30) + 1}
        condition = "1"
        if field == "fulltext":
            need(len(query) >= 2 and any(w.isalnum() for w in query))
            params["phrase"] = literal(self.glossary.get(query, query))
            condition = "p.availability='ready' AND +p.rowid IN (SELECT rowid FROM original WHERE original MATCH :phrase)"
        elif query:
            need(any(c.isalnum() for c in query))
            condition = metadata(query, params, "term", self.glossary, literal)
        ids = db.execute(
            f"SELECT p.pid,p.version FROM papers p WHERE {condition} ORDER BY p.year DESC,p.pid LIMIT :n",
            params,
        ).fetchall()
        result = {}
        for pid, ver in ids:
            owner = a["principal_role"] == "owner"
            if pid in policy["withdrawn"] or (not owner and pid in policy.get("private", [])):
                return None
            if (
                field == "fulltext"
                and not owner
                and policy["grants"].get(pid + ":" + ver, {}).get("read", (pid, ver) in self.legacy)
                is not True
            ):
                return None
            item = self.authorize(callback, ident, pid, ver, check_only=True)
            need(
                all(
                    item.get(k) == a.get(k)
                    for k in ("principal_role", "mode", "scope_rev", "expires_at")
                ),
                "scope_changed",
            )
            if not item["allow"] or (field == "fulltext" and item.get("read") is not True):
                return None
            result[(pid, ver)] = item.get("read") is True
        return result

    def grants(self, callback, ident, a, *, first=None):
        if a["mode"] == "all":
            return None
        if a["mode"] == "none":
            return {}
        # Only the trusted callback may opt into reusing continuation pages.
        # The first page must be authorized live before and after every request.
        ttl = a.get("scope_cache_seconds", 0)
        page_key = None
        deadline = 0
        if (
            ident["operation"] == "catalog"
            and a.get("next_cursor")
            and type(ttl) is int
            and 0 < ttl <= 15
        ):
            page_key = digest(
                canonical(
                    [
                        ident,
                        a["scope_rev"],
                        a["principal_role"],
                        a["papers"],
                        a["next_cursor"],
                        a["expires_at"],
                        ttl,
                    ]
                )
            )
            deadline = min(a["expires_at"] or float("inf"), time.time() + ttl)
            probe = None
            if first and len(a["papers"]) == 128:
                db, q, gen, policy, source_rev = first
                probe = digest(canonical([page_key, gen, source_rev, q]))
            with self._page_lock:
                for k in (page_key, probe):
                    saved = self._pages.get(k)
                    if saved and time.time() < saved[0]:
                        self._pages.move_to_end(k)
                        return saved[1]
            if probe:
                found = self.first_page_scope(db, q, ident, a, callback, policy)
                if found is not None:
                    self.remember(probe, deadline, found)
                    return found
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
            deadline = min(deadline, page["expires_at"] or float("inf"))
            need(
                page["scope_rev"] == a["scope_rev"]
                and page["principal_role"] == a["principal_role"]
                and page["mode"] == a["mode"],
                "scope_changed",
            )
        self.remember(page_key, deadline, keep)
        return keep

    def remember(self, page_key, deadline, keep):
        if page_key and deadline > time.time() and len(keep) <= 50000:
            # Keep a small working set for alternating students. Lock only
            # for bookkeeping, never across an authorization callback.
            with self._page_lock:
                now = time.time()
                for k in [k for k, (expiry, _) in self._pages.items() if expiry <= now]:
                    del self._pages[k]
                self._pages[page_key] = (deadline, keep)
                self._pages.move_to_end(page_key)
                while (
                    len(self._pages) > 32 or sum(len(v) for _, v in self._pages.values()) > 150000
                ):
                    self._pages.popitem(last=False)

    def visible(self, r, role, read, policy, *, eligibility=False):
        k = (r["pid"], r["version"])
        entry = policy["grants"].get(":".join(k), {})
        allowed = entry.get("read", k in self.legacy) is True
        grant_agent = allowed and entry.get("agent", k in self.legacy) is True
        state = r["availability"]
        eligible = state == "ready" and allowed and r["pid"] not in policy.get("private", [])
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
                **(
                    {
                        "eligible_read": bool(eligible),
                        "eligible_agent": bool(eligible and grant_agent),
                    }
                    if eligibility
                    else {}
                ),
                "read": can,
                "grant_read": bool(eligible and can),
                "grant_agent": bool(eligible and grant_agent and can),
            },
        }

    def browse(self, db, q, ident, auth, scope, gen, policy, source_rev=None):
        query = clean(q.get("query", ""), 200)
        limit = positive(q.get("limit", 16), 1, 30)
        field = q.get("field", "metadata")
        op = ident["operation"]
        need(field in ("metadata", "fulltext") and (op != "discover" or field == "metadata"))
        binding = digest(
            canonical(
                [
                    ident,
                    auth["scope_rev"],
                    gen,
                    query,
                    field,
                    source_rev or digest(canonical(policy)),
                    auth.get("filters"),
                ]
            )
        )
        offset = self.offset(clean(q.get("cursor", ""), 4096), binding)
        blocked = list(policy["withdrawn"])
        if auth["principal_role"] != "owner" or op in ("discover", "collection"):
            blocked.extend(policy.get("private", []))
        args = {"lim": limit + 1, "skip": offset, "blocked": json.dumps(blocked)}
        where = ["p.pid NOT IN (SELECT value FROM json_each(:blocked))"]
        if op == "collection":
            try:
                where.append(collection(auth.get("filters"), args, self.glossary, literal))
            except ValueError:
                raise Problem("denied") from None
        if field == "fulltext":
            need(op != "select" or auth["principal_role"] == "owner")
            need(len(query) >= 2 and any(w.isalnum() for w in query))
            args["phrase"] = literal(self.glossary.get(query, query))
            where.append("p.availability='ready'")
            # Keep the year/id index scan in display order, stopping at the page
            # boundary. Unary + prevents a random table lookup per matching FTS id.
            where.append("+p.rowid IN (SELECT rowid FROM original WHERE original MATCH :phrase)")
        elif query:
            need(any(c.isalnum() for c in query))
            where.append(metadata(query, args, "term", self.glossary, literal))

        # Restrict scoped searches before sorting. Never enumerate the private library
        # for a student with only a few accessible items.
        if op == "collection":
            approved = set(self.legacy)
            for key, grant in policy["grants"].items():
                k = tuple(key.split(":"))
                if grant.get("read") is True:
                    approved.add(k)
                else:
                    approved.discard(k)
            scope = {k: False for k in approved}
            where.append("p.availability='ready'")
        elif field == "fulltext" and scope is not None and len(scope) < 1024:
            scope = {
                k: True
                for k, ok in scope.items()
                if ok
                and (
                    auth["principal_role"] == "owner"
                    or policy["grants"].get(":".join(k), {}).get("read", k in self.legacy) is True
                )
            }

        if scope is None:
            tables = "papers p"
            access = "0" if op == "discover" else "1"
        elif len(scope) >= 1024:
            # A large scope should not require constructing and sorting a second
            # copy of every eligible row just to return a single short page.
            def permission(pid, ver):
                k = (pid, ver)
                if k not in scope:
                    return -1
                if (
                    field == "fulltext"
                    and op != "collection"
                    and (
                        not scope[k]
                        or (
                            auth["principal_role"] != "owner"
                            and policy["grants"]
                            .get(pid + ":" + ver, {})
                            .get("read", k in self.legacy)
                            is not True
                        )
                    )
                ):
                    return -1
                return int(scope[k])

            db.create_function("permitted", 2, permission, deterministic=True)
            access = "permitted(p.pid,p.version)"
            tables = "papers p"
            where.append(access + ">=0")
        else:
            if not scope:
                return [], ""
            args["scope"] = json.dumps(
                [(pid, version, int(ok)) for (pid, version), ok in scope.items()]
            )
            tables = "json_each(:scope) s CROSS JOIN papers p ON p.pid=json_extract(s.value,'$[0]') AND p.version=json_extract(s.value,'$[1]')"
            access = "0" if op in ("discover", "collection") else "json_extract(s.value,'$[2]')"

        sql = (
            f"SELECT {META}, {access} AS allowed FROM {tables} WHERE "
            + " AND ".join(where)
            + " ORDER BY p.year DESC,p.pid LIMIT :lim OFFSET :skip"
        )
        vals = list(db.execute(sql, args))
        results = [
            self.visible(
                r,
                auth["principal_role"],
                bool(r["allowed"]),
                policy,
                eligibility=op in ("discover", "collection"),
            )
            for r in vals[:limit]
        ]
        return results, self.cursor(binding, offset + limit) if len(vals) > limit else ""

    def describe_many(self, db, papers, a, scope, policy):
        need(type(papers) is list and 1 <= len(papers) <= 30)
        items = []
        seen = set()
        for paper in papers:
            need(type(paper) is dict and set(paper) == {"paper_id", "version"})
            pid = clean(paper["paper_id"])
            ver = clean(paper["version"])
            need(HEX.fullmatch(pid) and (not ver or HEX.fullmatch(ver)) and pid not in seen)
            seen.add(pid)
            need(scope is None or (pid, ver) in scope)
            need(
                pid not in policy["withdrawn"]
                and (a["principal_role"] == "owner" or pid not in policy.get("private", []))
            )
            r = db.execute(
                f"SELECT {META} FROM papers p WHERE pid=? AND version=?", (pid, ver)
            ).fetchone()
            need(r is not None)
            items.append(self.visible(r, a["principal_role"], True, policy))
        return items

    def issue_phrase(self, db, q, policy, deadline):
        with paragraph_index.open_index(self.path) as index:
            return self._issue_phrase(db, q, policy, deadline, index)

    def _issue_phrase(self, db, q, policy, deadline, index):
        def check_time():
            need(time.monotonic() < deadline, "statistics_timeout")

        check_time()
        journal = clean(q.get("journal"), 320)
        volume = clean(q.get("volume"))
        issue = clean(q.get("issue", ""))
        phrase = " ".join(clean(q.get("query")).casefold().split())
        limit = positive(q.get("limit", 4), 1, 8)
        need(
            journal
            and volume
            and ("issue" not in q or issue)
            and len(phrase) >= 2
            and any(c.isalnum() for c in phrase)
            and not q.get("cursor")
        )

        # Keep Chinese substring matching while respecting English word boundaries.
        left = r"(?<![a-z0-9_])" if phrase[0].isascii() and phrase[0].isalnum() else ""
        right = r"(?![a-z0-9_])" if phrase[-1].isascii() and phrase[-1].isalnum() else ""
        pattern = re.compile(left + re.escape(phrase) + right)

        needle = phrase.encode()

        def number(s):
            return (s.lstrip("0") or "0") if s.isdecimal() else s.casefold()

        need(
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_issues'"
            ).fetchone(),
            "unavailable",
        )
        counts = {
            "indexed": 0,
            "readable": 0,
            "matched": 0,
            "missing_volume_or_issue": 0,
            "missing_volume": 0,
            "missing_issue_in_volume": 0,
        }
        examples = []
        withdrawn = set(policy["withdrawn"])
        rows = db.execute(
            "SELECT pid,volume,issue FROM paper_issues WHERE venue=? COLLATE NOCASE ORDER BY pid",
            (journal,),
        )
        for item in rows:
            check_time()
            if item["pid"] in withdrawn:
                continue
            if not item["volume"] or not item["issue"]:
                counts["missing_volume_or_issue"] += 1
            if not item["volume"]:
                counts["missing_volume"] += 1
                continue
            if number(item["volume"]) != number(volume):
                continue
            if not item["issue"]:
                counts["missing_issue_in_volume"] += 1
            if issue and number(item["issue"] or "") != number(issue):
                continue
            r = db.execute(
                f"SELECT {META},p.object FROM papers p WHERE pid=?", (item["pid"],)
            ).fetchone()
            counts["indexed"] += 1
            m = self.visible(r, "owner", True, policy)
            if not m["capabilities"]["read"]:
                continue
            key = (r["pid"], r["version"])
            body = (
                None if key in self.legacy else paragraph_index.lookup(index, r["pid"], r["object"])
            )
            if body is None:
                packed = db.execute(
                    "SELECT packed FROM papers WHERE pid=?", (r["pid"],)
                ).fetchone()[0]
                passages = parsed(packed, m, self.legacy.get(key))
                seen = matched = False
                for paragraph in paragraphs(passages):
                    check_time()
                    seen = True
                    if pattern.search(" ".join(paragraph.casefold().split())):
                        matched = True
                        break
            else:
                seen = bool(body)
                # LF separates paragraphs. Normalized queries contain no LF.
                # Only decode candidate documents for exact word-boundary checks.
                matched = needle in body and pattern.search(body.decode()) is not None
            counts["readable"] += int(seen)
            if matched:
                counts["matched"] += 1
                if len(examples) < limit:
                    examples.append(m)
        check_time()
        return examples, counts

    def handle(self, q, callback, log):
        started = time.monotonic()
        who = context(q)
        tool = q["tool"]
        op = who["operation"]
        catalog = tool in ("catalog.search", "catalog.describe", "catalog.describe_many")
        need(
            op
            in (("select", "catalog", "discover", "collection") if catalog else ("read", "agent"))
        )
        need(op != "collection" or tool == "catalog.search")
        need(tool != "catalog.describe_many" or op == "select")
        common = set(who) | {"tool"}
        multi = tool in ("catalog.search", "catalog.describe_many")
        extra = {
            "catalog.search": {"cursor", "query", "limit", "field"},
            "catalog.describe": set(),
            "catalog.describe_many": {"papers"},
            "search": {"query", "section", "limit"},
            "fetch": {"part"},
            "context": {"part", "radius"},
        }
        stats = tool == "catalog.search" and q.get("field") == "issue_phrase"
        if stats:
            extra[tool].update(("journal", "volume", "issue"))
        need(
            tool in extra
            and set(q) <= common | extra[tool] | ({"paper_id", "version"} if not multi else set())
        )
        pid = clean(q.get("paper_id", ""))
        ver = clean(q.get("version", ""))
        if not multi:
            need(
                HEX.fullmatch(pid)
                and (HEX.fullmatch(ver) or tool == "catalog.describe" and not ver)
            )
        a = self.authorize(callback, who, pid, ver)
        if op == "agent" and "allowed_parts" in a:
            need(tool == "fetch" and q.get("part") in a["allowed_parts"])
        policy, source_rev = self.source()
        need(pid not in policy["withdrawn"])
        need(
            pid not in policy.get("private", [])
            or (a["principal_role"] == "owner" and op not in ("agent", "discover", "collection"))
        )
        details = {}
        nxt = ""
        with contextlib.closing(self.open()) as db:
            if stats:
                db.execute("PRAGMA busy_timeout=1000")
            db.execute("begin")
            gen, published = db.execute(
                "SELECT generation,updated FROM publication WHERE id=1"
            ).fetchone()
            need(HEX32.fullmatch(gen), "unavailable")
            if catalog:
                details["published_at"] = int(published)
            if tool == "catalog.describe_many":
                items = self.describe_many(
                    db, q.get("papers"), a, self.grants(callback, who, a), policy
                )
            elif stats:
                need(
                    op in ("select", "catalog")
                    and a["principal_role"] == "owner"
                    and a["mode"] == "all"
                    and not a.get("filters")
                    and not who["project"]
                    and a.get("read") is True
                    and a.get("allow", True) is True
                )
                items, details["counts"] = self.issue_phrase(db, q, policy, started + 7)
            elif tool == "catalog.search":
                first = (db, q, gen, policy, source_rev) if not q.get("cursor") else None
                scope = self.grants(callback, who, a, first=first)
                items, nxt = self.browse(db, q, who, a, scope, gen, policy, source_rev)
                phrase = clean(q.get("query", ""), 200)
                details.update(
                    lookup=self.glossary.get(phrase, phrase), field=q.get("field", "metadata")
                )
            else:
                r = db.execute(
                    f"SELECT {META},p.object FROM papers p WHERE p.pid=?", (pid,)
                ).fetchone()
                need(r is not None)
                need(not ver or ver == r["version"], "version_unavailable")
                m = self.visible(
                    r,
                    a["principal_role"],
                    op != "discover" and (op != "catalog" or a.get("read") is True),
                    policy,
                    eligibility=op == "discover",
                )
                if catalog:
                    items = [m]
                else:
                    need(
                        m["capabilities"]["read"]
                        and (op != "agent" or m["capabilities"]["grant_agent"])
                    )

                    def load():
                        packed = db.execute(
                            "SELECT packed FROM papers WHERE pid=?", (pid,)
                        ).fetchone()[0]
                        return parsed(packed, m, self.legacy.get((pid, ver)))

                    article = self.articles.load((pid, ver, r["object"]), load)
                    content = article.items
                    if tool == "search":
                        indices, details = lookup_article(
                            article,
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
        if a.get("scope_cache_seconds") and op == "catalog":
            need(
                all(
                    a.get(k) == z.get(k)
                    for k in ("scope_cache_seconds", "papers", "next_cursor", "expires_at")
                ),
                "scope_changed",
            )
        need(
            all(
                z.get(k) == a.get(k)
                for k in (
                    "scope_rev",
                    "mode",
                    "principal_role",
                    "read",
                    "filters",
                    "allowed_parts",
                    "allow",
                )
            )
            and self.source()[1] == source_rev
            and (not a["expires_at"] or time.time() < a["expires_at"]),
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
                "operation": op,
                "editions": [
                    digest(canonical([item["paper_id"], item["version"]])) for item in items
                ]
                if catalog
                else [],
                "paper_id": pid,
                "version": ver,
                "count": len(items),
                "parts": [i["part"] for i in items if "part" in i],
                "sha": [i["text_sha256"] for i in items if "part" in i],
            }
        )
        return data


HEX32 = re.compile(r"[0-9a-f]{32}")
