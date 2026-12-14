"""Runtime interface: Terminal-facing status, intake, authorization and diagnostics."""

import json

import pytest

from osiris_cli import runtime_interface as ri


def test_snapshot_is_versioned_and_read_only_without_state(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    data = ri.snapshot()
    assert data["schema"] == ri.SCHEMA
    assert data["console"]["available"] is True
    assert data["nodes"] == [] and data["models"] == []
    assert data["diagnostics"]["ledger"]["ok"] is True


def test_authorization_request_requires_the_operator(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    request = ri.authorization_request("fix it", workspace=str(tmp_path), target="a.py",
                                       test=["python", "-m", "pytest", "-q"])
    assert request["requires_operator"] is True
    assert request["request_id"].startswith("auth-")
    assert request["scope"]["target"] == "a.py"


def test_intake_and_knowledge_are_exposed(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    plan = ri.engineering_intake(
        "Fix the off-by-one defect in the Python module osiris_cli/engineering_cli.py and run pytest",
        workspace=str(tmp_path))
    assert plan["epic"]["stories"]
    assert ri.knowledge("node identity") == []


def test_task_evidence_and_cancel(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    run_id = "eng-0123456789ab"
    directory = tmp_path / "engineering" / run_id
    directory.mkdir(parents=True)
    (directory / "evidence.json").write_text(json.dumps({"run_id": run_id, "state": "VERIFIED"}) + "\n")
    assert ri.task_evidence(run_id)["state"] == "VERIFIED"
    assert ri.task_status(run_id)["state"] == "VERIFIED"
    assert ri.cancel(run_id, "test")["state"] == "CANCELLED"
    with pytest.raises(Exception):
        ri.task_evidence("eng-ffffffffffff")
