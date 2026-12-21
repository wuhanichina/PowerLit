"""No live library, server, subprocess, or user credentials needed."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
from check_reusable import create
from pydantic import ValidationError

from powerlit_mcp.review import ReviewPlan
from powerlit_mcp.review_source import Source
from powerlit_mcp.workbench import Desk

FOLDER = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def workspace(tmp_path):
    root, library, p = create(tmp_path, "replay")
    source = Source(library, p)
    row = {
        "case": p.case,
        "project": p.project,
        "doi": p.doi,
        "scope": p.scope,
        "version": p.version,
        "generation": (root / "pinned").read_text(),
        "title": "Wind and solar",
        "authors": "Test author",
        "source_title": "Energy",
        "licence": "https://creativecommons.org/licenses/by/4.0/",
        "year": 2026,
        "credit": "Example",
        "doi_url": "https://doi.org/" + p.doi,
        "keywords": ["风光"],
        "parts": [1, 6],
        "paragraphs": [1, 6],
        "characters": len(source.text),
        "sections": list(p.sections),
    }
    source.close()
    return library, p, row, Desk(library, [row], {p.case: p}, [p.project])


def test_allowlist_and_direct_lookups(workspace):
    library, p, doc, desk = workspace
    for word in ("风光", "author", "doi: " + p.doi, "https://doi.org/" + p.doi.upper()):
        papers = desk.request({"tool": "papers", "query": word})
        assert papers == [doc]
        papers[0]["parts"][0] = 0
    assert desk.request({"tool": "papers", "query": "absent"}) == []
    info = desk.request({"tool": "outline", "case": p.case})[0]
    assert info["caption_parts"] == [5] and info["parts"] == [1, 6]
    assert info["section_ranges"]["Case"] == [4, 6]
    hidden = Desk(library, [doc], {p.case: p}, ["different"])
    assert hidden.request({"tool": "papers"}) == []
    with pytest.raises(ValueError):
        hidden.request({"tool": "fetch", "doi": p.doi, "part": 1})


def test_identity_and_scope(workspace):
    library, p, doc, desk = workspace
    req = {
        "tool": "fetch",
        "doi": p.doi,
        "case": p.case,
        "project": p.project,
        "part": 6,
        "generation": doc["generation"],
        "version": doc["version"],
    }
    item = desk.request(req)[0]
    assert item["text_sha256"] == hashlib.sha256(item["text"].encode()).hexdigest()
    assert item["kind"] == "original" and item["role"] == "parsed_source"
    assert item["fragment_id"].endswith(".6") and item["offset_basis"] == "content"
    for opts in (
        {"part": 7},
        {"part": True},
        {"part": -1},
        {"part": "6"},
        {"doi": "10.1234/other"},
        {"version": "0" * 64},
        {"generation": "a" * 32},
        {"case": "other"},
        {"project": "other"},
        {"role": "desktop"},
        {"library": ".."},
        {"tool": "issue"},
        {"kind": "analysis"},
        {"tool": "context", "radius": 4},
        {"tool": "context", "radius": True},
    ):
        with pytest.raises(ValueError):
            desk.request(req | opts)
    (library / "json" / "sample.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="edition mismatch"):
        desk.request(req)


def test_fragment_set_and_boundaries(workspace):
    _, p, _, desk = workspace
    q = {"tool": "context", "doi": p.doi, "part": 6, "radius": 3}
    assert [x["part"] for x in desk.request(q)] == [3, 4, 5, 6]
    many = {"tool": "fetch_many", "case": p.case, "parts": [5, 6, 1]}
    assert [x["part"] for x in desk.request(many)] == [5, 6, 1]
    for invalid in ([5, 8], [], [True], ["1"], [1] * 51):
        with pytest.raises(ValueError):
            desk.request(many | {"parts": invalid})
    s = {"tool": "search", "case": p.case, "query": "Wind and solar"}
    assert {x["part"] for x in desk.request(s)} == {3, 6}
    assert desk.request(s | {"section": "Intro"})[0]["part"] == 3
    assert desk.request(s | {"section": "Captions", "query": "output"})[0]["part"] == 5
    for more in (
        {"limit": 21},
        {"limit": 0},
        {"query": "*"},
        {"section": "References"},
        {"query": "\0"},
    ):
        with pytest.raises(ValueError):
            desk.request(s | more)


def test_projects_and_metadata(tmp_path, workspace):
    library, plan, row, _ = workspace
    (tmp_path / "catalog.json").write_text(json.dumps([row]), encoding="utf8")
    (tmp_path / "projects.json").write_text(
        json.dumps(
            {
                "local_projects": [plan.project],
                "plans": {plan.case: plan.case + ".json"},
            }
        ),
        encoding="utf8",
    )
    d = Desk.configured(library, tmp_path, {plan.project})
    assert [x["case"] for x in d.request({"tool": "papers"})] == [plan.case]
    assert Desk.configured(library, tmp_path, set()).request({"tool": "papers"}) == []
    assert Desk.configured(library, tmp_path, {"other"}).request({"tool": "papers"}) == []
    assert d.request({"tool": "papers", "query": "风光"}) == [row]
    with pytest.raises(ValueError):
        d.request({"tool": "papers", "projects": ["other"]})


def test_loopback_only(workspace):
    _, plan, _, _ = workspace
    raw = plan.model_dump(mode="json") | {"resource": "http://127.0.0.1:8765/mcp"}
    assert ReviewPlan.model_validate(raw).resource.startswith("http://127.0.0.1:")
    for address in [
        "http://localhost:8765/mcp",
        "http://127.0.0.1:99999/mcp",
        "http://127.0.0.1:1000/mcp",
        "http://127.0.0.1:8765/mcp?x",
        "http://127.0.0.1:8765@other.invalid/mcp",
        "http://0.0.0.0:8765/mcp",
    ]:
        with pytest.raises(ValidationError):
            ReviewPlan.model_validate(raw | {"resource": address})


def test_separate_constraints():
    spec = importlib.util.spec_from_file_location("africa", FOLDER / "policy_screen.py")
    africa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(africa)
    rows = dict(zip(africa.SCENARIOS, ([36, 105, 73], [52, 109, 81], [42, 63, 73]), strict=True))
    a = africa.assess(rows, "3")
    assert a["feasible"] == []
    assert a["relax_reliability_pp"]["amount"] == 5
    assert a["relax_emissions_mt"]["amount"] == 9
    assert africa.assess(rows, "3", 73, 63)["feasible"] == ["Ctax_median"]
    assert africa.assess(rows, "3", 82, 60)["relax_reliability_pp"] is None
    assert africa.assess(rows, "3", 82, 60)["relax_emissions_mt"] is None
