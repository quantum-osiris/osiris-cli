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


def test_empty_frozenset_allowlist_denies_all_physical_targets_and_separates_local_id(tmp_path: Path) -> None:
    """Item 7 & Item 9: allowed_physical_targets=frozenset() is strict deny-all, and provider_job_id stays None."""
    secret = b"0123456789abcdef0123456789abcdef"
    ledger = tmp_path / "deny_all.jsonl"
    gw = GovernedQpuGateway(
        ledger_path=ledger,
        grant_secret=secret,
        allowed_physical_targets=frozenset(),
        remaining_budget_usd=25.0,
    )
    assert gw.allowed_physical_targets == frozenset()

    for prov, target in (("ibm", "ibm_fez"), ("ionq", "ionq_qpu.aria-1"), ("bluequbit", "quantum"), ("quantinuum", "H2-1")):
        req = QpuJobRequest(run_id=f"deny-{prov}", provider=prov, target_backend=target, qasm_source=SAMPLE_QASM3, dry_run=False)
        with pytest.raises(QpuGovernanceDeniedError) as exc:
            gw.submit(req, now_epoch_s=1500)
        assert exc.value.reason_code == "TARGET_NOT_ALLOWLISTED"

    sim_rec = gw.submit(
        QpuJobRequest(
            run_id="sim-local-1",
            provider="ibm",
            target_backend="aer_simulator",
            qasm_source=SAMPLE_QASM3,
            dry_run=False,
        )
    )
    assert sim_rec.disposition == "SIMULATOR_ACCEPTED"
    assert sim_rec.provider_job_id is None
    assert sim_rec.staging_id is None
    assert sim_rec.local_execution_id == "local-sim-ibm-sim-local-1"


def test_grant_binds_all_mutable_execution_parameters_and_runtime_cap(tmp_path: Path) -> None:
    """Item 6: mutating optimization_level, noise_model_enabled, shots, target, or exceeding max_runtime_seconds fails."""
    secret = b"0123456789abcdef0123456789abcdef"
    ledger = tmp_path / "param_bind.jsonl"
    gw = GovernedQpuGateway(ledger_path=ledger, grant_secret=secret, remaining_budget_usd=20.0)
    base_req = QpuJobRequest(
        run_id="ibm-bind",
        provider="ibm",
        target_backend="ibm_fez",
        qasm_source=SAMPLE_QASM3,
        shots=4096,
        dry_run=False,
        optimization_level=1,
        noise_model_enabled=False,
    )
    grant = mint_qpu_operator_grant(
        secret=secret,
        provider="ibm",
        target_backend="ibm_fez",
        qasm_sha256=base_req.qasm_sha256,
        shots=4096,
        optimization_level=1,
        noise_model_enabled=False,
        dry_run=False,
        max_cost_usd=10.0,
        max_runtime_seconds=2.50,
        expires_at_epoch_s=2000,
    )

    mutated_requests = [
        QpuJobRequest(run_id="m-opt", provider="ibm", target_backend="ibm_fez", qasm_source=SAMPLE_QASM3,
                      shots=4096, dry_run=False, optimization_level=2, operator_grant_token=grant),
        QpuJobRequest(run_id="m-noise", provider="ibm", target_backend="ibm_fez", qasm_source=SAMPLE_QASM3,
                      shots=4096, dry_run=False, noise_model_enabled=True, operator_grant_token=grant),
        QpuJobRequest(run_id="m-shots", provider="ibm", target_backend="ibm_fez", qasm_source=SAMPLE_QASM3,
                      shots=2048, dry_run=False, operator_grant_token=grant),
        QpuJobRequest(run_id="m-target", provider="ibm", target_backend="ibm_marrakesh", qasm_source=SAMPLE_QASM3,
                      shots=4096, dry_run=False, operator_grant_token=grant),
    ]
    for bad_req in mutated_requests:
        with pytest.raises(QpuGovernanceDeniedError) as exc:
            gw.submit(bad_req, now_epoch_s=1500)
        assert exc.value.reason_code == "GRANT_SIGNATURE_MISMATCH", bad_req.run_id

    # Runtime cap exceeded (8192 shots on ibm_fez estimates 4.4s > 2.5s cap)
    tight_rt_grant = mint_qpu_operator_grant(
        secret=secret,
        provider="ibm",
        target_backend="ibm_fez",
        qasm_sha256=base_req.qasm_sha256,
        shots=8192,
        max_cost_usd=20.0,
        max_runtime_seconds=2.50,
        expires_at_epoch_s=2000,
    )
    with pytest.raises(QpuGovernanceDeniedError) as rt_exc:
        gw.submit(
            QpuJobRequest(
                run_id="m-rt",
                provider="ibm",
                target_backend="ibm_fez",
                qasm_source=SAMPLE_QASM3,
                shots=8192,
                dry_run=False,
                operator_grant_token=tight_rt_grant,
            ),
            now_epoch_s=1500,
        )
    assert rt_exc.value.reason_code == "GRANT_RUNTIME_CAP_EXCEEDED"


def test_budget_and_ibm_open_plan_seconds_decrement_and_survive_gateway_restart(tmp_path: Path) -> None:
    """Items 6 & 9: IBM Open Plan seconds and USD budget decrement durably across gateway restarts; provider_job_id is None."""
    secret = b"0123456789abcdef0123456789abcdef"
    ledger = tmp_path / "durable_quota.jsonl"
    qasm_sha = QpuJobRequest("x", "ibm", "ibm_fez", SAMPLE_QASM3).qasm_sha256

    # 4096 shots on ibm_fez -> estimated_runtime_seconds = 2.2s, estimated_cost_usd = $3.52
    g1 = mint_qpu_operator_grant(
        secret=secret, provider="ibm", target_backend="ibm_fez", qasm_sha256=qasm_sha,
        shots=4096, max_cost_usd=5.0, expires_at_epoch_s=2000,
    )
    gw1 = GovernedQpuGateway(
        ledger_path=ledger,
        grant_secret=secret,
        remaining_budget_usd=10.0,
        remaining_open_plan_seconds=3.5,
    )
    rec1 = gw1.submit(
        QpuJobRequest(
            run_id="ibm-1",
            provider="ibm",
            target_backend="ibm_fez",
            qasm_source=SAMPLE_QASM3,
            shots=4096,
            dry_run=False,
            operator_grant_token=g1,
        ),
        now_epoch_s=1500,
    )
    assert rec1.disposition == "AUTHORIZED_STAGED"
    assert rec1.provider_job_id is None
    assert rec1.staging_id == "staged-ibm-ibm-1"
    assert rec1.estimate_source == "EMBEDDED_CONTRACT_HEURISTIC_NOT_LIVE_QUOTE"
    assert gw1.remaining_open_plan_seconds == pytest.approx(1.3, abs=0.01)
    assert gw1.remaining_budget_usd == pytest.approx(6.48, abs=0.01)

    # Simulate fresh process restart with same configured window ceilings (10.0 USD, 3.5s Open Plan)
    gw2 = GovernedQpuGateway(
        ledger_path=ledger,
        grant_secret=secret,
        remaining_budget_usd=10.0,
        remaining_open_plan_seconds=3.5,
    )
    assert gw2.remaining_open_plan_seconds == pytest.approx(1.3, abs=0.01)
    assert gw2.remaining_budget_usd == pytest.approx(6.48, abs=0.01)

    g2 = mint_qpu_operator_grant(
        secret=secret, provider="ibm", target_backend="ibm_fez", qasm_sha256=qasm_sha,
        shots=4096, max_cost_usd=5.0, expires_at_epoch_s=2001,
    )
    with pytest.raises(QpuGovernanceDeniedError) as exc_op:
        gw2.submit(
            QpuJobRequest(
                run_id="ibm-2",
                provider="ibm",
                target_backend="ibm_fez",
                qasm_source=SAMPLE_QASM3,
                shots=4096,
                dry_run=False,
                operator_grant_token=g2,
            ),
            now_epoch_s=1501,
        )
    assert exc_op.value.reason_code == "OPEN_PLAN_QUOTA_EXCEEDED"


def test_tampered_ledger_fails_closed_and_concurrent_gateways_never_fork_or_overspend(tmp_path: Path) -> None:
    """Item 8: verify_qpu_gateway_ledger catches field/hash tampering and flock serializes concurrent writers."""
    from concurrent.futures import ThreadPoolExecutor

    from osiris_cli.providers.qpu_contract import verify_qpu_gateway_ledger

    secret = b"0123456789abcdef0123456789abcdef"
    ledger = tmp_path / "concurrent_qpu.jsonl"
    qasm_sha = QpuJobRequest("x", "ionq", "ionq_qpu.aria-1", SAMPLE_QASM3).qasm_sha256

    # Each 1000-shot IonQ run costs $1.00; pool ceiling $2.50 allows at most 2 of 8 concurrent submissions
    def _worker(idx: int) -> str:
        gw = GovernedQpuGateway(
            ledger_path=ledger,
            grant_secret=secret,
            remaining_budget_usd=2.50,
        )
        grant = mint_qpu_operator_grant(
            secret=secret,
            provider="ionq",
            target_backend="ionq_qpu.aria-1",
            qasm_sha256=qasm_sha,
            shots=1000,
            max_cost_usd=2.00,
            expires_at_epoch_s=3000 + idx,
        )
        req = QpuJobRequest(
            run_id=f"race-{idx}",
            provider="ionq",
            target_backend="ionq_qpu.aria-1",
            qasm_source=SAMPLE_QASM3,
            shots=1000,
            dry_run=False,
            operator_grant_token=grant,
        )
        try:
            rec = gw.submit(req, now_epoch_s=1500)
            return rec.disposition
        except QpuGovernanceDeniedError as exc:
            return exc.reason_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_worker, range(8)))

    assert outcomes.count("AUTHORIZED_STAGED") == 2
    assert outcomes.count("BUDGET_CAP_EXCEEDED") == 6

    ver = verify_qpu_gateway_ledger(ledger)
    assert ver.ok is True
    assert ver.entries == 8
    assert ver.spent_budget_usd == pytest.approx(2.00, abs=0.001)

    # Tamper with line 1 estimated_cost_usd and confirm fail-closed LEDGER_CHAIN_TAMPERED
    lines = ledger.read_text("utf-8").splitlines()
    tampered_row = json.loads(lines[0])
    tampered_row["estimated_cost_usd"] = 0.0
    lines[0] = json.dumps(tampered_row, sort_keys=True)
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ver_bad = verify_qpu_gateway_ledger(ledger)
    assert ver_bad.ok is False and ver_bad.reason_code == "LEDGER_CHAIN_TAMPERED"

    gw_after = GovernedQpuGateway(ledger_path=ledger, grant_secret=secret, remaining_budget_usd=10.0)
    with pytest.raises(QpuGovernanceDeniedError) as tamper_exc:
        gw_after.submit(QpuJobRequest(run_id="post-tamper", provider="ibm", target_backend="aer_simulator", qasm_source=SAMPLE_QASM3))
    assert tamper_exc.value.reason_code == "LEDGER_CHAIN_TAMPERED"


def test_crash_recovery_uncertain_submission_quarantine_and_finite_validation(tmp_path: Path) -> None:
    """WP4: Two-phase live dispatch quarantines crashed adapter calls and prevents duplicate re-dispatch."""
    from osiris_cli.providers.qpu_contract import QpuLifecycleState, verify_qpu_gateway_ledger

    secret = b"0123456789abcdef0123456789abcdef"
    ledger = tmp_path / "crash_recovery.jsonl"

    # Non-finite or invalid constructor bounds fail closed immediately
    for bad_kw in (
        {"remaining_budget_usd": float("nan")},
        {"remaining_budget_usd": -1.0},
        {"remaining_open_plan_seconds": float("inf")},
        {"max_shots_ceiling": 0},
    ):
        with pytest.raises(ValueError):
            GovernedQpuGateway(ledger_path=ledger, grant_secret=secret, **bad_kw)

    gw = GovernedQpuGateway(
        ledger_path=ledger,
        grant_secret=secret,
        remaining_budget_usd=10.0,
        remaining_open_plan_seconds=20.0,
    )
    qasm_sha = QpuJobRequest("x", "ibm", "ibm_fez", SAMPLE_QASM3).qasm_sha256
    grant1 = mint_qpu_operator_grant(
        secret=secret,
        provider="ibm",
        target_backend="ibm_fez",
        qasm_sha256=qasm_sha,
        shots=4096,
        max_cost_usd=5.0,
        expires_at_epoch_s=2000,
    )
    req_crash = QpuJobRequest(
        run_id="ibm-uncertain-1",
        provider="ibm",
        target_backend="ibm_fez",
        qasm_source=SAMPLE_QASM3,
        shots=4096,
        dry_run=False,
        operator_grant_token=grant1,
    )

    def _crashing_adapter(_req: QpuJobRequest) -> str:
        raise TimeoutError("TLS read timed out after POST /jobs")

    with pytest.raises(QpuGovernanceDeniedError) as crash_exc:
        gw.dispatch_with_adapter(req_crash, _crashing_adapter, now_epoch_s=1500)
    assert crash_exc.value.reason_code == "UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED"
    assert gw.reconcile_uncertain_submissions() == ["ibm-uncertain-1"]

    # Attempting to re-submit the same run_id before reconciliation is blocked even with a new grant
    grant2 = mint_qpu_operator_grant(
        secret=secret,
        provider="ibm",
        target_backend="ibm_fez",
        qasm_sha256=qasm_sha,
        shots=4096,
        max_cost_usd=5.0,
        expires_at_epoch_s=2001,
    )
    with pytest.raises(QpuGovernanceDeniedError) as pending_exc:
        gw.submit(
            QpuJobRequest(
                run_id="ibm-uncertain-1",
                provider="ibm",
                target_backend="ibm_fez",
                qasm_source=SAMPLE_QASM3,
                shots=4096,
                dry_run=False,
                operator_grant_token=grant2,
            ),
            now_epoch_s=1501,
        )
    assert pending_exc.value.reason_code == "UNCERTAIN_SUBMISSION_PENDING_RECONCILIATION"

    # Reconciling as absent at provider clears uncertainty and refunds reserved budget while keeping grant1 consumed
    rec_resolved = gw.resolve_uncertain_submission(req_crash, confirmed_provider_job_id=None)
    assert rec_resolved.lifecycle_state == QpuLifecycleState.RECONCILED_NOT_SUBMITTED
    assert rec_resolved.provider_job_id is None
    assert gw.reconcile_uncertain_submissions() == []

    ver = verify_qpu_gateway_ledger(ledger)
    assert ver.ok is True
    assert ver.spent_budget_usd == pytest.approx(0.0, abs=1e-4)
    assert _grant_digest_check(grant1) in ver.consumed_grants

    # Successful two-phase dispatch records real vendor job ID only on PROVIDER_CONFIRMED
    req_ok = QpuJobRequest(
        run_id="ibm-confirmed-2",
        provider="ibm",
        target_backend="ibm_fez",
        qasm_source=SAMPLE_QASM3,
        shots=4096,
        dry_run=False,
        operator_grant_token=grant2,
    )
    rec_confirmed = gw.dispatch_with_adapter(req_ok, lambda _r: "ibm-job-dcbf3f06", now_epoch_s=1502)
    assert rec_confirmed.disposition == "PROVIDER_CONFIRMED"
    assert rec_confirmed.lifecycle_state == QpuLifecycleState.PROVIDER_CONFIRMED
    assert rec_confirmed.provider_job_id == "ibm-job-dcbf3f06"


def _grant_digest_check(token: str) -> str:
    import hashlib

    return hashlib.sha256(token.encode("utf-8")).hexdigest()
