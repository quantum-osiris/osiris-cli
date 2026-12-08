#!/usr/bin/env python3
"""Independent re-analysis of OSIRIS-ECHO-FEZ-CONFIRM from the W1-W6 raw counts.

This deliberately does not import run_echo_confirmatory.py, the parent stage_and_harvest_echo_fez.py, scipy, or
the paper's compute script. It re-implements count decoding, cell normalisation, average-rank Spearman, the
calibration score, the preregistered seeded bootstrap (numpy's Generator is the preregistered RNG, so it is the one
shared dependency), exact bootstrap enumeration, the Student-t interval (own incomplete-beta t distribution), the
exact sign test and the exact Wilcoxon signed-rank test (own enumeration, average ranks for tied |d|), and the window
eligibility gates. It then compares everything with the stored window records, confirmatory_results.json and the
values printed in the published paper (Zenodo 10.5281/zenodo.24988612).

A second, clearly labelled part is exploratory and post hoc: it looks at why the frozen 2026-11-24 calibration ranked
placements better than the fresh per-window calibration in five of six windows. Nothing in that part tests a
preregistered hypothesis.

Optional: --simulate-targets uses qiskit to check that every circuit's manifest target is its ideal output.

Data class: PHYSICAL_QPU counts; this analysis is CLASSICAL_REFERENCE post-processing. Writes
independent_reanalysis.json next to this file.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import itertools
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PARENT = ROOT / "experiments" / "echo_fez_staged"
OUT = HERE / "independent_reanalysis.json"
N_QUBITS = 5
SHOTS_PER_PUB = 256
SEED = 20261130
RESAMPLES = 10_000
MIN_SPACING_H = 12.0
TOL = 1e-6

# Values printed in the published paper (v1.0.0, Zenodo 10.5281/zenodo.24988612), rounded as printed.
PUBLISHED = {
    "primary_mean": 0.141, "primary_ci": (0.024, 0.230), "primary_exact_ci": (0.026, 0.230),
    "primary_t_ci": (-0.011, 0.294), "sign_p": 0.22, "wilcoxon_p": 0.094, "positive": 5,
    "secondary_mean": 0.069, "secondary_ci": (-0.067, 0.192), "secondary_sign_p": 0.69,
    "mean_rho_echo": 0.836, "mean_rho_fresh": 0.695, "mean_rho_frozen": 0.768, "mean_rho_topo": 0.214,
    "frozen_beats_fresh": 5, "dz": 0.97,
}


# ------------------------------------------------------------------ primitives (independent implementations)

def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def average_ranks(values: Sequence[float]) -> List[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(x: Sequence[float], y: Sequence[float]) -> float:
    rx, ry = average_ranks(x), average_ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    return sxy / math.sqrt(sxx * syy)


def n_ties(values: Sequence[float]) -> int:
    return len(values) - len(set(values))


def percentile_linear(sorted_vals: Sequence[float], q: float) -> float:
    """Linear interpolation between closest ranks (numpy's default 'linear' method)."""
    pos = (len(sorted_vals) - 1) * q / 100.0
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularized incomplete beta function (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return h


def reg_inc_beta(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lbt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(lbt) * _betacf(a, b, x) / a
    return 1.0 - math.exp(lbt) * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: int) -> float:
    x = df / (df + t * t)
    tail = 0.5 * reg_inc_beta(df / 2.0, 0.5, x)
    return 1.0 - tail if t >= 0 else tail


def t_quantile(p: float, df: int) -> float:
    lo, hi = 0.0, 100.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if t_cdf(mid, df) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def sign_test_p(deltas: Sequence[float]) -> Tuple[int, float]:
    nz = [d for d in deltas if d != 0]
    n, k = len(nz), sum(d > 0 for d in nz)
    probs = [math.comb(n, i) / 2 ** n for i in range(n + 1)]
    p_obs = probs[k]
    return k, min(1.0, sum(p for p in probs if p <= p_obs + 1e-15))


def wilcoxon_exact_p(deltas: Sequence[float]) -> float:
    """Exact two-sided signed-rank p by enumerating all 2^n sign patterns, average ranks for tied |d|."""
    nz = [d for d in deltas if d != 0]
    ranks = average_ranks([abs(d) for d in nz])
    w_obs = sum(r for r, d in zip(ranks, nz) if d > 0)
    centre = sum(ranks) / 2.0
    dev = abs(w_obs - centre)
    hits = 0
    for signs in itertools.product((0, 1), repeat=len(nz)):
        w = sum(r for r, s in zip(ranks, signs) if s)
        hits += abs(w - centre) >= dev - 1e-12
    return hits / 2 ** len(nz)


def cal_score(cz_error_sum: float, ro_mean: float, sx_mean: float) -> float:
    return -(16.0 * cz_error_sum / 4.0 + 5.0 * ro_mean + 20.0 * sx_mean)


def parse_utc(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


# ------------------------------------------------------------------ per-window reconstruction

def decode_window(manifest: Dict[str, Any], raw: Dict[str, Dict[str, int]]) -> Dict[str, Any]:
    ok: Dict[Tuple[int, str], int] = {}
    tot: Dict[Tuple[int, str], int] = {}
    per_block: Dict[int, set] = {}
    bad_keys = 0
    for item in manifest["schedule"]:
        counts = raw[str(item["pub_index"])]
        if sum(counts.values()) != SHOTS_PER_PUB:
            raise SystemExit(f"PUB {item['pub_index']} has {sum(counts.values())} shots")
        key = (int(item["placement_id"]), str(item["workload"]))
        per_block.setdefault(int(item["block"]), set()).add(key)
        for bits, c in counts.items():
            b = bits.replace(" ", "")
            if len(b) != N_QUBITS or set(b) - {"0", "1"}:
                bad_keys += 1
            value = 0
            for ch in b[-N_QUBITS:]:
                value = 2 * value + (ch == "1")
            tot[key] = tot.get(key, 0) + c
            if value == int(item["expected_y"]):
                ok[key] = ok.get(key, 0) + c
    cells = set(tot)
    if any(len(v) != len(cells) for v in per_block.values()) or len(per_block) != manifest["n_blocks"]:
        raise SystemExit("schedule is not one complete set of cells per block")
    if set(tot.values()) != {SHOTS_PER_PUB * manifest["n_blocks"]}:
        raise SystemExit("cells do not all have 768 shots")
    p = {k: ok.get(k, 0) / tot[k] for k in cells}
    return {"p": p, "n_cells": len(cells), "bad_bitstring_keys": bad_keys}


def heldout(p: Dict[Tuple[int, str], float], pid: int) -> float:
    bt = (p[(pid, "BT2T_72CZ_x00")] + p[(pid, "BT2T_72CZ_x02")] + p[(pid, "BT2T_72CZ_x08")]) / 3.0
    return (p[(pid, "CLIFFORD_30CZ")] + p[(pid, "MIRROR_24CZ")] + bt) / 3.0


def analyse_windows(manifest: Dict[str, Any], frozen_snap: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    issues: List[str] = []
    pids = [int(pl["placement_id"]) for pl in manifest["placements"]]
    topo = {int(pl["placement_id"]): float(pl["topology_degree_score"]) for pl in manifest["placements"]}
    frozen_rows = {int(r["placement_id"]): r for r in frozen_snap["placements"]}
    frozen = {pid: cal_score(frozen_rows[pid]["cz_error_sum"], frozen_rows[pid]["readout_error_mean"],
                             frozen_rows[pid]["sx_error_mean"]) for pid in pids}
    manifest_frozen = {int(pl["placement_id"]): float(pl["calibration_rank_score"]) for pl in manifest["placements"]}
    if average_ranks([frozen[p] for p in pids]) != average_ranks([manifest_frozen[p] for p in pids]):
        issues.append("frozen score recomputed from the staging snapshot ranks placements differently from the manifest")
    rows = []
    for w in range(1, 7):
        wdir = HERE / "windows" / f"W{w}"
        rec = json.loads((wdir / "window_record.json").read_text(encoding="utf-8"))
        snap = json.loads((wdir / "calibration_snapshot.json").read_text(encoding="utf-8"))
        gz = wdir / "raw_counts.json.gz"
        if sha256_file(gz) != rec["raw_counts_gz_sha256"]:
            issues.append(f"W{w}: raw counts hash differs from the window record")
        with gzip.open(gz, "rb") as fh:
            raw = json.loads(fh.read())
        dec = decode_window(manifest, raw)
        p = dec["p"]
        ho = [heldout(p, pid) for pid in pids]
        echo = [p[(pid, "ECHO_PROBE_16CZ")] for pid in pids]
        ident = [p[(pid, "IDENTITY_CTRL_0CZ")] for pid in pids]
        snap_rows = {int(r["placement_id"]): r for r in snap["placements"]}
        fresh_re = [cal_score(snap_rows[pid]["cz_error_sum"], snap_rows[pid]["readout_error_mean"],
                              snap_rows[pid]["sx_error_mean"]) for pid in pids]
        fresh_stored = [float(snap_rows[pid]["calibration_rank_score"]) for pid in pids]
        if average_ranks(fresh_re) != average_ranks(fresh_stored):
            issues.append(f"W{w}: fresh score recomputed from snapshot components ranks differently from stored score")
        rho = {"echo": spearman(echo, ho), "fresh": spearman(fresh_stored, ho),
               "frozen": spearman([frozen[p_] for p_ in pids], ho), "topology": spearman([topo[p_] for p_ in pids], ho)}
        d_primary = rho["echo"] - max(rho["fresh"], rho["topology"])
        d_secondary = rho["echo"] - max(rho["frozen"], rho["topology"])
        stored = rec["results"]
        for mine, key in ((rho["echo"], "spearman_echo"), (rho["fresh"], "spearman_fresh_calibration"),
                          (rho["frozen"], "spearman_frozen_calibration"), (rho["topology"], "spearman_topology"),
                          (d_primary, "delta_primary_vs_fresh_cal"), (d_secondary, "delta_secondary_vs_frozen_cal"),
                          (sum(echo) / 10, "mean_echo_return"), (sum(ident) / 10, "mean_identity_return")):
            if abs(round(mine, 6) - stored[key]) > TOL:
                issues.append(f"W{w}: {key} independent {mine:.6f} vs stored {stored[key]}")
        meta = rec["job_metadata"]
        rows.append({
            "window": f"W{w}", "job_id": rec["job_id"], "status": meta["status"], "backend": meta["backend"],
            "submitted_utc": rec["submitted_utc"], "job_created_utc": meta["timestamps"]["created"],
            "job_finished_utc": meta["timestamps"]["finished"], "calibration_last_update": rec["calibration_last_update"],
            "snapshot_captured_utc": snap["captured_utc"], "prereg_sha256": rec["preregistration_md_sha256"],
            "qpy_sha256": rec["qpy_sha256"], "prior_failed_job_ids": rec["prior_failed_job_ids"],
            "gate_violations": rec["gate_violations"], "n_cells": dec["n_cells"],
            "bad_bitstring_keys": dec["bad_bitstring_keys"],
            "ties": {"echo": n_ties(echo), "heldout": n_ties(ho), "fresh": n_ties(fresh_stored)},
            "rho": {k: round(v, 6) for k, v in rho.items()},
            "delta_primary": round(d_primary, 6), "delta_secondary": round(d_secondary, 6),
            "_echo": echo, "_heldout": ho, "_ident": ident, "_fresh": fresh_stored, "_snap": snap_rows,
            "_frozen": [frozen[p_] for p_ in pids], "_frozen_rows": frozen_rows, "_pids": pids,
        })
    return rows, issues


def eligibility(rows: List[Dict[str, Any]], prereg_sha: str, qpy_sha: str, prereg_commit_utc: str) -> Dict[str, Any]:
    subs = [parse_utc(r["submitted_utc"]) for r in rows]
    cals = [r["calibration_last_update"] for r in rows]
    spacing = [(b - a).total_seconds() / 3600.0 for a, b in zip(subs, subs[1:])]
    cal_age = [(s - parse_utc(c)).total_seconds() / 3600.0 for s, c in zip(subs, cals)]
    snap_lead = [(s - parse_utc(r["snapshot_captured_utc"])).total_seconds() for s, r in zip(subs, rows)]
    created_lag = [(parse_utc(r["job_created_utc"]) - s).total_seconds() for s, r in zip(subs, rows)]
    checks = {
        "all_jobs_done_on_ibm_fez": all(r["status"] == "DONE" and r["backend"] == "ibm_fez" for r in rows),
        "distinct_calibration_timestamps": len(set(cals)) == len(cals),
        "min_spacing_h": round(min(spacing), 3), "spacing_ok": min(spacing) >= MIN_SPACING_H,
        "same_prereg_hash_all_windows": all(r["prereg_sha256"] == prereg_sha for r in rows),
        "same_qpy_hash_all_windows": all(r["qpy_sha256"] == qpy_sha for r in rows),
        "no_failed_or_resubmitted_jobs": all(not r["prior_failed_job_ids"] for r in rows),
        "no_gate_violations_recorded": all(not r["gate_violations"] for r in rows),
        "prereg_commit_timestamp_before_w1": parse_utc(prereg_commit_utc) < subs[0],
        "calibration_age_at_submission_h": [round(a, 2) for a in cal_age],
        "fresh_snapshot_captured_s_before_submission": [round(a, 1) for a in snap_lead],
        "ibm_created_minus_local_submitted_s": [round(a, 1) for a in created_lag],
    }
    return checks


def aggregate(deltas: List[float]) -> Dict[str, Any]:
    n = len(deltas)
    mean = sum(deltas) / n
    rng = np.random.default_rng(SEED)
    idx = rng.integers(0, n, size=(RESAMPLES, n))
    seeded = sorted(sum(deltas[i] for i in row) / n for row in idx.tolist())
    exact = sorted(sum(deltas[i] for i in combo) / n for combo in itertools.product(range(n), repeat=n))
    sd = math.sqrt(sum((d - mean) ** 2 for d in deltas) / (n - 1))
    tq = t_quantile(0.975, n - 1)
    k, sp = sign_test_p(deltas)
    return {
        "mean": mean, "seeded_ci": (percentile_linear(seeded, 2.5), percentile_linear(seeded, 97.5)),
        "exact_ci": (percentile_linear(exact, 2.5), percentile_linear(exact, 97.5)), "n_exact": len(exact),
        "t_quantile_0975": tq, "t_ci": (mean - tq * sd / math.sqrt(n), mean + tq * sd / math.sqrt(n)),
        "sign_positive": k, "sign_p": sp, "wilcoxon_p": wilcoxon_exact_p(deltas), "dz": mean / sd,
    }


# ------------------------------------------------------------------ exploratory (post hoc) part

def frozen_vs_fresh(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"label": "EXPLORATORY / POST HOC: describes these six windows only; tests nothing"}
    per_window = []
    resid_fresh: Dict[int, List[float]] = {}
    resid_frozen: Dict[int, List[float]] = {}
    for r in rows:
        pids, ho = r["_pids"], r["_heldout"]
        snap = r["_snap"]
        comp = {
            "fresh_cz_only": spearman([-snap[p]["cz_error_sum"] for p in pids], ho),
            "fresh_ro_mean_only": spearman([-snap[p]["readout_error_mean"] for p in pids], ho),
            "fresh_ro_max_only": spearman([-snap[p]["readout_error_max"] for p in pids], ho),
            "fresh_sx_only": spearman([-snap[p]["sx_error_mean"] for p in pids], ho),
            "frozen_cz_only": spearman([-r["_frozen_rows"][p]["cz_error_sum"] for p in pids], ho),
            "frozen_ro_mean_only": spearman([-r["_frozen_rows"][p]["readout_error_mean"] for p in pids], ho),
            "frozen_sx_only": spearman([-r["_frozen_rows"][p]["sx_error_mean"] for p in pids], ho),
            "identity_return_only": spearman(r["_ident"], ho),
        }
        rh, rf, rz = average_ranks(ho), average_ranks(r["_fresh"]), average_ranks(r["_frozen"])
        for p, a, b, c in zip(pids, rh, rf, rz):
            resid_fresh.setdefault(p, []).append(b - a)
            resid_frozen.setdefault(p, []).append(c - a)
        per_window.append({"window": r["window"], "rho_fresh_vs_frozen_scores": round(spearman(r["_fresh"], r["_frozen"]), 6),
                           "component_rho": {k: round(v, 6) for k, v in comp.items()}})
    out["per_window"] = per_window
    out["mean_component_rho"] = {k: round(sum(w["component_rho"][k] for w in per_window) / len(per_window), 6)
                                 for k in per_window[0]["component_rho"]}
    out["mean_rank_residual_score_minus_heldout"] = {
        str(p): {"fresh": round(sum(v) / len(v), 3), "frozen": round(sum(resid_frozen[p]) / len(resid_frozen[p]), 3)}
        for p, v in sorted(resid_fresh.items())}
    ages = eligibility_cache.get("calibration_age_at_submission_h", [])
    if ages:
        out["rho_fresh_vs_calibration_age_spearman_n6"] = round(spearman(ages, [r["rho"]["fresh"] for r in rows]), 6)
    return out


eligibility_cache: Dict[str, Any] = {}


# ------------------------------------------------------------------ optional ideal-target simulation

def simulate_targets(manifest: Dict[str, Any]) -> Dict[str, Any]:
    from qiskit import QuantumCircuit, qpy
    from qiskit.quantum_info import Statevector

    with (PARENT / manifest["qpy_filename"]).open("rb") as fh:
        circuits = qpy.load(fh)
    worst: Dict[str, float] = {}
    argmax_mismatch = 0
    for item in manifest["schedule"]:
        qc = circuits[int(item["pub_index"])]
        active = sorted({qc.find_bit(q).index for inst in qc.data for q in inst.qubits
                         if inst.operation.name not in ("barrier", "delay")})
        local = {q: i for i, q in enumerate(active)}
        small = QuantumCircuit(len(active))
        meas: Dict[int, int] = {}
        for inst in qc.data:
            name = inst.operation.name
            qs = [local[qc.find_bit(q).index] for q in inst.qubits] if name not in ("barrier", "delay") else []
            if name == "measure":
                meas[qs[0]] = qc.find_bit(inst.clbits[0]).index
            elif name not in ("barrier", "delay"):
                small.append(inst.operation, qs)
        probs = Statevector(small).probabilities_dict()
        dist: Dict[int, float] = {}
        for bits, pr in probs.items():
            y = 0
            for q, cbit in meas.items():
                if bits[len(active) - 1 - q] == "1":
                    y |= 1 << cbit
            dist[y] = dist.get(y, 0.0) + pr
        target = int(item["expected_y"])
        argmax_mismatch += max(dist, key=dist.get) != target
        wl = str(item["workload"])
        worst[wl] = min(worst.get(wl, 1.0), dist.get(target, 0.0))
    return {"circuits_checked": len(manifest["schedule"]), "argmax_not_target": argmax_mismatch,
            "min_ideal_p_target_by_workload": {k: round(v, 9) for k, v in sorted(worst.items())}}


# ------------------------------------------------------------------ main

PREREG_COMMIT_UTC = "2026-11-30T14:48:44+00:00"  # git log -1 --format=%cI 2df624e5 (self-reported by git)


def reanalyse(simulate: bool = False, prereg_commit_utc: str = PREREG_COMMIT_UTC) -> Dict[str, Any]:
    """Run the whole independent re-analysis and return the report; writes nothing."""
    manifest = json.loads((PARENT / "echo_fez_staging_manifest.json").read_text(encoding="utf-8"))
    frozen_path = PARENT / "echo_fez_calibration_snapshot.json"
    issues: List[str] = []
    if sha256_file(frozen_path) != manifest["calibration_snapshot_sha256"]:
        issues.append("staging calibration snapshot hash differs from the manifest")
    if sha256_file(PARENT / manifest["qpy_filename"]) != manifest["qpy_sha256"]:
        issues.append("QPY hash differs from the manifest")
    frozen_snap = json.loads(frozen_path.read_text(encoding="utf-8"))
    rows, w_issues = analyse_windows(manifest, frozen_snap)
    issues += w_issues
    prereg_sha = sha256_file(HERE / "PRE_REGISTRATION.md")
    elig = eligibility(rows, prereg_sha, manifest["qpy_sha256"], prereg_commit_utc)
    eligibility_cache.clear()
    eligibility_cache.update(elig)
    prim = aggregate([r["delta_primary"] for r in rows])
    sec = aggregate([r["delta_secondary"] for r in rows])

    stored = json.loads((HERE / "confirmatory_results.json").read_text(encoding="utf-8"))
    sp, ss = stored["primary_vs_fresh_calibration"], stored["secondary_vs_frozen_calibration"]
    for mine, st, name in ((prim, sp, "primary"), (sec, ss, "secondary")):
        if abs(round(mine["mean"], 6) - st["mean_delta"]) > TOL:
            issues.append(f"{name}: mean {mine['mean']:.6f} vs stored {st['mean_delta']}")
        if any(abs(round(a, 6) - b) > TOL for a, b in zip(mine["seeded_ci"], st["ci95"])):
            issues.append(f"{name}: seeded CI {mine['seeded_ci']} vs stored {st['ci95']}")
        if abs(mine["sign_p"] - st["sign_test_p_two_sided"]) > TOL or mine["sign_positive"] != st["sign_test_positive"]:
            issues.append(f"{name}: sign test differs from stored")
    verdict = "SUPPORTED" if prim["seeded_ci"][0] > 0 else "REFUTED" if prim["seeded_ci"][1] < 0 else "INCONCLUSIVE"
    sec_verdict = "SUPPORTED" if sec["seeded_ci"][0] > 0 else "REFUTED" if sec["seeded_ci"][1] < 0 else "INCONCLUSIVE"
    if verdict != sp["verdict"] or sec_verdict != ss["verdict"]:
        issues.append("verdict differs from confirmatory_results.json")

    mean_rho = {k: sum(r["rho"][k] for r in rows) / 6 for k in ("echo", "fresh", "frozen", "topology")}
    pub_checks = {
        "primary_mean": (prim["mean"], PUBLISHED["primary_mean"]), "secondary_mean": (sec["mean"], PUBLISHED["secondary_mean"]),
        "primary_ci_lo": (prim["seeded_ci"][0], PUBLISHED["primary_ci"][0]), "primary_ci_hi": (prim["seeded_ci"][1], PUBLISHED["primary_ci"][1]),
        "primary_exact_ci_lo": (prim["exact_ci"][0], PUBLISHED["primary_exact_ci"][0]),
        "primary_exact_ci_hi": (prim["exact_ci"][1], PUBLISHED["primary_exact_ci"][1]),
        "primary_t_lo": (prim["t_ci"][0], PUBLISHED["primary_t_ci"][0]), "primary_t_hi": (prim["t_ci"][1], PUBLISHED["primary_t_ci"][1]),
        "secondary_ci_lo": (sec["seeded_ci"][0], PUBLISHED["secondary_ci"][0]), "secondary_ci_hi": (sec["seeded_ci"][1], PUBLISHED["secondary_ci"][1]),
        "mean_rho_echo": (mean_rho["echo"], PUBLISHED["mean_rho_echo"]), "mean_rho_fresh": (mean_rho["fresh"], PUBLISHED["mean_rho_fresh"]),
        "mean_rho_frozen": (mean_rho["frozen"], PUBLISHED["mean_rho_frozen"]), "mean_rho_topo": (mean_rho["topology"], PUBLISHED["mean_rho_topo"]),
        "dz": (prim["dz"], PUBLISHED["dz"]),
    }
    for name, (mine, printed) in pub_checks.items():
        digits = 2 if name == "dz" else 3
        if f"{mine:.{digits}f}" != f"{printed:.{digits}f}":
            issues.append(f"published {name}: printed {printed} but independent value is {mine:.6f}")
    for name, mine, printed in (("sign_p", prim["sign_p"], PUBLISHED["sign_p"]), ("wilcoxon_p", prim["wilcoxon_p"], PUBLISHED["wilcoxon_p"]),
                                ("secondary_sign_p", sec["sign_p"], PUBLISHED["secondary_sign_p"])):
        if f"{mine:.2g}" != f"{printed:.2g}":
            issues.append(f"published {name}: printed {printed} but independent value is {mine:.6f}")
    if prim["sign_positive"] != PUBLISHED["positive"]:
        issues.append("published count of positive windows differs")
    frozen_beats = sum(r["rho"]["frozen"] > r["rho"]["fresh"] for r in rows)
    if frozen_beats != PUBLISHED["frozen_beats_fresh"]:
        issues.append("published frozen-beats-fresh count differs")
    for key in ("all_jobs_done_on_ibm_fez", "distinct_calibration_timestamps", "spacing_ok", "same_prereg_hash_all_windows",
                "same_qpy_hash_all_windows", "no_failed_or_resubmitted_jobs", "no_gate_violations_recorded",
                "prereg_commit_timestamp_before_w1"):
        if not elig[key]:
            issues.append(f"eligibility check failed: {key}")

    def r6(x: Any) -> Any:
        return [round(v, 6) for v in x] if isinstance(x, (list, tuple)) else round(x, 6)

    out = {
        "schema": "osiris.echo_fez_confirm.independent_reanalysis/1",
        "classification": {"data": "PHYSICAL_QPU", "analysis": "CLASSICAL_REFERENCE",
                           "protocol_verdict": verdict, "secondary": sec_verdict,
                           "processor_independent_replication": "NO_EVIDENCE"},
        "inputs": {"preregistration_md_sha256": prereg_sha, "qpy_sha256": manifest["qpy_sha256"],
                   "staging_snapshot_sha256": manifest["calibration_snapshot_sha256"]},
        "windows": [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows],
        "eligibility": elig,
        "primary": {k: (r6(v) if isinstance(v, (float, tuple, list)) else v) for k, v in prim.items()},
        "secondary": {k: (r6(v) if isinstance(v, (float, tuple, list)) else v) for k, v in sec.items()},
        "mean_rho": {k: round(v, 6) for k, v in mean_rho.items()},
        "frozen_beats_fresh_windows": frozen_beats,
        "frozen_vs_fresh_exploratory": frozen_vs_fresh(rows),
        "provenance_note": ("The preregistration commit timestamp is self-reported by git. The earliest third-party "
                            "timestamp found for commit 2df624e5 is GitHub PR #95, opened 2026-12-01T07:01:31Z, after "
                            "W1 and W2 ran. All six window records carry the same preregistration hash."),
        "issues": issues,
    }
    if simulate:
        out["ideal_targets"] = simulate_targets(manifest)
        if out["ideal_targets"]["argmax_not_target"]:
            issues.append("some circuits' ideal most-likely output is not their manifest target")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--simulate-targets", action="store_true", help="also check manifest targets by statevector (qiskit)")
    args = ap.parse_args()
    out = reanalyse(simulate=args.simulate_targets)
    OUT.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    prim = out["primary"]
    print(f"wrote {OUT.name}: verdict {out['classification']['protocol_verdict']}, primary mean {prim['mean']:+.6f}, "
          f"seeded CI [{prim['seeded_ci'][0]:+.6f}, {prim['seeded_ci'][1]:+.6f}], issues {len(out['issues'])}")
    for msg in out["issues"]:
        print("ISSUE:", msg)
    raise SystemExit(1 if out["issues"] else 0)


if __name__ == "__main__":
    main()
