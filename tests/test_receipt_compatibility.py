"""ACT-08 compatibility: historical receipt preimages, canonical JSON, grants, chain verify.

The golden hash freezes the exact exec-canon-1 body of a task receipt. If a future change
alters a key, a default or an evidence class, this test fails before any ledger is written.
"""

import hashlib
import json

import pytest

from osiris_cli import grants
from osiris_cli.exec_kernel import canon
from osiris_cli.task_receipts import TaskReceiptLedger, build_transition_body

GOLDEN_RECEIPT_SHA256 = "ce186f90e8844959223862dbe6ad6f00f03c438ec3b4c20a9465a6872f8e714c"


def fixed_body(receipt_id="trcpt-0000000000000000"):
    return build_transition_body(
        graph_id="graph-0123456789ab", node_id="node-1",
        state_before="AUTHORIZED", state_after="EXECUTING",
        actor_role="orchestrator", actor_origin="system",
        action_digest="a" * 64, reason="fixture",
        evidence_class="COMPUTED", hardware=False,
        recorded_ms=1700000000000, receipt_id=receipt_id,
    )


def test_the_historical_receipt_preimage_is_unchanged():
    encoded = canon(fixed_body())
    assert hashlib.sha256(encoded.encode("utf-8")).hexdigest() == GOLDEN_RECEIPT_SHA256
    body = json.loads(encoded)
    assert body["kind"] == "task-receipt" and body["receipt_version"] == "1.0"
    assert body["hardware"] is False and body["evidence_class"] == "COMPUTED"
    assert body["refs"] == {
        "artifact_sha256": None,
        "authorization_ledger_hash": None,
        "exec_journal_hash": None,
        "genome_ledger_hash": None,
        "operational_journal_hash": None,
    }


def test_canonical_json_matches_rfc8785_and_rejects_floats():
    rfc8785 = pytest.importorskip("rfc8785")
    payload = {"b": [1, 2, True, None], "a": "é"}
    assert canon(payload) == rfc8785.dumps(payload).decode("utf-8")
    with pytest.raises(ValueError):
        canon({"x": 1.5})


def test_the_task_receipt_chain_verifies_and_detects_tampering(tmp_path):
    path = tmp_path / "receipts.jsonl"
    ledger = TaskReceiptLedger(path)
    ledger.append(fixed_body("trcpt-0000000000000001"))
    ledger.append(fixed_body("trcpt-0000000000000002"))
    ok, count, error = ledger.verify()
    assert (ok, count, error) == (True, 2, "")
    rows = path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(rows[0])
    tampered["body"]["reason"] = "edited after the fact"
    rows[0] = json.dumps(tampered, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    ok, count, error = ledger.verify()
    assert ok is False and count >= 0 and error


def test_a_malformed_grant_is_refused_before_signature_check():
    grant, why = grants.parse_grant(b"{}")
    assert grant is None and "lacks" in why
    grant, why = grants.parse_grant(b"not json")
    assert grant is None and "not JSON" in why
    grant, why = grants.parse_grant(json.dumps({
        "payload_digest": "a" * 64, "scope": "apply", "signed_at": "2026-12-12T00:00:00Z",
        "expires_s": 900,
    }).encode("utf-8"))
    assert grant is not None and why == "well formed"
    # Shape only: a well-formed grant is not an authorization until a signature verifies.
    assert "payload_digest" in grant
