"""Exercise the public distribution from a synthetic checkpoint to an offline read."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from powerlit_mcp.catalog import drive, ingest, prepare, publish, relay
from powerlit_mcp.catalog.reader import Catalog, Problem
from powerlit_mcp.catalog.util import destination, exclusive
from powerlit_mcp.source import canonical, digest


def test_checkpoint_to_original(tmp_path):
    source = tmp_path / "source"
    root = source / "literature"
    checkpoint = tmp_path / "checkpoint"
    state = tmp_path / "publisher"
    replica = tmp_path / "replica"
    for folder in [root / "metadata", root / "json", checkpoint, replica]:
        folder.mkdir(parents=True)
    paper = root / "json" / "meter.json"
    paper.write_bytes(
        canonical(
            {"doi": "10.0000/meter", "content": "## Results\n\nSynthetic demand 储能 verified"}
        )
    )
    with closing(sqlite3.connect(root / "metadata" / "papers.db")) as c, c:
        c.execute("""create table papers(dedupe_key primary key,title,authors_json,source_title,year,
             doi,parsed_json_path,local_pdf_path,analysis_json_path,paper_card_json_path)""")
        c.execute("""insert into papers values('unit', 'Tests', '["Researcher"]', 'Demo', 2024,
             '10.0000/meter', 'literature/json/meter.json',null,null,null)""")
    local = drive.local_inventory(source)
    remote = [{**row, "id": str(n)} for n, row in enumerate(local)]
    drive.bootstrap(source, checkpoint, "unit", local, remote)
    confirmed = prepare.project(root, checkpoint, state)
    obj = {key: v["object"] for key, v in confirmed["catalog"].items()}
    batch = publish.frame(state, obj, {"seq": 0, "head": "", "objects": {}})
    with closing(ingest.dbopen(replica)) as db:
        result = ingest.publish(db, batch, [state / "packs" / h for h in batch["packs"]])
    rules = tmp_path / "rights.json"
    rules.write_bytes(canonical({"grants": {}, "withdrawn": []}))
    api = Catalog(replica / "library.sqlite", None, rules)

    def owner(_):
        return {
            "ok": True,
            "mode": "all",
            "scope_rev": "one",
            "principal_role": "owner",
            "allow": True,
            "expires_at": 0,
        }

    who = {"subject": "u_" + "3" * 32, "v": 2, "project": "", "agent": "", "task": ""}
    answer = json.loads(
        api.handle(
            {
                **who,
                "operation": "select",
                "tool": "catalog.search",
                "field": "fulltext",
                "query": "储能",
            },
            owner,
            lambda _: None,
        )
    )
    (item,) = answer["items"]
    assert answer["generation"] == result["generation"]
    assert item["version"] == digest(paper.read_bytes())
    assert item["capabilities"] == {"read": True, "grant_read": False, "grant_agent": False}
    assert "text" not in item
    request = {
        **who,
        "operation": "read",
        "tool": "fetch",
        "part": 2,
        "paper_id": item["paper_id"],
        "version": item["version"],
    }
    text = json.loads(api.handle(request, owner, lambda _: None))["items"][0]
    assert text["text"] == "Synthetic demand 储能 verified"
    assert text["text_sha256"] == digest(text["text"].encode())
    with pytest.raises(Problem):
        api.handle(request | {"version": "c" * 64}, owner, lambda _: None)
    paper.write_bytes(canonical({"doi": "10.0000/meter", "content": "unconfirmed change"}))
    with pytest.raises(ValueError, match="not yet confirmed"):
        prepare.project(root, checkpoint, tmp_path / "new")


def test_endpoints_and_separation(tmp_path):
    assert destination("u@archive.example.org") == "u@archive.example.org"
    for bad in ("", "user@", "-F other", "archive.example.org/path", "name@host:port", "x\n"):
        with pytest.raises(ValueError):
            destination(bad)
    assert not drive.valid_path("literature/json/../journal.json")
    with pytest.raises(ValueError, match="separate_state_required"):
        drive.task(tmp_path, tmp_path / "inside", "example", "folder", "rclone", init=True)
    with pytest.raises(ValueError):
        prepare.project(tmp_path, tmp_path / "inside", tmp_path / "out")
    with (
        exclusive(tmp_path / "test.lock"),
        pytest.raises(OSError),
        exclusive(tmp_path / "test.lock"),
    ):
        pytest.fail("overlapping lock")


def test_relay_requires_successful_checkpoint(tmp_path):
    (tmp_path / "latest.json").write_bytes(canonical({"status": "held"}))
    with pytest.raises(ValueError, match="drive_held"):
        relay.cycle(tmp_path, tmp_path, tmp_path, Path("unused"), "unused")
