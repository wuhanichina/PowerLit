"""Exercise the local synthetic-only profile without any remote requests."""

import importlib.util
from pathlib import Path

import pytest

from powerlit_mcp.config import Config
from powerlit_mcp.retrieval import Library


def test_synthetic_pilot_isolated(tmp_path):
    path = Path(__file__).resolve().parents[1] / "examples/synthetic_library.py"
    spec = importlib.util.spec_from_file_location("pilot", path)
    pilot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pilot)
    root = tmp_path / "lab"
    pilot.ROOT = root
    pilot.CONFIG = Config(root / "source", root / "index", root / "style.jsonl")
    pilot.seed()
    assert pilot.app()
    with pytest.raises(FileExistsError):
        pilot.seed()
    lib = pilot.PilotLibrary(pilot.CONFIG)
    assert lib.status()["counts"]["original"] == 3
    for query, doi in pilot.CASES.items():
        (hit,) = lib.lookup(query)
        (first,) = lib.read(hit["id"])
        (second,) = lib.read(hit["id"])
        assert first["metadata"]["doi"] == doi
        assert first["metadata"]["char_range"][0] > 8000
        assert first["metadata"]["receipt"] != second["metadata"]["receipt"]
        assert first["text"] == second["text"]
    assert not lib.lookup("LabStyle") and not lib.lookup("LabComment")
    assert len(lib.lookup("LabStyle", "writing")) == 3
    assert len(lib.lookup("LabComment", "analysis")) == 3
    assert not Library(pilot.CONFIG).read(hit["id"])[0]["metadata"].get("receipt")
