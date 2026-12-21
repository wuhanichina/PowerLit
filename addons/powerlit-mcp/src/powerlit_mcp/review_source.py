"""Independent comparison with a pinned source, without changing PowerLit."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from powerlit_mcp.chunker import spans, terms
from powerlit_mcp.indexing import VERSION as INDEX_VERSION
from powerlit_mcp.permissions import paper_key
from powerlit_mcp.retrieval import _phrase
from powerlit_mcp.review import ReviewPlan
from powerlit_mcp.source import Material, canonical, digest, relative_key


def check(value, reason):
    if not value:
        raise ValueError(reason)


class Source:
    def __init__(self, root: Path, plan: ReviewPlan):
        self.plan = plan
        DOI, VERSION = plan.doi, plan.version
        root = root.resolve(strict=True)
        db = (root / "metadata" / "papers.db").resolve(strict=True)
        check(db.is_relative_to(root), "database outside library")
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as c:
            c.execute("PRAGMA query_only=ON")
            c.execute("PRAGMA trusted_schema=OFF")
            (path,) = c.execute(
                "SELECT parsed_json_path FROM papers WHERE lower(doi)=?", (DOI,)
            ).fetchall()
        source = (root / "json" / relative_key(path[0])).resolve(strict=True)
        check(source.is_relative_to(root / "json"), "outside corpus")
        data = source.read_bytes()
        check(digest(data) == VERSION, "edition mismatch")
        obj = json.loads(data)
        check(
            obj["doi"].lower() == DOI and obj["content_format"] == "markdown_transcription",
            "wrong source",
        )
        self.text = obj["content"]
        self.token = digest(canonical([INDEX_VERSION, paper_key(DOI), "original", VERSION]))
        self.spans = {}
        self.locators = {}
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE VIRTUAL TABLE f USING fts5(terms,content='')")
        for i, (p, section, page, start, end, t) in enumerate(
            spans(
                Material(
                    "original",
                    self.text,
                    VERSION,
                    {},
                    obj.get("pages") or obj.get("page_map") or [],
                )
            ),
            1,
        ):
            check(self.text[start:end] == t, "offset mismatch")
            self.spans[i] = t
            self.db.execute("INSERT INTO f(rowid,terms) VALUES(?,?)", (i, terms(t)))
            self.locators[i] = {
                "part": i,
                "paragraph": p,
                "section": plan.section(p) or section,
                "page": page,
                "char_range": [start, end],
                "text_sha256": hashlib.sha256(t.encode()).hexdigest(),
                "fragment_id": self.token + "." + str(i),
            }
        check(len(self.spans) == plan.expected_parts, "splitter mismatch")
        self.allowed = {i for i, v in self.locators.items() if self.plan.section(v["paragraph"])}

    def close(self):
        self.db.close()

    def ranked(self, query, section="Body", unfiltered=False):
        candidates = [
            r[0]
            for r in self.db.execute(
                "SELECT rowid FROM f WHERE f MATCH ? ORDER BY bm25(f),rowid", (_phrase(query),)
            )
        ]
        if unfiltered:
            return candidates
        out = []
        for i in candidates:
            loc = self.locators[i]
            if self.plan.includes(loc["paragraph"], section):
                out.append(i)
        return out

    def assert_item(self, item):
        expected = self.locators[item["part"]]
        for key, value in expected.items():
            check(item[key] == value, "different " + key)
        check(
            item["version"] == self.plan.version
            and item["doi"] == self.plan.doi
            and item["role"] == "parsed_source",
            "wrong source",
        )
        check(item["text"] == self.spans[item["part"]], "passage differs")

    def assert_request(self, tool, params, parts):
        if tool in ("evidence", "search"):
            expected = self.ranked(params["query"], params.get("section", ""))[
                : params.get("limit", 5)
            ]
        elif tool in ("fetch", "context"):
            if "part" in params:
                k = params["part"]
            else:
                k = int(params["id"].split(".")[-1])
                check(self.locators[k]["fragment_id"] == params["id"], "wrong requested id")
            radius = 0 if tool == "fetch" else params.get("radius", 1)
            check(k in self.allowed and 0 <= radius <= 3, "excluded part or radius")
            expected = [v for v in range(k - radius, k + radius + 1) if v in self.allowed]
        else:
            check(tool == "status", "unknown tool")
            expected = []
        check(parts == expected, "query replay mismatch " + repr((parts, expected)))
