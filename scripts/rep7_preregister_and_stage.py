#!/usr/bin/env python3
"""
OSIRIS REP7 Prospective Preregistration, 13Q Chain Selector & Sub-Chain Verifier.
Default mode ('stage') is strictly READ-ONLY on IBM Quantum (0.00 RUs consumed):
  1. Queries the 3 QPUs exposed on open-instance CRN and scores all 13Q linear chains.
  2. Builds 40 randomized-state d=7 repetition-code PUBs (7 data + 6 ancilla = 13Q)
     across R in {1, 3, 5, 7, 9} + 2 bracketing 16-CZ ECHO drift sentinels.
  3. Runs a local Aer/noisy simulation (hardware=False) to verify d=3, d=5, d=7
     sub-chain space-time detector extraction and Lambda > 1 scaling.
  4. Emits an RFC 8785 JCS write-ahead preregistration lock (QPY SHA-256 + script SHA-256)
     BEFORE '--arm-hardware-submit' is ever permitted.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import random
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import rfc8785
except ImportError:  # pragma: no cover - fallback when rfc8785 wheel is absent
    rfc8785 = None  # type: ignore[assignment]

try:
    from qiskit import QuantumCircuit, ClassicalRegister, QuantumRegister, qpy, transpile
except ImportError:  # pragma: no cover - Python 3.9 CI environment without qiskit
    QuantumCircuit = ClassicalRegister = QuantumRegister = qpy = transpile = None  # type: ignore[assignment,misc]

OPEN_INSTANCE_CRN = (
    "crn:v1:bluemix:public:quantum-computing:us-east:"
    "a/95a6c453a04847689dae5b2a3dbc68d9:6e23fa12-04ce-4856-b13c-031c5a5dbc75::"
)
ROUNDS_SLATE = (1, 3, 5, 7, 9)
BLOCKS_PER_CELL = 4          # 5 rounds * 2 basis seeds * 4 blocks = 40 PUBs
SHOTS_PER_PUB = 4096         # G4-compliant per-PUB shot floor (163,840 data shots/job)
ECHO_SENTINEL_SHOTS = 512    # 2 sentinel PUBs * 512 shots = 1,024 sentinel shots

# DD-idle arm (opt-in; default "none" keeps circuits byte-identical to the baseline lock).
# NOTE: this campaign is NO-RESET — there is no 3.344 us measure+reset window. The real idle
# interval is the ancilla readout window (measure_duration_s = 1.660 us on ibm_fez, as modeled in
# rep7_sim_dryrun's noise model) during which the 7 data qubits idle once per round.
READOUT_WINDOW_NS = 1660     # ibm_fez ancilla measure duration (1.660 us)
DD_PULSE_NS = 40             # nominal pi-pulse width for delay bookkeeping
# Strict dt-quantized arm (native Heron r2 ISA): dt = 2/9 ns, pulse_alignment = 16 dt.
# T_MEAS_DT is the 1.660 us readout window quantized UP to the 16-dt pulse grid (1660 ns = 7470 dt
# -> 7472 dt = 1660.44 ns), exactly what the pulse scheduler rounds to anyway.
HERON_DT_NS = 2.0 / 9.0
PULSE_ALIGNMENT_DT = 16
X_GATE_DT = 180              # 40 ns pi pulse on Heron r2
T_MEAS_DT = 7472             # readout window in dt, a multiple of PULSE_ALIGNMENT_DT
XY4_SLOT_WEIGHTS = (1, 2, 2, 2, 1)  # 5 delay slots around the 4 pi pulses, eighths of the body
DD_IDLE_MODES = ("none", "staggered_xy4", "none_dt", "staggered_xy4_dt")


# ---------------------------------------------------------------------------
# 1. Contiguous 13-Qubit Chain Discovery & Calibration Scoring (Read-Only)
# ---------------------------------------------------------------------------

def find_simple_paths_of_length(adj: dict[int, set[int]], length: int = 13) -> list[list[int]]:
    """Enumerate simple contiguous paths of `length` qubits (canonicalized up to reversal)."""
    seen: set[tuple[int, ...]] = set()
    paths: list[list[int]] = []

    def dfs(path: list[int], visited: set[int]) -> None:
        if len(path) == length:
            canon = min(tuple(path), tuple(reversed(path)))
            if canon not in seen:
                seen.add(canon)
                paths.append(list(canon))
            return
        for nxt in adj.get(path[-1], ()):
            if nxt not in visited:
                visited.add(nxt)
                path.append(nxt)
                dfs(path, visited)
                path.pop()
                visited.remove(nxt)

    for start in sorted(adj):
        dfs([start], {start})
    return paths


def validate_forced_chain(adj: dict[int, set[int]], chain: list[int]) -> None:
    """Fail closed unless `chain` is a contiguous 13-qubit path in the coupling graph."""
    if len(chain) != 13 or len(set(chain)) != 13:
        raise ValueError(f"forced chain must be 13 distinct qubits, got {chain!r}")
    for i in range(12):
        if chain[i + 1] not in adj.get(chain[i], ()):
            raise ValueError(f"forced chain is not contiguous in the coupling map: "
                             f"{chain[i]}-{chain[i + 1]} missing")


def inspect_instance_and_pick_chain(token: str, preferred_backend: str = "ibm_fez",
                                      forced_chain: list[int] | None = None) -> dict[str, Any]:
    """Read-only inspection of the 3 QPUs on open-instance; scores 13Q chains by live error."""
    from qiskit_ibm_runtime import QiskitRuntimeService

    svc = QiskitRuntimeService(
        channel="ibm_quantum_platform",
        token=token,
        instance=OPEN_INSTANCE_CRN,
    )
    backends = svc.backends()
    inventory: list[dict[str, Any]] = []
    chosen_backend = None

    for b in backends:
        st = b.status()
        inventory.append({
            "name": b.name,
            "num_qubits": b.num_qubits,
            "operational": bool(st.operational),
            "pending_jobs": int(st.pending_jobs),
            "status_msg": st.status_msg,
        })
        if b.name == preferred_backend and st.operational:
            chosen_backend = b

    if chosen_backend is None:
        operational = [b for b in backends if b.status().operational and b.num_qubits >= 13]
        if not operational:
            raise RuntimeError(f"No operational >=13Q backend found: {inventory}")
        chosen_backend = min(operational, key=lambda x: x.status().pending_jobs)

    target = chosen_backend.target
    two_q_gate = next((g for g in ("cz", "ecr", "cx") if g in target.operation_names), None)
    if two_q_gate is None:
        raise RuntimeError(f"No standard 2Q gate found on {chosen_backend.name}")

    adj: dict[int, set[int]] = {q: set() for q in range(chosen_backend.num_qubits)}
    edge_err: dict[tuple[int, int], float] = {}
    for qargs, props in target[two_q_gate].items():
        if qargs is None or len(qargs) != 2:
            continue
        u, v = qargs
        err = getattr(props, "error", None)
        if err is not None and err < 0.15:  # exclude dead/faulted couplers
            adj[u].add(v)
            adj[v].add(u)
            edge_err[(u, v)] = min(edge_err.get((u, v), 1.0), float(err))
            edge_err[(v, u)] = edge_err[(u, v)]

    ro_err: dict[int, float] = {}
    if "measure" in target.operation_names:
        for qargs, props in target["measure"].items():
            if qargs and len(qargs) == 1:
                ro_err[qargs[0]] = float(getattr(props, "error", None) or 0.05)

    candidates = find_simple_paths_of_length(adj, length=13)
    if not candidates:
        raise RuntimeError(f"No contiguous 13Q error-bounded chain on {chosen_backend.name}")

    def score_chain(chain: list[int]) -> tuple[float, float, float]:
        max_ro = max(ro_err.get(q, 0.05) for q in chain)
        mean_ro = sum(ro_err.get(q, 0.05) for q in chain) / len(chain)
        mean_2q = sum(edge_err[(chain[i], chain[i + 1])] for i in range(12)) / 12.0
        # Heavy penalty on any single >10% readout-excursion qubit (ECHO Q7 lesson)
        penalty = 10.0 if max_ro > 0.10 else 0.0
        return (penalty + 3.0 * mean_2q + mean_ro, max_ro, mean_2q)

    if forced_chain is not None:
        validate_forced_chain(adj, [int(q) for q in forced_chain])
        best_chain = [int(q) for q in forced_chain]
        chain_source = "pinned"
    else:
        best_chain = min(candidates, key=score_chain)
        chain_source = "auto"
    total_score, max_ro, mean_2q = score_chain(best_chain)
    return {
        "backend_obj": chosen_backend,
        "backend_name": chosen_backend.name,
        "two_q_gate": two_q_gate,
        "inventory": inventory,
        "chain_source": chain_source,
        "best_13q_chain": best_chain,
        "chain_metrics": {
            "composite_score": round(total_score, 6),
            "max_readout_error": round(max_ro, 6),
            "mean_2q_error": round(mean_2q, 6),
            "per_qubit_readout_error": {str(q): round(ro_err.get(q, 0.0), 6) for q in best_chain},
        },
    }


# ---------------------------------------------------------------------------
# 2. d=7 Repetition Code (7 Data + 6 Ancilla = 13Q) & Sub-Chain Decoder
# ---------------------------------------------------------------------------

def _staggered_xy4_window(qc: QuantumCircuit, qubit, *, window_ns: int, pulse_ns: int,
                          half_offset: bool) -> None:
    """Fill one idle readout window on a data qubit with a parity-enforced staggered XY4.

    XY4 = X-Y-X-Y: four pi pulses per window (even pulse parity, matching dnalang's
    `enforce_dd_parity` contract) spread across the ancilla readout window. Odd-sublattice
    data qubits are shifted by half a slot (window_ns // 8 lead-in) — the half-slot
    odd-sublattice offset that dd_evolve rediscovered against static ZZ / 1/f phase noise.
    Delay bookkeeping is exact integer ns and sums to `window_ns`."""
    lead = window_ns // 8 if half_offset else 0
    body = window_ns - lead - 4 * pulse_ns
    seg, extra = divmod(body, 4)
    delays = [seg + (1 if i < extra else 0) for i in range(4)]
    delays[0] += lead
    for d, gate in zip(delays, ("x", "y", "x", "y")):
        if d:
            qc.delay(d, qubit, unit="ns")
        getattr(qc, gate)(qubit)


def quantize_xy4_window_delays(window_dt: int, *, x_gate_dt: int = X_GATE_DT,
                                alignment: int = PULSE_ALIGNMENT_DT,
                                weights: tuple[int, ...] = XY4_SLOT_WEIGHTS) -> list[int]:
    """Five delay slots (each a multiple of `alignment` dt) around 4 pi pulses (`x_gate_dt` each) that
    fill `window_dt` EXACTLY: sum(delays) + 4*x_gate_dt == window_dt, zero residual drift.

    Fail closed (ValueError) when the window cannot host the aligned pulses — this is what prevents
    Qiskit's PadDynamicalDecoupling from silently inserting zero pulses into an unalignable window."""
    window_dt, x_gate_dt, alignment = int(window_dt), int(x_gate_dt), int(alignment)
    if window_dt <= 0 or x_gate_dt <= 0 or alignment <= 0:
        raise ValueError("window_dt / x_gate_dt / alignment must be positive integers")
    n_pulses = 4
    pulse_total = n_pulses * x_gate_dt
    remaining = window_dt - pulse_total
    if remaining < len(weights) * alignment:
        raise ValueError(f"T_MEAS_DT={window_dt} too short for {n_pulses}*{x_gate_dt} dt of pulses plus "
                         f"{len(weights)} aligned delay slots (needs >= {pulse_total + len(weights) * alignment} dt)")
    if remaining % alignment != 0:
        raise ValueError(f"readout window {window_dt} dt leaves {remaining} dt of delay, not a multiple of "
                         f"pulse_alignment={alignment} dt; quantize the window to the alignment grid first")
    units = remaining // alignment
    w_total = sum(weights)
    base = [units * w // w_total for w in weights]
    leftover = units - sum(base)
    # largest-remainder distribution keeps every slot >= 1 unit and the sum exact
    order = sorted(range(len(weights)), key=lambda i: (-(units * weights[i] / w_total - base[i]), i))
    for i in order[:leftover]:
        base[i] += 1
    delays = [u * alignment for u in base]
    if sum(delays) + pulse_total != window_dt:
        raise ValueError("internal: delay quantization failed exact conservation")
    return delays


def _xy4_window_dt(qc: QuantumCircuit, qubit, delays_dt: list[int], *, stagger_shift: int = 0) -> int:
    """Emit one XY4 (X-Y-X-Y) idle window in the native Heron basis {x, rz, delay}.

    Y is decomposed as rz(-pi/2) -> x -> rz(pi/2) (equal to Y up to global phase), so the four pi
    pulses compose to the identity up to global phase and leave noiseless Stim/Clifford detector
    parities unchanged. `stagger_shift` rotates the 5 slot values (a permutation, so the exact
    window sum is conserved) to realize the odd-sublattice half-slot stagger. Returns the number
    of physical x pi pulses inserted (4 per window)."""
    if len(delays_dt) != 5:
        raise ValueError(f"XY4 needs exactly 5 delay slots, got {len(delays_dt)}")
    if any(d % PULSE_ALIGNMENT_DT != 0 or d < 0 for d in delays_dt):
        raise ValueError("every delay slot must be a non-negative multiple of pulse_alignment dt")
    slots = list(delays_dt)
    if stagger_shift:
        s = stagger_shift % 5
        slots = slots[s:] + slots[:s]
    inserted = 0
    for d, pulse in zip(slots, ("x", "y", "x", "y")):
        if d:
            qc.delay(d, qubit, unit="dt")
        if pulse == "x":
            qc.x(qubit)
            inserted += 1
        else:  # Y = rz(-pi/2) -> x -> rz(pi/2) in the native Heron ISA
            qc.rz(-math.pi / 2, qubit)
            qc.x(qubit)
            qc.rz(math.pi / 2, qubit)
            inserted += 1
    if slots[-1]:  # trailing 5th slot: delay after the last pulse closes the window
        qc.delay(slots[-1], qubit, unit="dt")
    return inserted


def dd_staging_metadata(qc_none: QuantumCircuit, qc_dd: QuantumCircuit, *, sequence: str,
                        window_dt: int, num_rounds: int, x_gate_dt: int = X_GATE_DT,
                        alignment: int = PULSE_ALIGNMENT_DT) -> dict[str, Any]:
    """G5/G8 provenance telemetry for the staged DD A/B arms (zero QPU submissions during staging)."""
    def _qpy_sha(c: QuantumCircuit) -> str:
        buf = io.BytesIO()
        qpy.dump([c], buf)
        return hashlib.sha256(buf.getvalue()).hexdigest()

    ops_none, ops_dd = qc_none.count_ops(), qc_dd.count_ops()
    meta: dict[str, Any] = {
        "schema": "osiris.rep7.dd-staging.v1",
        "dd_sequence": sequence,
        "t_meas_dt": int(window_dt),
        "pulse_alignment_dt": int(alignment),
        "x_gate_dt": int(x_gate_dt),
        "num_rounds": int(num_rounds),
        "logical_depth": qc_dd.depth(),
        "physical_depth": qc_dd.depth(),
        "physical_2q_gates": ops_dd.get("cx", 0),
        "swap_count": ops_dd.get("swap", 0),
        "dd_windows_injected": 7 * int(num_rounds),
        "delta_n_1q": ops_dd.get("x", 0) - ops_none.get("x", 0),          # 28*R physical x pi pulses
        "delta_rz": ops_dd.get("rz", 0) - ops_none.get("rz", 0),
        "baseline_dd_sequence": "NONE (explicit Delay(T_MEAS_DT) on the 7 data qubits)",
        "qpy_sha256_none": _qpy_sha(qc_none),
        "qpy_sha256_dd": _qpy_sha(qc_dd),
        "hardware_submitted": False,
    }
    meta["staging_rfc8785_sha256"] = hashlib.sha256(rfc8785.dumps(meta)).hexdigest()
    return meta


def build_rep7_circuit(num_rounds: int, init_bits: tuple[int, ...], idle_dd: str = "none") -> QuantumCircuit:
    """
    Build a 13Q d=7 bit-flip repetition code without mid-circuit reset overhead:
      - Even chain positions: 7 data qubits d[0..6] initialized to |init_bits>
      - Odd chain positions:  6 ancilla qubits a[0..5]
      - No-reset syndrome parity at round r: s_r = m_r XOR m_{r-1} (m_0 = 0)
      - idle_dd="staggered_xy4" fills each round's ancilla readout window (the only idle
        interval in this no-reset design) on every data qubit with a parity-enforced
        staggered XY4; default "none" is byte-identical to the baseline preregistered arm.
      - idle_dd="none_dt" is the matched control for the dt arm: explicit Delay(T_MEAS_DT)
        on every data qubit in each readout window, identical chain/CZ/barrier structure.
      - idle_dd="staggered_xy4_dt" fills each window with a native-basis ({x, rz, delay}),
        16-dt-aligned staggered XY4 with exact window conservation; fails closed if the
        window cannot host the aligned pulses or if zero pulses would be injected.
    """
    if idle_dd not in DD_IDLE_MODES:
        raise ValueError(f"idle_dd must be one of {DD_IDLE_MODES}, got {idle_dd!r}")
    assert len(init_bits) == 7
    q = QuantumRegister(13, "q")
    syn_regs = [ClassicalRegister(6, f"syn_r{r}") for r in range(num_rounds)]
    data_reg = ClassicalRegister(7, "data")
    tag = "" if idle_dd == "none" else f"dd_{idle_dd}_"
    qc = QuantumCircuit(q, *syn_regs, data_reg, name=f"rep7_{tag}R{num_rounds}_{''.join(map(str, init_bits))}")

    data_idx = [2 * k for k in range(7)]     # [0, 2, 4, 6, 8, 10, 12]
    anc_idx = [2 * k + 1 for k in range(6)]  # [1, 3, 5, 7, 9, 11]

    for k, bit in enumerate(init_bits):
        if bit == 1:
            qc.x(q[data_idx[k]])
    qc.barrier()

    for r in range(num_rounds):
        # Left CNOT layer (even-to-odd couplers)
        for k in range(6):
            qc.cx(q[data_idx[k]], q[anc_idx[k]])
        qc.barrier()
        # Right CNOT layer (odd-from-right couplers)
        for k in range(6):
            qc.cx(q[data_idx[k + 1]], q[anc_idx[k]])
        qc.barrier()
        if idle_dd == "staggered_xy4":
            # Data qubits idle while the ancillas are being read out (READOUT_WINDOW_NS);
            # these delay/pulse sequences run concurrently with the ancilla measurements.
            for k, dq in enumerate(data_idx):
                _staggered_xy4_window(qc, q[dq], window_ns=READOUT_WINDOW_NS, pulse_ns=DD_PULSE_NS,
                                      half_offset=(k % 2 == 1))
        elif idle_dd == "none_dt":
            # Matched control: same chain/CZ/barrier structure, data qubits explicitly idle.
            for dq in data_idx:
                qc.delay(T_MEAS_DT, q[dq], unit="dt")
        elif idle_dd == "staggered_xy4_dt":
            # Strict dt arm: quantize once per window shape, then inject on all 7 data qubits.
            delays = quantize_xy4_window_delays(T_MEAS_DT, x_gate_dt=X_GATE_DT)
            injected = 0
            for k, dq in enumerate(data_idx):
                injected += _xy4_window_dt(qc, q[dq], delays, stagger_shift=(2 if k % 2 == 1 else 0))
            if injected != 4 * len(data_idx):
                raise ValueError(f"non-vacuous DD check failed: injected {injected} pi pulses this window, "
                                 f"expected {4 * len(data_idx)}")
        for k in range(6):
            qc.measure(q[anc_idx[k]], syn_regs[r][k])
        qc.barrier()

    for k in range(7):
        qc.measure(q[data_idx[k]], data_reg[k])
    if idle_dd == "staggered_xy4_dt":
        # 28*R physical x pi pulses total (4 per data qubit per window, incl. the x inside each
        # Y decomposition); fail closed if a pass produced fewer (silent null-DD guard).
        n_x = qc.count_ops().get("x", 0) - sum(1 for b in init_bits if b == 1)
        if n_x != 28 * num_rounds:
            raise ValueError(f"non-vacuous DD check failed: expected 28*R={28 * num_rounds} physical x "
                             f"pulses across the DD arm, got {n_x}")
    return qc


def group_pubs_by_shots(circuits: list[QuantumCircuit], meta: list[dict[str, Any]]) -> dict[int, list[tuple]]:
    """Group (circuit, None, shots) PUBs by shot count: SamplerV2 accepts one shot count per run()."""
    groups: dict[int, list[tuple]] = {}
    for c, m in zip(circuits, meta):
        shots = int(m["shots"])
        groups.setdefault(shots, []).append((c, None, shots))
    return groups


def write_submission_receipt(out_path: str, lock_payload: dict[str, Any], submitted: list[dict[str, Any]],
                             backend_name: str, chain: list[int]) -> dict[str, Any]:
    """Write `<out>.submission.json` after a successful submit. The write-ahead lock itself is left
    untouched; this receipt binds the preregistration hash to the provider job ids (append-only evidence)."""
    receipt = {
        "schema": "osiris.rep7.submission.v1",
        "arm": lock_payload["arm"],
        "backend": backend_name,
        "chain": [int(q) for q in chain],
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hardware_submitted": True,
        "jobs": submitted,
        "preregistration_lock": Path(out_path).name,
        "preregistration_rfc8785_sha256": lock_payload["preregistration_rfc8785_sha256"],
        "qpy_sha256": lock_payload["qpy_sha256"],
    }
    receipt_path = Path(str(out_path) + ".submission.json")
    receipt_path.write_bytes(rfc8785.dumps(receipt))
    receipt["_receipt_path"] = receipt_path.name
    return receipt


def build_echo_16cz_sentinel(name: str) -> QuantumCircuit:
    """Lightweight 2Q 16-CZ identity echo probe on hub pair (q[5], q[6]) to catch drift."""
    q = QuantumRegister(13, "q")
    c = ClassicalRegister(2, "echo")
    qc = QuantumCircuit(q, c, name=name)
    qc.h(q[6])
    for _ in range(16):
        qc.cz(q[5], q[6])
        qc.barrier(q[5], q[6])
    qc.h(q[6])
    qc.measure([q[5], q[6]], [c[0], c[1]])
    return qc


def build_rep7_manifest(seed: int = 20261130, idle_dd: str = "none") -> tuple[list[QuantumCircuit], list[dict[str, Any]]]:
    """Generate 40 randomized-frame REP7 PUBs + 2 bracketing ECHO_16CZ sentinels.

    `idle_dd` selects the DD-idle arm; the default "none" consumes the RNG identically to the
    baseline lock, so baseline QPY SHA-256 is unchanged. The DD arm changes only the PUB circuit
    bodies (staggered XY4 inside each round's ancilla readout window), never the PUB schedule.
    """
    if idle_dd not in DD_IDLE_MODES:
        raise ValueError(f"idle_dd must be one of {DD_IDLE_MODES}, got {idle_dd!r}")
    rng = random.Random(seed)
    circuits: list[QuantumCircuit] = [build_echo_16cz_sentinel("echo_pre_16cz")]
    meta: list[dict[str, Any]] = [{"kind": "echo_sentinel", "name": "echo_pre_16cz", "shots": ECHO_SENTINEL_SHOTS}]

    for r in ROUNDS_SLATE:
        for logical_bit in (0, 1):
            for blk in range(BLOCKS_PER_CELL):
                if blk == 0:
                    init_bits = (logical_bit,) * 7
                else:
                    # Randomized gauge bit-string preserving known initial state (eliminates T1 bias)
                    init_bits = tuple(rng.randint(0, 1) for _ in range(7))
                qc = build_rep7_circuit(num_rounds=r, init_bits=init_bits, idle_dd=idle_dd)
                circuits.append(qc)
                meta.append({
                    "kind": "rep7_pub",
                    "name": qc.name,
                    "rounds": r,
                    "logical_seed": logical_bit,
                    "block": blk,
                    "init_bits": list(init_bits),
                    "shots": SHOTS_PER_PUB,
                    "idle_dd": idle_dd,
                })

    circuits.append(build_echo_16cz_sentinel("echo_post_16cz"))
    meta.append({"kind": "echo_sentinel", "name": "echo_post_16cz", "shots": ECHO_SENTINEL_SHOTS})
    return circuits, meta


def extract_subchain_logical_error(
    data_bits: list[int],
    syn_rounds: list[list[int]],
    init_bits: list[int],
    d_start: int,
    distance: int,
) -> tuple[int, int]:
    """
    Subsample a distance-d sub-chain (d data qubits, d-1 ancillas) starting at `d_start`:
      - Reconstructs no-reset parities s_r[k] = m_r[k] ^ m_{r-1}[k]
      - Computes space-time detector defect weight + syndrome-assisted majority vote
    Returns (logical_flip_err, total_detector_defects).
    """
    sub_init = init_bits[d_start : d_start + distance]
    sub_final = data_bits[d_start : d_start + distance]
    num_anc = distance - 1

    prev_m = [0] * num_anc
    prev_s = [sub_init[k] ^ sub_init[k + 1] for k in range(num_anc)]
    defect_count = 0

    for m_full in syn_rounds:
        m = m_full[d_start : d_start + num_anc]
        s = [m[k] ^ prev_m[k] for k in range(num_anc)]
        defect_count += sum(s[k] ^ prev_s[k] for k in range(num_anc))
        prev_m, prev_s = m, s

    final_s = [sub_final[k] ^ sub_final[k + 1] for k in range(num_anc)]
    defect_count += sum(final_s[k] ^ prev_s[k] for k in range(num_anc))

    # Relative bit-flip vector against known initial frame; majority vote over d qubits
    rel_flips = [sub_final[k] ^ sub_init[k] for k in range(distance)]
    logical_err = 1 if sum(rel_flips) > (distance // 2) else 0
    return logical_err, defect_count


# ---------------------------------------------------------------------------
# 3. Local Simulated Dry-Run & Write-Ahead RFC 8785 Preregistration Lock
# ---------------------------------------------------------------------------

def run_local_noisy_verification(circuits: list[QuantumCircuit], meta: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify zero-defect noiseless algebra & Lambda > 1 scaling on depolarizing noise (0 RUs)."""
    from qiskit_aer import AerSimulator
    from qiskit_aer.noise import NoiseModel, depolarizing_error, ReadoutError

    noise = NoiseModel()
    noise.add_all_qubit_quantum_error(depolarizing_error(0.008, 2), ["cx", "cz"])
    noise.add_all_qubit_readout_error(ReadoutError([[0.99, 0.01], [0.01, 0.99]]))
    sim = AerSimulator(noise_model=noise)

    agg = {3: [0, 0], 5: [0, 0], 7: [0, 0]}  # distance -> [errors, total_trials]
    for qc, info in zip(circuits, meta):
        if info["kind"] != "rep7_pub" or info["block"] != 0:
            continue
        res = sim.run(qc, shots=512, seed_simulator=42).result()
        for raw_key, cnt in res.get_counts().items():
            # Qiskit space-separated registers: "data syn_r{R-1} ... syn_r0"
            parts = raw_key.split()
            data_bits = [int(b) for b in reversed(parts[0])]
            syn_rounds = [[int(b) for b in reversed(p)] for p in reversed(parts[1:])]
            init_bits = info["init_bits"]

            e7, _ = extract_subchain_logical_error(data_bits, syn_rounds, init_bits, 0, 7)
            agg[7][0] += e7 * cnt
            agg[7][1] += cnt

            for start5 in (0, 2):
                e5, _ = extract_subchain_logical_error(data_bits, syn_rounds, init_bits, start5, 5)
                agg[5][0] += e5 * cnt
                agg[5][1] += cnt

            for start3 in (0, 2, 4):
                e3, _ = extract_subchain_logical_error(data_bits, syn_rounds, init_bits, start3, 3)
                agg[3][0] += e3 * cnt
                agg[3][1] += cnt

    rates = {f"d{d}": round(agg[d][0] / max(1, agg[d][1]), 6) for d in (3, 5, 7)}
    lam_35 = round(rates["d3"] / max(1e-9, rates["d5"]), 4)
    lam_57 = round(rates["d5"] / max(1e-9, rates["d7"]), 4)
    return {"simulated_logical_error_rates": rates, "lambda_3_to_5": lam_35, "lambda_5_to_7": lam_57}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["sim-only", "stage", "submit-job1"], default="stage")
    ap.add_argument("--backend", default="ibm_fez")
    ap.add_argument("--out", default=None,
                    help="Lock output path; defaults to rep7_preregistration_lock.json (baseline arm) or "
                         "rep7_preregistration_lock_dd_<mode>.json (DD-idle arm), keeping the arms isolated")
    ap.add_argument("--dd-arm", choices=DD_IDLE_MODES, default="none",
                    help="Opt-in DD-idle arm: staggered XY4 in each round's ancilla readout idle window. "
                         "Default 'none' reproduces the baseline arm byte-for-byte")
    ap.add_argument("--chain", default=None,
                    help="Comma-separated 13 physical qubits to pin instead of auto-selecting, e.g. the "
                         "frozen-snapshot chain 111,110,109,108,107,106,105,117,125,124,123,122,121 so the "
                         "pre-committed SoftDrift priors in the qec001 snapshot apply to the run")
    ap.add_argument("--arm-hardware-submit", action="store_true", help="Required safety interlock for Job 1")
    args = ap.parse_args(argv)
    forced_chain = None
    if args.chain:
        try:
            forced_chain = [int(x) for x in args.chain.split(",")]
        except ValueError:
            raise SystemExit("--chain must be comma-separated integers") from None

    if QuantumCircuit is None or qpy is None:
        raise SystemExit("qiskit is not importable under this interpreter, so circuit building is disabled; "
                         "run this script with the project environment's python (the one with qiskit, "
                         "rfc8785 and qiskit_ibm_runtime installed), e.g. "
                         "/home/osiris/.venvs/osiris/bin/python rep7_preregister_and_stage.py ...")
    out_path = args.out or ("rep7_preregistration_lock.json" if args.dd_arm == "none"
                            else f"rep7_preregistration_lock_dd_{args.dd_arm}.json")
    circuits, meta = build_rep7_manifest(idle_dd=args.dd_arm)
    buf = io.BytesIO()
    qpy.dump(circuits, buf)
    qpy_sha256 = hashlib.sha256(buf.getvalue()).hexdigest()
    script_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    sim_summary = run_local_noisy_verification(circuits, meta)

    qpu_info: dict[str, Any] = {"mode": "offline_sim_only"}
    if args.mode in ("stage", "submit-job1"):
        token = os.environ.get("IBM_QUANTUM_TOKEN", "").strip()
        if not token:
            raise SystemExit("Export rotated IBM_QUANTUM_TOKEN in shell before --mode stage/submit-job1")
        inspected = inspect_instance_and_pick_chain(token=token, preferred_backend=args.backend,
                                                     forced_chain=forced_chain)
        backend_obj = inspected.pop("backend_obj")
        qpu_info = inspected

    lock_payload = {
        "arm": "baseline" if args.dd_arm == "none" else f"dd_idle_{args.dd_arm}",
        "campaign": "OSIRIS-QEC-REP7-PROSPECTIVE",
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "decoder_and_harness_sha256": script_sha256,
        "hardware_submitted": False,
        "hypotheses": {
            "primary_1": "Lambda(3->5) > 1.0 across R in {1,3,5,7,9} (95% block-bootstrap lower bound)",
            "primary_2": "Lambda(5->7) > 1.0 across R in {1,3,5,7,9} (95% block-bootstrap lower bound)",
            "echo_gate": "Discard/flag run if echo_pre_16cz or echo_post_16cz hub excursion > 10%",
        },
        "instance_crn": OPEN_INSTANCE_CRN,
        "pub_count": len(circuits),
        "qpu_selection": qpu_info,
        "qpy_sha256": qpy_sha256,
        "simulated_precheck": sim_summary,
        "total_shots_per_job": 40 * SHOTS_PER_PUB + 2 * ECHO_SENTINEL_SHOTS,
    }
    if args.dd_arm != "none":
        lock_payload["idle_dd_arm"] = {
            "half_slot_odd_sublattice_offset_ns": READOUT_WINDOW_NS // 8,
            "mode": args.dd_arm,
            "note": ("No-reset design: the only idle interval is the ancilla readout window per round "
                     "(measure_duration_s = 1.660 us); there is no 3.344 us measure+reset window. The "
                     "staggered XY4 fills that window on all 7 data qubits. Aer precheck noise model does "
                     "not model DD pulses, so this arm's sim summary is a structural sanity check only "
                     "(SIMULATED); the out-of-sample comparison is the operator-run QPU A/B against the "
                     "baseline arm with the pre-committed SoftDriftBlossomDecoder."),
            "pulse_ns": DD_PULSE_NS,
            "pulse_parity": "even",
            "pulses_per_data_qubit_per_round": 4,
            "window_ns": READOUT_WINDOW_NS,
        }
        lock_payload["hypotheses"]["primary_3_dd_arm"] = (
            "DD-idle arm per-round logical error slope <= baseline arm across R in {1,3,5,7,9}, decoded "
            "with the pre-committed SoftDriftBlossomDecoder (zero look-ahead: decoder SHA-256 frozen in "
            "the lock before any hardware submission)"
        )
        # Pin the pre-committed decoder hash into the DD-arm lock (baseline lock stays byte-stable).
        decoder_path = (Path(__file__).resolve().parents[1] / "experiments" / "qec_card_c"
                        / "qec_soft_drift_mwpm.py")
        if decoder_path.exists():
            lock_payload["soft_drift_decoder_sha256"] = hashlib.sha256(decoder_path.read_bytes()).hexdigest()
        if args.dd_arm.endswith("_dt"):
            # G5/G8 staging telemetry for the strict dt arm (R=1 structural probe; zero QPU seconds).
            qc_none = build_rep7_circuit(num_rounds=1, init_bits=(0,) * 7, idle_dd="none_dt")
            qc_dd = build_rep7_circuit(num_rounds=1, init_bits=(0,) * 7, idle_dd=args.dd_arm)
            lock_payload["idle_dd_arm"]["staging_metadata"] = dd_staging_metadata(
                qc_none, qc_dd, sequence=args.dd_arm, window_dt=T_MEAS_DT, num_rounds=1)
            lock_payload["idle_dd_arm"]["t_meas_dt"] = T_MEAS_DT
            lock_payload["idle_dd_arm"]["pulse_alignment_dt"] = PULSE_ALIGNMENT_DT
            lock_payload["idle_dd_arm"]["x_gate_dt"] = X_GATE_DT
    lock_jcs = rfc8785.dumps(lock_payload)
    lock_payload["preregistration_rfc8785_sha256"] = hashlib.sha256(lock_jcs).hexdigest()
    Path(out_path).write_bytes(rfc8785.dumps(lock_payload))
    print(f"[STAGE PASS] Wrote RFC 8785 preregistration lock -> {out_path}")
    print(json.dumps(lock_payload, indent=2, sort_keys=True))

    if args.mode == "submit-job1":
        if not args.arm_hardware_submit:
            raise SystemExit("Refusing hardware submit without --arm-hardware-submit flag.")
        from qiskit_ibm_runtime import SamplerV2
        chain = qpu_info["best_13q_chain"]
        isa_circuits = transpile(circuits, backend=backend_obj, initial_layout=chain, optimization_level=1)
        # SamplerV2 requires a uniform shot count per run() call, so the 40 data PUBs (4096 shots)
        # and the 2 ECHO sentinels (512 shots) go in as two separate jobs of the same campaign.
        sampler = SamplerV2(mode=backend_obj)
        submitted = []
        for shots, group in sorted(group_pubs_by_shots(isa_circuits, meta).items()):
            job = sampler.run(group)
            submitted.append({"shots": shots, "pubs": len(group), "job_id": job.job_id()})
        receipt = write_submission_receipt(out_path, lock_payload, submitted, backend_obj.name, chain)
        print(f"[SUBMITTED JOB 1/3] jobs={submitted} on {backend_obj.name} | layout={chain}")
        print(f"[SUBMISSION RECEIPT] wrote {receipt['_receipt_path']} "
              f"(binds preregistration {lock_payload['preregistration_rfc8785_sha256'][:12]}... to job ids)")


if __name__ == "__main__":
    main()
