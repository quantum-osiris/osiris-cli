"""
Offline 5-qubit OPENQASM 3.0 d=3 bit-flip (`x q[1]`) syndrome regression test paired with its
matched fault-free G6 baseline (`CLASSICAL_SIMULATOR` only; quarantined from `PHYSICAL_QPU` tables
under Quantum Provenance Gates G1-G8 and SYS-024).
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict

import pytest
import rfc8785
from qiskit import qasm3
from qiskit.quantum_info import Statevector
from qiskit_aer import AerSimulator

# Fault-injected 5Q d=3 bit-flip code with explicit `x q[1]` fault:
#   q[0..2]: 3-qubit GHZ / d=3 bit-flip codewords
#   q[3]:    Z0 Z1 parity check ancilla -> c[3] = 1
#   q[4]:    Z1 Z2 parity check ancilla -> c[4] = 1
#   Noiseless output in c[0..4] order: 50% "01011" and 50% "10111" (Qiskit c[4..0]: "11010", "11101")
SYNDROME_5Q_X_Q1_QASM3 = """OPENQASM 3.0;
include "stdgates.inc";
qubit[5] q;
bit[5] c;
h q[0];
cx q[0], q[1];
cx q[0], q[2];
x q[1];
cx q[0], q[3];
cx q[1], q[3];
cx q[1], q[4];
cx q[2], q[4];
c[0] = measure q[0];
c[1] = measure q[1];
c[2] = measure q[2];
c[3] = measure q[3];
c[4] = measure q[4];
"""

# Matched G6 fault-free baseline (identical circuit topology without injected `x q[1]`):
#   Noiseless output in c[0..4] order: 50% "00000" and 50% "11100" (syndrome (c[3], c[4]) = (0, 0))
SYNDROME_5Q_FAULT_FREE_BASELINE_QASM3 = """OPENQASM 3.0;
include "stdgates.inc";
qubit[5] q;
bit[5] c;
h q[0];
cx q[0], q[1];
cx q[0], q[2];
cx q[0], q[3];
cx q[1], q[3];
cx q[1], q[4];
cx q[2], q[4];
c[0] = measure q[0];
c[1] = measure q[1];
c[2] = measure q[2];
c[3] = measure q[3];
c[4] = measure q[4];
"""

SYNDROME_LOOKUP_TABLE = {
    (0, 0): None,
    (1, 0): 0,
    (1, 1): 1,
    (0, 1): 2,
}


def build_syndrome_smoke_receipt(
    *,
    qasm_text: str,
    counts_c0_to_c4: Dict[str, int],
    execution_class: str = "CLASSICAL_SIMULATOR",
    hardware: bool = False,
    job_id: str | None = None,
) -> Dict[str, Any]:
    """Enforce G1-G8 / SYS-024 provenance quarantine: reject pooling simulator smoke runs into PHYSICAL_QPU."""
    if hardware or execution_class == "PHYSICAL_QPU":
        raise ValueError(
            "[G3_G6_PROVENANCE_BLOCK] Standalone 5Q syndrome .qasm lacks QPU job_id lineage, "
            "dual-depth DD metadata (G5), and multi-trial hardware attestation; cannot enter PHYSICAL_QPU."
        )
    if job_id is not None:
        raise ValueError("[G3_PROVENANCE_BLOCK] Simulator smoke receipt must not claim a hardware job_id.")

    shots = sum(counts_c0_to_c4.values())
    if shots < 4096:
        raise ValueError(f"[G4_SHOT_FLOOR] Expected >= 4096 shots, got {shots}")

    payload: Dict[str, Any] = {
        "schema": "osiris.qec.syndrome-smoke.v1",
        "execution_class": execution_class,
        "hardware": False,
        "qasm3_sha256": hashlib.sha256(qasm_text.encode("utf-8")).hexdigest(),
        "shots": shots,
        "counts_c0_to_c4": {k: int(v) for k, v in sorted(counts_c0_to_c4.items())},
    }
    payload["receipt_rfc8785_sha256"] = hashlib.sha256(rfc8785.dumps(payload)).hexdigest()
    return payload


def _qiskit_counts_to_c0_c4(raw_counts: Dict[str, int]) -> Dict[str, int]:
    """Convert Qiskit little-endian `c[4]c[3]c[2]c[1]c[0]` keys into `c[0]c[1]c[2]c[3]c[4]`."""
    return {bits.replace(" ", "")[::-1]: int(cnt) for bits, cnt in raw_counts.items()}


def test_5q_d3_x_q1_syndrome_exact_and_matched_g6_baseline() -> None:
    qc_fault = qasm3.loads(SYNDROME_5Q_X_Q1_QASM3)
    qc_base = qasm3.loads(SYNDROME_5Q_FAULT_FREE_BASELINE_QASM3)

    # 1. Exact statevector verification before measurement
    sv_fault = Statevector(qc_fault.remove_final_measurements(inplace=False)).probabilities_dict()
    c0_c4_fault_probs = {bits[::-1]: round(float(p), 12) for bits, p in sv_fault.items() if p > 1e-12}
    assert c0_c4_fault_probs == {"01011": 0.5, "10111": 0.5}

    sv_base = Statevector(qc_base.remove_final_measurements(inplace=False)).probabilities_dict()
    c0_c4_base_probs = {bits[::-1]: round(float(p), 12) for bits, p in sv_base.items() if p > 1e-12}
    assert c0_c4_base_probs == {"00000": 0.5, "11100": 0.5}

    # 2. G4-compliant 4,096-shot offline AerSimulator verification + syndrome recovery
    sim = AerSimulator()
    fault_counts = _qiskit_counts_to_c0_c4(
        sim.run(qc_fault, shots=4096, seed_simulator=42).result().get_counts()
    )
    base_counts = _qiskit_counts_to_c0_c4(
        sim.run(qc_base, shots=4096, seed_simulator=42).result().get_counts()
    )
    assert set(fault_counts.keys()) == {"01011", "10111"}
    assert set(base_counts.keys()) == {"00000", "11100"}

    # Every shot in faulted run yields syndrome (c[3], c[4]) = (1, 1) -> lookup flips q[1] -> restores c[0]==c[1]==c[2]
    for bits in fault_counts:
        data = [int(bits[0]), int(bits[1]), int(bits[2])]
        syndrome = (int(bits[3]), int(bits[4]))
        assert syndrome == (1, 1)
        fault_loc = SYNDROME_LOOKUP_TABLE[syndrome]
        assert fault_loc == 1
        data[fault_loc] ^= 1
        assert data[0] == data[1] == data[2]

    # Matched G6 fault-free baseline yields syndrome (0, 0) on 100% of shots
    for bits in base_counts:
        assert (int(bits[3]), int(bits[4])) == (0, 0)
        assert bits[0] == bits[1] == bits[2]

    # 3. Sealed CLASSICAL_SIMULATOR receipts succeed; PHYSICAL_QPU pooling is blocked fail-closed
    rec_fault = build_syndrome_smoke_receipt(qasm_text=SYNDROME_5Q_X_Q1_QASM3, counts_c0_to_c4=fault_counts)
    rec_base = build_syndrome_smoke_receipt(qasm_text=SYNDROME_5Q_FAULT_FREE_BASELINE_QASM3, counts_c0_to_c4=base_counts)
    assert rec_fault["execution_class"] == "CLASSICAL_SIMULATOR" and rec_fault["hardware"] is False
    assert rec_base["execution_class"] == "CLASSICAL_SIMULATOR" and rec_base["hardware"] is False

    with pytest.raises(ValueError, match="G3_G6_PROVENANCE_BLOCK"):
        build_syndrome_smoke_receipt(
            qasm_text=SYNDROME_5Q_X_Q1_QASM3,
            counts_c0_to_c4=fault_counts,
            execution_class="PHYSICAL_QPU",
        )
    with pytest.raises(ValueError, match="G3_G6_PROVENANCE_BLOCK"):
        build_syndrome_smoke_receipt(
            qasm_text=SYNDROME_5Q_X_Q1_QASM3,
            counts_c0_to_c4=fault_counts,
            hardware=True,
        )
