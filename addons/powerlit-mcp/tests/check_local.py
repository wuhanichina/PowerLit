import json
import sqlite3
from contextlib import closing

import pytest

from powerlit_mcp.chunker import WINDOW
from powerlit_mcp.config import Config
from powerlit_mcp.indexing import build, reader
from powerlit_mcp.retrieval import Library
from powerlit_mcp.source import PowerLitSourceReader, digest, relative_key

DOI = "10.0000/unit.grid"
TITLE = "PublicTitleMarker"
TEXT = (
    "# Introduction\n\nProbabilistic power flow\n\n"
    + "a " * (WINDOW // 2 - 2)
    + "BoundaryProbe "
    + "b " * 4000
    + "\n\n## 运行约束\n\n联络线有功潮流增加。\n\n"
    + "受端无功备用不足时，母线电压下降。 ZonalTailProbe\n\n增加动态无功补偿。"
)
HIT = "ZonalTailProbe"


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")


@pytest.fixture
def cfg(tmp_path):
    root = tmp_path / "literature"
    (root / "metadata").mkdir(parents=True)
    corpus = root / "json"
    corpus.mkdir()
    write(
        corpus / "paper.json",
        {
            "doi": DOI,
            "content": TEXT,
            "title": TITLE,
            "page_count": 12,
            "content_format": "markdown_transcription",
            "pages": [{"page": 2, "text": "联络线有功潮流增加。"}],
        },
    )
    write(
        corpus / "paper-analysis.json",
        {
            "doi": DOI,
            "analysis": {"key_findings": ["AIOnlyHypothesis"]},
            "source_text_excerpt": "PrivateExcerpt",
        },
    )
    write(
        corpus / "paper-card.json",
        {
            "record": {"doi": DOI},
            "card_version": 1,
            "artifact_paths": {"pdf": "private"},
            "analysis": {"methods": ["CardOnlyMethod"]},
        },
    )
    write(corpus / "unregistered.json", {"doi": DOI, "content": "DoNotPublish"})
    write(corpus / "legacy.json", {"title": "Legacy", "content": "NoDoiMarker and some text"})
    with closing(sqlite3.connect(root / "metadata/papers.db")) as c, c:
        c.execute("""CREATE TABLE papers(dedupe_key TEXT,title TEXT,doi TEXT,parsed_json_path TEXT,
           analysis_json_path TEXT,paper_card_json_path TEXT,source_title TEXT,year INTEGER,authors_json TEXT)""")
        c.execute(
            "INSERT INTO papers VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "doi:" + DOI,
                TITLE,
                DOI.upper(),
                "/old/literature/json/PAPER.json",
                r"C:\Example\literature\json\paper-analysis.json",
                "paper-card.json",
                "IEEE Demo",
                2023,
                "[]",
            ),
        )
        c.execute(
            "INSERT INTO papers VALUES(?,?,?,?,?,?,?,?,?)",
            ("title:legacy:2021", "Legacy", None, "legacy.json", None, None, "Legacy", 2021, "[]"),
        )
    ex = tmp_path / "writing.jsonl"
    write(
        ex,
        {
            "doi": DOI,
            "text": "StyleOnlyMarker",
            "purpose": "discussion",
            "provenance": "synthetic",
            "source_version": digest((corpus / "paper.json").read_bytes()),
        },
    )
    return Config(root, tmp_path / "index", ex)


@pytest.fixture
def lib(cfg):
    build(cfg)
    return Library(cfg)


def fingerprint(root):
    return {
        p.relative_to(root): (digest(p.read_bytes()), p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    }


def test_scan_and_build_leave_source_intact(cfg):
    before = fingerprint(cfg.library)
    stats = PowerLitSourceReader(cfg).scan()
    assert not cfg.state.exists()
    assert stats["counts"]["unregistered_json"] == 1 and not stats["issues"]
    summary = build(cfg)
    assert summary["counts"]["original"] == 2
    assert fingerprint(cfg.library) == before
    with reader(cfg) as (c, _), pytest.raises(sqlite3.OperationalError):
        c.execute("DELETE FROM chunks")


def test_tail_chinese_and_context(lib):
    result = lib.lookup(HIT.lower())[0]
    meta = result["metadata"]
    assert meta["char_range"][0] > 8000 and meta["page"] is None
    assert result["text"] == TEXT[slice(*meta["char_range"])]
    assert meta["section"] == "运行约束" and meta["doi"] == DOI
    assert lib.lookup("电压") == lib.lookup("无功备用不足") == [result]
    assert lib.lookup("probabilistic power flow")
    assert lib.lookup("BoundaryProbe")
    assert lib.read(result["id"]) == [result]
    window = lib.read(result["id"], 1)
    assert len(window) == 3 and window[0]["metadata"]["page"] == 2
    assert len({x["metadata"]["version"] for x in window}) == 1
    assert not lib.lookup("ZonalTailProbe", year_to=2022)
    assert lib.lookup(HIT, doi=DOI, venue="IEEE Demo", section="约束", year_from=2023, year_to=2023)
    assert not lib.lookup(HIT, venue="Legacy")
    assert not lib.lookup("DoNotPublish")


def test_title_doi_and_no_doi(lib):
    assert lib.lookup(TITLE, include_titles=True)
    assert not lib.lookup(TITLE)
    assert lib.lookup("https://doi.org/" + DOI)
    info = lib.paper(DOI.upper())
    assert info["year"] == 2023 and len(info["materials"]) == 4
    assert lib.read(info["materials"][0]["first_id"])
    h = lib.lookup("NoDoiMarker")[0]
    assert h["metadata"]["doi"] is None
    assert lib.paper(h["metadata"]["paper_id"])["title"] == "Legacy"
    with pytest.raises(ValueError):
        lib.paper("")


def test_separate_artifacts(lib):
    for q, kind in [
        ("AIOnlyHypothesis", "analysis"),
        ("CardOnlyMethod", "analysis"),
        ("StyleOnlyMarker", "writing"),
    ]:
        assert not lib.lookup(q)
        item = lib.lookup(q, kind)[0]
        assert item["metadata"]["kind"] == kind
        assert "private" not in str(item).lower()
        with pytest.raises(ValueError):
            lib.read(item["id"])
    assert not lib.lookup("PrivateExcerpt", "analysis")
    assert not lib.lookup("CardOnlyMethod", "writing")


def test_incomplete_file_fails_closed_and_retains_previous(lib, cfg):
    old = lib.status()
    p = cfg.corpus / "paper.json"
    p.write_text('{"content":', encoding="utf8")
    with pytest.raises(ValueError, match="not published"):
        build(cfg)
    assert lib.status() == old and lib.lookup(HIT)
    write(p, {"doi": "10.0000/wrong", "content": "BadTitle"})
    source = PowerLitSourceReader(cfg)
    assert source.scan()["issues"]["original_doi_mismatch"] == 1
    assert source.details[0]["registered_doi"] == DOI
    build(cfg, allow_skips=True)
    assert not lib.lookup(HIT) and not lib.lookup("BadTitle")


def test_new_generation_no_stale_id(lib, cfg):
    old = lib.lookup(HIT)[0]
    with reader(cfg) as (conn, prior):
        write(cfg.corpus / "paper.json", {"doi": DOI, "content": "NewVersion"})
        built = build(cfg, allow_skips=True)
        assert built["issues"] == {"stale_example": 1}
        assert conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == prior["chunks"]
    assert lib.lookup("NewVersion") and not lib.lookup(HIT)
    assert not lib.lookup("StyleOnlyMarker", "writing")
    with pytest.raises(ValueError):
        lib.read(old["id"])


@pytest.mark.parametrize(
    "unsafe", ["../../a.json", "/etc/passwd", r"C:\outside\evil.json", "json/x/../a"]
)
def test_paths(unsafe):
    with pytest.raises(ValueError):
        relative_key(unsafe)


def test_limits_and_isolation(lib, cfg):
    with pytest.raises(ValueError):
        Config(cfg.library, cfg.library / "state")
    for term in ["", "a", "x" * 129, "\0x", "***"]:
        with pytest.raises(ValueError):
            lib.lookup(term)
    with pytest.raises(ValueError):
        lib.lookup("foo", kind="bad")
    with pytest.raises(ValueError):
        lib.lookup("foo", limit=1000)
    with pytest.raises(ValueError):
        lib.read(lib.lookup(HIT)[0]["id"], radius=4)
    assert not lib.lookup('foo" OR "ZonalTailProbe')
    assert not lib.lookup(HIT, section="%' OR 1=1 --")
    assert str(cfg.library) not in str(lib.status())
