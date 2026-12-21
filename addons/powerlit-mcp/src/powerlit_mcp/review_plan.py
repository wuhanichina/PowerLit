"""Inspect a local PowerLit document and preflight Academic Hub review specifications."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .chunker import spans
from .review import ReviewPlan
from .review_source import Source, check
from .source import Material, canonical, digest, normalize_doi, relative_key


def outline(root: Path, doi: str):
    """Read exactly one registered transcription. No remote requests or credential material."""
    doi = normalize_doi(doi)
    root = root.resolve(strict=True)
    db = (root / "metadata" / "papers.db").resolve(strict=True)
    check(db.is_relative_to(root), "outside metadata")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as c:
        c.execute("PRAGMA query_only=ON")
        c.execute("PRAGMA trusted_schema=OFF")
        ((title, journal, path),) = c.execute(
            "SELECT title,source_title,parsed_json_path FROM papers WHERE lower(doi)=?", (doi,)
        ).fetchall()
    source = (root / "json" / relative_key(path)).resolve(strict=True)
    check(source.is_relative_to(root / "json"), "outside source")
    data = source.read_bytes()
    obj = json.loads(data)
    check(
        doi
        and normalize_doi(obj["doi"]) == doi
        and obj["content_format"] == "markdown_transcription"
        and "analysis" not in obj,
        "not an original",
    )
    doc = Material(
        "original", obj["content"], digest(data), {}, obj.get("pages") or obj.get("page_map") or []
    )
    groups = []
    figures = set()
    for part, (p, s, _page, _start, _end, body) in enumerate(spans(doc), 1):
        if not groups or s != groups[-1]["heading"]:
            groups.append({"heading": s, "paragraphs": [p, p], "parts": [part, part]})
        groups[-1]["parts"][1] = part
        groups[-1]["paragraphs"][1] = p
        if re.search(
            r"(?m)^(?:[a-z一][\s]+)?(?:Fig\.|Table|图|表)\s*\d+\s*(?:\||[A-Z])", body[:60]
        ):
            figures.add(p)
    check(groups, "no body")
    return {
        "doi": doi,
        "title": title,
        "source_title": journal,
        "version": doc.version,
        "characters": len(doc.text),
        "expected_parts": groups[-1]["parts"][-1],
        "headings": groups,
        "caption_candidates": sorted(figures),
    }


def preflight(source, hub, generation):
    plan = source.plan
    for key in ("case", "doi", "project", "version"):
        check(hub.get(key) == getattr(plan, key), "wrong " + key)
    check(hub.get("schema") == "academic-hub.paper/1", "unsupported review schema")
    check(
        re.fullmatch("[a-f0-9]{32}", generation) and hub["generation"] == generation,
        "wrong generation",
    )
    check(hub["characters"] == len(source.text), "wrong text length")
    numbers = sorted(source.allowed)
    bounds = [min(numbers), max(numbers)]
    check(
        hub["parts"] == bounds and numbers == list(range(bounds[0], bounds[1] + 1)),
        "wrong or noncontiguous Hub range",
    )
    check(
        hub["paragraphs"] == [source.locators[i]["paragraph"] for i in bounds],
        "wrong paragraph range",
    )
    check(isinstance(hub.get("rounds"), list) and len(hub["rounds"]) == 3, "three rounds required")
    result = []
    for number, rnd in enumerate(hub["rounds"], 1):
        selected = set()
        for a in rnd["anchors"]:
            k = a["part"]
            check(type(k) is int and k in source.allowed and k not in selected, "invalid anchor")
            selected.add(k)
            rank = None
            if "query" in a:
                items = source.ranked(a["query"], a["section"])[:12]
                check(k in items, "anchor not in first 12: " + str(k))
                rank = items.index(k) + 1
            result.append(
                {"round": number, "part": k, "rank": rank, "section": source.locators[k]["section"]}
            )
        check(
            2 <= len(selected) <= 6 and set(rnd["required"]) <= selected,
            "required evidence missing",
        )
        for term in rnd["terms"]:
            check(source.ranked(term), "no supplementary hits for " + term)
    return {
        "ok": True,
        "case": plan.case,
        "project": plan.project,
        "generation": generation,
        "scope": plan.scope,
        "hub_sha256": digest(canonical(hub)),
        "visible_parts": len(numbers),
        "anchors": result,
        "supplementary_terms": sum(len(r["terms"]) for r in hub["rounds"]),
    }


def main():
    app = argparse.ArgumentParser(prog="powerlit-plan")
    cmd = app.add_subparsers(dest="cmd", required=True)
    show = cmd.add_parser("outline")
    show.add_argument("--library", type=Path, required=True)
    show.add_argument("--doi", required=True)
    verify = cmd.add_parser("check")
    for name in ("plan", "hub", "library"):
        verify.add_argument("--" + name, type=Path, required=True)
    verify.add_argument("--generation", required=True)
    args = app.parse_args()
    try:
        if args.cmd == "outline":
            result = outline(args.library, args.doi)
        else:
            with closing(Source(args.library, ReviewPlan.load(args.plan))) as source:
                result = preflight(source, json.loads(args.hub.read_bytes()), args.generation)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        app.error(str(exc))


if __name__ == "__main__":
    main()
