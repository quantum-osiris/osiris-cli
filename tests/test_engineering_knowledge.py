"""Verified engineering findings use the existing retrieval ledger and are retrievable."""

import pytest

from osiris_cli import engineering_knowledge as ek
from osiris_cli.retrieval.evidence import RetrievalLedger


def evidence(run_id="eng-0123456789ab"):
    return {
        "schema": "osiris.engineering-run/v1", "run_id": run_id,
        "objective": "Fix the signed-envelope node identity mismatch in task_protocol",
        "workspace": "/tmp/ws", "target": "osiris_cli/orchestration/task_protocol.py",
        "original_sha256": "a" * 64, "post_image_sha256": "b" * 64, "diff_sha256": "c" * 64,
        "state": "VERIFIED", "test": {"post": {"exit_code": 0}},
        "attempts": [{"attempt": 1, "result": "REJECTED", "code": "BAD_PATCH"},
                     {"attempt": 2, "result": "VERIFIED"}],
    }


def test_verified_finding_is_chained_and_retrievable(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    result = ek.record(evidence(), finding="The envelope node id must equal the body node id",
                       limitations=["local model proposal"])
    assert len(result["row_hash"]) == 64
    ledger = RetrievalLedger(str(tmp_path / "retrieval" / "ledger.jsonl"))
    ok, message = ledger.verify()
    assert ok is True and "chain intact" in message
    found = ek.retrieve("node identity task_protocol")
    assert found and found[0]["finding"].startswith("The envelope node id")
    assert found[0]["trust_state"] == "VERIFIED_ENGINEERING_FINDING"
    assert found[0]["learning_eligible"] is False
    assert found[0]["model_weight_update"] is False
    assert found[0]["failed_hypotheses"][0]["code"] == "BAD_PATCH"
    text = ek.context_for("node identity task_protocol")
    assert "Verified prior engineering findings" in text and "evidence_row=" in text


def test_unverified_runs_cannot_be_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    bad = evidence()
    bad["state"] = "BLOCKED"
    with pytest.raises(ValueError):
        ek.record(bad, finding="not verified")


def test_a_corrected_finding_supersedes_the_earlier_row(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    first = ek.record(evidence(), finding="node identity binding")
    second = ek.record(evidence(), finding="node identity binding corrected",
                       supersedes=first["row_hash"])
    found = ek.retrieve("node identity binding")
    assert [item["ledger_row_hash"] for item in found] == [second["row_hash"]]
    ok, _ = RetrievalLedger(str(tmp_path / "retrieval" / "ledger.jsonl")).verify()
    assert ok is True


def test_retrieval_does_not_match_unrelated_queries(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    ek.record(evidence(), finding="node identity binding")
    assert ek.retrieve("quantum error correction surface code") == []
