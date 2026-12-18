"""REP7 DD-idle arm: opt-in staggered XY4 in the ancilla-readout idle windows (no-reset design).

The staged REP7 campaign is NO-RESET: syndromes are parity differences s_r = m_r ^ m_{r-1}, so
there is no 3.344 us measure+reset window. The actual idle interval is the per-round ancilla
readout (measure_duration_s = 1.660 us on ibm_fez, as modeled in rep7_sim_dryrun), during which
the 7 data qubits idle. The DD arm fills exactly that window with a parity-enforced staggered
XY4 (4 pi pulses, even parity; odd sublattice shifted half a slot). Default arm stays
byte-identical so the committed baseline preregistration locks remain valid.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path

import pytest

pytest.importorskip("qiskit")  # 3.9 CI does not install qiskit (see .github/workflows/ci.yml)
import rfc8785
from qiskit import qpy

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_stage_module():
    script_path = REPO_ROOT / "scripts" / "rep7_preregister_and_stage.py"
    spec = importlib.util.spec_from_file_location("rep7_preregister_and_stage", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load_stage_module()
BITS = (0, 0, 0, 0, 0, 0, 0)
DATA_IDX = [2 * k for k in range(7)]
ANC_IDX = [2 * k + 1 for k in range(6)]


def _qpy_sha(circuits) -> str:
    buf = io.BytesIO()
    qpy.dump(circuits, buf)
    return hashlib.sha256(buf.getvalue()).hexdigest()


def test_baseline_arm_is_byte_identical_with_and_without_default_flag():
    a = mod.build_rep7_circuit(num_rounds=3, init_bits=BITS)
    b = mod.build_rep7_circuit(num_rounds=3, init_bits=BITS, idle_dd="none")
    assert _qpy_sha([a]) == _qpy_sha([b]) and a.name == b.name
    ca, ma = mod.build_rep7_manifest()
    cb, mb = mod.build_rep7_manifest(idle_dd="none")
    assert _qpy_sha(ca) == _qpy_sha(cb)
    pubs_a = [m for m in ma if m["kind"] == "rep7_pub"]
    pubs_b = [m for m in mb if m["kind"] == "rep7_pub"]
    assert [m["init_bits"] for m in pubs_a] == [m["init_bits"] for m in pubs_b]   # same RNG stream
    assert all(m.get("idle_dd", "none") == "none" for m in pubs_b)


def test_dd_arm_fills_exactly_the_readout_window_on_data_qubits_only():
    rounds = 3
    qc = mod.build_rep7_circuit(num_rounds=rounds, init_bits=BITS, idle_dd="staggered_xy4")
    assert qc.name.startswith("rep7_dd_staggered_xy4_R3_")
    ops = qc.count_ops()
    # XY4 = X-Y-X-Y: 2 x + 2 y per data qubit per round (4 pi pulses, even parity), R rounds
    assert ops.get("x", 0) == 7 * 2 * rounds and ops.get("y", 0) == 7 * 2 * rounds
    assert ops.get("delay", 0) == 7 * 4 * rounds
    # syndrome structure unchanged: 6 ancilla measures per round + 7 final data measures
    assert ops.get("measure", 0) == 6 * rounds + 7
    assert ops.get("cx", 0) == 12 * rounds
    per_qubit_delay: dict[int, int] = {}
    first_delay: dict[int, int] = {}
    for inst in qc.data:
        name = inst.operation.name
        if name == "delay":
            q = qc.find_bit(inst.qubits[0]).index
            assert inst.operation.unit == "ns"
            per_qubit_delay[q] = per_qubit_delay.get(q, 0) + int(inst.operation.duration)
            first_delay.setdefault(q, int(inst.operation.duration))
        elif name in ("x", "y"):
            assert qc.find_bit(inst.qubits[0]).index in DATA_IDX, "DD pulses must land on data qubits only"
    for dq in DATA_IDX:
        # delays + 4 pulse widths exactly fill the 1660 ns readout window each round
        assert per_qubit_delay[dq] == rounds * (mod.READOUT_WINDOW_NS - 4 * mod.DD_PULSE_NS)
    for q in ANC_IDX:
        assert q not in per_qubit_delay
    # staggered half-slot offset: odd-sublattice data qubits (k odd -> physical 2k) lead with
    # window//8 + seg, even-sublattice qubits lead with seg only
    w, p = mod.READOUT_WINDOW_NS, mod.DD_PULSE_NS
    even_first = (w - 4 * p) // 4
    odd_first = w // 8 + (w - w // 8 - 4 * p) // 4 + 1
    for k, dq in enumerate(DATA_IDX):
        assert first_delay[dq] == (odd_first if k % 2 == 1 else even_first)


def test_dd_arm_manifest_keeps_schedule_and_diverges_only_in_circuit_bodies():
    ca, ma = mod.build_rep7_manifest()
    cb, mb = mod.build_rep7_manifest(idle_dd="staggered_xy4")
    assert len(cb) == len(ca) == 42 and len(mb) == 42
    assert _qpy_sha(cb) != _qpy_sha(ca)
    for m in mb:
        if m["kind"] == "rep7_pub":
            assert m["idle_dd"] == "staggered_xy4" and m["rounds"] in mod.ROUNDS_SLATE
    # same PUB schedule (rounds/blocks/init bits), only circuit bodies differ
    assert [(m["kind"], m.get("rounds"), m.get("block"), m.get("init_bits")) for m in ma] == \
           [(m["kind"], m.get("rounds"), m.get("block"), m.get("init_bits")) for m in mb]


def test_invalid_idle_dd_mode_rejected():
    with pytest.raises(ValueError, match="idle_dd"):
        mod.build_rep7_circuit(num_rounds=1, init_bits=BITS, idle_dd="xy8")
    with pytest.raises(ValueError, match="idle_dd"):
        mod.build_rep7_manifest(idle_dd="xy8")


def test_submit_pubs_grouped_by_uniform_shots():
    # SamplerV2 rejects mixed shot counts in one run() ("Found: {512, 4096}"); the submit path must
    # split the 40 data PUBs (4096) from the 2 ECHO sentinels (512) into per-shot-count jobs.
    for idle_dd in ("none", "staggered_xy4"):
        circuits, meta = mod.build_rep7_manifest(idle_dd=idle_dd)
        groups = mod.group_pubs_by_shots(circuits, meta)
        assert sorted(groups) == [512, 4096]
        assert len(groups[4096]) == 40 and len(groups[512]) == 2
        for shots, group in groups.items():
            assert all(pub[2] == shots for pub in group)          # uniform within each run() call
        assert sum(len(g) for g in groups.values()) == len(circuits) == 42


def test_main_fails_closed_with_clear_message_when_qiskit_missing(monkeypatch, tmp_path):
    # system python3 without qiskit hits the ImportError fallback (QuantumCircuit = None);
    # main() must say so instead of dying with TypeError: 'NoneType' object is not callable
    monkeypatch.setattr(mod, "QuantumCircuit", None)
    monkeypatch.setattr(mod, "qpy", None)
    with pytest.raises(SystemExit, match="qiskit is not importable"):
        mod.main(["--mode", "sim-only", "--out", str(tmp_path / "x.json")])


def test_dd_arm_lock_is_self_consistent_and_isolated(tmp_path):
    out = tmp_path / "dd_lock.json"
    mod.main(["--mode", "sim-only", "--dd-arm", "staggered_xy4", "--out", str(out)])
    lock = json.loads(out.read_text(encoding="utf-8"))
    assert lock["campaign"] == "OSIRIS-QEC-REP7-PROSPECTIVE"
    assert lock["arm"] == "dd_idle_staggered_xy4"
    assert lock["hardware_submitted"] is False
    assert lock["pub_count"] == 42 and lock["total_shots_per_job"] == 164864
    arm = lock["idle_dd_arm"]
    assert arm["mode"] == "staggered_xy4" and arm["window_ns"] == 1660
    assert arm["pulses_per_data_qubit_per_round"] == 4 and arm["pulse_parity"] == "even"
    assert arm["half_slot_odd_sublattice_offset_ns"] == 1660 // 8
    assert "primary_3_dd_arm" in lock["hypotheses"]
    assert lock["qpy_sha256"] == _qpy_sha(mod.build_rep7_manifest(idle_dd="staggered_xy4")[0])
    claimed = lock.pop("preregistration_rfc8785_sha256")
    assert hashlib.sha256(rfc8785.dumps(lock)).hexdigest() == claimed


def test_baseline_lock_unchanged_by_dd_arm(tmp_path):
    out = tmp_path / "base_lock.json"
    mod.main(["--mode", "sim-only", "--out", str(out)])
    lock = json.loads(out.read_text(encoding="utf-8"))
    assert lock["arm"] == "baseline" and "idle_dd_arm" not in lock
    assert lock["qpy_sha256"] == _qpy_sha(mod.build_rep7_manifest()[0])
    assert lock["qpy_sha256"] != _qpy_sha(mod.build_rep7_manifest(idle_dd="staggered_xy4")[0])
    claimed = lock.pop("preregistration_rfc8785_sha256")
    assert hashlib.sha256(rfc8785.dumps(lock)).hexdigest() == claimed
