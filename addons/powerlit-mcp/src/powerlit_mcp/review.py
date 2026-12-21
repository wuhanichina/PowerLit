"""Data-defined single-edition review projects. No default access to the whole corpus."""

from __future__ import annotations

import json
import re
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import Config
from .indexing import reader
from .permissions import Access, paper_key
from .retrieval import Library, _phrase
from .source import canonical, digest, normalize_doi

Slug = Annotated[str, Field(pattern="^[a-z][a-z0-9_-]{0,47}$")]
Hash = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class ReviewPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    case: Slug
    project: Slug
    doi: str
    version: Hash
    object_sha256: Hash
    resource: Annotated[
        str,
        Field(
            pattern=r"^(https://[a-zA-Z0-9.-]+/[a-z0-9_-]+|http://127\.0\.0\.1:[1-9][0-9]{3,4})/mcp$"
        ),
    ]
    reviewers: tuple[Slug, ...] = Field(min_length=1, max_length=32)
    probes: tuple[Slug, ...] = ()
    ttl_seconds: int = Field(default=3600, ge=60, le=28800)
    expected_parts: int = Field(gt=0)
    sections: dict[str, tuple[int, int]]
    captions: tuple[int, ...] = ()

    @model_validator(mode="after")
    def validate_scope(self):
        if self.resource.startswith("http://"):
            port = int(self.resource.split(":")[-1].split("/")[0])
            if not 1024 <= port <= 65535:
                raise ValueError("invalid loopback port")
        if normalize_doi(self.doi) != self.doi or not self.doi.startswith("10."):
            raise ValueError("a normalized DOI is required")
        paper_key(self.doi)
        roles = self.reviewers + self.probes
        if len(set(roles)) != len(roles):
            raise ValueError("roles must be distinct")
        names = {"body", "captions", "references", "bibliography", "acknowledgements", "参考文献"}
        covered = set()
        for section, (a, b) in self.sections.items():
            label = section.casefold().strip()
            if (
                not label
                or label in names
                or not 1 <= a <= b <= self.expected_parts
                or section.strip() != section
            ):
                raise ValueError("invalid section range or name")
            if not covered.isdisjoint(range(a, b + 1)):
                raise ValueError("overlapping sections")
            names.add(label)
            covered.update(range(a, b + 1))
        if not covered or not set(self.captions) <= covered:
            raise ValueError("unmapped paragraphs")
        return self

    @property
    def scope(self):
        return digest(canonical(self.model_dump(mode="json")))

    def section(self, paragraph):
        return next((name for name, (a, b) in self.sections.items() if a <= paragraph <= b), None)

    def includes(self, paragraph, area):
        name = self.section(paragraph)
        if name is None:
            return False
        area = area.casefold().strip()
        if area == "captions":
            return paragraph in self.captions
        return area in ("", "body", name.casefold())

    @classmethod
    def load(cls, path):
        return cls.model_validate_json(Path(path).read_bytes())


def stamp(plan, generation):
    return {
        "case": plan.case,
        "project": plan.project,
        "version": plan.version,
        "doi": plan.doi,
        "resource": plan.resource,
        "scope": plan.scope,
        "generation": generation,
    }


def identity(root, plan, generation, auth):
    if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{64}", auth):
        return None
    key = digest(auth[7:].encode())
    try:
        grants = json.loads((root / "grants.json").read_bytes())
        for name, g in grants.items():
            if (
                name in plan.reviewers + plan.probes
                and g["enabled"]
                and g["expires"] > time.time()
                and all(g[k] == v for k, v in stamp(plan, generation).items())
                and secrets.compare_digest(key, g["key"])
            ):
                return name, g["grant_id"]
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        return None
    return None


class Review:
    def __init__(self, root: Path):
        self.root = root
        self.plan = p = ReviewPlan.load(root / "plan.json")
        self.generation = (root / "pinned").read_text(encoding="ascii")
        self.cfg = Config(root / "unused", root / "index")
        self.pid = paper_key(p.doi)
        paper = Library(self.cfg).paper(p.doi)
        (mat,) = paper["materials"]
        if (
            paper["generation"] != self.generation
            or mat["kind"] != "original"
            or mat["version"] != p.version
            or mat["parts"] != p.expected_parts
        ):
            raise ValueError("edition mismatch")
        self.prefix = mat["first_id"].split(".")[0] + "."
        self.citation = {
            k: paper[k] for k in ("authors", "title", "source_title", "year", "licence", "doi_url")
        }
        with reader(self.cfg) as (c, _):
            rows = c.execute("SELECT paragraph,section,body FROM chunks ORDER BY rowid").fetchall()
        if (
            len(rows) != p.expected_parts
            or max(b for _, b in p.sections.values()) > rows[-1]["paragraph"]
        ):
            raise ValueError("unmapped edition")
        for row in rows:
            if p.section(row["paragraph"]) and re.fullmatch(
                r"(?i)(references|bibliography|参考文献|acknowledg[e]?ments|author contributions|competing interests|additional information)",
                row["section"].strip(),
            ):
                raise ValueError("review range includes back matter")
        self.mapping = {i: r["paragraph"] for i, r in enumerate(rows, 1)}
        self.ranges = {}
        for section in ["body", "captions", *p.sections]:
            self.ranges[section.casefold()] = sorted(
                {v for v in self.mapping.values() if p.includes(v, section)}
            )

    def identity(self, auth):
        return identity(self.root, self.plan, self.generation, auth)

    def guard(self, doi, version):
        if (
            doi != self.plan.doi
            or version != self.plan.version
            or (self.cfg.state / "CURRENT").read_text(encoding="ascii") != self.generation
            or (self.root / "pinned").read_text(encoding="ascii") != self.generation
            or ReviewPlan.load(self.root / "plan.json").scope != self.plan.scope
        ):
            raise ValueError("document or version unavailable")

    def candidates(self, query, section, limit):
        if not 1 <= limit <= 20 or len(section) > 160:
            raise ValueError("invalid selection")
        numbers = self.ranges.get(section.strip().casefold() or "body", [])
        if not numbers:
            return []
        with reader(self.cfg) as (c, manifest):
            if manifest["generation"] != self.generation:
                raise ValueError("edition unavailable")
            sql = """SELECT c.rowid-m.first_row+1 AS part FROM ft_original
            JOIN chunks c ON ft_original.rowid=c.rowid JOIN materials m ON m.mid=c.mid
            WHERE ft_original MATCH ? AND m.pid=? AND m.kind='original' AND m.version=?
            AND c.paragraph IN (SELECT value FROM json_each(?))
            ORDER BY bm25(ft_original), c.rowid LIMIT ?"""
            return [
                self.prefix + str(x[0])
                for x in c.execute(
                    sql, (_phrase(query), self.pid, self.plan.version, json.dumps(numbers), limit)
                )
            ]

    def run(
        self, ctx, tool, doi, version, *, query="", section="", limit=5, id="", part=0, radius=0
    ):
        auth = ctx.request_context.request.headers.get("authorization", "")
        who = self.identity(auth)
        if not who:
            raise ValueError("connection unavailable")
        name, grant_id = who
        self.guard(doi, version)
        if tool in ("search", "evidence"):
            ids = self.candidates(query, section, limit)
        elif tool in ("fetch", "context"):
            if bool(id) == bool(part) or (id and not id.startswith(self.prefix)):
                raise ValueError("supply one valid fragment identifier or part")
            ids = [id or self.prefix + str(part)]
        elif tool == "status":
            ids = []
        else:
            raise ValueError("unknown tool")
        library = Library(
            self.cfg,
            Access(
                name,
                name,
                name,
                self.plan.project,
                frozenset({"original"}),
                {"original": [self.pid]},
                None,
            ),
        )
        receipt = secrets.token_hex(12)
        items = []
        for fid in ids:
            group = library.read(fid, radius)
            if not any(
                v["id"] == fid and self.plan.section(v["metadata"]["paragraph"]) for v in group
            ):
                raise ValueError("outside research evidence range")
            for row in group:
                m = row["metadata"]
                if (
                    m["version"] != version
                    or m["generation"] != self.generation
                    or m["role"] != "parsed_source"
                ):
                    raise ValueError("edition unavailable")
                p = m["paragraph"]
                label = self.plan.section(p)
                if label is None:
                    continue
                items.append(
                    {
                        **m,
                        "section": label,
                        "source_section": m["section"],
                        "caption": p in self.plan.captions,
                        "id": row["id"],
                        "fragment_id": row["id"],
                        "text": row["text"],
                        "text_sha256": digest(row["text"].encode()),
                        "receipt": receipt,
                    }
                )
        self.guard(doi, version)
        if who != self.identity(auth):
            raise ValueError("connection expired")
        info = {
            **stamp(self.plan, self.generation),
            "ok": True,
            "role": name,
            "tool": tool,
            "receipt": receipt,
            "grant_id": grant_id,
            "utc": datetime.now(UTC).isoformat(),
        }
        event = {
            **info,
            "query_sha256": digest(query.encode()) if query else None,
            "selection": section,
            "parts": [v["part"] for v in items],
            "item_digests": [v["text_sha256"] for v in items],
            "request_part": part or (int(id.split(".")[-1]) if id else None),
            "limit": limit if query else None,
            "radius": radius if tool == "context" else None,
        }
        print("PLREVIEW " + canonical(event).decode(), flush=True)
        return {**info, "items": items, "citation": self.citation}
