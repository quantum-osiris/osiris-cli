#!/usr/bin/env python3
"""S117 WP-07: recalculate the calibration-aging design from measured historical data.

Everything this script reads is **development data**:

- the six ECHO-FEZ-CONFIRM windows, W1–W6;
- the parent ECHO-FEZ pilot;
- the job records that carry a charged QPU time.

The script uses that data only to plan the study: cost, variance and power. It confirms nothing, and no number
here is evidence for H1–H4. Data class: PHYSICAL_QPU counts and receipts, re-used as CLASSICAL_REFERENCE planning
inputs.

What it computes:

1. **Acquisition cost.** An ordinary least-squares fit of the charged QPU seconds against total shots, over every
   job record in the repository that states both. Records lacking a shot total are listed and left out.
2. **Development statistics.** The window-level values of the four questions, plus calibration ages. They are
   reconstructed with the independent re-analysis decoder (`echo_fez_confirmatory/independent_reanalysis.py`) and
   checked against the stored window records.
3. **Lagged-snapshot pairs (EXPLORATORY).** Every calibration snapshot S_j is scored against every later window
   k, so that snapshot age and snapshot identity separate. The pairs are descriptive only.
4. **Shot-noise variance.** A parametric binomial bootstrap of each window's cells at 128, 256 and 512 shots
   per PUB.
5. **Planning parameters.** The mean is the lower 80 % one-sided confidence bound of the development mean, a
   guard against winner's curse. The SD is the upper 80 % chi-square bound. The temporal component is that SD
   with the shot-noise component removed.
6. **Seeded Monte Carlo.** Type I error and power of the planned sign-flip tests under AR(1) window dependence
   and missing-completely-at-random window loss.

Usage:

- `python design_calc.py` writes `design_calc.json` and `DESIGN_TABLES.md`.
- `--check` exits 1 if either file differs from a fresh computation.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import importlib.util
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ECHO = ROOT / "experiments" / "echo_fez_confirmatory"
PARENT = ROOT / "experiments" / "echo_fez_staged"
OUT_JSON = HERE / "design_calc.json"
OUT_MD = HERE / "DESIGN_TABLES.md"
SCHEMA = "osiris.calibration_aging.design_calc/1"
SEED = 20261209
QUOTA_S = 600.0                 # rolling 28-day Open-plan allowance (window records: quota_remaining_s = 600.0 at W1)
QUOTA_PERIOD_DAYS = 28
RESERVE_S = 90.0                # max(60 s, 15 % of the allowance) kept for failed jobs and queue drift
MIN_SPACING_H = 12.0
PUBS_PER_PLACEMENT = 24         # 8 circuits x 3 interleaved blocks, as in ECHO-FEZ-CONFIRM
SHOT_OPTIONS = (64, 128, 256, 512)
ATTRITION = 0.10                # planned share of windows lost to ineligibility (failed job, unchanged calibration)
PLANNING_PHI = 0.3              # AR(1) dependence assumed for planning; six windows cannot estimate it
POWER_TARGET = 0.80
R_SIM = 2000                    # simulated studies per grid point
R_TYPE_I = 4000                 # simulated null studies per type I estimate
K_FLIPS = 1000                  # random sign flips per test
ALPHA_FIXED_SEQUENCE = 0.025    # one-sided, each test in the fixed sequence H1 -> H3 -> H2
ALPHA_HOLM3_FIRST = 0.025 / 3   # one-sided, worst-case first Holm step over H1, H2, H3
BLOCKS = (1, 2, 3, 4)
TESTS = ("block1", "block2", "block3", "block4", "vif_t")
H2_AGE_RANGE_D = (0.5, 14.0)    # each window's dedicated aging snapshot is captured this many days before it
H2_BINS = 4                     # age strata, filled evenly and visited in a seeded random order

# (path, dotted path to the charged seconds, dotted path to the total shots or None = the ECHO manifest's total)
COST_SOURCES: List[Tuple[str, str, Any]] = [
    ("experiments/echo_fez_staged/echo_fez_submitted_job.json", "provider_metadata.usage.qpu_charge_time_seconds",
     "total_shots"),
    ("experiments/bt2t003_fez/bt2t003_fez_submitted_job.json", "provider_metadata.usage.qpu_charge_time_seconds",
     "total_shots"),
    ("experiments/rep3_fez_staged/rep3_fez_submitted_job.json", "provider_metadata.usage.qpu_charge_time_seconds",
     "total_shots"),
    ("experiments/rep5_fez_staged/rep5_fez_submitted_job.json", "usage.qpu_charge_time_seconds", "total_shots"),
    ("experiments/hp004/physical_hp004_results.json", "job_metrics.usage.qpu_charge_time_seconds", "total_shots"),
    ("experiments/hp004b_fez/physical_hp004b_fez_results.json", "job_metrics.usage.qpu_charge_time_seconds",
     "total_shots"),
    ("experiments/qec001/physical_qec001_fez_results.json", "job_metrics.usage.qpu_charge_time_seconds", "total_shots"),
] + [(f"experiments/echo_fez_confirmatory/windows/W{w}/window_record.json",
      "job_metadata.usage.qpu_charge_time_seconds", None) for w in range(1, 7)]

COST_EXCLUDED = {
    "experiments/bt2t_fez/bt2t_fez_submitted_job.json": "no total shot count in the record",
    "experiments/wp2_27q_fez/wp2_27q_fez_submitted_job.json": "no total shot count in the record",
    "experiments/xtop006_fez/xtop006_fez_submitted_job.json": "no total shot count in the record",
    "experiments/xtop006b_fez/xtop006b_fez_submitted_job.json": "no total shot count in the record",
    "experiments/hp001/job_receipt_hp001_phase2_fez.json": "shots per circuit only; circuit count not in the record",
    "experiments/hp002/job_receipt_hp002.json": "shots per circuit only; circuit count not in the record",
    "experiments/qaml_001_adversarial_feature_map/job_receipt_qaml_001_marrakesh.json":
        "shots per circuit only; circuit count not in the record",
    "docs/phase3/correlated_noise_01_job_usage.json": "no total shot count in the record",
    "docs/phase3/tesseract_map_02_job_usage.json": "no total shot count in the record",
    "experiments/qpe_n15_pilot/results/job.json": "records 0 quantum seconds; not a usable charge",
}


def _load_reanalysis() -> Any:
    spec = importlib.util.spec_from_file_location("echo_independent_reanalysis", ECHO / "independent_reanalysis.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RA = _load_reanalysis()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _get(doc: Mapping[str, Any], dotted: str) -> Any:
    cur: Any = doc
    for part in dotted.split("."):
        cur = cur[part]
    return cur


def _utc(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T")).astimezone(dt.timezone.utc)


def _r(x: float, nd: int = 6) -> float:
    return float(round(float(x), nd))


# ------------------------------------------------------------------ 1. acquisition cost

def cost_model() -> Dict[str, Any]:
    manifest = json.loads((PARENT / "echo_fez_staging_manifest.json").read_text(encoding="utf-8"))
    obs = []
    for rel, sec_key, shot_key in COST_SOURCES:
        path = ROOT / rel
        doc = json.loads(path.read_text(encoding="utf-8"))
        shots = int(manifest["total_shots"]) if shot_key is None else int(_get(doc, shot_key))
        backend = doc.get("backend") or _get(doc, "job_metadata.backend")
        obs.append({"path": rel, "sha256": _sha(path), "backend": backend, "total_shots": shots,
                    "charged_s": float(_get(doc, sec_key))})
    x = np.array([o["total_shots"] for o in obs], dtype=float)
    y = np.array([o["charged_s"] for o in obs], dtype=float)
    a_mat = np.column_stack([np.ones_like(x), x])
    (a, b), *_ = np.linalg.lstsq(a_mat, y, rcond=None)
    resid = y - (a + b * x)
    for o, e in zip(obs, resid):
        o["residual_s"] = _r(e, 3)
    return {
        "model": "charged_s = overhead_s + per_shot_s * total_shots (ordinary least squares)",
        "overhead_s": _r(a, 4), "per_shot_us": _r(b * 1e6, 3), "max_abs_residual_s": _r(np.max(np.abs(resid)), 3),
        "n_observations": len(obs), "observations": obs, "excluded": COST_EXCLUDED,
        "note": "Charged seconds are whole numbers in the records. The fit is used with its largest residual added "
                "and rounded up (window_cost_s).",
    }


def job_cost_s(cost: Mapping[str, Any], total_shots: int) -> int:
    return int(math.ceil(cost["overhead_s"] + cost["per_shot_us"] * 1e-6 * total_shots + cost["max_abs_residual_s"]))


def window_cost_s(cost: Mapping[str, Any], placements: int, shots_per_pub: int) -> int:
    return job_cost_s(cost, placements * PUBS_PER_PLACEMENT * shots_per_pub)


# Other programs that draw on the same allowance, by their preregistered shot totals (DRAFT, not approved).
OTHER_PROGRAMS = {
    "OSIRIS-NP01-DQPT (experiments/np_pathway/NP01_PRE_REGISTRATION.md section 5)": 36_000,
    "OSIRIS-NP02-DTC (experiments/np_pathway/NP02_PRE_REGISTRATION.md section 5)": 22_000,
}


# ------------------------------------------------------------------ 2-3. development statistics

def _composite(rows: Mapping[int, Mapping[str, Any]], pids: Sequence[int]) -> List[float]:
    return [RA.cal_score(rows[p]["cz_error_sum"], rows[p]["readout_error_mean"], rows[p]["sx_error_mean"]) for p in pids]


def development() -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]:
    manifest = json.loads((PARENT / "echo_fez_staging_manifest.json").read_text(encoding="utf-8"))
    frozen_snap = json.loads((PARENT / "echo_fez_calibration_snapshot.json").read_text(encoding="utf-8"))
    rows, issues = RA.analyse_windows(manifest, frozen_snap)
    if issues:
        raise RuntimeError(f"development data failed the re-analysis checks: {issues}")
    frozen_at = _utc(frozen_snap["captured_utc"])
    windows = []
    for r in rows:
        pids, ho = r["_pids"], r["_heldout"]
        rho_cz = RA.spearman([-r["_snap"][p]["cz_error_sum"] for p in pids], ho)
        rec = json.loads((ECHO / "windows" / r["window"] / "window_record.json").read_text(encoding="utf-8"))
        sub = _utc(r["submitted_utc"])
        windows.append({
            "window": r["window"], "job_id": r["job_id"],
            "rho": dict(r["rho"], fresh_cz_only=_r(rho_cz)),
            "H1_delta": r["delta_primary"],
            "H3_frozen_minus_fresh": _r(r["rho"]["frozen"] - r["rho"]["fresh"]),
            "H4_czonly_minus_composite": _r(rho_cz - r["rho"]["fresh"]),
            "properties_age_h": _r((sub - _utc(r["calibration_last_update"])).total_seconds() / 3600, 3),
            "frozen_snapshot_age_d": _r((sub - frozen_at).total_seconds() / 86400, 3),
            "stored_delta_primary": rec["results"]["delta_primary_vs_fresh_cal"],
        })
    dev_ids = sorted({w["job_id"] for w in windows}
                     | {json.loads((PARENT / "echo_fez_submitted_job.json").read_text(encoding="utf-8"))["job_id"]})

    # Lagged snapshots: S0 = the staging snapshot, S_k = the fresh snapshot of window k.
    snaps = [(frozen_at, {int(p["placement_id"]): p for p in frozen_snap["placements"]})]
    for r in rows:
        snap = json.loads((ECHO / "windows" / r["window"] / "calibration_snapshot.json").read_text(encoding="utf-8"))
        snaps.append((_utc(snap["captured_utc"]), {int(p["placement_id"]): p for p in snap["placements"]}))
    pairs = []
    for k, r in enumerate(rows, start=1):
        pids, ho = r["_pids"], r["_heldout"]
        own = RA.spearman(_composite(snaps[k][1], pids), ho)
        for j in range(k):
            rho_j = RA.spearman(_composite(snaps[j][1], pids), ho)
            pairs.append({"snapshot": f"S{j}", "window": r["window"],
                          "age_d": _r((snaps[k][0] - snaps[j][0]).total_seconds() / 86400, 4),
                          "rho_snapshot": _r(rho_j), "rho_fresh": _r(own), "d": _r(rho_j - own)})
    ages = np.array([p["age_d"] for p in pairs])
    ds = np.array([p["d"] for p in pairs])
    slope, icept = np.polyfit(ages, ds, 1)
    lag = {
        "label": "EXPLORATORY / DEVELOPMENT: W1–W6 only; describes, tests nothing, and may not confirm H2",
        "n_pairs": len(pairs), "pairs": pairs,
        "ols_slope_per_day": _r(slope), "ols_intercept": _r(icept),
        "residual_sd": _r(np.std(ds - (icept + slope * ages), ddof=2)),
    }
    return {"job_ids": dev_ids, "label": "DEVELOPMENT DATA: may plan the study, may not confirm it"}, windows, lag


# ------------------------------------------------------------------ 4. shot-noise variance

def shot_noise(rng: np.random.Generator, n_boot: int = 400) -> Dict[str, Any]:
    manifest = json.loads((PARENT / "echo_fez_staging_manifest.json").read_text(encoding="utf-8"))
    frozen_snap = json.loads((PARENT / "echo_fez_calibration_snapshot.json").read_text(encoding="utf-8"))
    rows, _ = RA.analyse_windows(manifest, frozen_snap)
    pids = rows[0]["_pids"]
    topo = {int(p["placement_id"]): float(p["topology_degree_score"]) for p in manifest["placements"]}
    out: Dict[str, Any] = {}
    for shots in SHOT_OPTIONS:
        n_cell = 3 * shots
        var = {"H1": [], "H3": [], "H4": []}
        for r in rows:
            with gzip.open(ECHO / "windows" / r["window"] / "raw_counts.json.gz", "rb") as fh:
                p = RA.decode_window(manifest, json.loads(fh.read()))["p"]
            cells = sorted(p)
            draws = rng.binomial(n_cell, np.array([p[c] for c in cells]), size=(n_boot, len(cells))) / n_cell
            idx = {c: i for i, c in enumerate(cells)}
            fresh, frozen = r["_fresh"], r["_frozen"]
            cz = [-r["_snap"][q]["cz_error_sum"] for q in pids]
            tp = [topo[q] for q in pids]
            vals = {"H1": [], "H3": [], "H4": []}
            for b in range(n_boot):
                pb = {c: draws[b, idx[c]] for c in cells}
                ho = [RA.heldout(pb, q) for q in pids]
                echo = [pb[(q, "ECHO_PROBE_16CZ")] for q in pids]
                r_fresh = RA.spearman(fresh, ho)
                vals["H1"].append(RA.spearman(echo, ho) - max(r_fresh, RA.spearman(tp, ho)))
                vals["H3"].append(RA.spearman(frozen, ho) - r_fresh)
                vals["H4"].append(RA.spearman(cz, ho) - r_fresh)
            for key in var:
                var[key].append(float(np.var(vals[key], ddof=1)))
        out[str(shots)] = {key: _r(math.sqrt(sum(v) / len(v)), 4) for key, v in var.items()}
    return {"label": "shot-noise SD of each window-level statistic (parametric binomial bootstrap, scores fixed)",
            "n_boot_per_window": n_boot, "sd_by_shots_per_pub": out}


# ------------------------------------------------------------------ 5. planning parameters

def _gammainc_lower_reg(a: float, x: float) -> float:
    if x <= 0:
        return 0.0
    term = total = 1.0 / a
    n = 0
    while abs(term) > 1e-15 * abs(total) and n < 10_000:
        n += 1
        term *= x / (a + n)
        total += term
    return total * math.exp(-x + a * math.log(x) - math.lgamma(a))


def chi2_ppf(p: float, df: int) -> float:
    lo, hi = 1e-12, 1000.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if _gammainc_lower_reg(df / 2, mid / 2) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def planning(windows: Sequence[Mapping[str, Any]], noise: Mapping[str, Any]) -> Dict[str, Any]:
    keys = {"H1": "H1_delta", "H3": "H3_frozen_minus_fresh", "H4": "H4_czonly_minus_composite"}
    n = len(windows)
    t80 = RA.t_quantile(0.80, n - 1)
    sd_up = math.sqrt((n - 1) / chi2_ppf(0.20, n - 1))
    out: Dict[str, Any] = {"n_development_windows": n, "t_0.80": _r(t80, 4), "sd_upper80_factor": _r(sd_up, 4)}
    for h, key in keys.items():
        vals = [float(w[key]) for w in windows]
        m = sum(vals) / n
        s = math.sqrt(sum((v - m) ** 2 for v in vals) / (n - 1))
        lag1 = float(np.corrcoef(vals[:-1], vals[1:])[0, 1])
        s_plan = s * sd_up
        meas256 = noise["sd_by_shots_per_pub"]["256"][h]
        temporal = math.sqrt(max(0.0, s_plan ** 2 - meas256 ** 2))
        out[h] = {
            "development_mean": _r(m), "development_sd": _r(s), "development_lag1_autocorr_n6": _r(lag1, 3),
            "planning_mean_lower80": _r(m - t80 * s / math.sqrt(n)), "planning_sd_upper80": _r(s_plan),
            "temporal_sd": _r(temporal),
            "planning_sd_by_shots": {str(sh): _r(math.sqrt(temporal ** 2 + noise["sd_by_shots_per_pub"][str(sh)][h] ** 2))
                                     for sh in SHOT_OPTIONS},
        }
    out["H3"]["planning_mean_assumed"] = 0.0
    out["H3"]["note"] = ("Noninferiority is planned at a true difference of 0. The positive development mean was found "
                         "post hoc on the same six windows, so it is not credited.")
    return out


# ------------------------------------------------------------------ 6. Monte Carlo

def _ar1(rng: np.random.Generator, reps: int, n: int, phi: float) -> np.ndarray:
    e = rng.standard_normal((reps, n))
    x = np.empty_like(e)
    x[:, 0] = e[:, 0]
    c = math.sqrt(1.0 - phi * phi)
    for t in range(1, n):
        x[:, t] = phi * x[:, t - 1] + c * e[:, t]
    return x


def _flips(rng: np.random.Generator, n: int, block: int) -> np.ndarray:
    nb = -(-n // block)
    return np.repeat(rng.choice(np.array([-1.0, 1.0]), size=(K_FLIPS, nb)), block, axis=1)[:, :n]


_TCRIT: Dict[Tuple[int, float], float] = {}


def _tcrit(df: int, alpha: float) -> float:
    if (df, alpha) not in _TCRIT:
        _TCRIT[(df, alpha)] = RA.t_quantile(1.0 - alpha, df)
    return _TCRIT[(df, alpha)]


def vif(phi: float) -> float:
    """Long-run variance factor of an AR(1) mean, (1 + phi) / (1 - phi): conservative for any finite n."""
    return (1.0 + phi) / (1.0 - phi)


def reject_rate(rng: np.random.Generator, n: int, mean: float, sd: float, phi: float, attrition: float,
                test: str, alpha: float, shift: float = 0.0, two_sided: bool = False, reps: int = R_SIM) -> float:
    """Share of simulated studies in which `test` rejects at one-sided level alpha (two-sided: alpha split).

    - Missing windows are zeroed out and leave the denominator. `shift` is added to every value, which is how
      noninferiority is tested: x + margin > 0.
    - `blockB` is a sign-flip test that flips blocks of B consecutive planned windows together.
    - `vif_t` is a one-sample t-test whose variance is multiplied by vif(PLANNING_PHI). The factor is fixed before
      any data exist, so the test holds alpha for any AR(1) dependence up to the planning phi."""
    x = mean + shift + sd * _ar1(rng, reps, n, phi)
    keep = rng.random((reps, n)) >= attrition
    keep[:, :2] = True                                      # at least two windows
    xm = np.where(keep, x, 0.0)
    nk = keep.sum(axis=1)
    obs = xm.sum(axis=1) / nk
    if test == "vif_t":
        var = (np.where(keep, (x - obs[:, None]) ** 2, 0.0).sum(axis=1)) / (nk - 1)
        t = obs / np.sqrt(var * vif(PLANNING_PHI) / nk)
        a = alpha / 2 if two_sided else alpha
        crit = np.array([_tcrit(int(k) - 1, a) for k in nk])
        return float(np.mean((np.abs(t) if two_sided else t) >= crit))
    block = int(test.removeprefix("block"))
    null = (xm @ _flips(rng, n, block).T) / nk[:, None]
    if two_sided:
        hits = (np.abs(null) >= np.abs(obs)[:, None] - 1e-12).sum(axis=1)
    else:
        hits = (null >= obs[:, None] - 1e-12).sum(axis=1)
    p = (1.0 + hits) / (K_FLIPS + 1.0)
    return float(np.mean(p <= alpha))


def h2_reject_rate(rng: np.random.Generator, n: int, beta: float, spacing_d: float, sd_snap: float, sd_win: float,
                   test: str, alpha: float, reps: int = 2000) -> float:
    """Dedicated-snapshot design for H2. Window k is scored against one snapshot captured age_k days earlier (a
    calibration read, no QPU time). Ages fill H2_BINS strata of H2_AGE_RANGE_D evenly, in random order, so age is
    not confounded with calendar drift. Model: d_k = beta * age_k + snapshot noise + AR(1) window noise. Test:
    one-sided OLS t-test for a negative slope; `ols_vif_t` multiplies the slope variance by vif(PLANNING_PHI)."""
    lo, hi = H2_AGE_RANGE_D
    edges = np.linspace(lo, hi, H2_BINS + 1)
    rej = 0
    for _ in range(reps):
        bins = np.resize(np.arange(H2_BINS), n)
        rng.shuffle(bins)
        ages = rng.uniform(edges[bins], edges[bins + 1])
        d = beta * ages + sd_snap * rng.standard_normal(n) + sd_win * _ar1(rng, 1, n, PLANNING_PHI)[0]
        keep = rng.random(n) >= ATTRITION
        keep[:3] = True
        ages, d = ages[keep], d[keep]
        x = ages - ages.mean()
        b = float(x @ (d - d.mean()) / (x @ x))
        resid = d - d.mean() - b * x
        var_b = float(resid @ resid) / (len(d) - 2) / float(x @ x)
        if test == "ols_vif_t":
            var_b *= vif(PLANNING_PHI)
        rej += (-b / math.sqrt(var_b)) >= _tcrit(len(d) - 2, alpha)
    return rej / reps


N_GRID = (12, 16, 20, 24, 28, 32, 40, 48, 56, 64, 72, 80, 96, 112, 128)


def _se(p: float, reps: int) -> float:
    return math.sqrt(p * (1 - p) / reps)


def simulate(rng: np.random.Generator, plan: Mapping[str, Any], lag: Mapping[str, Any],
             cost: Mapping[str, Any]) -> Dict[str, Any]:
    a = ALPHA_FIXED_SEQUENCE
    out: Dict[str, Any] = {"R": R_SIM, "R_type_I": R_TYPE_I, "K": K_FLIPS, "attrition": ATTRITION,
                           "planning_phi": PLANNING_PHI, "vif_at_planning_phi": _r(vif(PLANNING_PHI), 6),
                           "alpha_fixed_sequence": a, "alpha_holm3_first_step": _r(ALPHA_HOLM3_FIRST, 6)}
    out["type_I"] = {f"n{n}_{t}_phi{phi}": reject_rate(rng, n, 0.0, 1.0, phi, ATTRITION, t, a, reps=R_TYPE_I)
                     for n in (24, 64) for t in TESTS for phi in (0.0, 0.3, 0.5)}
    limit = a + 2 * _se(a, R_TYPE_I)
    out["admissibility_rule"] = (f"a test is admissible if its simulated type I error at n = 24 and at n = 64, "
                                 f"phi = {PLANNING_PHI}, is at most alpha + 2 Monte Carlo SE = {_r(limit, 4)}")
    out["admissible_tests"] = [t for t in TESTS
                               if all(out["type_I"][f"n{n}_{t}_phi{PLANNING_PHI}"] <= limit for n in (24, 64))]
    h1 = {}
    for shots in (64, 128, 256):
        sd = plan["H1"]["planning_sd_by_shots"][str(shots)]
        for alpha in (ALPHA_HOLM3_FIRST, a):
            for t in TESTS:
                h1[f"shots{shots}_alpha{_r(alpha, 4)}_{t}"] = {
                    "shots_per_pub": shots, "alpha": _r(alpha, 6), "test": t,
                    "power": {str(n): round(reject_rate(rng, n, plan["H1"]["planning_mean_lower80"], sd, PLANNING_PHI,
                                                        ATTRITION, t, alpha), 3) for n in N_GRID}}
    out["H1_power"] = h1
    dev = plan["H1"]
    out["H1_power_sensitivity_development_point_estimates"] = {
        "mean": dev["development_mean"], "sd": dev["development_sd"], "shots": 256, "alpha": a, "test": "vif_t",
        "label": "OPTIMISTIC: the six-window point estimates, uncorrected for winner's curse",
        "power": {str(n): round(reject_rate(rng, n, dev["development_mean"], dev["development_sd"], PLANNING_PHI,
                                            ATTRITION, "vif_t", a), 3) for n in N_GRID[:8]}}
    h3 = {}
    for margin in (0.05, 0.10, 0.15):
        sd = plan["H3"]["planning_sd_by_shots"]["64"]
        h3[f"margin{margin}"] = {str(n): round(reject_rate(rng, n, 0.0, sd, PLANNING_PHI, ATTRITION, "vif_t", a,
                                                           shift=margin), 3) for n in N_GRID}
    out["H3_noninferiority_power_shots64_vif_t"] = h3
    h4_mean = plan["H4"]["planning_mean_lower80"]
    out["H4"] = ("NOT_PLANNABLE: the lower 80 % bound of the development mean is not above 0, so H4 cannot be powered "
                 "from these data; it leaves the confirmatory family" if h4_mean <= 0 else
                 {str(n): round(reject_rate(rng, n, h4_mean, plan["H4"]["planning_sd_by_shots"]["64"], PLANNING_PHI,
                                            ATTRITION, "vif_t", a, two_sided=True), 3) for n in N_GRID})
    res = lag["residual_sd"]
    spacing = QUOTA_PERIOD_DAYS / windows_per_period(window_cost_s(cost, 10, 64))
    sd_snap = sd_win = res / math.sqrt(2.0)
    h2: Dict[str, Any] = {
        "design": "one dedicated aging snapshot per window, captured age_k days before it; ages stratified over "
                  f"{H2_AGE_RANGE_D} d in {H2_BINS} bins, seeded random order",
        "assumptions": {"spacing_d": _r(spacing, 3), "sd_snapshot": _r(sd_snap, 4), "sd_window": _r(sd_win, 4),
                        "note": "The residual SD of the exploratory lagged pairs is split equally between snapshot and "
                                "window noise. Six windows cannot separate the two, so the split is an assumption."},
        "type_I": {f"{t}_n{n}_phi{PLANNING_PHI}": h2_reject_rate(rng, n, 0.0, spacing, sd_snap, sd_win, t, a,
                                                                   reps=R_TYPE_I)
                   for t in ("ols_t", "ols_vif_t") for n in (24, 64)},
    }
    h2["admissible_tests"] = [t for t in ("ols_t", "ols_vif_t")
                              if all(h2["type_I"][f"{t}_n{n}_phi{PLANNING_PHI}"] <= limit for n in (24, 64))]
    h2["power"] = {f"{t}_n{n}": {str(b): h2_reject_rate(rng, n, b, spacing, sd_snap, sd_win, t, a)
                                 for b in (-0.002, -0.005, -0.0075, -0.01)}
                   for t in h2["admissible_tests"] for n in (32, 64, 96, 112)}
    out["H2"] = h2
    return out


def windows_per_period(cost_s: int) -> int:
    return min(int((QUOTA_S - RESERVE_S) // cost_s), int(QUOTA_PERIOD_DAYS * 24 // MIN_SPACING_H))


def designs(cost: Mapping[str, Any], sim: Mapping[str, Any]) -> List[Dict[str, Any]]:
    rows = []
    for key, entry in sim["H1_power"].items():
        shots, alpha, test, curve = entry["shots_per_pub"], entry["alpha"], entry["test"], entry["power"]
        n_req = next((int(n) for n in curve if curve[n] >= POWER_TARGET), None)
        c = window_cost_s(cost, 10, shots)
        per = windows_per_period(c)
        rows.append({
            "design": key, "placements": 10, "shots_per_pub": shots, "alpha": alpha, "test": test,
            "admissible": test in sim["admissible_tests"], "window_cost_s": c,
            "windows_needed_per_processor": n_req, "windows_per_quota_period": per,
            "quota_periods_per_processor": (None if n_req is None else -(-n_req // per)),
            "qpu_s_per_processor": (None if n_req is None else n_req * c),
        })
    return rows


def compute() -> Dict[str, Any]:
    rng = np.random.default_rng(SEED)
    cost = cost_model()
    dev, windows, lag = development()
    noise = shot_noise(rng)
    plan = planning(windows, noise)
    sim = simulate(rng, plan, lag, cost)
    return {
        "schema": SCHEMA, "seed": SEED,
        "classification": "CLASSICAL_REFERENCE planning from DEVELOPMENT data; confirms nothing",
        "constants": {"quota_s": QUOTA_S, "quota_period_days": QUOTA_PERIOD_DAYS, "reserve_s": RESERVE_S,
                      "min_spacing_h": MIN_SPACING_H, "pubs_per_placement": PUBS_PER_PLACEMENT,
                      "attrition": ATTRITION, "planning_phi": PLANNING_PHI, "power_target": POWER_TARGET},
        "development_set": dev, "cost": cost,
        "other_programs_estimated_cost_s": {k: job_cost_s(cost, v) for k, v in OTHER_PROGRAMS.items()}, "development_windows": windows, "lagged_snapshots": lag,
        "shot_noise": noise, "planning": plan, "simulation": sim, "designs": designs(cost, sim),
    }


def tables_md(doc: Mapping[str, Any]) -> str:
    c, p, s = doc["cost"], doc["planning"], doc["simulation"]
    lines = ["<!-- Generated by design_calc.py from design_calc.json; do not edit. -->",
             "# Calibration-aging design tables (DEVELOPMENT data, planning only)", "",
             f"Measured cost: {c['overhead_s']} s + {c['per_shot_us']} µs per shot (OLS over "
             f"{c['n_observations']} charged jobs; largest residual {c['max_abs_residual_s']} s).", "",
             "| statistic | development mean (n = 6) | SD | lag-1 r | planning mean | planning SD (256 / 128 shots) |",
             "|---|---|---|---|---|---|"]
    for h in ("H1", "H3", "H4"):
        q = p[h]
        lines.append(f"| {h} | {q['development_mean']} | {q['development_sd']} | {q['development_lag1_autocorr_n6']} | "
                     f"{q.get('planning_mean_assumed', q['planning_mean_lower80'])} | "
                     f"{q['planning_sd_by_shots']['256']} / {q['planning_sd_by_shots']['128']} |")
    lines += ["", f"Type I error, one-sided α = {s['alpha_fixed_sequence']}, {int(s['attrition'] * 100)} % missing windows "
              f"({s['R_type_I']} null studies; vif_t uses VIF = {s['vif_at_planning_phi']}):", "",
              "| test | n | φ = 0 | φ = 0.3 | φ = 0.5 |", "|---|---|---|---|---|"]
    for t in TESTS:
        for n in (24, 64):
            lines.append(f"| {t} | {n} | "
                         + " | ".join(str(s["type_I"][f"n{n}_{t}_phi{phi}"]) for phi in (0.0, 0.3, 0.5)) + " |")
    lines += ["", f"Admissible: {s['admissibility_rule']}. Tests: {s['admissible_tests']}.", "",
              f"Designs (10 placements; H1 power ≥ {doc['constants']['power_target']} at φ = {s['planning_phi']}, "
              f"{int(s['attrition'] * 100)} % missing; admissible tests only):", "",
              "| design | cost/window (s) | windows needed | windows per 28 d | 28-day periods | QPU s |",
              "|---|---|---|---|---|---|"]
    for d in doc["designs"]:
        if not d["admissible"]:
            continue
        lines.append(f"| {d['design']} | {d['window_cost_s']} | {d['windows_needed_per_processor'] or '> 128'} | "
                     f"{d['windows_per_quota_period']} | {d['quota_periods_per_processor'] or '—'} | "
                     f"{d['qpu_s_per_processor'] or '—'} |")
    sens = s["H1_power_sensitivity_development_point_estimates"]
    lines += ["", f"Sensitivity ({sens['label']}; mean {sens['mean']}, SD {sens['sd']}, vif_t, α = {sens['alpha']}): "
              "H1 power by n: " + ", ".join(f"{n}: {sens['power'][str(n)]}" for n in N_GRID[:8]), ""]
    h3 = s["H3_noninferiority_power_shots64_vif_t"]
    lines += ["H3 noninferiority power (64 shots, vif_t, α = 0.025, true difference 0):", "",
              "| margin | " + " | ".join(f"n = {n}" for n in N_GRID) + " |", "|---|" + "---|" * len(N_GRID)]
    for m, curve in h3.items():
        lines.append(f"| {m.removeprefix('margin')} | "
                     + " | ".join(str(curve[str(n)]) for n in N_GRID) + " |")
    h2 = s["H2"]
    lines += ["", f"H2 ({h2['design']}; spacing {h2['assumptions']['spacing_d']} d). Type I: "
              + ", ".join(f"{k}: {v}" for k, v in h2["type_I"].items()) + f". Admissible: {h2['admissible_tests']}.", "",
              "| test, windows | slope −0.002/d | −0.005/d | −0.0075/d | −0.01/d |", "|---|---|---|---|---|"]
    for k in sorted(h2["power"], key=lambda k: (k.rsplit("_n", 1)[0], int(k.rsplit("_n", 1)[1]))):
        v = h2["power"][k]
        lines.append(f"| {k.replace('_n', ', n = ')} | "
                     + " | ".join(str(v[b]) for b in sorted(v, key=lambda b: -float(b))) + " |")
    h4 = s["H4"]
    lines += ["", "H4: " + (h4 if isinstance(h4, str) else ", ".join(f"n = {n}: {h4[str(n)]}" for n in N_GRID)), ""]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the stored outputs differ from a fresh run")
    args = ap.parse_args(argv)
    text = json.dumps(compute(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    md = tables_md(json.loads(text))                       # render from the stored form, as a reader would
    if args.check:
        ok = OUT_JSON.read_text(encoding="utf-8") == text and OUT_MD.read_text(encoding="utf-8") == md
        print("design_calc outputs match" if ok else "design_calc outputs DIFFER from a fresh computation")
        return 0 if ok else 1
    OUT_JSON.write_text(text, encoding="utf-8")
    OUT_MD.write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
