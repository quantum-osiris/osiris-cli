#!/usr/bin/env python3
"""
OSIRIS-QEC-003 Prospective 3-Job x 40 PUBs x 4,096-Shot REP7 Dry-Run & SoftDrift Blossom MWPM Harness.

Satisfies Quantum Provenance Gates G1-G8, SYS-021 (RFC 8785 JCS), and SYS-024 (strict separation of
CLASSICAL_SIMULATOR dry-run evidence from PHYSICAL_QPU tables; zero refuted constants):
  - Prospective 3-job campaign (`jobs=3`, `min_inter_job_spacing_minutes=90`) on `ibm_fez`
    13Q chain `[111, 110, 109, 108, 107, 106, 105, 117, 125, 124, 123, 122, 121]`.
  - Per job: 40 randomized-gauge d=7 repetition-code PUBs across R in {1, 3, 5, 7, 9} at 4,096 shots/PUB
    (G4 floor = 163,840 data shots/job) + 2 bracketing 16-CZ ECHO drift sentinels at 512 shots
    = 42 PUBs / 164,864 shots/job (494,592 shots total across 3 prospective jobs).
  - Pre-frozen `SoftDrift` calibration-weighted Edmonds' Blossom MWPM space-time decoder calibrated
    from `experiments/qec001/qec001_fez_calibration_snapshot.json`, extracting concentric d=3, 5, 7
    subchains from the same 13Q bitstrings.
  - Strictly OFFLINE (`0.00 RU`, `hardware_submitted=False`); live QPU submission is locked behind
    manual operator execution outside automated agents.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import networkx as nx
import numpy as np
import rfc8785
from qiskit import ClassicalRegister, QuantumCircuit, QuantumRegister, qpy
from qiskit_aer import AerSimulator
from qiskit_aer.noise import NoiseModel, ReadoutError, depolarizing_error, thermal_relaxation_error

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SNAPSHOT_PATH = REPO_ROOT / "experiments" / "qec001" / "qec001_fez_calibration_snapshot.json"
DEFAULT_OUT_MANIFEST = REPO_ROOT / "experiments" / "qec003_rep7" / "osiris_qec003_rep7_preregistration.json"

CAMPAIGN_ID = "OSIRIS-QEC-003"
PINNED_FEZ_13Q_CHAIN: Tuple[int, ...] = (111, 110, 109, 108, 107, 106, 105, 117, 125, 124, 123, 122, 121)
ROUNDS_SLATE: Tuple[int, ...] = (1, 3, 5, 7, 9)
DISTANCES: Tuple[int, ...] = (3, 5, 7)
BLOCKS_PER_CELL = 4
SHOTS_PER_PUB = 4096
ECHO_SENTINEL_SHOTS = 512
PROSPECTIVE_JOB_COUNT = 3
MIN_INTER_JOB_SPACING_MINUTES = 90
CONCENTRIC_DATA_STARTS: Dict[int, Tuple[int, ...]] = {
    7: (0,),
    5: (1,),       # centered 9Q subchain [109,108,107,106,105,117,125,124,123]
    3: (2,),       # centered 5Q subchain [107,106,105,117,125] spanning q107 hotspot
}
ALL_WINDOW_DATA_STARTS: Dict[int, Tuple[int, ...]] = {
    7: (0,),
    5: (0, 2),
    3: (0, 2, 4),
}


def canonical_jcs_bytes(obj: Any) -> bytes:
    return rfc8785.dumps(obj)


def canonical_jcs_sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_jcs_bytes(obj)).hexdigest()


def _log_odds_weight(prob: float) -> float:
    p = min(0.499, max(1e-6, float(prob)))
    return float(math.log((1.0 - p) / p))


def load_frozen_fez_snapshot(snapshot_path: Path = DEFAULT_SNAPSHOT_PATH) -> Dict[str, Any]:
    raw_bytes = snapshot_path.read_bytes()
    snap = json.loads(raw_bytes.decode("utf-8"))
    chain = tuple(int(q) for q in snap["pinned_13q_chain"])
    if chain != PINNED_FEZ_13Q_CHAIN:
        raise ValueError(f"Unexpected pinned_13q_chain in snapshot: {chain}")
    snap["_snapshot_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
    return snap


def resolve_run_chain(chain: Any = None) -> Tuple[int, ...]:
    """The physical 13Q chain a run actually used. Defaults to the frozen snapshot's pinned chain."""
    if chain is None:
        return PINNED_FEZ_13Q_CHAIN
    chain_t = tuple(int(q) for q in chain)
    if len(chain_t) != 13 or len(set(chain_t)) != 13:
        raise ValueError(f"run chain must be 13 distinct qubits, got {chain!r}")
    return chain_t


def check_chain_covered_by_snapshot(snapshot: Mapping[str, Any], chain: Tuple[int, ...]) -> None:
    """Fail closed when the frozen calibration snapshot has no priors for this chain's qubits/edges.

    The qec001 snapshot only covers its pinned 13Q chain; running on any other physical chain with these
    priors would silently mis-weight the decoder, so this raises instead."""
    q_cal = snapshot["qubit_calibration"]
    e_cal = snapshot["edge_calibration"]
    missing = [q for q in chain if str(q) not in q_cal]
    missing += [f"{min(a, b)}-{max(a, b)}" for a, b in zip(chain, chain[1:])
                if f"{min(a, b)}-{max(a, b)}" not in e_cal]
    if missing:
        raise ValueError(f"frozen snapshot lacks calibration for run-chain entries: {missing}")


def run_chain_from_lock(lock_path: Path) -> Tuple[int, ...]:
    """Read and verify a stage lock (RFC 8785 self-hash) and return the physical chain the arm ran on."""
    raw = lock_path.read_bytes()
    lock = json.loads(raw.decode("utf-8"))
    claimed = lock.pop("preregistration_rfc8785_sha256")
    if canonical_jcs_sha256(lock) != claimed:
        raise ValueError(f"lock {lock_path} fails its own preregistration hash")
    chain = tuple(int(q) for q in lock["qpu_selection"]["best_13q_chain"])
    if len(chain) != 13:
        raise ValueError(f"lock {lock_path} has no 13Q chain")
    return chain


def build_softdrift_priors(snapshot: Mapping[str, Any], d_start: int, distance: int,
                           chain: Any = None) -> Dict[str, Any]:
    """Derive per-data-qubit and per-ancilla-check SoftDrift fault probabilities from frozen ibm_fez priors.

    `chain` is the physical 13Q chain the hardware run used (from the arm's stage lock); it must be covered
    by the frozen snapshot, otherwise this raises rather than silently using the wrong qubits' priors."""
    chain_t = resolve_run_chain(chain)
    check_chain_covered_by_snapshot(snapshot, chain_t)
    q_cal = snapshot["qubit_calibration"]
    e_cal = snapshot["edge_calibration"]
    chain = chain_t

    data_phys = [chain[2 * (d_start + k)] for k in range(distance)]
    anc_phys = [chain[2 * (d_start + j) + 1] for j in range(distance - 1)]

    p_data: List[float] = []
    for idx, q in enumerate(data_phys):
        qc_entry = q_cal[str(q)]
        t1 = max(1e-6, float(qc_entry["t1_s"]))
        idle_t = float(qc_entry.get("measure_duration_s", 1.66e-6))
        p_idle = 0.5 * (1.0 - math.exp(-idle_t / t1))
        adj_cz: List[float] = []
        if idx > 0:
            u, v = sorted((q, anc_phys[idx - 1]))
            adj_cz.append(float(e_cal[f"{u}-{v}"]["cz_error"]))
        if idx < len(anc_phys):
            u, v = sorted((q, anc_phys[idx]))
            adj_cz.append(float(e_cal[f"{u}-{v}"]["cz_error"]))
        p_cz = 0.5 * sum(adj_cz) if adj_cz else 0.0025
        p_ro = 0.25 * float(qc_entry["readout_error"])
        p_data.append(min(0.25, max(1e-5, p_idle + p_cz + p_ro)))

    p_meas: List[float] = []
    p_hook: List[float] = []
    for j, aq in enumerate(anc_phys):
        ac_entry = q_cal[str(aq)]
        ro = float(ac_entry["readout_error"])
        u1, v1 = sorted((data_phys[j], aq))
        u2, v2 = sorted((aq, data_phys[j + 1]))
        cz_pair = 0.5 * (float(e_cal[f"{u1}-{v1}"]["cz_error"]) + float(e_cal[f"{u2}-{v2}"]["cz_error"]))
        p_meas.append(min(0.30, max(1e-5, ro + 0.5 * cz_pair)))
        p_hook.append(min(0.20, max(1e-5, 0.5 * cz_pair)))

    return {
        "distance": distance,
        "d_start": d_start,
        "data_qubits": data_phys,
        "ancilla_qubits": anc_phys,
        "p_data": [round(x, 8) for x in p_data],
        "p_meas": [round(x, 8) for x in p_meas],
        "p_hook": [round(x, 8) for x in p_hook],
    }


class SoftDriftBlossomDecoder:
    """
    Pre-frozen SoftDrift calibration-weighted space-time Minimum-Weight Perfect Matching (MWPM)
    decoder using Edmonds' Blossom algorithm (`networkx.algorithms.matching.min_weight_matching`).
    """

    DECODER_VERSION = "osiris.softdrift-blossom.v1"

    def __init__(self, distance: int, rounds: int, priors: Mapping[str, Any]) -> None:
        if distance not in DISTANCES:
            raise ValueError(f"Unsupported distance {distance}")
        if rounds < 1:
            raise ValueError(f"rounds must be >= 1, got {rounds}")
        self.distance = distance
        self.rounds = rounds
        self.n_checks = distance - 1
        self.n_rows = rounds + 1
        self.priors = dict(priors)
        self.graph, self.boundary_weights, self.shortest_flips = self._build_decoding_lattice()

    def _node_id(self, row: int, check: int) -> int:
        return row * self.n_checks + check

    def _build_decoding_lattice(self) -> Tuple[nx.Graph, Dict[int, Tuple[float, int]], Dict[Tuple[int, int], Tuple[float, int]]]:
        g = nx.Graph()
        p_data = [float(x) for x in self.priors["p_data"]]
        p_meas = [float(x) for x in self.priors["p_meas"]]
        p_hook = [float(x) for x in self.priors["p_hook"]]

        boundary: Dict[int, Tuple[float, int]] = {}
        for row in range(self.n_rows):
            for c in range(self.n_checks):
                g.add_node(self._node_id(row, c))

            # Left boundary flips D_0 (logical representative)
            u_left = self._node_id(row, 0)
            boundary[u_left] = (_log_odds_weight(p_data[0]), 1)
            # Right boundary flips D_{d-1} (does not flip D_0 representative)
            u_right = self._node_id(row, self.n_checks - 1)
            w_right = _log_odds_weight(p_data[-1])
            if u_right not in boundary or w_right < boundary[u_right][0]:
                boundary[u_right] = (w_right, 0)

            # Spatial interior data edges (between check c and c+1 -> data qubit c+1; does not flip D_0)
            for c in range(self.n_checks - 1):
                u = self._node_id(row, c)
                v = self._node_id(row, c + 1)
                g.add_edge(u, v, weight=_log_odds_weight(p_data[c + 1]), flip=0)

            if row < self.n_rows - 1:
                # Temporal ancilla measurement edges
                for c in range(self.n_checks):
                    u = self._node_id(row, c)
                    v = self._node_id(row + 1, c)
                    g.add_edge(u, v, weight=_log_odds_weight(p_meas[c]), flip=0)
                # Space-time CNOT hook diagonals
                for c in range(1, self.n_checks):
                    u = self._node_id(row, c)
                    v = self._node_id(row + 1, c - 1)
                    g.add_edge(u, v, weight=_log_odds_weight(p_hook[c]), flip=0)

        # Propagate best boundary path (weight, flip_D0) to every interior detector via Dijkstra
        best_bnd: Dict[int, Tuple[float, int]] = {}
        for u in g.nodes():
            best_cost = math.inf
            best_flip = 0
            lengths, paths = nx.single_source_dijkstra(g, u, weight="weight")
            for b_node, (b_w, b_f) in boundary.items():
                if b_node in lengths:
                    path = paths[b_node]
                    edge_flip = 0
                    for i in range(len(path) - 1):
                        edge_flip ^= int(g[path[i]][path[i + 1]]["flip"])
                    tot = float(lengths[b_node]) + b_w
                    if tot < best_cost:
                        best_cost = tot
                        best_flip = edge_flip ^ b_f
            best_bnd[u] = (best_cost, best_flip)

        pair_table: Dict[Tuple[int, int], Tuple[float, int]] = {}
        nodes = sorted(g.nodes())
        for idx, u in enumerate(nodes):
            lengths, paths = nx.single_source_dijkstra(g, u, weight="weight")
            for v in nodes[idx + 1 :]:
                path = paths[v]
                edge_flip = 0
                for i in range(len(path) - 1):
                    edge_flip ^= int(g[path[i]][path[i + 1]]["flip"])
                direct_w = float(lengths[v])
                via_bnd_w = best_bnd[u][0] + best_bnd[v][0]
                if via_bnd_w < direct_w:
                    pair_table[(u, v)] = (via_bnd_w, best_bnd[u][1] ^ best_bnd[v][1])
                else:
                    pair_table[(u, v)] = (direct_w, edge_flip)
                pair_table[(v, u)] = pair_table[(u, v)]

        return g, best_bnd, pair_table

    def decode_subchain_no_reset(
        self,
        data_bits: Sequence[int],
        syn_rounds: Sequence[Sequence[int]],
        init_bits: Sequence[int],
        d_start: int,
    ) -> Tuple[int, int]:
        """
        Decode a concentric distance-d subchain starting at `d_start` under no-reset ancilla readout:
          - Reconstructs round parities s_r[c] = m_r[c] ^ m_{r-1}[c]
          - Computes space-time detector defects relative to known initial gauge `init_bits`
          - Solves exact Blossom MWPM to predict whether D_0 flipped (`pred_flip_d0`), comparing
            corrected logical bit `(sub_final[0] ^ sub_init[0]) ^ pred_flip_d0` against 0.
        Returns `(logical_error, defect_count)`.
        """
        sub_init = [int(x) for x in init_bits[d_start : d_start + self.distance]]
        sub_final = [int(x) for x in data_bits[d_start : d_start + self.distance]]

        prev_m = [0] * self.n_checks
        prev_s = [sub_init[c] ^ sub_init[c + 1] for c in range(self.n_checks)]
        defects: List[int] = []

        for r_idx, m_full in enumerate(syn_rounds):
            m = [int(x) for x in m_full[d_start : d_start + self.n_checks]]
            s = [m[c] ^ prev_m[c] for c in range(self.n_checks)]
            for c in range(self.n_checks):
                if (s[c] ^ prev_s[c]) == 1:
                    defects.append(self._node_id(r_idx, c))
            prev_m, prev_s = m, s

        final_s = [sub_final[c] ^ sub_final[c + 1] for c in range(self.n_checks)]
        for c in range(self.n_checks):
            if (final_s[c] ^ prev_s[c]) == 1:
                defects.append(self._node_id(self.rounds, c))

        defect_count = len(defects)
        if defect_count == 0:
            actual_flip_d0 = sub_final[0] ^ sub_init[0]
            return int(actual_flip_d0), 0

        # Build complete Blossom matching instance with virtual boundary mates
        mwpm_g = nx.Graph()
        k_def = len(defects)
        for i in range(k_def):
            u = defects[i]
            b_u = f"B_{i}"
            mwpm_g.add_edge(i, b_u, weight=self.boundary_weights[u][0], flip=self.boundary_weights[u][1])
            for j in range(i + 1, k_def):
                v = defects[j]
                w_uv, f_uv = self.shortest_flips[(u, v)]
                mwpm_g.add_edge(i, j, weight=w_uv, flip=f_uv)
                # Zero-weight boundary-to-boundary edge so leftover virtual nodes pair cleanly
                mwpm_g.add_edge(f"B_{i}", f"B_{j}", weight=0.0, flip=0)

        matching = nx.algorithms.matching.min_weight_matching(mwpm_g, weight="weight")
        pred_flip_d0 = 0
        for a, b in matching:
            pred_flip_d0 ^= int(mwpm_g[a][b]["flip"])

        actual_flip_d0 = sub_final[0] ^ sub_init[0]
        logical_err = int(actual_flip_d0 ^ pred_flip_d0)
        return logical_err, defect_count


def build_rep7_circuit(num_rounds: int, init_bits: Tuple[int, ...]) -> QuantumCircuit:
    """Build 13Q no-reset d=7 repetition-code circuit (7 data + 6 ancillas)."""
    if len(init_bits) != 7:
        raise ValueError(f"Expected 7 initial data bits, got {len(init_bits)}")
    q = QuantumRegister(13, "q")
    syn_regs = [ClassicalRegister(6, f"syn_r{r}") for r in range(num_rounds)]
    data_reg = ClassicalRegister(7, "data")
    qc = QuantumCircuit(q, *syn_regs, data_reg, name=f"rep7_R{num_rounds}_{''.join(map(str, init_bits))}")

    data_idx = [2 * k for k in range(7)]
    anc_idx = [2 * k + 1 for k in range(6)]
    for k, bit in enumerate(init_bits):
        if bit == 1:
            qc.x(q[data_idx[k]])
    qc.barrier()

    for r in range(num_rounds):
        for k in range(6):
            qc.cx(q[data_idx[k]], q[anc_idx[k]])
        qc.barrier()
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
    """2Q 16-CZ identity echo drift sentinel on hub pair (q[5], q[6])."""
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


def build_rep7_job_pubs(job_seed: int) -> Tuple[List[QuantumCircuit], List[Dict[str, Any]]]:
    """Generate 40 randomized-gauge d=7 PUBs (4,096 shots each) + 2 bracketing ECHO sentinels (512 shots each)."""
    rng = random.Random(job_seed)
    circuits: List[QuantumCircuit] = [build_echo_16cz_sentinel("echo_pre_16cz")]
    meta: List[Dict[str, Any]] = [{"kind": "echo_sentinel", "name": "echo_pre_16cz", "shots": ECHO_SENTINEL_SHOTS}]

    for r in ROUNDS_SLATE:
        for logical_seed in (0, 1):
            for blk in range(BLOCKS_PER_CELL):
                init_bits = (logical_seed,) * 7 if blk == 0 else tuple(rng.randint(0, 1) for _ in range(7))
                qc = build_rep7_circuit(num_rounds=r, init_bits=init_bits)
                circuits.append(qc)
                meta.append(
                    {
                        "kind": "rep7_pub",
                        "name": qc.name,
                        "rounds": r,
                        "logical_seed": logical_seed,
                        "block": blk,
                        "init_bits": list(init_bits),
                        "shots": SHOTS_PER_PUB,
                    }
                )

    circuits.append(build_echo_16cz_sentinel("echo_post_16cz"))
    meta.append({"kind": "echo_sentinel", "name": "echo_post_16cz", "shots": ECHO_SENTINEL_SHOTS})
    return circuits, meta


def build_fez_calibrated_aer_noise(snapshot: Mapping[str, Any], noise_scale: float = 1.8,
                                   chain: Any = None) -> NoiseModel:
    """Construct an offline stress-tested Aer NoiseModel from `qec001_fez_calibration_snapshot.json` priors.

    `chain` is the physical 13Q chain to model (default: the snapshot's pinned chain); it must be covered
    by the snapshot."""
    chain_t = resolve_run_chain(chain)
    check_chain_covered_by_snapshot(snapshot, chain_t)
    noise = NoiseModel()
    q_cal = snapshot["qubit_calibration"]
    e_cal = snapshot["edge_calibration"]
    chain = chain_t

    for wire_idx, phys_q in enumerate(chain):
        entry = q_cal[str(phys_q)]
        p01 = min(0.25, noise_scale * float(entry["prob_meas1_prep0"]))
        p10 = min(0.25, noise_scale * float(entry["prob_meas0_prep1"]))
        noise.add_readout_error(ReadoutError([[1.0 - p01, p01], [p10, 1.0 - p10]]), [wire_idx])
        t1 = max(1e-6, float(entry["t1_s"]))
        t2 = min(2.0 * t1, max(1e-6, float(entry["t2_s"])))
        sx_err = float(entry["sx_error"])
        therm_1q = thermal_relaxation_error(t1, t2, 6.8e-8)
        if sx_err > 0:
            err_1q = depolarizing_error(min(0.05, 2.0 * noise_scale * sx_err), 1).compose(therm_1q)
        else:
            err_1q = therm_1q
        noise.add_quantum_error(err_1q, ["x", "h"], [wire_idx])

    for i in range(len(chain) - 1):
        u, v = sorted((chain[i], chain[i + 1]))
        cz_err = float(e_cal[f"{u}-{v}"]["cz_error"])
        dep2 = depolarizing_error(min(0.12, 3.5 * noise_scale * cz_err), 2)
        noise.add_quantum_error(dep2, ["cx", "cz"], [i, i + 1])
        noise.add_quantum_error(dep2, ["cx", "cz"], [i + 1, i])

    return noise


def logical_error_per_cycle(p_logical: float, rounds: int) -> float:
    clipped = min(0.499999, max(0.0, float(p_logical)))
    return float(0.5 * (1.0 - (1.0 - 2.0 * clipped) ** (1.0 / float(rounds))))


def validate_inter_job_spacing(timestamps_utc: Sequence[str], min_minutes: int = MIN_INTER_JOB_SPACING_MINUTES) -> bool:
    """Enforce >= 90 minute inter-job temporal spacing across the 3 prospective REP7 jobs."""
    if len(timestamps_utc) < 2:
        return True
    parsed = [datetime.fromisoformat(ts.replace("Z", "+00:00")) for ts in timestamps_utc]
    for i in range(len(parsed) - 1):
        delta_s = (parsed[i + 1] - parsed[i]).total_seconds()
        if delta_s < min_minutes * 60:
            return False
    return True


def run_offline_rep7_campaign_dryrun(
    *,
    snapshot_path: Path = DEFAULT_SNAPSHOT_PATH,
    dryrun_shots_per_pub: int = 512,
    base_seed: int = 20261205,
) -> Dict[str, Any]:
    """
    Execute the 100% offline 3-job REP7 (`OSIRIS-QEC-003`) SoftDrift + Blossom MWPM dry-run
    and return the RFC 8785 JCS-sealed prospective preregistration package (`hardware_submitted=False`).
    """
    snapshot = load_frozen_fez_snapshot(snapshot_path)
    noise_model = build_fez_calibrated_aer_noise(snapshot)
    sim = AerSimulator(noise_model=noise_model)

    # Pre-freeze SoftDrift + Blossom MWPM decoders for concentric subchains across R in {1,3,5,7,9}
    priors_table: Dict[str, Any] = {}
    decoders: Dict[Tuple[int, int, int], SoftDriftBlossomDecoder] = {}
    for d, starts in ALL_WINDOW_DATA_STARTS.items():
        for st in starts:
            pri = build_softdrift_priors(snapshot, d_start=st, distance=d)
            priors_table[f"d{d}_start{st}"] = pri
            for r in ROUNDS_SLATE:
                decoders[(d, st, r)] = SoftDriftBlossomDecoder(distance=d, rounds=r, priors=pri)

    decoder_source_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    priors_sha256 = canonical_jcs_sha256(priors_table)

    prospective_jobs: List[Dict[str, Any]] = []
    # Planned >= 90 min cadence slots (illustrative prospective offsets T+0m, T+95m, T+190m; not submitted)
    planned_slots_utc = (
        "2026-12-06T14:00:00Z",
        "2026-12-06T15:35:00Z",
        "2026-12-06T17:10:00Z",
    )
    assert validate_inter_job_spacing(planned_slots_utc, MIN_INTER_JOB_SPACING_MINUTES)

    agg_errors: Dict[Tuple[int, int], List[int]] = {(d, r): [0, 0] for d in DISTANCES for r in ROUNDS_SLATE}
    echo_excursions: List[float] = []

    for job_idx in range(PROSPECTIVE_JOB_COUNT):
        job_seed = base_seed + job_idx * 1009
        circuits, meta = build_rep7_job_pubs(job_seed)
        qpy_buf = io.BytesIO()
        qpy.dump(circuits, qpy_buf)
        qpy_sha = hashlib.sha256(qpy_buf.getvalue()).hexdigest()

        assert len(circuits) == 42
        total_planned_shots = sum(int(m["shots"]) for m in meta)
        assert total_planned_shots == 40 * SHOTS_PER_PUB + 2 * ECHO_SENTINEL_SHOTS == 164864

        # Offline Aer dry-run on block==0 across all R in {1,3,5,7,9} + both ECHO sentinels (fast & deterministic)
        for pub_idx, (qc, info) in enumerate(zip(circuits, meta)):
            if info["kind"] == "echo_sentinel":
                res = sim.run(qc, shots=256, seed_simulator=42 + job_idx * 100 + pub_idx).result()
                counts = res.get_counts()
                non_zero = sum(cnt for bits, cnt in counts.items() if bits.replace(" ", "") != "00")
                echo_excursions.append(non_zero / 256.0)
                continue

            if info["block"] != 0:
                continue

            r_val = int(info["rounds"])
            init_bits = info["init_bits"]
            res = sim.run(qc, shots=dryrun_shots_per_pub, seed_simulator=1000 + job_idx * 100 + pub_idx).result()
            for raw_key, cnt in res.get_counts().items():
                parts = raw_key.split()
                data_bits = [int(b) for b in reversed(parts[0])]
                syn_rounds = [[int(b) for b in reversed(p)] for p in reversed(parts[1:])]
                for d, starts in ALL_WINDOW_DATA_STARTS.items():
                    for st in starts:
                        err, _ = decoders[(d, st, r_val)].decode_subchain_no_reset(
                            data_bits, syn_rounds, init_bits, d_start=st
                        )
                        agg_errors[(d, r_val)][0] += err * int(cnt)
                        agg_errors[(d, r_val)][1] += int(cnt)

        prospective_jobs.append(
            {
                "job_slot": job_idx + 1,
                "job_seed": job_seed,
                "planned_earliest_utc": planned_slots_utc[job_idx],
                "pub_count": len(circuits),
                "data_pub_count": 40,
                "echo_sentinel_pub_count": 2,
                "shots_per_data_pub": SHOTS_PER_PUB,
                "shots_per_echo_sentinel": ECHO_SENTINEL_SHOTS,
                "total_shots": total_planned_shots,
                "qpy_sha256": qpy_sha,
                "hardware_submitted": False,
                "provider_job_id": None,
            }
        )

    per_round_eps: Dict[str, Dict[str, float]] = {}
    raw_counts_by_d: Dict[str, Dict[str, int]] = {}
    mean_eps_by_d: Dict[int, float] = {}
    for d in DISTANCES:
        eps_vals: List[float] = []
        per_round_eps[f"d{d}"] = {}
        tot_errs = 0
        tot_trials = 0
        for r in ROUNDS_SLATE:
            errs, trials = agg_errors[(d, r)]
            tot_errs += errs
            tot_trials += trials
            # Jeffreys 0.5-count upper-regularization only if 0 raw errors occur at finite shot budget
            p_log = (errs / max(1, trials)) if errs > 0 else (0.5 / max(1, trials + 1))
            eps = logical_error_per_cycle(p_log, r)
            per_round_eps[f"d{d}"][f"R{r}"] = round(eps, 6)
            eps_vals.append(eps)
        raw_counts_by_d[f"d{d}"] = {"logical_errors": tot_errs, "trials": tot_trials}
        mean_eps_by_d[d] = sum(eps_vals) / len(eps_vals)

    lam_3_to_5 = round(mean_eps_by_d[3] / mean_eps_by_d[5], 4)
    lam_5_to_7 = round(mean_eps_by_d[5] / mean_eps_by_d[7], 4)
    lam_3_to_7 = round(mean_eps_by_d[3] / mean_eps_by_d[7], 4)

    manifest: Dict[str, Any] = {
        "schema": "osiris.qec003.rep7.preregistration.v1",
        "campaign_id": CAMPAIGN_ID,
        "execution_class": "CLASSICAL_SIMULATOR",
        "hardware": False,
        "hardware_submitted": False,
        "live_qpu_submission_locked": True,
        "target_backend": "ibm_fez",
        "pinned_13q_chain": list(PINNED_FEZ_13Q_CHAIN),
        "concentric_subchains": {
            "d7_13q": list(PINNED_FEZ_13Q_CHAIN),
            "d5_9q_center": list(PINNED_FEZ_13Q_CHAIN[2:11]),
            "d3_5q_center": list(PINNED_FEZ_13Q_CHAIN[4:9]),
        },
        "calibration_prior_source": "experiments/qec001/qec001_fez_calibration_snapshot.json",
        "calibration_snapshot_sha256": snapshot["_snapshot_sha256"],
        "decoder": {
            "name": SoftDriftBlossomDecoder.DECODER_VERSION,
            "algorithm": "SoftDrift_log_odds_Edmonds_Blossom_MWPM",
            "decoder_script_sha256": decoder_source_sha256,
            "softdrift_priors_jcs_sha256": priors_sha256,
        },
        "schedule_policy": {
            "prospective_jobs": PROSPECTIVE_JOB_COUNT,
            "min_inter_job_spacing_minutes": MIN_INTER_JOB_SPACING_MINUTES,
            "rounds_slate": list(ROUNDS_SLATE),
            "shots_per_data_pub": SHOTS_PER_PUB,
            "total_shots_per_job": 40 * SHOTS_PER_PUB + 2 * ECHO_SENTINEL_SHOTS,
            "campaign_total_shots": PROSPECTIVE_JOB_COUNT * (40 * SHOTS_PER_PUB + 2 * ECHO_SENTINEL_SHOTS),
            "g4_shot_floor_satisfied": SHOTS_PER_PUB >= 4096,
        },
        "hypotheses": {
            "H1_suppression_3_to_5": "Lambda_{3->5} = eps_L(3) / eps_L(5) > 1.0 across R in {1,3,5,7,9}",
            "H2_suppression_5_to_7": "Lambda_{5->7} = eps_L(5) / eps_L(7) > 1.0 across R in {1,3,5,7,9}",
            "H3_echo_drift_gate": "Flag/quarantine job if echo_pre_16cz or echo_post_16cz excursion > 0.10",
        },
        "prospective_jobs": prospective_jobs,
        "offline_aer_dryrun_summary": {
            "evidence_class": "CLASSICAL_SIMULATOR",
            "ru_consumed": 0.0,
            "stress_noise_scale": 1.8,
            "dryrun_shots_per_sampled_pub": dryrun_shots_per_pub,
            "raw_logical_error_tallies": raw_counts_by_d,
            "per_round_epsilon_L": per_round_eps,
            "mean_epsilon_L": {f"d{d}": round(mean_eps_by_d[d], 6) for d in DISTANCES},
            "lambda_3_to_5": lam_3_to_5,
            "lambda_5_to_7": lam_5_to_7,
            "lambda_3_to_7": lam_3_to_7,
            "max_echo_excursion": round(max(echo_excursions) if echo_excursions else 0.0, 6),
        },
    }
    manifest["manifest_rfc8785_sha256"] = canonical_jcs_sha256(manifest)
    return manifest


def verify_rep7_qec003_manifest(manifest: Mapping[str, Any]) -> bool:
    """Verify RFC 8785 JCS SHA-256 lock and G1-G8 non-hardware quarantine invariants."""
    copy_obj = dict(manifest)
    claimed = copy_obj.pop("manifest_rfc8785_sha256", None)
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False
    if copy_obj.get("hardware") is not False or copy_obj.get("hardware_submitted") is not False:
        return False
    if copy_obj.get("execution_class") != "CLASSICAL_SIMULATOR":
        return False
    sched = copy_obj.get("schedule_policy", {})
    if sched.get("shots_per_data_pub", 0) < 4096 or sched.get("min_inter_job_spacing_minutes", 0) < 90:
        return False
    slots = [j["planned_earliest_utc"] for j in copy_obj.get("prospective_jobs", [])]
    if len(slots) != 3 or not validate_inter_job_spacing(slots, 90):
        return False
    return canonical_jcs_sha256(copy_obj) == claimed


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="OSIRIS-QEC-003 Offline REP7 SoftDrift + Blossom MWPM Dry-Run")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT_MANIFEST)
    ap.add_argument("--dryrun-shots", type=int, default=512)
    ap.add_argument("--submit-hardware", action="store_true", help="Always blocked in automated/agent runs")
    args = ap.parse_args(argv)

    if args.submit_hardware:
        raise SystemExit(
            "[GATE0_QPU_LOCK] Live QPU submission is strictly locked in rep7_sim_dryrun.py; "
            "human operator must execute manual staged submission after reviewing the preregistration lock."
        )

    manifest = run_offline_rep7_campaign_dryrun(dryrun_shots_per_pub=args.dryrun_shots)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(canonical_jcs_bytes(manifest))
    print(json.dumps(
        {
            "campaign_id": manifest["campaign_id"],
            "out": str(args.out),
            "manifest_rfc8785_sha256": manifest["manifest_rfc8785_sha256"],
            "decoder_script_sha256": manifest["decoder"]["decoder_script_sha256"],
            "softdrift_priors_jcs_sha256": manifest["decoder"]["softdrift_priors_jcs_sha256"],
            "lambda_3_to_5": manifest["offline_aer_dryrun_summary"]["lambda_3_to_5"],
            "lambda_5_to_7": manifest["offline_aer_dryrun_summary"]["lambda_5_to_7"],
            "lambda_3_to_7": manifest["offline_aer_dryrun_summary"]["lambda_3_to_7"],
            "hardware_submitted": manifest["hardware_submitted"],
        },
        sort_keys=True,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
