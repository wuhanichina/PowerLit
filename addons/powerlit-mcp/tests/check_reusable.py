"""Offline regression of the reusable project contract. No live credentials, data, or network."""

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from powerlit_mcp.permissions import paper_key
from powerlit_mcp.review import Review, ReviewPlan
from powerlit_mcp.review_admin import manage, provision
from powerlit_mcp.review_plan import outline, preflight
from powerlit_mcp.review_source import Source
from powerlit_mcp.review_verify import validate_event
from powerlit_mcp.source import Material, Paper, canonical, digest


def create(tmp, name, offset=0):
    root = tmp / name
    library = tmp / (name + "-library")
    root.mkdir()
    (library / "metadata").mkdir(parents=True)
    (library / "json").mkdir()
    objects = tmp / (name + "-objects")
    objects.mkdir()
    doi = "10.0000/test." + name
    text = ("Local header\n\n" * offset) + "\n\n".join(
        [
            "Synthetic joint power",
            "## Intro",
            "Wind and solar prior",
            "## Case",
            "Fig. 1 | Output result",
            "Wind and solar output result",
            "## References",
            "Wind and solar prior. " * 8,
        ]
    )
    doc = {
        "title": "synthetic",
        "doi": doi,
        "content": text,
        "content_format": "markdown_transcription",
        "pages": [{"page": 1, "text": text}],
    }
    raw = canonical(doc)
    (library / "json" / "sample.json").write_bytes(raw)
    with closing(sqlite3.connect(library / "metadata" / "papers.db")) as db, db:
        db.execute("CREATE TABLE papers(doi,title,source_title,parsed_json_path)")
        db.execute("INSERT INTO papers VALUES(?,?,?,?)", (doi, "Test", "Synthetic", "sample.json"))
    licence = "https://creativecommons.org/licenses/by/4.0/"
    mat = Material(
        "original",
        text,
        digest(raw),
        {"licence": licence, "text_sha256": digest(text.encode())},
        doc["pages"],
    )
    paper = Paper(
        paper_key(doi),
        {
            "title": "Test",
            "source_title": "Synthetic",
            "year": 2026,
            "doi": doi,
            "authors": ["Lab"],
            "licence": licence,
            "doi_url": "https://doi.org/" + doi,
        },
        [mat],
    )
    payload = canonical(asdict(paper))
    key = digest(payload)
    (objects / key).write_bytes(payload)
    plan = ReviewPlan(
        case=name,
        project="study-" + name,
        doi=doi,
        version=digest(raw),
        object_sha256=key,
        resource="https://review.example.org/powerlit-example/mcp",
        reviewers=["reader1", "reader2"],
        probes=["canary"],
        expected_parts=8 + offset,
        sections={
            "Abstract": [1 + offset, 1 + offset],
            "Intro": [2 + offset, 3 + offset],
            "Case": [4 + offset, 6 + offset],
        },
        captions=[5 + offset],
    )
    file = tmp / (name + ".json")
    file.write_text(plan.model_dump_json(), encoding="utf8")
    provision(root, file, objects)
    return root, library, plan


def connect(root, role="reader1"):
    t = manage(root, "issue", [role])[role]["token"]
    return SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(headers={"authorization": "Bearer " + t})
        )
    )


def read(service, ctx, tool, **params):
    return service.run(ctx, tool, service.plan.doi, service.plan.version, **params)


@pytest.mark.parametrize("offset", [0, 4])
def test_nonliteral_scope_and_ranking(tmp_path, offset):
    root, library, spec = create(tmp_path, "case-two", offset)
    svc = Review(root)
    ctx = connect(root)
    data = read(svc, ctx, "evidence", query="wind and solar", section="Case")
    assert [v["part"] for v in data["items"]] == [6 + offset]
    assert data["scope"] == spec.scope
    assert (
        read(svc, ctx, "search", section="captions", query="result")["items"][0]["part"]
        == 5 + offset
    )
    assert not read(svc, ctx, "evidence", section="References", query="solar")["items"]
    with pytest.raises(ValueError):
        read(svc, ctx, "fetch", part=offset + 8)
    context = read(svc, ctx, "context", part=6 + offset, radius=3)["items"]
    assert max(v["part"] for v in context) == 6 + offset
    assert outline(library, spec.doi)["expected_parts"] == spec.expected_parts
    with closing(Source(library, spec)) as source:
        source.assert_item(data["items"][0])
        assert source.ranked("wind and solar", section="Case") == [6 + offset]


def test_no_shared_grants_between_cases(tmp_path):
    first, _, _ = create(tmp_path, "one")
    second, _, _ = create(tmp_path, "two", 2)
    a, b = Review(first), Review(second)
    actor, other = connect(first), connect(second)
    one = read(a, actor, "fetch", part=6)
    with pytest.raises(ValueError):
        read(b, actor, "fetch", part=6)
    with pytest.raises(ValueError):
        read(b, other, "fetch", id=one["items"][0]["id"])
    manage(first, "revoke", ["reader1"])
    with pytest.raises(ValueError):
        read(a, actor, "status")
    assert read(b, other, "fetch", part=8)["role"] == "reader1"


def test_edited_scope_and_generation_require_new_authorization(tmp_path):
    root, _, plan = create(tmp_path, "first")
    svc = Review(root)
    ctx = connect(root)
    (root / "plan.json").write_text(plan.model_copy(update={"ttl_seconds": 300}).model_dump_json())
    with pytest.raises(ValueError):
        read(svc, ctx, "status")
    with pytest.raises(ValueError):
        read(Review(root), ctx, "status")
    (root / "plan.json").write_text(plan.model_dump_json())
    (root / "pinned").write_text("1" * 32)
    with pytest.raises(ValueError):
        read(svc, ctx, "status")


def test_reject_ambiguous_plans(tmp_path):
    _, _, plan = create(tmp_path, "sample")
    obj = plan.model_dump()
    for changes in [
        {"sections": {"A": [1, 5], "B": [5, 6]}},
        {"captions": [8]},
        {"reviewers": ["canary"]},
        {"ttl_seconds": 28801},
        {"reviewers": ["../dump"]},
        {"resource": "http://example.org/unsafe"},
        {"sections": {"References": [1, 8]}},
    ]:
        with pytest.raises(ValidationError):
            ReviewPlan.model_validate({**obj, **changes})


def test_wrong_case_or_anchor_rejected(tmp_path):
    root, lib, p = create(tmp_path, "testcase")
    service = Review(root)
    x = {
        "schema": "academic-hub.paper/1",
        "case": p.case,
        "project": p.project,
        "doi": p.doi,
        "version": p.version,
        "generation": service.generation,
        "parts": [1, 6],
        "paragraphs": [1, 6],
        "characters": len((json.loads((lib / "json" / "sample.json").read_bytes()))["content"]),
        "rounds": [
            {
                "anchors": [{"part": 1}, {"part": 6, "query": "solar", "section": "Case"}],
                "required": [6],
                "terms": ["wind"],
            }
            for _ in range(3)
        ],
    }
    with closing(Source(lib, p)) as source:
        assert preflight(source, x, service.generation)["ok"]
        for key, value in [
            ("project", "bad"),
            ("doi", "wrong"),
            ("parts", [1, 8]),
            ("generation", "0" * 32),
        ]:
            with pytest.raises(ValueError):
                preflight(source, {**x, key: value}, service.generation)
        x["rounds"][0]["anchors"][1]["section"] = "Intro"
        with pytest.raises(ValueError):
            preflight(source, x, service.generation)


def test_tampered_limit_and_section(tmp_path, capsys):
    root, lib, plan = create(tmp_path, "scope")
    s = Review(root)
    ctx = connect(root)
    values = {"query": "wind", "section": "Intro", "limit": 3}
    read(s, ctx, "evidence", **values)
    event = json.loads(capsys.readouterr().out.split("PLREVIEW ")[-1])
    with closing(Source(lib, plan)) as source:
        validate_event({**event, "params": values}, event, source)
        for opt in [{"limit": 4}, {"section": "Case"}, {"query": "solar"}]:
            with pytest.raises(ValueError):
                validate_event({**event, "params": {**values, **opt}}, event, source)
