"""Only approved editions of originals are visible. Identities come from a trusted local broker."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

from .chunker import spans, terms
from .phrases import search as phrase_search
from .source import Material, canonical, digest

ROUTES = {"alpha": frozenset(("pl-01", "pl-03")), "beta": frozenset(("pl-02",))}
PAPERS = frozenset().union(*ROUTES.values())
WHO = ("subject", "project", "agent", "task")
TOOLS = {
    "papers": {"query", "limit"},
    "outline": {"case"},
    "search": {"case", "query", "section", "limit"},
    "fetch": {"case", "part"},
    "context": {"case", "part", "radius"},
    "fetch_many": {"case", "part"},
}
MAX_REQUEST = 8192
MAX_RESPONSE = 768 * 1024


class Denied(Exception):
    """No grant for this read."""


class Unavailable(Exception):
    """No current authorization decision available."""


def require(x):
    if not x:
        raise ValueError("invalid input")


def string(value, maximum=160):
    require(type(value) is str and len(value) <= maximum and value.isprintable())
    value.encode("utf8")
    return value.strip()


def integer(value, a, b):
    require(type(value) is int and a <= value <= b)
    return value


def authorize_fields(q):
    require(type(q) is dict and all(type(q.get(k)) is str for k in WHO))
    require(re.fullmatch(r"u_[a-f0-9]{32}", q["subject"]))
    require(q["project"] in ROUTES or re.fullmatch(r"p_[a-f0-9]{32}", q["project"]))
    if q["agent"] or q["task"]:
        require(
            re.fullmatch(r"a_[a-f0-9]{32}", q["agent"])
            and re.fullmatch(r"t_[a-f0-9]{32}", q["task"])
        )
    return {k: q[k] for k in WHO}


def permissions(identity, response):
    if type(response) is not dict or response.get("ok") is not True:
        raise Denied
    assigned = response.get("cases")
    if (
        type(assigned) is not list
        or not 1 <= len(assigned) <= len(PAPERS)
        or any(type(k) is not str or k not in PAPERS for k in assigned)
        or len(set(assigned)) != len(assigned)
        or (identity["agent"] and len(assigned) != 1)
    ):
        raise Denied
    granted = frozenset(assigned)
    if not granted <= ROUTES.get(identity["project"], PAPERS):
        raise Denied
    return granted


class Edition:
    """Validate the public object and every permitted location before accepting any queries."""

    def __init__(self, case, plan, raw):
        require(digest(raw) == plan["object"])
        document = json.loads(raw)
        (mat,) = document["materials"]
        data = Material(**mat)
        meta = plan["meta"]
        self.meta = meta
        require(
            case == meta["case"] and data.kind == "original" and data.version == meta["version"]
        )
        require(
            meta["licence"]
            == data.info["licence"]
            == "https://creativecommons.org/licenses/by/4.0/"
        )
        require(data.info["text_sha256"] == plan["body_sha256"] == digest(data.text.encode()))
        require(meta["characters"] == len(data.text))
        require(
            all(
                document["metadata"][k] == meta[k]
                for k in ("doi", "title", "year", "source_title", "licence", "doi_url")
            )
        )
        require(", ".join(document["metadata"]["authors"]) == meta["authors"])
        require(document["id"] == digest(("doi:" + meta["doi"]).encode()))
        require(re.fullmatch("[a-f0-9]{32}", meta["generation"]))
        locators = []
        self.items = {}
        self.groups = {"body": [], "captions": []}
        num = 0
        for num, (par, heading, page, a, b, text) in enumerate(spans(data), 1):
            labels = [s for s, (start, end) in plan["sections"].items() if start <= par <= end]
            if not labels:
                continue
            (section,) = labels
            require(
                text == data.text[a:b]
                and not re.fullmatch(
                    r"(?i)(references|bibliography|参考文献|acknowledg[e]?ments|author contributions|competing interests|additional information)",
                    heading.strip(),
                )
            )
            fragment = plan["prefix"] + "." + str(num)
            loc = {
                "paragraph": par,
                "section": section,
                "page": page,
                "part": num,
                "char_range": [a, b],
                "fragment_id": fragment,
                "text_sha256": digest(text.encode()),
            }
            locators.append(loc)
            caption = par in plan["captions"]
            self.items[num] = {
                **loc,
                "text": text,
                "caption": caption,
                "source_section": heading,
                "id": fragment,
                "kind": "original",
                "role": "parsed_source",
                "offset_basis": "content",
                "source_version": meta["version"],
            }
            self.groups["body"].append(num)
            self.groups.setdefault(section.casefold(), []).append(num)
            if caption:
                self.groups["captions"].append(num)
        require(num == plan["expected"] and digest(canonical(locators)) == plan["locators_sha256"])
        require(list(self.items) == list(range(meta["parts"][0], meta["parts"][1] + 1)))
        require([locators[0]["paragraph"], locators[-1]["paragraph"]] == meta["paragraphs"])
        self.sql = sqlite3.connect(":memory:", check_same_thread=False)
        self.lock = Lock()
        self.sql.execute("PRAGMA temp_store=MEMORY")
        self.sql.execute("CREATE VIRTUAL TABLE f USING fts5(t,content='')")
        self.sql.executemany(
            "INSERT INTO f(rowid,t) VALUES(?,?)",
            [(n, terms(i["text"])) for n, i in self.items.items()],
        )
        self.sql.commit()
        self.sql.execute("PRAGMA query_only=ON")

    def close(self):
        self.sql.close()

    def outline(self):
        ranges = {
            s: [min(self.groups[s.casefold()]), max(self.groups[s.casefold()])]
            for s in self.meta["sections"]
        }
        return {**self.meta, "section_ranges": ranges, "caption_parts": self.groups["captions"]}

    def search(self, q, glossary):
        query = string(q.get("query"), 128)
        require(len(query) >= 2 and any(c.isalnum() for c in query))
        section = string(q.get("section", "Body")).casefold() or "body"
        if section not in self.groups:
            raise Denied
        lim = integer(q.get("limit", 12), 1, 20)
        allowed = json.dumps(self.groups[section])

        def rank(word):
            literal = '"' + terms(word).replace('"', '""') + '"'
            with self.lock:
                return [
                    r[0]
                    for r in self.sql.execute(
                        "SELECT rowid FROM f WHERE f MATCH ? AND rowid IN (SELECT value FROM json_each(?)) ORDER BY bm25(f),rowid",
                        (literal, allowed),
                    )
                ]

        return phrase_search(self.meta["doi"], query, glossary, rank, lim)

    def lookup(self, q, glossary):
        hits, metadata = self.search(q, glossary)
        return hits, metadata["lookup"]

    def read(self, tool, q, glossary, metadata=None):
        if tool == "outline":
            return [self.outline()]
        lookup = None
        if tool == "search":
            ids, details = self.search(q, glossary)
            lookup = details["lookup"]
            if metadata is not None:
                metadata.update(details)
        elif tool == "fetch_many":
            ids = q.get("part")
            require(type(ids) is list and 1 <= len(ids) <= 50 and all(type(i) is int for i in ids))
            require(len(set(ids)) == len(ids))
        else:
            n = q.get("part")
            require(type(n) is int)
            if n not in self.items:
                raise Denied
            radius = integer(q.get("radius", 1), 0, 3) if tool == "context" else 0
            ids = [i for i in range(n - radius, n + radius + 1) if i in self.items]
        if not all(i in self.items for i in ids):
            raise Denied
        return [{**self.meta, **self.items[i], "lookup": lookup} for i in ids]


class Evidence:
    def __init__(self, manifest: Path, objects: Path):
        blob = manifest.read_bytes()
        self.snapshot = digest(blob)
        spec = json.loads(blob)
        require(spec["schema"] == 1 and set(spec["papers"]) == PAPERS)
        self.glossary = spec["glossary"]
        self.docs = {}
        try:
            for case, doc in spec["papers"].items():
                require(re.fullmatch("[a-f0-9]{64}", doc["object"]))
                path = objects / doc["object"]
                require(path.is_file() and not path.is_symlink())
                self.docs[case] = Edition(case, doc, path.read_bytes())
        except BaseException:
            self.close()
            raise

    def close(self):
        for doc in self.docs.values():
            doc.close()

    def process(self, q, authority, record):
        who = authorize_fields(q)
        tool = q.get("tool")
        require(
            type(tool) is str and tool in TOOLS and set(q) <= (set(WHO) | {"tool"} | TOOLS[tool])
        )
        current = permissions(who, authority(who))
        metadata = {}
        if tool == "papers":
            query = string(q.get("query", ""), 256).casefold()
            limit = integer(q.get("limit", 20), 1, 100)
            result = []
            for key in sorted(current):
                v = self.docs[key].meta
                hay = " ".join(
                    [v["title"], v["authors"], v["doi"], v["credit"], v["case"], *v["keywords"]]
                ).casefold()
                if all(w in hay for w in query.split()):
                    result.append(v)
            result = result[:limit]
        else:
            case = q.get("case")
            if type(case) is not str or case not in current:
                raise Denied
            result = self.docs[case].read(tool, q, self.glossary, metadata)
        receipt = secrets.token_hex(12)
        items = [
            {**v, "project": who["project"], "snapshot": self.snapshot, "receipt": receipt}
            for v in result
        ]
        message = {
            **metadata,
            "ok": True,
            "items": items,
            "receipt": receipt,
            "snapshot": self.snapshot,
            "utc": datetime.now(UTC).isoformat(),
        }
        wire = canonical(message) + b"\n"
        require(len(wire) <= MAX_RESPONSE)
        # No caching. Re-check after selection and serialization, before releasing data.
        if permissions(who, authority(who)) != current:
            raise Denied
        record(
            {
                "utc": message["utc"],
                "receipt": receipt,
                "snapshot": self.snapshot,
                "tool": tool,
                "principal_sha256": digest(canonical(who)),
                "actor": "agent" if who["agent"] else "person",
                "case": q.get("case"),
                "parts": [v["part"] for v in items if "part" in v],
                "text_digests": [v["text_sha256"] for v in items if "text_sha256" in v],
                "count": len(items),
            }
        )
        return wire
