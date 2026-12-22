"""Public publisher migration and byline lookup on two synthetic checkpoints."""

import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from powerlit_mcp.catalog import bylines, drive, prepare
from powerlit_mcp.source import canonical


def test_byline_migration_preserves_cached_text(tmp_path):
    source = tmp_path / "source"
    library = source / "literature"
    target = tmp_path / "publish"
    for folder in [library / "metadata", library / "json"]:
        folder.mkdir(parents=True)
    db = library / "metadata" / "papers.db"
    doc = library / "json" / "sample.json"
    doc.write_bytes(canonical({"title": "Example", "content": "## Results\n\nDemo"}))
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("""CREATE TABLE papers(
            dedupe_key PRIMARY KEY,title,authors_json,source_title,year,doi,parsed_json_path,
            local_pdf_path,analysis_json_path,paper_card_json_path)""")
        c.execute(
            """INSERT INTO papers VALUES(
            'sample','Example',?,'Example publication',2026,'','literature/json/sample.json',
            NULL,NULL,NULL)""",
            (json.dumps([{"literal": "作者甲"}, {"given": "B", "family": "Jones"}]),),
        )

    def checkpoint(name):
        folder = tmp_path / name
        folder.mkdir()
        local = drive.local_inventory(source)
        remote = [{**r, "id": str(n)} for n, r in enumerate(local)]
        drive.bootstrap(source, folder, "mock", local, remote)
        saved = json.loads((folder / "baseline.json").read_bytes())
        snapshot = folder / "backups" / (saved["files"][prepare.DB][1] + ".db")
        return folder, snapshot

    def first_object(state):
        entry = next(iter(state["catalog"].values()))
        return json.loads((target / "objects" / entry["object"]).read_bytes())

    start, _ = checkpoint("one")
    with patch.object(prepare, "normalize_people", return_value=", "):
        original = prepare.project(library, start, target)
    before = first_object(original)
    assert before["authors"] == ", "
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("create table other_data(v)")

    next_dir, snapshot = checkpoint("two")
    migrated = prepare.project(library, next_dir, target)
    preserved = first_object(migrated)
    assert before == preserved
    output = tmp_path / "names.db"
    bylines.build(snapshot, target / "projection.json", output)
    assert (
        bylines.display({**preserved, "venue": preserved["source_title"]}, output)
        == "作者甲, B Jones"
    )
    with closing(sqlite3.connect(db)) as c, c:
        c.execute(
            "update papers set authors_json=?",
            (json.dumps([{"literal": "作者乙"}, {"family": "Jones"}]),),
        )
    third, _ = checkpoint("three")
    fresh = first_object(prepare.project(library, third, target))
    assert fresh["version"] == before["version"]
    assert fresh["authors"] == "作者乙, Jones"
    assert bylines.display(fresh, output) == fresh["authors"]
    with pytest.raises(ValueError, match="snapshot changed"):
        bylines.build(snapshot, target / "projection.json", tmp_path / "unverified.db")
    assert not (tmp_path / "unverified.db").exists()
