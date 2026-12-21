"""Local, read-only workbench. The host chooses the permitted projects before handling input."""

from __future__ import annotations

import json
import re
from contextlib import closing
from copy import deepcopy
from pathlib import Path

from .phrases import search as phrase_search
from .review import ReviewPlan
from .review_source import Source
from .source import normalize_doi

# Curated search aids only. These never change the source, identifier, or offsets.
GLOSSARY = {
    "储能": "energy storage",
    "供电可靠性": "reliability",
    "可靠性": "reliability",
    "离网光伏": "off-grid PV",
    "光伏": "PV",
    "碳价": "carbon price",
    "碳定价": "carbon pricing",
    "备用": "reserves",
    "运行备用": "operational reserves",
    "电量不平衡": "energy imbalance",
    "净负荷": "net demand",
    "日前预测": "day-ahead",
    "风电": "wind",
    "非洲": "Africa",
    "可靠性惩罚": "reliability penalty",
    "投资": "investment",
    "需求加权可靠性": "demand-weighted mean reliability",
    "中国": "China",
    "排放": "emissions",
    "未满足需求": "unmet demand",
    "电力普及": "universal electricity access",
}
IDENTITY = {"case", "doi", "version", "generation", "project"}
EXTRA = {
    "outline": set(),
    "search": {"query", "section", "limit"},
    "fetch": {"part"},
    "context": {"part", "radius"},
    "fetch_many": {"parts"},
}


def require(condition):
    if not condition:
        raise ValueError("request or edition unavailable")


def string(value, length=160):
    require(type(value) is str and len(value) <= length and not any(ord(c) < 32 for c in value))
    return value.strip()


def number(value, low, high):
    require(type(value) is int and low <= value <= high)
    return value


class Desk:
    """No file paths, identities, arbitrary SQL, or network destinations in user input."""

    def __init__(self, library: Path, records, plans, projects):
        self.library = library
        self.rows = {}
        self.plans = {}
        for doc in records:
            if doc["project"] not in projects:
                continue
            plan = plans[doc["case"]]
            require(
                all(
                    doc[f] == getattr(plan, f)
                    for f in ("case", "project", "version", "doi", "scope")
                )
            )
            require(doc["licence"] == "https://creativecommons.org/licenses/by/4.0/")
            require(re.fullmatch("[0-9a-f]{32}", doc["generation"]))
            require(doc["doi_url"] == "https://doi.org/" + plan.doi)
            require(plan.doi not in self.rows and doc["sections"] == list(plan.sections))
            self.rows[plan.doi] = deepcopy(doc)
            self.plans[plan.doi] = plan

    @classmethod
    def configured(cls, library, folder, projects=None):
        records = json.loads((folder / "catalog.json").read_bytes())
        mapping = json.loads((folder / "projects.json").read_bytes())
        # The allowlist is operator configuration, never a client-supplied selector.
        allowed = set(mapping["local_projects"])
        if projects is not None:
            allowed.intersection_update(projects)
        plans = {case: ReviewPlan.load(folder / path) for case, path in mapping["plans"].items()}
        return cls(library, records, plans, allowed)

    def request(self, q, *, metadata=None):
        require(type(q) is dict)
        tool = string(q.get("tool"))
        if tool == "papers":
            require(set(q) <= {"query", "limit", "tool"})
            limit = number(q.get("limit", 20), 1, 100)
            query = string(q.get("query", ""), 256).casefold()
            if query.startswith(("doi:", "http://doi.org/", "https://doi.org/")):
                query = normalize_doi(query)
            matches = []
            for doc in self.rows.values():
                tokens = [
                    doc[k] for k in ("title", "authors", "doi", "source_title", "case", "credit")
                ]
                hay = " ".join([*tokens, *doc["keywords"]]).casefold()
                if all(w in hay for w in query.split()):
                    matches.append(deepcopy(doc))
            return matches[:limit]
        require(tool in EXTRA and set(q) <= (IDENTITY | {"tool"} | EXTRA[tool]))
        require("doi" in q or "case" in q)
        if "doi" in q:
            target = normalize_doi(string(q["doi"], 256))
        else:
            target = next((d for d, v in self.rows.items() if v["case"] == q["case"]), None)
        require(target in self.rows)
        doc = self.rows[target]
        plan = self.plans[target]
        require(all(q[k] == doc[k] for k in (IDENTITY - {"doi"}) & set(q)))
        with closing(Source(self.library, plan)) as source:
            allowed = sorted(source.allowed)
            require(allowed and [allowed[0], allowed[-1]] == doc["parts"])
            require([source.locators[k]["paragraph"] for k in doc["parts"]] == doc["paragraphs"])
            require(len(source.text) == doc["characters"])
            if tool == "outline":
                return [
                    {
                        **deepcopy(doc),
                        "section_ranges": {
                            name: [min(ks), max(ks)]
                            for name in plan.sections
                            if (ks := [k for k in allowed if source.locators[k]["section"] == name])
                        },
                        "caption_parts": [
                            k for k in allowed if source.locators[k]["paragraph"] in plan.captions
                        ],
                    }
                ]
            lookup = None
            if tool == "search":
                query = string(q.get("query"), 128)
                section = string(q.get("section", "Body"))
                require(
                    section.casefold()
                    in {"", "body", "captions", *(s.casefold() for s in plan.sections)}
                )
                hits, details = phrase_search(
                    plan.doi,
                    query,
                    GLOSSARY,
                    lambda word: source.ranked(word, section),
                    number(q.get("limit", 12), 1, 20),
                )
                lookup = details["lookup"]
                if metadata is not None:
                    metadata.update(details)
            elif tool == "fetch_many":
                hits = q.get("parts")
                require(type(hits) is list and 1 <= len(hits) <= 50)
                require(all(type(k) is int and k in source.allowed for k in hits))
            else:
                k = number(q.get("part"), 1, plan.expected_parts)
                require(k in source.allowed)
                r = number(q.get("radius", 1), 0, 3) if tool == "context" else 0
                hits = [i for i in range(k - r, k + r + 1) if i in source.allowed]
            meta = {
                k: doc[k]
                for k in (
                    "case",
                    "project",
                    "doi",
                    "version",
                    "generation",
                    "licence",
                    "title",
                    "authors",
                    "doi_url",
                    "credit",
                    "year",
                    "source_title",
                )
            }
            return [
                {
                    **meta,
                    **source.locators[k],
                    "id": source.locators[k]["fragment_id"],
                    "role": "parsed_source",
                    "kind": "original",
                    "offset_basis": "content",
                    "caption": source.locators[k]["paragraph"] in plan.captions,
                    "source_version": plan.version,
                    "lookup": lookup,
                    "text": source.spans[k],
                }
                for k in hits
            ]
