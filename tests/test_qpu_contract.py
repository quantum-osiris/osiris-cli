"""Offline contract & denial tests for `osiris_cli.providers.qpu_contract` ($0 live spend)."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

from osiris_cli.providers.qpu_contract import (
    ExecutionClass,
    GovernedQpuGateway,
    QpuGovernanceDeniedError,
    QpuJobRequest,
    mint_qpu_operator_grant,
)

SAMPLE_QASM3 = """OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c = measure q;
"""


def test_four_providers_classify_execution_classes_and_default_to_dry_run(tmp_path: Path) -> None:
    gw = GovernedQpuGateway(ledger_path=tmp_path / "qpu.jsonl", grant_secret=b"test-secret-key-32bytes-minimum!")
    cases = [
        ("bluequbit", "cpu", False, ExecutionClass.CLASSICAL_SIMULATOR, False),
        ("bluequbit", "quantum", False, ExecutionClass.PHYSICAL_QPU, True),
        ("ibm", "aer_simulator", False, ExecutionClass.CLASSICAL_SIMULATOR, False),
        ("ibm", "fake_fez", False, ExecutionClass.HARDWARE_EMULATOR, False),
        ("ibm", "ibm_fez", False, ExecutionClass.PHYSICAL_QPU, True),
        ("ionq", "ionq_simulator", False, ExecutionClass.CLASSICAL_SIMULATOR, False),
        ("ionq", "ionq_simulator", True, ExecutionClass.HARDWARE_EMULATOR, False),
        ("ionq", "ionq_qpu.aria-1", False, ExecutionClass.PHYSICAL_QPU, True),
        ("quantinuum", "H2-1SC", False, ExecutionClass.CLASSICAL_SIMULATOR, False),
        ("quantinuum", "H2-1E", False, ExecutionClass.HARDWARE_EMULATOR, False),
        ("quantinuum", "H2-1", False, ExecutionClass.PHYSICAL_QPU, True),
    ]
    for idx, (prov, target, noisy, expected_cls, expected_hw) in enumerate(cases):
        rec = gw.submit(
            QpuJobRequest(
                run_id=f"dry-{idx}",
                provider=prov,
                target_backend=target,
                qasm_source=SAMPLE_QASM3,
                noise_model_enabled=noisy,
            )
        )
        assert rec.dry_run is True
        assert rec.disposition == "DRY_RUN_VALIDATED"
        assert rec.execution_class == expected_cls
        assert rec.hardware is expected_hw


def test_ionq_rejects_aggressive_transpile_optimization_level(tmp_path: Path) -> None:
    gw = GovernedQpuGateway(ledger_path=tmp_path / "qpu.jsonl", grant_secret=b"s" * 32)
    with pytest.raises(QpuGovernanceDeniedError) as exc:
        gw.submit(
            QpuJobRequest(
                run_id="ionq-bad-opt",
                provider="ionq",
                target_backend="ionq_simulator",
                qasm_source=SAMPLE_QASM3,
                optimization_level=3,
            )
        )
    assert exc.value.reason_code == "VALIDATION_FAILED"


def test_live_physical_qpu_enforces_grant_budget_replay_and_appends_denied_receipts(tmp_path: Path) -> None:
    secret = b"0123456789abcdef0123456789abcdef"
    ledger = tmp_path / "qpu_audit.jsonl"
    gw = GovernedQpuGateway(
        ledger_path=ledger,
        grant_secret=secret,
        remaining_budget_usd=5.00,
    )

    # 1. Missing grant -> DENIED receipt written to ledger
    req_no_grant = QpuJobRequest(
        run_id="fez-no-grant",
        provider="ibm",
        target_backend="ibm_fez",
        qasm_source=SAMPLE_QASM3,
        shots=4096,
        dry_run=False,
    )
    with pytest.raises(QpuGovernanceDeniedError) as exc1:
        gw.submit(req_no_grant, now_epoch_s=1000)
    assert exc1.value.reason_code == "MISSING_OPERATOR_GRANT"

    # 2. Valid grant within budget -> AUTHORIZED_STAGED, then replay of same grant -> GRANT_REPLAY_DETECTED
    grant = mint_qpu_operator_grant(
        secret=secret,
        provider="ionq",
        target_backend="ionq_qpu.aria-1",
        qasm_sha256=req_no_grant.qasm_sha256,
        shots=1000,
        max_cost_usd=2.50,
        expires_at_epoch_s=2000,
    )
    req_ok = QpuJobRequest(
        run_id="ionq-auth-1",
        provider="ionq",
        target_backend="ionq_qpu.aria-1",
        qasm_source=SAMPLE_QASM3,
        shots=1000,
        dry_run=False,
        operator_grant_token=grant,
    )
    rec_ok = gw.submit(req_ok, now_epoch_s=1500)
    assert rec_ok.disposition == "AUTHORIZED_STAGED"
    assert rec_ok.execution_class == ExecutionClass.PHYSICAL_QPU

    with pytest.raises(QpuGovernanceDeniedError) as exc_replay:
        gw.submit(req_ok, now_epoch_s=1501)
    assert exc_replay.value.reason_code == "GRANT_REPLAY_DETECTED"

    # Verify unbroken hash chain in ledger
    rows = [json.loads(ln) for ln in ledger.read_text("utf-8").splitlines() if ln]
    assert [r["disposition"] for r in rows] == ["DENIED", "AUTHORIZED_STAGED", "DENIED"]
    assert rows[0]["seq"] == 1 and rows[1]["seq"] == 2 and rows[2]["seq"] == 3


def test_ionq_unknown_targets_fail_closed_to_physical_qpu(tmp_path: Path) -> None:
    """PR #114 review: an IonQ system the table does not know (e.g. "tempo") was a free simulator."""
    gw = GovernedQpuGateway(ledger_path=tmp_path / "qpu.jsonl", grant_secret=b"s" * 32)
    for target in ("tempo", "qpu.forte-enterprise-1", "aria-2"):
        rec = gw.submit(QpuJobRequest(run_id=f"dry-{target}", provider="ionq",
                                      target_backend=target, qasm_source=SAMPLE_QASM3))
        assert rec.execution_class == ExecutionClass.PHYSICAL_QPU and rec.hardware is True, target
    with pytest.raises(QpuGovernanceDeniedError) as exc:
        gw.submit(QpuJobRequest(run_id="live-tempo", provider="ionq", target_backend="tempo",
                                qasm_source=SAMPLE_QASM3, dry_run=False))
    assert exc.value.reason_code == "TARGET_NOT_ALLOWLISTED"


def _authorized_ionq(tmp_path: Path, secret: bytes):
    grant = mint_qpu_operator_grant(secret=secret, provider="ionq", target_backend="ionq_qpu.aria-1",
                                    qasm_sha256=QpuJobRequest("x", "ionq", "t", SAMPLE_QASM3).qasm_sha256,
                                    shots=1000, max_cost_usd=2.50, expires_at_epoch_s=2000)
    return QpuJobRequest(run_id="ionq-auth", provider="ionq", target_backend="ionq_qpu.aria-1",
                         qasm_source=SAMPLE_QASM3, shots=1000, dry_run=False, operator_grant_token=grant)


def test_grant_single_use_survives_a_new_gateway_process(tmp_path: Path) -> None:
    """The consumed-grant set used to live only in memory: a new process could replay a grant."""
    secret = b"0123456789abcdef0123456789abcdef"
    ledger = tmp_path / "qpu_audit.jsonl"
    req = _authorized_ionq(tmp_path, secret)
    first = GovernedQpuGateway(ledger_path=ledger, grant_secret=secret, remaining_budget_usd=5.0)
    assert first.submit(req, now_epoch_s=1500).disposition == "AUTHORIZED_STAGED"

    second = GovernedQpuGateway(ledger_path=ledger, grant_secret=secret, remaining_budget_usd=5.0)
    with pytest.raises(QpuGovernanceDeniedError) as exc:
        second.submit(req, now_epoch_s=1501)
    assert exc.value.reason_code == "GRANT_REPLAY_DETECTED"
    assert req.operator_grant_token not in ledger.read_text("utf-8")   # digest only, never the token


def test_unreadable_ledger_fails_closed_and_non_finite_grants_are_malformed(tmp_path: Path) -> None:
    secret = b"0123456789abcdef0123456789abcdef"
    ledger = tmp_path / "qpu_audit.jsonl"
    ledger.write_text("{not json\n", encoding="utf-8")
    gw = GovernedQpuGateway(ledger_path=ledger, grant_secret=secret, remaining_budget_usd=5.0)
    with pytest.raises(QpuGovernanceDeniedError) as exc:
        gw.submit(_authorized_ionq(tmp_path, secret), now_epoch_s=1500)
    assert exc.value.reason_code == "LEDGER_UNREADABLE"

    nan_grant = mint_qpu_operator_grant(secret=secret, provider="ionq", target_backend="ionq_qpu.aria-1",
                                        qasm_sha256="0" * 64, shots=1, max_cost_usd=float("nan"),
                                        expires_at_epoch_s=2000)
    from osiris_cli.providers.qpu_contract import verify_qpu_operator_grant
    ok, code, _ = verify_qpu_operator_grant(nan_grant, secret=secret, provider="ionq",
                                            target_backend="ionq_qpu.aria-1", qasm_sha256="0" * 64,
                                            shots=1, now_epoch_s=1000)
    assert ok is False and code == "MALFORMED_GRANT_FIELDS"
