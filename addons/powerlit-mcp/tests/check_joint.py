"""Verify project-specific access, pinned generations and evidence boundaries on synthetic data."""

import json

import pytest
from check_reusable import connect, create

from powerlit_mcp.review import Review


def test_identity_expiration_and_policy(tmp_path):
    root, _, _ = create(tmp_path, "access")
    svc = Review(root)
    ctx = connect(root)
    header = ctx.request_context.request.headers["authorization"]
    path = root / "grants.json"
    grants = json.loads(path.read_bytes())
    assert svc.identity(header) == ("reader1", grants["reader1"]["grant_id"])
    for field, wrong in [
        ("expires", 0),
        ("project", "wrong"),
        ("version", "stale"),
        ("resource", "wrong"),
        ("enabled", False),
        ("generation", "stale"),
        ("scope", "wrong"),
        ("case", "different"),
        ("doi", "10.0000/unrelated"),
    ]:
        path.write_text(
            json.dumps({"reader1": {**grants["reader1"], field: wrong}}), encoding="utf8"
        )
        assert svc.identity(header) is None, field
    path.write_text("bad json", encoding="utf8")
    assert svc.identity(header) is None


def test_does_not_read_other_generations(tmp_path):
    root, _, plan = create(tmp_path, "pin")
    svc = Review(root)
    svc.guard(plan.doi, plan.version)
    for doi, version in [(plan.doi, "0" * 64), ("10.0000/other", plan.version)]:
        with pytest.raises(ValueError):
            svc.guard(doi, version)
    for marker in [root / "index" / "CURRENT", root / "pinned"]:
        marker.write_text("b" * 32, encoding="ascii")
        with pytest.raises(ValueError):
            svc.guard(plan.doi, plan.version)
        marker.write_text(svc.generation, encoding="ascii")
    (root / "plan.json").write_text(
        plan.model_copy(update={"project": "changed"}).model_dump_json(), encoding="utf8"
    )
    with pytest.raises(ValueError):
        svc.guard(plan.doi, plan.version)


def test_reference_exclusion_and_evidence_replay(tmp_path):
    root, _, plan = create(tmp_path, "sections", offset=4)
    svc = Review(root)
    assert svc.candidates("Wind and solar", "References", 10) == []
    assert svc.candidates("Wind and solar", "Intro", 1) == [svc.prefix + "7"]
    assert svc.candidates("Output", "Captions", 20) == [svc.prefix + "9"]
    assert svc.candidates("Output", "Case", 20) == [svc.prefix + "9", svc.prefix + "10"]
    assert svc.candidates("Synthetic", "", 1) == [svc.prefix + "5"]
    (root / "plan.json").write_text(
        plan.model_copy(update={"version": "0" * 64}).model_dump_json(), encoding="utf8"
    )
    with pytest.raises(ValueError, match="edition mismatch"):
        Review(root)
