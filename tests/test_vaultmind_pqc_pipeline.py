"""Tests for OSIRIS x VaultMind PQC Edge Logging & Consequence Assurance Pipeline."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from osiris_cli.pqc_enclave import PQCEnclaveGate
from osiris_cli.vaultmind_gate import (
    BELL_GOLDEN_VECTOR,
    ConsequenceAssurancePipeline,
    ConsequenceGovernanceError,
    ConsequenceRequest,
    GENESIS_PREV_HASH,
    IdempotencyConflictError,
    KeyStorageAttestation,
    LedgerTruncationError,
    VaultMindConsequenceAuthority,
    VaultMindPolicy,
    reproduce_bell_golden_vector,
    verify_ledger_chain,
)


def test_bell_golden_vector_reproduction_and_five_stage_ledger(tmp_path: Path) -> None:
    ledger_path = tmp_path / "edge_ledger.jsonl"
    out = reproduce_bell_golden_vector(ledger_path)

    assert out["ok"] is True
    assert out["replayed"] is False
    assert out["idempotency_status"] == "ALLOW"
    assert out["receipt"]["source_sha256"] == BELL_GOLDEN_VECTOR["source_sha256"]
    assert out["receipt"]["qasm_sha256"] == BELL_GOLDEN_VECTOR["qasm_sha256"]
    assert out["output_sha256"] == BELL_GOLDEN_VECTOR["output_sha256"]
    assert out["receipt_sha256"] == BELL_GOLDEN_VECTOR["receipt_sha256"]
    assert out["receipt"]["output_digest"]["counts"] == {"00": 494, "11": 530}
    assert out["ledger_stages"] == [
        "EXECUTION_INTENT",
        "AUTH_DISPOSITION",
        "EXECUTION_START",
        "RESULT_COMPLETED",
        "RECEIPT_INCLUDED",
    ]

    entries = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 5
    assert entries[0]["sequence"] == 0
    assert entries[0]["previous_entry_sha256"] == GENESIS_PREV_HASH
    assert [e["event_type"] for e in entries] == [
        "EXECUTION_INTENT",
        "AUTH_DISPOSITION",
        "EXECUTION_START",
        "RESULT_COMPLETED",
        "RECEIPT_INCLUDED",
    ]
    chain_status = verify_ledger_chain(entries)
    assert chain_status["ok"] is True
    assert chain_status["entry_count"] == 5


def test_key_storage_tier_attestation_blocks_false_hardware_backed_claims() -> None:
    att = KeyStorageAttestation(
        node_id="node_alpha_fold8",
        key_storage_tier="APP_PRIVATE_SOFTWARE_ED25519",
        hardware_backed=False,
    )
    assert att.to_dict()["hardware_backed"] is False

    with pytest.raises(ConsequenceGovernanceError, match="must never assert hardware_backed=True"):
        KeyStorageAttestation(
            node_id="node_alpha_fold8",
            key_storage_tier="APP_PRIVATE_SOFTWARE_ED25519",
            hardware_backed=True,
        )

    with pytest.raises(ConsequenceGovernanceError, match="must never assert hardware_backed=True"):
        KeyStorageAttestation(
            node_id="node_beta_wsl2",
            key_storage_tier="LOCAL_POSIX_0600_HYBRID_ED25519_MLDSA65",
            hardware_backed=True,
        )


def test_vaultmind_three_pillars_block_amplification_revocation_and_budget_overrun() -> None:
    policy = VaultMindPolicy(
        revoked_signers=("compromised-agent",),
        revoked_conditions=("CALIBRATION_STALE_Q7",),
        max_qubits=36,
        max_cost_usd=10.0,
        max_delegation_depth=2,
    )
    authority = VaultMindConsequenceAuthority(policy)

    # 1. Authority amplification attempt (local:sim-only parent -> privileged:hardware-submit child)
    amp_req = ConsequenceRequest(
        request_id="req-amp-1",
        idempotency_key="idem-amp-1",
        action="submit_qpu",
        backend="quantum",
        requested_scope=("privileged:hardware-submit",),
        parent_scope=("local:sim-only",),
        num_qubits=12,
        shots=1000,
        hardware=True,
        delegation_depth=3,
    )
    disp_amp = authority.evaluate(amp_req)
    assert not disp_amp.allowed
    assert disp_amp.pillars["authority_non_amplification"]["passed"] is False
    assert any("Authority amplification denied" in r for r in disp_amp.reasons)
    assert any("delegation depth" in r for r in disp_amp.reasons)

    # 2. Current-admissibility failure (revoked signer + stale calibration condition)
    rev_req = ConsequenceRequest(
        request_id="req-rev-1",
        idempotency_key="idem-rev-1",
        action="run_sim",
        backend="gpu",
        requested_scope=("cloud:sim",),
        parent_scope=("cloud:sim",),
        num_qubits=20,
        shots=1024,
        signer_id="compromised-agent",
        active_conditions=("CALIBRATION_STALE_Q7",),
    )
    disp_rev = authority.evaluate(rev_req)
    assert not disp_rev.allowed
    assert disp_rev.pillars["current_admissibility"]["passed"] is False

    # 3. Target-context ceiling failure (qubits & cost overrun)
    ctx_req = ConsequenceRequest(
        request_id="req-ctx-1",
        idempotency_key="idem-ctx-1",
        action="run_sim",
        backend="gpu",
        requested_scope=("cloud:sim",),
        parent_scope=("cloud:sim",),
        num_qubits=42,
        shots=1024,
        estimated_cost_usd=25.0,
    )
    disp_ctx = authority.evaluate(ctx_req)
    assert not disp_ctx.allowed
    assert disp_ctx.pillars["target_context"]["passed"] is False


def test_dil_mode_requires_hybrid_mldsa65_ed25519_grant_for_remote_or_hardware() -> None:
    signer = PQCEnclaveGate(operator_id="Devin Phillip Davis")
    pubs = signer.public_keys_hex()
    verifier = PQCEnclaveGate(
        operator_id="Devin Phillip Davis",
        trusted_public_keys=[
            {
                "operator_id": "Devin Phillip Davis",
                "ed25519_public_key": pubs["ed25519_public_key"],
                "ml_dsa_public_key": pubs["ml_dsa_public_key"],
            }
        ],
        verifier_only=True,
    )
    authority = VaultMindConsequenceAuthority(
        VaultMindPolicy(dil_mode=True),
        pqc_verifier=verifier,
    )
    payload = {"circuit": "bell", "shots": 1000}

    # Without PQC grant -> DENIED in DIL mode
    req_unauth = ConsequenceRequest(
        request_id="req-dil-0",
        idempotency_key="idem-dil-0",
        action="bluequbit.quantum.run",
        backend="quantum",
        requested_scope=("privileged:hardware-submit",),
        parent_scope=("privileged:hardware-submit",),
        num_qubits=2,
        shots=1000,
        hardware=True,
    )
    disp_unauth = authority.evaluate(req_unauth)
    assert not disp_unauth.allowed
    assert any("DIL mode blocks" in r for r in disp_unauth.reasons)

    # With valid FIPS 204 ML-DSA-65 + Ed25519 grant -> GRANTED
    from osiris_cli.vaultmind_gate import _parse_iso_utc, canonical_jcs_sha256

    payload_sha = canonical_jcs_sha256(payload)
    issued_epoch = _parse_iso_utc("2026-11-30T00:00:00.000Z")
    grant = signer.generate_hybrid_grant(
        sequence_index=1,
        prev_block_hash=GENESIS_PREV_HASH,
        event_type="bluequbit.quantum.run",
        payload_sha256=payload_sha,
        operation_schema={"backend": "quantum", "shots": 1000},
        scope=["privileged:hardware-submit"],
        ttl_seconds=600.0,
        issued_at=issued_epoch,
    )
    req_auth = ConsequenceRequest(
        request_id="req-dil-1",
        idempotency_key="idem-dil-1",
        action="bluequbit.quantum.run",
        backend="quantum",
        requested_scope=("privileged:hardware-submit",),
        parent_scope=("privileged:hardware-submit",),
        num_qubits=2,
        shots=1000,
        hardware=True,
        payload_sha256=payload_sha,
        pqc_grant=grant,
    )
    disp_auth = authority.evaluate(req_auth, now_iso="2026-11-30T00:05:00.000Z")
    assert disp_auth.allowed


def test_idempotency_replay_conflict_denial_halt_and_ledger_truncation_detection(tmp_path: Path) -> None:
    ledger_path = tmp_path / "pipeline_ledger.jsonl"
    pipeline = ConsequenceAssurancePipeline(ledger_path)

    calls = {"count": 0}

    def _exec() -> tuple[str, dict[str, str]]:
        calls["count"] += 1
        return "a" * 64, {"receipt_sha256": "b" * 64}

    req = ConsequenceRequest(
        request_id="req-idem-1",
        idempotency_key="idem-key-1",
        action="local_sim",
        backend="osiris-cli-local",
        requested_scope=("local:sim-only",),
        parent_scope=("local:sim-only",),
        num_qubits=4,
        shots=256,
    )
    first = pipeline.execute_governed(req, _exec)
    assert first["ok"] is True
    assert first["idempotency_status"] == "ALLOW"
    assert calls["count"] == 1

    # Byte-identical retry returns REPLAY without re-running executor_fn
    second = pipeline.execute_governed(req, _exec)
    assert second["ok"] is True
    assert second["replayed"] is True
    assert second["idempotency_status"] == "REPLAY"
    assert calls["count"] == 1

    # Divergent payload reusing same idempotency_key fails closed with CONFLICT
    divergent_req = ConsequenceRequest(
        request_id="req-idem-1",
        idempotency_key="idem-key-1",
        action="local_sim",
        backend="osiris-cli-local",
        requested_scope=("local:sim-only",),
        parent_scope=("local:sim-only",),
        num_qubits=4,
        shots=512,  # mutated!
    )
    with pytest.raises(IdempotencyConflictError, match="CONFLICT"):
        pipeline.execute_governed(divergent_req, _exec)

    # Denied request records EXECUTION_INTENT + AUTH_DISPOSITION only, halting before EXECUTION_START
    denied_req = ConsequenceRequest(
        request_id="req-denied-1",
        idempotency_key="idem-denied-1",
        action="escalated_hw",
        backend="quantum",
        requested_scope=("privileged:hardware-submit",),
        parent_scope=("local:sim-only",),
        num_qubits=4,
        shots=256,
        hardware=True,
    )
    denied_out = pipeline.execute_governed(denied_req, _exec)
    assert denied_out["ok"] is False
    assert denied_out["idempotency_status"] == "DENIED"
    assert denied_out["ledger_stages"] == ["EXECUTION_INTENT", "AUTH_DISPOSITION"]
    assert calls["count"] == 1  # executor never invoked!

    # Checkpoint & truncation detection
    cp = pipeline.checkpoint()
    assert cp["entry_count"] == 7  # 5 from allowed run + 2 from denied run
    assert pipeline.verify_chain(checkpoint=cp)["ok"] is True

    entries = pipeline.ledger.entries
    with pytest.raises(LedgerTruncationError, match="Ledger truncation detected"):
        verify_ledger_chain(entries[:-1], checkpoint=cp)
