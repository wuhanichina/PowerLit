"""Lookup never broadens scope. Only actual hits can change order."""

import json

import pytest
from check_remote_desk import USER, create

from powerlit_mcp.phrases import SOURCES, key_of, resolve, search
from powerlit_mcp.remote_desk import Denied, Evidence
from powerlit_mcp.workbench import GLOSSARY

DOI1, DOI2, DOI3 = SOURCES


@pytest.mark.parametrize(
    ("doi", "query", "expected", "part"),
    [
        (DOI1, "年电量满足率", "total annual electricity demand met", 16),
        (DOI1, "缺电小时数", "hours of unmet electricity demand", 25),
        (DOI1, "12 h 储能", "12 h of storage", 16),
        (DOI2, "请帮我查一下净负荷。", "net demand", 63),
        (DOI2, "购入电量", "imports", 67),
        (DOI3, "请问需求加权可靠性是什么？", "demand-weighted mean reliability", 52),
        (DOI3, "请问论文中的折现投资是多少？", "discounted investment costs", 51),
        (DOI3, "表 ２ 脚注", "investment includes", 53),
        (DOI3, "碳定价", "carbon pricing", 49),
    ],
)
def test_resolve(doi, query, expected, part):
    assert resolve(doi, query, GLOSSARY) == (expected, part)


def test_exact_and_unknown():
    for q in (
        "Net Demand",
        "net load",
        "operator's cut-off",
        "not an alias",
        "最低折现投资与历史天气有关吗",
    ):
        assert resolve(DOI2, q, GLOSSARY) == (q, 0)
    assert resolve(DOI1, "投资口径", GLOSSARY) == ("投资口径", 0)
    assert resolve("10.0000/other", "储能", GLOSSARY) == ("energy storage", 0)


def test_keep_hits_only():
    def rank(word):
        if word == "reliability":
            return [36, 21, 13, 52, 12]
        return []

    assert search(DOI3, "可靠性", GLOSSARY, rank, 2)[0] == [52, 36]
    assert search(DOI3, "reliability", GLOSSARY, rank, 2)[0] == [36, 21]
    assert search(DOI3, "可靠性", GLOSSARY, lambda _: [21, 12], 2)[0] == [21, 12]
    assert search(DOI3, "无结果", GLOSSARY, rank, 2)[1]["suggestions"] == ["可靠性"]
    assert search(DOI3, "无结果", GLOSSARY, lambda _: [], 2)[1]["suggestions"] == []


def test_distinct_keys():
    for doi, rows in SOURCES.items():
        keys = set()
        for labels, word, preferred in rows:
            for label in labels.split("|"):
                key = key_of(label)
                assert key not in keys
                keys.add(key)
                assert resolve(doi, label, GLOSSARY) == (word, preferred)


def test_metadata_scope(tmp_path):
    desk = Evidence(create(tmp_path), tmp_path)
    try:
        query = USER | {"tool": "search", "case": "pl-03", "query": "风能"}

        def auth(_actor):
            return {"ok": True, "cases": ["pl-03"]}

        logs = []
        data = json.loads(desk.process(query, auth, logs.append))
        assert data["lookup"] == "Wind energy" and data["translated"] is True
        assert all(i["lookup"] == "Wind energy" for i in data["items"])
        assert "lookup" not in logs[0] and "query" not in logs[0]
        miss = json.loads(desk.process(query | {"query": "没有结果"}, auth, logs.append))
        assert miss["items"] == [] and miss["suggestions"] == [] and miss["translated"] is False
        with pytest.raises(Denied):
            desk.process(query | {"case": "pl-01"}, auth, logs.append)
    finally:
        desk.close()


def test_personal_adapter():
    from powerlit_mcp.team import verified

    payload = {
        "items": [],
        "receipt": "b" * 24,
        "credit": "synthetic",
        "utc": "2026-12-21T12:00:00+00:00",
        "case": "pl-03",
        "lookup": "price",
        "translated": True,
        "suggestions": ["碳价"],
    }
    result = verified(payload, "search", {"limit": 8, "task": "t_" + "f" * 32})
    assert result["lookup"] == "price" and result["suggestions"] == ["碳价"]
    with pytest.raises(ValueError):
        verified(
            payload | {"suggestions": ["bad"] * 4}, "search", {"limit": 8, "task": "t_" + "f" * 32}
        )
