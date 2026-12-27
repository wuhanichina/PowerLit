"""Exercise the public distribution from a synthetic checkpoint to an offline read."""

import json
import sqlite3
import time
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
             doi,parsed_json_path,local_pdf_path,analysis_json_path,paper_card_json_path,volume,issue)""")
        c.execute("""insert into papers values('unit', 'Tests', '["Researcher"]', 'Demo', 2024,
             '10.0000/meter', 'literature/json/meter.json',null,null,null,'40','02')""")
    local = drive.local_inventory(source)
    remote = [{**row, "id": str(n)} for n, row in enumerate(local)]
    drive.bootstrap(source, checkpoint, "unit", local, remote)
    # A transiently unavailable file must not leave a metadata-only projection
    # that an unchanged checkpoint would then keep using.
    hidden = paper.rename(root / "json" / "moved.tmp")
    with pytest.raises(FileNotFoundError):
        prepare.project(root, checkpoint, state)
    assert not (state / "projection.json").exists()
    hidden.rename(paper)
    confirmed = prepare.project(root, checkpoint, state)
    assert next(iter(confirmed["catalog"].values()))["availability"] == "ready"
    from unittest.mock import patch

    # With a stable publication marker the local object cache must still heal.
    original = state / "objects" / next(iter(confirmed["catalog"].values()))["object"]
    saved = original.read_bytes()
    manifest = (state / "projection.json").read_bytes()
    original.unlink()
    hidden = paper.rename(root / "json" / "moved.tmp")
    with pytest.raises(FileNotFoundError):
        prepare.project(root, checkpoint, state)
    assert (state / "projection.json").read_bytes() == manifest
    hidden.rename(paper)
    assert prepare.project(root, checkpoint, state) == confirmed
    assert original.read_bytes() == saved
    with patch.object(prepare, "rows", side_effect=AssertionError("unnecessary rebuild")):
        assert prepare.project(root, checkpoint, state) == confirmed

    record = list(next(prepare.rows(root / "metadata" / "papers.db", include_issue=True)))
    for idx, field, bad in [
        (-1, "issue", "1" * 129),
        (-2, "volume", "1" * 129),
        (-1, "issue", "2" + chr(8203) + "3"),
    ]:
        invalid = record.copy()
        invalid[idx] = bad
        folder = tmp_path / ("bad-" + field + str(len(bad)))
        with patch.object(prepare, "rows", return_value=[invalid]):
            result = prepare.project(root, checkpoint, folder)
        pid, entry = next(iter(result["catalog"].items()))
        assert result["issue_warnings"]["invalid_" + field] == 1
        assert result["issue_warnings"]["examples"] == [{"field": field, "paper_id": pid}]
        data = (folder / "objects" / entry["object"]).read_bytes()
        assert field not in json.loads(data)
        assert json.loads(data)["availability"] == "ready"
        with closing(ingest.dbopen(folder)) as db, db:
            assert ingest.insert(db, data) == pid
    # Simulate a pre-upgrade projection of the same immutable snapshot.
    legacy = {**confirmed, "catalog": {}}
    legacy.pop("schema")
    (state / "projection.json").write_bytes(canonical(legacy))
    assert prepare.project(root, checkpoint, state) == confirmed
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
            "read": True,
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
    stats = json.loads(
        api.handle(
            {
                **who,
                "operation": "select",
                "tool": "catalog.search",
                "field": "issue_phrase",
                "journal": "demo",
                "volume": "40",
                "issue": "2",
                "query": "储能",
            },
            owner,
            lambda _: None,
        )
    )
    assert stats["counts"]["matched"] == 1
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


def test_relay_upgrade_and_manual_batch(tmp_path, monkeypatch):
    watch = {
        "status": "ok",
        "commit": True,
        "pending_database": False,
        "db_sha256": "same",
        "last_published": "same",
    }
    (tmp_path / "latest.json").write_bytes(canonical(watch))
    (tmp_path / "latest-relay.json").write_bytes(
        canonical(
            {
                "ok": True,
                "remote_checked": time.time(),
                "drive_checkpoint": "same",
                "drive_changed": "same",
            }
        )
    )
    old = {"seq": 1, "head": "a" * 64, "objects": {}}
    catalog = {}
    cache = tmp_path / "objects"
    cache.mkdir()
    for i in range(501):
        pid = digest(str(i).encode())
        doc = {
            "paper_id": pid,
            "title": "demo",
            "source_title": "Demo",
            "authors": "",
            "year": 2020,
            "version": "",
            "doi": "",
            "availability": "metadata_only",
            "content": "",
        }
        old["objects"][pid] = digest(canonical(doc))
        data = canonical(doc | {"volume": "5", "issue": "1"})
        key = digest(data)
        (cache / key).write_bytes(data)
        catalog[pid] = {"object": key}
    (tmp_path / "ack.json").write_bytes(canonical(old))
    monkeypatch.setattr(relay, "project", lambda *_: {"catalog": catalog})
    with pytest.raises(ValueError, match="review_large_update"):
        relay.cycle(tmp_path, tmp_path, tmp_path, None, None)
    target = {pid: r["object"] for pid, r in catalog.items()}
    batch = publish.frame(tmp_path, target, old)
    with closing(ingest.dbopen(tmp_path)) as db:
        db.execute("UPDATE publication SET seq=1,head=?", (old["head"],))
        db.commit()
        ingest.publish(db, batch, [tmp_path / "packs" / key for key in batch["packs"]])
        assert db.execute("SELECT count(*) FROM paper_issues WHERE volume='5'").fetchone()[0] == 501


def test_legacy_rollback(tmp_path):
    with closing(sqlite3.connect(tmp_path / "library.sqlite")) as db, db:
        db.execute(
            "CREATE TABLE papers(pid TEXT UNIQUE,version,availability,title,authors,venue,year,doi,object,packed)"
        )
        sql = "INSERT INTO papers VALUES(?, '', 'metadata_only', '', '', 'Demo',2025,'','',NULL)"
        db.execute(sql, ("first",))
    for _ in range(2):
        with closing(ingest.dbopen(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM paper_issues").fetchone()[0] == 1
    with closing(sqlite3.connect(tmp_path / "library.sqlite")) as db, db:
        db.execute("DELETE FROM papers")
        db.execute(sql, ("legacy",))
        assert db.execute("SELECT pid FROM paper_issues").fetchall() == [("legacy",)]
