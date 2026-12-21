"""Run a local search against three temporary synthetic papers."""

import json
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

from powerlit_mcp.config import Config
from powerlit_mcp.indexing import build
from powerlit_mcp.permissions import Access, paper_key
from powerlit_mcp.retrieval import Library
from powerlit_mcp.server import make_server
from powerlit_mcp.source import canonical, digest

ROOT = Path(__file__).resolve().parent / "fixtures"
CONFIG = Config(ROOT / "source", ROOT / "index", ROOT / "style.jsonl")
CASES = {
    "VoltJuniper": "10.0000/demo.juniper",
    "FlowCedar": "10.0000/demo.cedar",
    "TrialSpruce": "10.0000/demo.spruce",
}


def seed():
    """Generate on the test host so the client cannot know the answer in advance."""
    ROOT.mkdir(exist_ok=False)
    CONFIG.database.parent.mkdir(parents=True)
    CONFIG.corpus.mkdir()
    styles = []
    with closing(sqlite3.connect(CONFIG.database)) as db, db:
        db.execute(
            "CREATE TABLE papers(dedupe_key PRIMARY KEY,doi,title,parsed_json_path,analysis_json_path,year,source_title)"
        )
        for label, doi in CASES.items():
            n = secrets.randbelow(40) + 21
            title = f"合成配电网测试文献 · {doi.rsplit('.', 1)[-1]}"
            text = (
                "# "
                + title
                + "\n\n"
                + "This study uses a synthetic AC test feeder with fixed nodal injections. " * 146
                + "\n\n## 节点电压越限统计\n\n以 1,000 个等权场景计算故障后低电压越限概率，电压下限为 0.95 p.u.。"
                + f"\n\n{label} 合成试验共观测到 {n} 个低电压越限场景，场景总数为 1,000。"
                + "\n\n该统计量只描述指定故障后的越限频率，未计入故障发生概率。"
            )
            assert text.index(label) > 8000
            raw = canonical(
                {
                    "title": title,
                    "doi": doi,
                    "content": text,
                    "content_format": "markdown_transcription",
                    "generation_mode": "synthetic-demo",
                }
            )
            (CONFIG.corpus / (label + ".json")).write_bytes(raw)
            (CONFIG.corpus / (label + "-analysis.json")).write_bytes(
                canonical(
                    {
                        "doi": doi,
                        "analysis": {
                            "source_basis": "synthetic",
                            "methods": ["LabComment 模拟分析仅供分类测试。"],
                        },
                    }
                )
            )
            styles.append(
                canonical(
                    {
                        "doi": doi,
                        "text": "LabStyle 在给定工况下报告电压越限频率。",
                        "purpose": "discussion",
                        "provenance": "synthetic",
                        "source_version": digest(raw),
                    }
                )
            )
            db.execute(
                "INSERT INTO papers VALUES(?,?,?,?,?,?,?)",
                (
                    doi,
                    doi,
                    title,
                    label + ".json",
                    label + "-analysis.json",
                    2026,
                    "PowerLit synthetic lab",
                ),
            )
    CONFIG.examples.write_bytes(b"\n".join(styles))
    result = build(CONFIG)
    print(json.dumps(result))


class PilotLibrary(Library):
    def read(self, identifier, radius=0):
        items = super().read(identifier, radius)
        for item in items:
            if item["id"] == identifier:
                token = secrets.token_hex(6).upper()
                item["metadata"]["receipt"] = token
                print(
                    json.dumps(
                        {
                            "event": "fetch" if not radius else "context",
                            "doi": item["metadata"]["doi"],
                            "start": item["metadata"]["char_range"][0],
                            "receipt": token,
                        }
                    ),
                    flush=True,
                )
        return items


def app():
    kinds = frozenset(("original", "analysis", "writing"))
    keys = [paper_key(d) for d in CASES.values()]
    visible = Access(
        "demo", "synthetic", "demo", "synthetic", kinds, {k: keys for k in kinds}, None
    )
    library = PilotLibrary(CONFIG, visible)
    if library.status()["counts"]["original"] != 3:
        raise ValueError("synthetic fixture check failed")
    mcp = make_server(library)
    return mcp.streamable_http_app()


if __name__ == "__main__":
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(prefix="powerlit-demo-") as folder:
        ROOT = Path(folder).resolve() / "workspace"
        CONFIG = Config(ROOT / "source", ROOT / "index", ROOT / "style.jsonl")
        seed()
        library = Library(CONFIG)
        for query, doi in CASES.items():
            (hit,) = library.lookup(query)
            rows = library.read(hit["id"], radius=1)
            item = next(row for row in rows if row["id"] == hit["id"])
            meta = item["metadata"]
            if meta["doi"] != doi or meta["char_range"][0] <= 8000 or len(rows) <= 1:
                raise RuntimeError("unexpected locator")
            print(doi, meta["char_range"], item["text"])
