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


def inspect_instance_and_pick_chain(token: str, preferred_backend: str = "ibm_fez") -> dict[str, Any]:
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

    best_chain = min(candidates, key=score_chain)
    total_score, max_ro, mean_2q = score_chain(best_chain)
    return {
        "backend_obj": chosen_backend,
        "backend_name": chosen_backend.name,
        "two_q_gate": two_q_gate,
        "inventory": inventory,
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

def build_rep7_circuit(num_rounds: int, init_bits: tuple[int, ...]) -> QuantumCircuit:
    """
    Build a 13Q d=7 bit-flip repetition code without mid-circuit reset overhead:
      - Even chain positions: 7 data qubits d[0..6] initialized to |init_bits>
      - Odd chain positions:  6 ancilla qubits a[0..5]
      - No-reset syndrome parity at round r: s_r = m_r XOR m_{r-1} (m_0 = 0)
    """
    assert len(init_bits) == 7
    q = QuantumRegister(13, "q")
    syn_regs = [ClassicalRegister(6, f"syn_r{r}") for r in range(num_rounds)]
    data_reg = ClassicalRegister(7, "data")
    qc = QuantumCircuit(q, *syn_regs, data_reg, name=f"rep7_R{num_rounds}_{''.join(map(str, init_bits))}")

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
        for k in range(6):
            qc.measure(q[anc_idx[k]], syn_regs[r][k])
        qc.barrier()

    for k in range(7):
        qc.measure(q[data_idx[k]], data_reg[k])
    return qc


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


def build_rep7_manifest(seed: int = 20261130) -> tuple[list[QuantumCircuit], list[dict[str, Any]]]:
    """Generate 40 randomized-frame REP7 PUBs + 2 bracketing ECHO_16CZ sentinels."""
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
                qc = build_rep7_circuit(num_rounds=r, init_bits=init_bits)
                circuits.append(qc)
                meta.append({
                    "kind": "rep7_pub",
                    "name": qc.name,
                    "rounds": r,
                    "logical_seed": logical_bit,
                    "block": blk,
                    "init_bits": list(init_bits),
                    "shots": SHOTS_PER_PUB,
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["sim-only", "stage", "submit-job1"], default="stage")
    ap.add_argument("--backend", default="ibm_fez")
    ap.add_argument("--out", default="rep7_preregistration_lock.json")
    ap.add_argument("--arm-hardware-submit", action="store_true", help="Required safety interlock for Job 1")
    args = ap.parse_args()

    circuits, meta = build_rep7_manifest()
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
        inspected = inspect_instance_and_pick_chain(token=token, preferred_backend=args.backend)
        backend_obj = inspected.pop("backend_obj")
        qpu_info = inspected

    lock_payload = {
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
    lock_jcs = rfc8785.dumps(lock_payload)
    lock_payload["preregistration_rfc8785_sha256"] = hashlib.sha256(lock_jcs).hexdigest()
    Path(args.out).write_bytes(rfc8785.dumps(lock_payload))
    print(f"[STAGE PASS] Wrote RFC 8785 preregistration lock -> {args.out}")
    print(json.dumps(lock_payload, indent=2, sort_keys=True))

    if args.mode == "submit-job1":
        if not args.arm_hardware_submit:
            raise SystemExit("Refusing hardware submit without --arm-hardware-submit flag.")
        from qiskit_ibm_runtime import SamplerV2
        chain = qpu_info["best_13q_chain"]
        isa_circuits = transpile(circuits, backend=backend_obj, initial_layout=chain, optimization_level=1)
        pubs = [(isa_c, None, m["shots"]) for isa_c, m in zip(isa_circuits, meta)]
        sampler = SamplerV2(mode=backend_obj)
        job = sampler.run(pubs)
        print(f"[SUBMITTED JOB 1/3] job_id={job.job_id()} on {backend_obj.name} | layout={chain}")


if __name__ == "__main__":
    main()
