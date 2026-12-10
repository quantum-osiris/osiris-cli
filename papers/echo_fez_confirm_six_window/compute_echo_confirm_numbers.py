#!/usr/bin/env python3
"""Recompute every number quoted in the OSIRIS-ECHO-FEZ-CONFIRM paper from the committed data.

Classical post-processing of PHYSICAL_QPU records: it reads experiments/echo_fez_confirmatory/windows/W1..W6
(gzipped raw counts, calibration snapshots, window records) and the frozen parent manifest, and never
contacts a backend. Each window's statistics are re-derived from its raw counts with the preregistered
runner's own functions and must match the stored record to 1e-6; otherwise the script stops.

Writes echo_confirm_numbers.json next to this file.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import itertools
import json
import sys
from math import comb
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
from scipy import stats

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CONF = REPO / "experiments" / "echo_fez_confirmatory"
PARENT = REPO / "experiments" / "echo_fez_staged"
OUT = HERE / "echo_confirm_numbers.json"
TOL = 1e-6

# PRE_REGISTRATION.md section 2: pilot windows, excluded from inference. P1 is re-read from the parent
# results file below; P2 ran inside BT2T-003 and is quoted from the preregistration table.
PILOT_P2 = {"window": "P2", "job_id": "dc38nreq4uuc73a6g0k0", "spearman_echo": 0.9483,
            "spearman_frozen_calibration": 0.4545, "delta": 0.4938, "source": "PRE_REGISTRATION.md section 2"}


def _runner() -> Any:
    spec = importlib.util.spec_from_file_location("_echo_confirm_runner", CONF / "run_echo_confirmatory.py")
    if spec is None or spec.loader is None:
        raise SystemExit("cannot load run_echo_confirmatory.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _r6(x: float) -> float:
    return round(float(x), 6)


def _check_matches(window: int, stored: Dict[str, Any], recomputed: Dict[str, Any]) -> None:
    for key, val in stored.items():
        new = recomputed.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if new is None or abs(float(new) - float(val)) > TOL:
                raise SystemExit(f"W{window}: {key} recomputed {new} != stored {val}")
        elif new != val:
            raise SystemExit(f"W{window}: {key} recomputed {new!r} != stored {val!r}")


def _top1_regret(placements: List[Dict[str, Any]], score_key: str) -> float:
    best = max(p["heldout_composite"] for p in placements)
    pick = max(placements, key=lambda p: p[score_key])
    return best - pick["heldout_composite"]


def _per_placement(parent: Any, manifest: Dict[str, Any], raw: Dict[str, Dict[str, int]],
                   topo: Dict[int, float]) -> List[Dict[str, Any]]:
    """Per-placement success probabilities, by the same cell rule as the parent's analyze_harvested."""
    ok: Dict[Any, int] = {}
    tot: Dict[Any, int] = {}
    for item in manifest["schedule"]:
        key = (int(item["placement_id"]), str(item["workload"]))
        for bstr, cnt in raw[str(item["pub_index"])].items():
            obs = int(bstr.replace(" ", "").zfill(5)[-5:], 2)
            tot[key] = tot.get(key, 0) + int(cnt)
            if obs == int(item["expected_y"]):
                ok[key] = ok.get(key, 0) + int(cnt)

    def p(pid: int, wl: str) -> float:
        return ok.get((pid, wl), 0) / max(1, tot.get((pid, wl), 0))

    rows = []
    for pl in manifest["placements"]:
        pid = int(pl["placement_id"])
        bt2t = float(np.mean([p(pid, f"BT2T_72CZ_x{x:02d}") for x in parent.BT2T_STRATIFIED_INPUTS]))
        heldout = float(np.mean([p(pid, "CLIFFORD_30CZ"), p(pid, "MIRROR_24CZ"), bt2t]))
        echo, ident = p(pid, "ECHO_PROBE_16CZ"), p(pid, "IDENTITY_CTRL_0CZ")
        rows.append({
            "placement_id": pid,
            "physical_qubits": [int(q) for q in pl["physical_qubits"]],
            "echo_probe_16cz": _r6(echo),
            "identity_ctrl_0cz": _r6(ident),
            "spam_normalized_echo_ratio": _r6(echo / ident if ident else 0.0),
            "heldout_composite": _r6(heldout),
            "fresh_calibration_rank_score": _r6(pl["calibration_rank_score"]),
            "topology_degree_score": topo[pid],
        })
    return rows


def window_rows(run: Any) -> List[Dict[str, Any]]:
    parent = run._load_parent()
    manifest = run.load_parent_manifest()
    topo = {int(p["placement_id"]): float(p["topology_degree_score"]) for p in manifest["placements"]}
    rows: List[Dict[str, Any]] = []
    prev_submit = None
    for w in range(1, run.N_WINDOWS + 1):
        wdir = CONF / "windows" / f"W{w}"
        rec = json.loads((wdir / "window_record.json").read_text(encoding="utf-8"))
        fresh = json.loads((wdir / "calibration_snapshot.json").read_text(encoding="utf-8"))
        gz_path = wdir / "raw_counts.json.gz"
        raw_sha = _sha256(gz_path)
        if raw_sha != rec["raw_counts_gz_sha256"]:
            raise SystemExit(f"W{w}: raw_counts.json.gz sha256 does not match the window record")
        with gzip.open(gz_path, "rb") as fh:
            raw = json.loads(fh.read())
        jmeta = rec["job_metadata"]
        recomputed = run.window_statistics(parent, manifest, raw, jmeta, raw_sha, fresh)
        _check_matches(w, rec["results"], recomputed)

        fresh_by_pid = {r["placement_id"]: r for r in fresh["placements"]}
        m_fresh = dict(manifest)
        m_fresh["placements"] = [dict(p, calibration_rank_score=fresh_by_pid[int(p["placement_id"])]["calibration_rank_score"])
                                 for p in manifest["placements"]]
        primary = parent.analyze_harvested(m_fresh, raw, jmeta, raw_sha)
        placements = _per_placement(parent, m_fresh, raw, topo)
        rho_echo = stats.spearmanr([p["echo_probe_16cz"] for p in placements],
                                   [p["heldout_composite"] for p in placements]).statistic
        rho_cal = stats.spearmanr([p["fresh_calibration_rank_score"] for p in placements],
                                  [p["heldout_composite"] for p in placements]).statistic
        if abs(rho_echo - primary["spearman_echo"]) > TOL or abs(rho_cal - primary["spearman_calibration"]) > TOL:
            raise SystemExit(f"W{w}: per-placement replica disagrees with analyze_harvested")
        spam_rho = stats.spearmanr([p["spam_normalized_echo_ratio"] for p in placements],
                                   [p["heldout_composite"] for p in placements]).statistic
        submitted = rec["submitted_utc"]
        sub_dt = np.datetime64(submitted[:26])
        spacing_h = None if prev_submit is None else _r6((sub_dt - prev_submit) / np.timedelta64(1, "s") / 3600.0)
        prev_submit = sub_dt
        res = rec["results"]
        rows.append({
            "window": f"W{w}",
            "job_id": rec["job_id"],
            "submitted_utc": submitted,
            "hours_since_previous_window": spacing_h,
            "calibration_last_update": rec["calibration_last_update"],
            "qpu_charge_time_seconds": jmeta["usage"].get("qpu_charge_time_seconds"),
            "credential_key_sha256_prefix16": rec["credential_provenance"]["key_file_sha256_prefix16"],
            "spearman_echo": _r6(res["spearman_echo"]),
            "spearman_fresh_calibration": _r6(res["spearman_fresh_calibration"]),
            "spearman_frozen_calibration": _r6(res["spearman_frozen_calibration"]),
            "spearman_topology": _r6(res["spearman_topology"]),
            "delta_primary": _r6(res["delta_primary_vs_fresh_cal"]),
            "delta_secondary": _r6(res["delta_secondary_vs_frozen_cal"]),
            "mean_identity_return": _r6(res["mean_identity_return"]),
            "mean_echo_return": _r6(res["mean_echo_return"]),
            "mean_overrot_return": _r6(res["mean_overrot_return"]),
            "posthoc_spearman_spam_normalized_echo": _r6(spam_rho),
            "posthoc_top1_regret_echo": _r6(_top1_regret(placements, "echo_probe_16cz")),
            "posthoc_top1_regret_fresh_calibration": _r6(_top1_regret(placements, "fresh_calibration_rank_score")),
            "posthoc_top1_regret_topology": _r6(_top1_regret(placements, "topology_degree_score")),
            "recomputed_from_raw_counts": True,
            "placements": placements,
        })
    return rows


def exact_bootstrap(deltas: List[float]) -> Dict[str, Any]:
    """All n**n equally likely resamples of the window deltas (46,656 for n = 6)."""
    arr = np.asarray(deltas, dtype=float)
    n = arr.size
    idx = np.array(list(itertools.product(range(n), repeat=n)), dtype=np.int64)
    means = arr[idx].mean(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return {"n_resamples": int(means.size), "ci95": [_r6(lo), _r6(hi)],
            "fraction_of_resample_means_at_or_below_zero": _r6((means <= 0).mean())}


def aggregate(run: Any, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    stored = json.loads((CONF / "confirmatory_results.json").read_text(encoding="utf-8"))
    for name, key, stored_key in (("primary_vs_fresh_calibration", "delta_primary", "primary_vs_fresh_calibration"),
                                  ("secondary_vs_frozen_calibration", "delta_secondary", "secondary_vs_frozen_calibration")):
        deltas = [r[key] for r in rows]
        seeded = run.bootstrap_verdict(deltas)
        for k in ("mean_delta", "verdict", "sign_test_positive"):
            if seeded[k] != stored[stored_key][k]:
                raise SystemExit(f"{name}: {k} {seeded[k]} != confirmatory_results.json {stored[stored_key][k]}")
        if any(abs(a - b) > TOL for a, b in zip(seeded["ci95"], stored[stored_key]["ci95"])):
            raise SystemExit(f"{name}: seeded CI differs from confirmatory_results.json")
        pos = sum(d > 0 for d in deltas)
        exact_p = min(1.0, 2.0 * sum(comb(6, k) for k in range(max(pos, 6 - pos), 7)) / 2 ** 6)
        loo = [_r6(np.mean([d for j, d in enumerate(deltas) if j != i])) for i in range(len(deltas))]
        sd = float(np.std(deltas, ddof=1))
        n = len(deltas)
        half = float(stats.t.ppf(0.975, n - 1)) * sd / np.sqrt(n)
        mean = float(np.mean(deltas))
        wil = stats.wilcoxon(deltas, alternative="two-sided", method="exact")
        out[name] = {
            "deltas": deltas,
            "preregistered_seeded_bootstrap": seeded,
            "exact_bootstrap": exact_bootstrap(deltas),
            "sign_test_exact_two_sided_p": _r6(exact_p),
            "sample_sd": _r6(sd),
            "standardized_mean_dz": _r6(mean / sd),
            "posthoc_leave_one_window_out_means": loo,
            "posthoc_student_t_ci95": [_r6(mean - half), _r6(mean + half)],
            "posthoc_wilcoxon_signed_rank_exact_two_sided_p": _r6(wil.pvalue),
        }
    for key in ("spearman_echo", "spearman_fresh_calibration", "spearman_frozen_calibration", "spearman_topology",
                "posthoc_spearman_spam_normalized_echo", "posthoc_top1_regret_echo",
                "posthoc_top1_regret_fresh_calibration", "posthoc_top1_regret_topology", "qpu_charge_time_seconds"):
        vals = [float(r[key]) for r in rows]
        out[f"mean_{key}"] = _r6(np.mean(vals))
    out["n_windows_echo_beats_fresh_calibration"] = sum(r["spearman_echo"] > r["spearman_fresh_calibration"] for r in rows)
    out["n_windows_echo_beats_frozen_calibration"] = sum(r["spearman_echo"] > r["spearman_frozen_calibration"] for r in rows)
    out["n_windows_frozen_beats_fresh_calibration"] = sum(
        r["spearman_frozen_calibration"] > r["spearman_fresh_calibration"] for r in rows)
    out["n_windows_overrot_below_echo"] = sum(r["mean_overrot_return"] < r["mean_echo_return"] for r in rows)
    out["total_shots"] = 61_440 * len(rows)
    every = [p for r in rows for p in r["placements"]]
    for key in ("echo_probe_16cz", "heldout_composite", "identity_ctrl_0cz"):
        out[f"range_{key}"] = [_r6(min(p[key] for p in every)), _r6(max(p[key] for p in every))]
    out["total_qpu_charge_time_seconds"] = int(sum(r["qpu_charge_time_seconds"] for r in rows))
    out["confirmatory_results_sha256"] = _sha256(CONF / "confirmatory_results.json")
    return out


def main() -> None:
    run = _runner()
    parent_results = json.loads((PARENT / "physical_echo_fez_results.json").read_text(encoding="utf-8"))
    rows = window_rows(run)
    numbers = {
        "schema": "osiris.echo_fez_confirm.paper_numbers/1",
        "execution_class": "PHYSICAL_QPU data, CLASSICAL post-processing",
        "protocol_id": run.PROTOCOL_ID,
        "preregistration_md_sha256": _sha256(CONF / "PRE_REGISTRATION.md"),
        "parent_preregistration_md_sha256": _sha256(PARENT / "PRE_REGISTRATION.md"),
        "qpy_sha256": _sha256(PARENT / "echo_fez_staged_circuits.qpy"),
        "windows": rows,
        "aggregate": aggregate(run, rows),
        "pilots_excluded": [
            {"window": "P1", "job_id": parent_results["provider_job_id"],
             "spearman_echo": _r6(parent_results["spearman_echo"]),
             "spearman_frozen_calibration": _r6(parent_results["spearman_calibration"]),
             "delta": _r6(parent_results["spearman_echo"] - parent_results["spearman_calibration"]),
             "source": "experiments/echo_fez_staged/physical_echo_fez_results.json"},
            PILOT_P2,
        ],
    }
    OUT.write_text(json.dumps(numbers, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    agg = numbers["aggregate"]["primary_vs_fresh_calibration"]
    print(f"wrote {OUT.name}: 6 windows recomputed from raw counts; primary mean {agg['preregistered_seeded_bootstrap']['mean_delta']}, "
          f"seeded CI {agg['preregistered_seeded_bootstrap']['ci95']}, exact CI {agg['exact_bootstrap']['ci95']}")


if __name__ == "__main__":
    main()
