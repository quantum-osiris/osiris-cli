"""
Offline unit, malformed-input, compatibility, provenance, and ledger tests for
`osiris_cli.providers.bluequbit_adapter` and `osiris_cli.bluequbit_ledger`.

Zero live network or BlueQubit API calls (`$0.00` spend); uses deterministic mock SDK objects
mirroring BlueQubit Python SDK `0.19.1b1`.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pytest
from qiskit import QuantumCircuit

from osiris_cli import models_cli
from osiris_cli.bluequbit_ledger import BlueQubitAuditLedger
from osiris_cli.pqc_enclave import PQCEnclaveGate
from osiris_cli.providers.bluequbit_adapter import (
    BlueQubitConfig,
    BlueQubitDisposition,
    BlueQubitGovernanceError,
    GovernedBlueQubitAdapter,
    generate_tier3_hmac_token,
    prepare_bluequbit_circuit,
    select_heterogeneous_backend,
    verify_bluequbit_disposition_receipt,
)
from osiris_cli.vaultmind_gate import GENESIS_PREV_HASH, LedgerTruncationError


@dataclass
class FakeEstimateResult:
    device: str = "gpu"
    estimated_runtime: int = 420
    estimated_cost: float = 0.35
    num_qubits: int = 2
    warning_message: Optional[str] = None
    error_message: Optional[str] = None


@dataclass
class FakeJobResult:
    job_id: str = "bq-job-sim-0001"
    run_status: str = "COMPLETED"
    device: str = "gpu"
    num_qubits: int = 2
    shots: Optional[int] = 1024
    run_time_ms: int = 380
    queue_time_ms: int = 25
    cost: float = 0.32
    expectation_value: Optional[Any] = None
    has_statevector: bool = False
    error_message: Optional[str] = None
    batch_id: Optional[str] = None
    run_results: Dict[str, Any] = field(default_factory=dict)
    device_metadata: Dict[str, Any] = field(default_factory=dict)
    _counts: Optional[Dict[str, float]] = None
    _statevector: Optional[np.ndarray] = None

    @property
    def ok(self) -> bool:
        return self.run_status == "COMPLETED"

    def get_counts(self) -> Optional[Dict[str, float]]:
        return self._counts

    def get_statevector(self) -> np.ndarray:
        assert self._statevector is not None
        return self._statevector


class FakeBQClient:
    def __init__(
        self,
        *,
        estimate_result: Optional[FakeEstimateResult] = None,
        run_result: Optional[FakeJobResult] = None,
        waited_result: Optional[FakeJobResult] = None,
    ) -> None:
        self.estimate_result = estimate_result or FakeEstimateResult()
        self.run_result = run_result or FakeJobResult(_counts={"00": 510, "11": 514})
        self.waited_result = waited_result
        self.estimate_calls: List[Dict[str, Any]] = []
        self.run_calls: List[Dict[str, Any]] = []
        self.wait_calls: List[str] = []

    def estimate(self, circuits: Any, device: str = "cpu") -> FakeEstimateResult:
        self.estimate_calls.append({"circuits": circuits, "device": device})
        return self.estimate_result

    def run(self, circuits: Any, **kwargs: Any) -> FakeJobResult:
        self.run_calls.append({"circuits": circuits, **kwargs})
        return self.run_result

    def wait(self, job_id: str, timeout: Optional[float] = None) -> FakeJobResult:
        self.wait_calls.append(job_id)
        return self.waited_result or self.run_result


BELL_QASM2 = (
    'OPENQASM 2.0;\ninclude "qelib1.inc";\nqreg q[2];\ncreg c[2];\n'
    "h q[0];\ncx q[0],q[1];\nmeasure q[0] -> c[0];\nmeasure q[1] -> c[1];\n"
)
BELL_QASM3 = (
    'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\nbit[2] c;\n'
    "h q[0];\ncx q[0], q[1];\nc[0] = measure q[0];\nc[1] = measure q[1];\n"
)


def _default_cfg(**overrides: Any) -> BlueQubitConfig:
    base: Dict[str, Any] = {
        "api_token": "test_dummy_bq_token_do_not_leak_9999",
        "execution_mode": "cloud",
        "max_shots": 100_000,
        "max_cost_usd": 10.0,
        "max_runtime_ms": 600_000,
        "approval_secret": "tier3-test-approval-secret-key-0123456789",
    }
    base.update(overrides)
    return BlueQubitConfig(**base)


def test_qasm2_qasm3_and_stored_circuit_id_validation() -> None:
    p2 = prepare_bluequbit_circuit(BELL_QASM2)
    assert p2.input_kind == "openqasm2"
    assert p2.num_qubits == 2
    assert p2.two_qubit_gates == 1
    assert isinstance(p2.sdk_circuit, QuantumCircuit)

    p3 = prepare_bluequbit_circuit(BELL_QASM3)
    assert p3.input_kind == "openqasm3"
    assert p3.num_qubits == 2
    assert isinstance(p3.sdk_circuit, QuantumCircuit)

    # Raw competition ID rejected unless allow_stored_circuit_id=True
    with pytest.raises(BlueQubitGovernanceError, match="neither valid OpenQASM"):
        prepare_bluequbit_circuit("snr-1-3", allow_stored_circuit_id=False)

    p_id = prepare_bluequbit_circuit("snr-1-3", allow_stored_circuit_id=True)
    assert p_id.input_kind == "stored_circuit_id"
    assert p_id.sdk_circuit == "snr-1-3"

    # Path traversal and malformed inputs fail closed
    for bad in ("..", "../secret", "snr/1", "", "OPENQASM 3.0; syntax_error_here"):
        with pytest.raises(BlueQubitGovernanceError):
            prepare_bluequbit_circuit(bad, allow_stored_circuit_id=True)

    empty_qc = QuantumCircuit(2)
    with pytest.raises(BlueQubitGovernanceError, match="at least 1 instruction"):
        prepare_bluequbit_circuit(empty_qc)


def test_estimate_preview_and_budget_ceiling_abort_before_run() -> None:
    expensive_client = FakeBQClient(
        estimate_result=FakeEstimateResult(device="gpu", estimated_runtime=1000, estimated_cost=42.50)
    )
    adapter = GovernedBlueQubitAdapter(_default_cfg(max_cost_usd=5.0), sdk_client=expensive_client)

    with pytest.raises(BlueQubitGovernanceError, match="exceeds budget ceiling"):
        adapter.run(BELL_QASM3, device="gpu", shots=1024)

    # Estimate ran, but client.run was NEVER called ($0.00 spent)
    assert len(expensive_client.estimate_calls) == 1
    assert len(expensive_client.run_calls) == 0


def test_simulator_backends_typed_results_and_anti_spoofing() -> None:
    # 1. GPU sampled counts (runs estimate() first)
    gpu_client = FakeBQClient(
        estimate_result=FakeEstimateResult(device="gpu", estimated_cost=0.12),
        run_result=FakeJobResult(
            job_id="bq-gpu-1",
            device="gpu",
            shots=1024,
            _counts={"00": 500, "11": 524},
        ),
    )
    gpu_adapter = GovernedBlueQubitAdapter(_default_cfg(), sdk_client=gpu_client)
    disp_gpu = gpu_adapter.run(BELL_QASM3, device="gpu", shots=1024)
    assert disp_gpu.disposition == "SIMULATED"
    assert disp_gpu.hardware is False
    assert disp_gpu.hardware_provenance == "SIMULATION_ONLY"
    assert disp_gpu.result_kind == "sampled_counts"
    assert disp_gpu.counts_or_probabilities == {"00": 500, "11": 524}
    assert disp_gpu.estimate_preview is not None
    assert len(gpu_client.estimate_calls) == 1
    assert verify_bluequbit_disposition_receipt(disp_gpu.to_dict()) is True

    # 2. MPS.GPU approximate probabilities (estimate() NOT called on mps.gpu)
    mps_client = FakeBQClient(
        run_result=FakeJobResult(
            job_id="bq-mps-1",
            device="mps.gpu",
            shots=None,
            _counts={"00": 0.5, "11": 0.5},
            run_results={"mps_build_time": 0.14},
        ),
    )
    mps_adapter = GovernedBlueQubitAdapter(_default_cfg(), sdk_client=mps_client)
    disp_mps = mps_adapter.run(
        BELL_QASM3,
        device="mps.gpu",
        shots=None,
        options={"mps_bond_dimension": 128},
    )
    assert len(mps_client.estimate_calls) == 0
    assert disp_mps.disposition == "SIMULATED"
    assert disp_mps.result_kind == "approximate_probabilities"
    assert disp_mps.backend_options == {"mps_bond_dimension": 128}
    assert disp_mps.provider_metadata["run_results"]["mps_build_time"] == 0.14

    # 3. Pauli-path observable expectation value
    qc_16 = QuantumCircuit(16)
    qc_16.h(0)
    for idx in range(15):
        qc_16.cx(idx, idx + 1)
    pp_client = FakeBQClient(
        run_result=FakeJobResult(
            job_id="bq-pp-1",
            device="pauli-path",
            num_qubits=16,
            shots=None,
            expectation_value=0.987654,
        )
    )
    pp_adapter = GovernedBlueQubitAdapter(_default_cfg(), sdk_client=pp_client)
    disp_pp = pp_adapter.run(
        qc_16,
        device="pauli-path",
        pauli_sum=[("Z" + "I" * 15, 1.0)],
        options={
            "pauli_path_truncation_threshold": 1e-5,
            "pauli_path_circuit_transpilation_level": 2,
        },
    )
    assert disp_pp.result_kind == "expectation_value"
    assert disp_pp.expectation_value == pytest.approx(0.987654)
    assert disp_pp.hardware is False

    # 4. Statevector digest extraction on <= 16Q CPU simulator
    sv_vec = np.array([1.0 / np.sqrt(2), 0.0, 0.0, 1.0 / np.sqrt(2)], dtype=np.complex128)
    sv_client = FakeBQClient(
        estimate_result=FakeEstimateResult(device="cpu", estimated_cost=0.0),
        run_result=FakeJobResult(
            job_id="bq-cpu-sv",
            device="cpu",
            shots=None,
            has_statevector=True,
            _statevector=sv_vec,
        ),
    )
    sv_adapter = GovernedBlueQubitAdapter(_default_cfg(), sdk_client=sv_client)
    disp_sv = sv_adapter.run(BELL_QASM3, device="cpu", shots=None, include_statevector=True)
    assert disp_sv.result_kind == "statevector"
    assert isinstance(disp_sv.statevector_sha256, str) and len(disp_sv.statevector_sha256) == 64

    # 5. Simulator disposition spoofing fails closed
    tampered = disp_gpu.to_dict()
    tampered["hardware"] = True
    tampered["disposition"] = "HARDWARE_ATTESTED"
    assert verify_bluequbit_disposition_receipt(tampered) is False
    with pytest.raises(BlueQubitGovernanceError, match="must never assert hardware=True"):
        BlueQubitDisposition(
            device="gpu",
            tier=2,
            disposition="HARDWARE_ATTESTED",
            hardware=True,
            hardware_provenance="PROVIDER_JOB_RECONCILED",
            completed=True,
            run_status="COMPLETED",
            result_kind="sampled_counts",
            job_id="spoof-1",
            source_sha256="a" * 64,
            compiled_sha256="b" * 64,
            input_kind="openqasm3",
            num_qubits=2,
            shots=1024,
        )


def test_malformed_backend_options_and_credential_leak_prevention() -> None:
    client = FakeBQClient()
    cfg = _default_cfg()
    adapter = GovernedBlueQubitAdapter(cfg, sdk_client=client)

    # Pauli-path >13Q without truncation threshold rejected
    qc_14 = QuantumCircuit(14)
    qc_14.h(0)
    with pytest.raises(BlueQubitGovernanceError, match="require 'pauli_path_truncation_threshold'"):
        adapter.run(qc_14, device="pauli-path", pauli_sum="Z" + "I" * 13)

    # Pauli-path threshold < 1e-5 rejected
    with pytest.raises(BlueQubitGovernanceError, match="below SDK minimum"):
        adapter.run(
            BELL_QASM3,
            device="pauli-path",
            pauli_sum="ZZ",
            options={"pauli_path_truncation_threshold": 1e-6},
        )

    # Invalid Pauli string length or character rejected
    with pytest.raises(BlueQubitGovernanceError, match="does not match circuit num_qubits"):
        adapter.run(BELL_QASM3, device="pauli-path", pauli_sum="ZZZ")
    with pytest.raises(BlueQubitGovernanceError, match="Invalid Pauli operator"):
        adapter.run(BELL_QASM3, device="pauli-path", pauli_sum="ZH")

    # MPS bond dimension out of bounds on mps.cpu (>2048) rejected
    with pytest.raises(BlueQubitGovernanceError, match="mps_bond_dimension"):
        adapter.run(BELL_QASM3, device="mps.cpu", options={"mps_bond_dimension": 3000})

    # Quantum shots=0 rejected
    with pytest.raises(BlueQubitGovernanceError, match="shots=0 is rejected"):
        adapter.run(BELL_QASM3, device="quantum", shots=0)

    # Dynamic mid-circuit measurement/reset on quantum blocked unless verified
    qc_dyn = QuantumCircuit(2, 2)
    qc_dyn.h(0)
    qc_dyn.measure(0, 0)
    qc_dyn.reset(0)
    qc_dyn.x(0)
    qc_dyn.measure([0, 1], [0, 1])
    with pytest.raises(BlueQubitGovernanceError, match="Dynamic circuit"):
        adapter.run(qc_dyn, device="quantum", shots=1000)

    # Credential leak in tags rejected before submission
    with pytest.raises(BlueQubitGovernanceError, match="Forbidden credential field"):
        adapter.run(BELL_QASM3, device="cpu", tags={"api_token": "leak"})
    with pytest.raises(BlueQubitGovernanceError, match="Raw credential value leaked"):
        adapter.run(BELL_QASM3, device="cpu", tags={"note": cfg.api_token})
    assert len(client.run_calls) == 0


def test_tier3_quantum_gate_status_reconciliation_and_audit_ledger(tmp_path: Path) -> None:
    prepared = prepare_bluequbit_circuit(BELL_QASM3)
    cfg = _default_cfg()

    # 1. Unapproved Tier 3 quantum run fails closed before submission
    qpu_client = FakeBQClient(
        estimate_result=FakeEstimateResult(device="quantum", estimated_cost=1.20),
        run_result=FakeJobResult(
            job_id="bq-qpu-9001",
            run_status="QUEUED",
            device="quantum",
            shots=1000,
        ),
        waited_result=FakeJobResult(
            job_id="bq-qpu-9001",
            run_status="COMPLETED",
            device="quantum",
            shots=1000,
            cost=1.15,
            _counts={"00": 488, "11": 512},
            device_metadata={"backend_name": "bq_qpu_alpha", "calibration_window": "2026-11-30"},
        ),
    )
    adapter_no_grant = GovernedBlueQubitAdapter(cfg, sdk_client=qpu_client)
    with pytest.raises(BlueQubitGovernanceError, match="requires an explicit PQC operator grant"):
        adapter_no_grant.run(
            BELL_QASM3,
            device="quantum",
            shots=1000,
            requested_scope=("privileged:hardware-submit",),
            parent_scope=("privileged:hardware-submit",),
        )
    assert len(qpu_client.run_calls) == 0

    # 2. Approved via FIPS 204 ML-DSA-65 + Ed25519 PQC grant, reconciles QUEUED -> COMPLETED via wait()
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
    grant = signer.generate_hybrid_grant(
        sequence_index=1,
        prev_block_hash=GENESIS_PREV_HASH,
        event_type="bluequbit.quantum.run",
        payload_sha256=prepared.compiled_sha256,
        operation_schema={"device": "quantum", "shots": 1000},
        scope=["privileged:hardware-submit"],
        ttl_seconds=300.0,
        issued_at=time.time(),
    )
    adapter_pqc = GovernedBlueQubitAdapter(cfg, sdk_client=qpu_client, pqc_verifier=verifier)
    disp_qpu = adapter_pqc.run(
        BELL_QASM3,
        device="quantum",
        shots=1000,
        pqc_grant=grant,
        requested_scope=("privileged:hardware-submit",),
        parent_scope=("privileged:hardware-submit",),
    )
    assert qpu_client.wait_calls == ["bq-qpu-9001"]
    assert disp_qpu.disposition == "HARDWARE_ATTESTED"
    assert disp_qpu.hardware is True
    assert disp_qpu.hardware_provenance == "PROVIDER_DEVICE_ATTESTED"
    assert disp_qpu.completed is True
    assert verify_bluequbit_disposition_receipt(disp_qpu.to_dict()) is True

    # 3. Asynchronous non-terminal submission does NOT declare completion or hardware=True
    hmac_tok = generate_tier3_hmac_token(
        cfg.approval_secret or "",
        device="quantum",
        compiled_sha256=prepared.compiled_sha256,
        shots=1000,
    )
    async_client = FakeBQClient(
        estimate_result=FakeEstimateResult(device="quantum", estimated_cost=1.0),
        run_result=FakeJobResult(job_id="bq-qpu-async-2", run_status="PENDING", device="quantum", shots=1000),
    )
    adapter_async = GovernedBlueQubitAdapter(cfg, sdk_client=async_client)
    disp_pending = adapter_async.run(
        BELL_QASM3,
        device="quantum",
        shots=1000,
        asynchronous=True,
        approval_token=hmac_tok,
        requested_scope=("privileged:hardware-submit",),
        parent_scope=("privileged:hardware-submit",),
    )
    assert disp_pending.disposition == "SUBMITTED_PENDING"
    assert disp_pending.completed is False
    assert disp_pending.hardware is False

    # 4. Failed terminal status (NOT_ENOUGH_FUNDS) records EXECUTION_FAILED cleanly
    fail_client = FakeBQClient(
        estimate_result=FakeEstimateResult(device="gpu", estimated_cost=0.5),
        run_result=FakeJobResult(
            job_id="bq-gpu-fail-1",
            run_status="NOT_ENOUGH_FUNDS",
            device="gpu",
            error_message="Insufficient balance",
        ),
    )
    disp_fail = GovernedBlueQubitAdapter(cfg, sdk_client=fail_client).run(BELL_QASM3, device="gpu", shots=512)
    assert disp_fail.disposition == "EXECUTION_FAILED"
    assert disp_fail.completed is False
    assert disp_fail.result_kind == "failed_terminal"

    # 5. Persist into BlueQubitAuditLedger and verify chain + truncation guard
    ledger = BlueQubitAuditLedger(ledger_path=tmp_path / "bq_ledger.jsonl")
    rec1 = ledger.append_disposition(disp_qpu, timestamp="2026-11-30T12:00:00.000Z")
    rec2 = ledger.append_disposition(disp_pending, timestamp="2026-11-30T12:00:01.000Z")
    rec3 = ledger.append_disposition(disp_fail, timestamp="2026-11-30T12:00:02.000Z")
    assert [rec1["sequence"], rec2["sequence"], rec3["sequence"]] == [0, 1, 2]

    found = ledger.find_receipt("bq-qpu-9001")
    assert found["receipt_sha256"] == disp_qpu.receipt_sha256
    verified = ledger.verify()
    assert verified["ok"] is True
    assert verified["entry_count"] == 3

    checkpoint = {
        "ledger_id": verified["ledger_id"],
        "entry_count": 4,
        "head_sequence": 3,
        "head_entry_sha256": verified["head_entry_sha256"],
    }
    with pytest.raises(LedgerTruncationError, match="Ledger truncation detected"):
        ledger.verify(checkpoint=checkpoint)


def test_h3_heterogeneous_router_and_cli_integration(capsys: pytest.CaptureFixture[str]) -> None:
    assert select_heterogeneous_backend(num_qubits=12, two_qubit_gates=40)["recommended_device"] == "cpu"
    assert select_heterogeneous_backend(num_qubits=30, two_qubit_gates=120)["recommended_device"] == "gpu"
    mps_plan = select_heterogeneous_backend(
        num_qubits=42, two_qubit_gates=300, quasi_1d_or_bounded_entanglement=True
    )
    assert mps_plan["recommended_device"] == "mps.gpu"
    assert mps_plan["options"]["mps_bond_dimension"] in (32, 64, 128, 256)

    pp_plan = select_heterogeneous_backend(
        num_qubits=54, two_qubit_gates=800, requires_observable_only=True
    )
    assert pp_plan["recommended_device"] == "pauli-path"
    assert pp_plan["options"]["pauli_path_truncation_threshold"] >= 1e-5

    qpu_plan = select_heterogeneous_backend(num_qubits=20, two_qubit_gates=40, require_hardware=True)
    assert qpu_plan["recommended_device"] == "quantum"
    assert qpu_plan["tier"] == 3

    rc = models_cli.main(["quantum", "bluequbit-route", "--qubits", "48", "--observable-only", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["recommended_device"] == "pauli-path"

    backends = {b["backend"] for b in models_cli.list_quantum_backends()}
    assert {
        "bluequbit:cpu",
        "bluequbit:gpu",
        "bluequbit:mps.cpu",
        "bluequbit:mps.gpu",
        "bluequbit:pauli-path",
        "bluequbit:quantum",
    }.issubset(backends)


def test_offline_local_shor_n15_a7_cswap_cx_and_oidc_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify repaired ShorPeriodProbe_N15 (CSWAP + CX 7x mod 15) on offline bluequbit==0.19.1b1 local mode."""
    import hashlib

    # 1. OIDC / JWT token confusion fails closed
    fake_jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ2ZXJjZWwtdGVzdCJ9.c2lnbmF0dXJlMTIzNDU2Nzg"
    with pytest.raises(BlueQubitGovernanceError, match="CREDENTIAL_CONFUSION_BLOCKED"):
        BlueQubitConfig(api_token=fake_jwt, execution_mode="cloud")

    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "oidc_token_placeholder_value_1234")
    with pytest.raises(BlueQubitGovernanceError, match="CREDENTIAL_CONFUSION_BLOCKED"):
        BlueQubitConfig(api_token="oidc_token_placeholder_value_1234", execution_mode="cloud")
    monkeypatch.delenv("VERCEL_OIDC_TOKEN", raising=False)

    # 2. Local execution mode forbids Tier 3 hardware QPU
    local_cfg = BlueQubitConfig(execution_mode="local")
    local_adapter = GovernedBlueQubitAdapter(local_cfg)
    with pytest.raises(BlueQubitGovernanceError, match="LOCAL_QPU_FORBIDDEN"):
        local_adapter.run(BELL_QASM3, device="quantum", shots=128)

    # 3. Repaired Shor N=15 a=7 (CSWAP + CX) preset verified via BlueQubit 0.19.1b1 local CPU
    shor_qasm = (
        'OPENQASM 2.0;\ninclude "qelib1.inc";\n'
        "qreg q[8];\ncreg c[4];\n"
        "h q[0];\nh q[1];\nh q[2];\nh q[3];\nx q[7];\n"
        "cswap q[3],q[6],q[7];\ncswap q[3],q[5],q[6];\ncswap q[3],q[4],q[5];\n"
        "cx q[3],q[4];\ncx q[3],q[5];\ncx q[3],q[6];\ncx q[3],q[7];\n"
        "cswap q[2],q[4],q[6];\ncswap q[2],q[5],q[7];\n"
        "h q[0];\ncp(-pi/2) q[0],q[1];\nh q[1];\n"
        "cp(-pi/4) q[0],q[2];\ncp(-pi/2) q[1],q[2];\nh q[2];\n"
        "cp(-pi/8) q[0],q[3];\ncp(-pi/4) q[1],q[3];\ncp(-pi/2) q[2],q[3];\nh q[3];\n"
        "swap q[0],q[3];\nswap q[1],q[2];\n"
        "measure q[0] -> c[3];\nmeasure q[1] -> c[2];\n"
        "measure q[2] -> c[1];\nmeasure q[3] -> c[0];\n"
    )
    preset = models_cli._shor_preset_data("shor_n15_a7", shots=4096)
    assert preset["circuit_sha256"] == hashlib.sha256(shor_qasm.encode("utf-8")).hexdigest()

    pytest.importorskip("bluequbit")
    disp = local_adapter.run(shor_qasm, device="cpu", shots=4096)
    assert disp.disposition == "SIMULATED"
    assert disp.hardware is False
    assert disp.hardware_provenance == "SIMULATION_ONLY"
    assert disp.result_kind in ("exact_probabilities", "sampled_counts")
    assert verify_bluequbit_disposition_receipt(disp.to_dict()) is True
    total = sum(disp.counts_or_probabilities.values())
    marginal_c: Dict[str, float] = {}
    for bits, val in disp.counts_or_probabilities.items():
        if val <= 0:
            continue
        # bluequbit local CPU samples all 8 qubits q[7..0]; c[3..0] maps to q[0..3] = bits[-4:][::-1]
        c_bits = bits[-4:][::-1] if len(bits) == 8 else bits
        marginal_c[c_bits] = marginal_c.get(c_bits, 0.0) + (val / total)
    assert set(marginal_c.keys()) == {"0000", "0100", "1000", "1100"}
    for prob in marginal_c.values():
        assert prob == pytest.approx(0.25, abs=0.04)

    ledger = BlueQubitAuditLedger(ledger_path=tmp_path / "local_shor_bq.jsonl")
    ledger.append_disposition(disp, timestamp="2026-12-05T18:00:00.000Z")
    assert ledger.verify()["ok"] is True
