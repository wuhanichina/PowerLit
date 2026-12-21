"""Synthetic project and role tests using no customer material, credentials or network."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

import pytest

from powerlit_mcp.chunker import spans
from powerlit_mcp.remote_desk import Denied, Evidence, Unavailable
from powerlit_mcp.source import Material, canonical, digest

USER = {"subject": "u_" + "1" * 32, "project": "alpha", "agent": "", "task": ""}
AGENT = {**USER, "agent": "a_" + "2" * 32, "task": "t_" + "3" * 32}
PERMIT = {"ok": True, "cases": ["pl-01", "pl-03"]}
LIMIT = {"ok": True, "cases": ["pl-03"]}


def create(folder):
    docs = {}
    for idx in (1, 2, 3):
        case = f"pl-0{idx}"
        doi = f"10.0000/example.{idx}"
        text = (
            "Front matter\n\nPower systems\n\n"
            + "Wind energy "
            + ("A" * 720)
            + "\n\n储能 energy storage "
            + case
            + "\n\nReferences"
        )
        sha = digest(text.encode())
        prefix = digest(case.encode())
        mat = Material(
            "original",
            text,
            sha,
            {"text_sha256": sha, "licence": "https://creativecommons.org/licenses/by/4.0/"},
            [{"text": text, "page": 1}],
        )
        meta = {
            "case": case,
            "doi": doi,
            "doi_url": "https://doi.org/" + doi,
            "licence": mat.info["licence"],
            "generation": "1" * 32,
            "version": sha,
            "title": "Wind study",
            "authors": "A, B",
            "year": 2025,
            "source_title": "Test",
            "characters": len(text),
            "parts": [2, 4],
            "sections": ["Results"],
            "credit": "A and B",
            "keywords": ["风能"],
            "paragraphs": [2, 4],
        }
        blob = canonical(
            {
                "id": digest(("doi:" + doi).encode()),
                "materials": [asdict(mat)],
                "metadata": {**meta, "authors": ["A", "B"]},
            }
        )
        (folder / digest(blob)).write_bytes(blob)
        locs = []
        for part, (par, _s, page, a, b, t) in enumerate(spans(mat), 1):
            if 2 <= part <= 4:
                locs.append(
                    {
                        "paragraph": par,
                        "part": part,
                        "page": page,
                        "section": "Results",
                        "char_range": [a, b],
                        "fragment_id": prefix + "." + str(part),
                        "text_sha256": digest(t.encode()),
                    }
                )
        docs[case] = {
            "meta": meta,
            "object": digest(blob),
            "locators_sha256": digest(canonical(locs)),
            "prefix": prefix,
            "captions": [3],
            "sections": {"Results": [2, 4]},
            "expected": 5,
            "body_sha256": sha,
        }
    p = folder / "manifest.json"
    p.write_bytes(canonical({"schema": 1, "papers": docs, "glossary": {"风能": "Wind energy"}}))
    return p


@pytest.fixture
def engine(tmp_path):
    e = Evidence(create(tmp_path), tmp_path)
    try:
        yield e
    finally:
        e.close()


def ask(engine, q, scope=PERMIT):
    records = []
    data = json.loads(engine.process(q, lambda _who: scope, records.append))
    assert len(records) == 1 and records[0]["receipt"] == data["receipt"]
    assert "subject" not in records[0] and "query" not in records[0] and "text" not in records[0]
    return data


def test_member_roster(engine):
    papers = ask(engine, USER | {"tool": "papers"})
    assert [r["case"] for r in papers["items"]] == ["pl-01", "pl-03"]
    assert [r["case"] for r in ask(engine, AGENT | {"tool": "papers"}, LIMIT)["items"]] == ["pl-03"]
    with pytest.raises(Denied):
        ask(engine, AGENT | {"tool": "papers"})
    with pytest.raises(Denied):
        ask(engine, USER | {"tool": "papers"}, {"ok": True, "cases": ["pl-02"]})
    with pytest.raises(Denied):
        ask(engine, USER | {"tool": "papers", "project": "beta"})
    result = ask(
        engine,
        USER | {"tool": "papers", "project": "p_" + "d" * 32},
        {"ok": True, "cases": ["pl-02"]},
    )
    assert result["items"][0]["case"] == "pl-02"


def test_section_filter_and_retrieval(engine):
    q = AGENT | {"case": "pl-03", "tool": "search"}
    assert ask(engine, q | {"query": "references"}, LIMIT)["items"] == []
    assert ask(engine, q | {"query": "风能", "section": "Captions"}, LIMIT)["items"][0]["part"] == 3
    assert ask(engine, q | {"query": "储能"}, LIMIT)["items"][0]["part"] == 4
    assert ask(engine, q | {"tool": "outline"}, LIMIT)["items"][0]["section_ranges"] == {
        "Results": [2, 4]
    }
    c = ask(engine, q | {"tool": "context", "part": 4, "radius": 3}, LIMIT)
    assert [v["part"] for v in c["items"]] == [2, 3, 4]
    for row in c["items"]:
        assert row["text_sha256"] == digest(row["text"].encode()) and row["receipt"] == c["receipt"]
        assert (
            row["project"] == "alpha"
            and row["kind"] == "original"
            and row["role"] == "parsed_source"
        )


def test_changed_or_missing_decision(engine):
    q = USER | {"tool": "fetch", "case": "pl-03", "part": 4}
    for verdicts in (
        [PERMIT, LIMIT],
        [PERMIT, {"ok": False, "cases": []}],
        [{"ok": 1, "cases": ["pl-03"]}],
        [{"ok": True, "cases": ["pl-03", "other"]}],
        [{"ok": True, "cases": []}],
        [None],
    ):
        events = []
        it = iter(verdicts)
        with pytest.raises(Denied):
            engine.process(q, lambda _who, responses=it: next(responses), events.append)
        assert not events

    def down(_who):
        raise Unavailable

    with pytest.raises(Unavailable):
        engine.process(q, down, events.append)
    assert not events


def test_invalid_context_and_batch(engine):
    q = AGENT | {"tool": "fetch", "case": "pl-03", "part": 4}
    for change in (
        {"agent": ""},
        {"task": ""},
        {"subject": "admin"},
        {"task": "x"},
        {"role": "teacher"},
        {"project": "beta"},
        {"token": "bad"},
        {"project": "*"},
        {"case": "pl-01"},
        {"part": 1},
        {"part": True},
        {"part": "4"},
        {"part": [4, 1], "tool": "fetch_many"},
        {"tool": "fetch_many", "part": [4, 4]},
        {"radius": 4, "tool": "context"},
        {"tool": "analysis"},
        {"section": "Results"},
    ):
        with pytest.raises((ValueError, Denied)):
            ask(engine, q | change, LIMIT)


def test_concurrent_isolation(engine):
    def query(i):
        active = USER if i % 2 else USER | {"project": "beta", "subject": "u_" + "f" * 32}
        case = "pl-01" if i % 2 else "pl-02"
        r = ask(
            engine,
            active | {"tool": "search", "case": case, "query": "energy storage"},
            {"ok": True, "cases": [case]},
        )
        assert r["items"][0]["text"].endswith(case)
        return r["receipt"]

    with ThreadPoolExecutor(8) as pool:
        assert len(set(pool.map(query, range(60)))) == 60


@pytest.mark.parametrize("kind", ["file", "locator", "missing", "boundary"])
def test_fail_closed(tmp_path, kind):
    p = create(tmp_path)
    j = json.loads(p.read_bytes())
    s = j["papers"]["pl-02"]
    if kind == "file":
        (tmp_path / s["object"]).write_bytes(b"{}")
    if kind == "locator":
        s["locators_sha256"] = "0" * 64
    if kind == "boundary":
        s["sections"]["Results"][1] = 5
    if kind == "missing":
        del j["papers"]["pl-02"]
    p.write_bytes(canonical(j))
    with pytest.raises(ValueError):
        Evidence(p, tmp_path)
