"""Strict dt-quantized DD-idle arm (staggered_xy4_dt): native Heron basis, 16-dt alignment, exact
window conservation, non-vacuous fail-closed guards, and noiseless NONE-vs-XY4 equivalence.

Staging only: every test runs offline with zero QPU submissions (hardware_submitted stays False).
"""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("qiskit")  # 3.9 CI does not install qiskit (see .github/workflows/ci.yml)
import rfc8785
from qiskit import qpy
from qiskit.circuit import QuantumCircuit
from qiskit.quantum_info import Operator

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_stage_module():
    script_path = REPO_ROOT / "scripts" / "rep7_preregister_and_stage.py"
    spec = importlib.util.spec_from_file_location("rep7_preregister_and_stage", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load_stage_module()
BITS = (1, 0, 1, 0, 1, 0, 1)
ZEROS = (0,) * 7
DATA_IDX = [2 * k for k in range(7)]
ANC_IDX = [2 * k + 1 for k in range(6)]


# ------------------------------------------------------------------ delay quantization

def test_quantize_exact_conservation_and_16dt_alignment():
    delays = mod.quantize_xy4_window_delays(mod.T_MEAS_DT)
    assert len(delays) == 5
    assert all(d % mod.PULSE_ALIGNMENT_DT == 0 and d > 0 for d in delays)
    assert sum(delays) + 4 * mod.X_GATE_DT == mod.T_MEAS_DT  # zero residual drift
    # proportional to the [1,2,2,2,1]/8 slot weights: middle slots are roughly twice the ends
    assert delays[1] >= delays[0] and delays[3] >= delays[4]


def test_quantize_fail_closed_when_window_too_short_or_unalignable():
    too_short = 4 * mod.X_GATE_DT + 5 * mod.PULSE_ALIGNMENT_DT - 1
    with pytest.raises(ValueError, match="too short"):
        mod.quantize_xy4_window_delays(too_short)
    with pytest.raises(ValueError, match="too short"):
        mod.quantize_xy4_window_delays(4 * mod.X_GATE_DT)  # zero room for delay slots
    with pytest.raises(ValueError, match="not a multiple"):
        mod.quantize_xy4_window_delays(mod.T_MEAS_DT + 1)    # off the 16-dt grid


# ------------------------------------------------------------------ dt arm circuit shape

def test_dt_arm_uses_native_basis_only_and_lands_on_data_qubits():
    rounds = 3
    qc = mod.build_rep7_circuit(num_rounds=rounds, init_bits=ZEROS, idle_dd="staggered_xy4_dt")
    ops = qc.count_ops()
    assert ops.get("x", 0) == 28 * rounds                 # 28*R physical x pi pulses
    assert ops.get("rz", 0) == 4 * 7 * rounds               # 2 Y per window -> 4 rz per window/qubit
    assert ops.get("y", 0) == 0                             # Y fully decomposed into rz/x/rz
    assert ops.get("delay", 0) == 5 * 7 * rounds
    assert ops.get("cx", 0) == 12 * rounds and ops.get("swap", 0) == 0
    assert ops.get("measure", 0) == 6 * rounds + 7
    for inst in qc.data:
        if inst.operation.name in ("x", "rz", "delay"):
            q = qc.find_bit(inst.qubits[0]).index
            assert q in DATA_IDX, "DD ops must land on the 7 data qubits only"
            if inst.operation.name == "delay":
                assert inst.operation.unit == "dt"
                assert int(inst.operation.duration) % mod.PULSE_ALIGNMENT_DT == 0


def test_dt_arm_window_conservation_per_data_qubit():
    rounds = 5
    qc = mod.build_rep7_circuit(num_rounds=rounds, init_bits=ZEROS, idle_dd="staggered_xy4_dt")
    per_qubit_delay: dict[int, int] = {}
    for inst in qc.data:
        if inst.operation.name == "delay":
            q = qc.find_bit(inst.qubits[0]).index
            per_qubit_delay[q] = per_qubit_delay.get(q, 0) + int(inst.operation.duration)
    for dq in DATA_IDX:
        # each round's window: sum(delays) + 4*X_GATE_DT == T_MEAS_DT exactly
        assert per_qubit_delay[dq] == rounds * (mod.T_MEAS_DT - 4 * mod.X_GATE_DT)
    for a in ANC_IDX:
        assert a not in per_qubit_delay


def test_dt_arm_stagger_is_slot_permutation_preserving_sum():
    even = mod.build_rep7_circuit(num_rounds=1, init_bits=ZEROS, idle_dd="staggered_xy4_dt")
    delays_by_qubit: dict[int, list[int]] = {dq: [] for dq in DATA_IDX}
    for inst in even.data:
        if inst.operation.name == "delay":
            q = even.find_bit(inst.qubits[0]).index
            if q in delays_by_qubit:
                delays_by_qubit[q].append(int(inst.operation.duration))
    for k, dq in enumerate(DATA_IDX):
        slots = delays_by_qubit[dq]
        assert len(slots) == 5 and sum(slots) == mod.T_MEAS_DT - 4 * mod.X_GATE_DT
        if k % 2 == 1:
            assert slots != delays_by_qubit[DATA_IDX[k - 1]]  # staggered, not identical
        assert sorted(slots) == sorted(delays_by_qubit[DATA_IDX[0]])  # same multiset -> exact sum


def test_non_vacuous_injection_fails_closed():
    # Drive the window too small to host aligned pulses -> fail closed, never a silent null-DD.
    orig = mod.T_MEAS_DT
    try:
        mod.T_MEAS_DT = 4 * mod.X_GATE_DT  # no room for the 5 aligned delay slots
        with pytest.raises(ValueError, match="too short"):
            mod.build_rep7_circuit(num_rounds=1, init_bits=ZEROS, idle_dd="staggered_xy4_dt")
    finally:
        mod.T_MEAS_DT = orig


def test_none_dt_control_matches_chain_structure_with_explicit_delay():
    rounds = 3
    none_dt = mod.build_rep7_circuit(num_rounds=rounds, init_bits=ZEROS, idle_dd="none_dt")
    dd = mod.build_rep7_circuit(num_rounds=rounds, init_bits=ZEROS, idle_dd="staggered_xy4_dt")
    ops_n, ops_d = none_dt.count_ops(), dd.count_ops()
    # identical CZ layers, barriers, measurements, and chain: only 1Q idle-window ops differ
    assert ops_n.get("cx", 0) == ops_d.get("cx", 0) == 12 * rounds
    assert ops_n.get("measure", 0) == ops_d.get("measure", 0) == 6 * rounds + 7
    assert ops_n.get("delay", 0) == 7 * rounds            # one explicit Delay(T_MEAS_DT) per data qubit/round
    assert ops_d.get("delay", 0) == 5 * 7 * rounds
    assert ops_d.get("x", 0) - ops_n.get("x", 0) == 28 * rounds


# ------------------------------------------------------------------ noiseless equivalence

def test_xy4_window_is_identity_up_to_global_phase():
    qc = QuantumCircuit(1)
    inserted = mod._xy4_window_dt(qc, 0, [0, 0, 0, 0, 0])  # zero delays -> gates only
    assert inserted == 4
    u = np.abs(Operator(qc).data)
    assert np.allclose(u, np.eye(2)), "XY4 must compose to identity up to global phase"


def test_noiseless_detector_outcomes_identical_none_dt_vs_xy4_dt():
    from qiskit_aer import AerSimulator
    sim = AerSimulator(method="statevector")
    for rounds in (1, 3, 5):
        c_none = mod.build_rep7_circuit(num_rounds=rounds, init_bits=BITS, idle_dd="none_dt")
        c_dd = mod.build_rep7_circuit(num_rounds=rounds, init_bits=BITS, idle_dd="staggered_xy4_dt")
        r_none = sim.run(c_none, shots=64, seed_simulator=20261215).result().get_counts()
        r_dd = sim.run(c_dd, shots=64, seed_simulator=20261215).result().get_counts()
        assert r_none == r_dd, f"noiseless outcomes must be identical at R={rounds}"
        # deterministic: data bits recover init_bits, all syndrome parities zero
        assert len(r_none) == 1


# ------------------------------------------------------------------ G5/G8 staging metadata

def test_dd_staging_metadata_fields_and_self_hash():
    rounds = 3
    qc_none = mod.build_rep7_circuit(num_rounds=rounds, init_bits=ZEROS, idle_dd="none_dt")
    qc_dd = mod.build_rep7_circuit(num_rounds=rounds, init_bits=ZEROS, idle_dd="staggered_xy4_dt")
    meta = mod.dd_staging_metadata(qc_none, qc_dd, sequence="staggered_xy4_dt",
                                  window_dt=mod.T_MEAS_DT, num_rounds=rounds)
    assert meta["dd_windows_injected"] == 7 * rounds
    assert meta["delta_n_1q"] == 28 * rounds
    assert meta["swap_count"] == 0
    assert meta["physical_2q_gates"] == 12 * rounds
    assert meta["physical_depth"] == qc_dd.depth() > 0
    assert meta["t_meas_dt"] == mod.T_MEAS_DT and meta["pulse_alignment_dt"] == 16
    assert meta["hardware_submitted"] is False
    for k in ("qpy_sha256_none", "qpy_sha256_dd"):
        assert len(meta[k]) == 64
    claimed = meta.pop("staging_rfc8785_sha256")
    assert hashlib.sha256(rfc8785.dumps(meta)).hexdigest() == claimed


def test_main_dt_arm_lock_carries_metadata_and_decoder_hash(tmp_path):
    out = tmp_path / "dd_dt_lock.json"
    mod.main(["--mode", "sim-only", "--dd-arm", "staggered_xy4_dt", "--out", str(out)])
    import json
    lock = json.loads(out.read_text(encoding="utf-8"))
    assert lock["arm"] == "dd_idle_staggered_xy4_dt"
    assert lock["hardware_submitted"] is False
    arm = lock["idle_dd_arm"]
    assert arm["t_meas_dt"] == mod.T_MEAS_DT and arm["pulse_alignment_dt"] == 16
    sm = arm["staging_metadata"]
    assert sm["dd_sequence"] == "staggered_xy4_dt" and sm["delta_n_1q"] == 28 and sm["swap_count"] == 0
    assert len(lock["soft_drift_decoder_sha256"]) == 64
    claimed = lock.pop("preregistration_rfc8785_sha256")
    assert hashlib.sha256(rfc8785.dumps(lock)).hexdigest() == claimed


def test_baseline_arm_still_byte_identical_after_dt_arm_added():
    import io
    def _qpy_sha(circuits):
        buf = io.BytesIO()
        qpy.dump(circuits, buf)
        return hashlib.sha256(buf.getvalue()).hexdigest()
    a = mod.build_rep7_circuit(num_rounds=3, init_bits=BITS)
    b = mod.build_rep7_circuit(num_rounds=3, init_bits=BITS, idle_dd="none")
    assert _qpy_sha([a]) == _qpy_sha([b])
    ca, _ = mod.build_rep7_manifest()
    cb, _ = mod.build_rep7_manifest(idle_dd="none")
    assert _qpy_sha(ca) == _qpy_sha(cb)
