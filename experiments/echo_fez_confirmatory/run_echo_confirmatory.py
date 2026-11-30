#!/usr/bin/env python3
"""Confirmatory multi-window runner for OSIRIS-ECHO-FEZ-CONFIRM (see PRE_REGISTRATION.md).

Modes:
  --dry-run --window N             all gates + fresh calibration snapshot, 0 s QPU, no submission
  --submit  --window N --approve S submit the frozen parent bundle once (S = ECHO-CONF-W<N>:<qpy16>)
  --analyze                        aggregate completed windows and apply the preregistered rule
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
from scipy import stats

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
PARENT_DIR = REPO_ROOT / "experiments" / "echo_fez_staged"
WINDOWS_DIR = HERE / "windows"
PROTOCOL_ID = "OSIRIS-ECHO-FEZ-CONFIRM"
N_WINDOWS = 6
MIN_SPACING_HOURS = 12.0
MIN_QUOTA_SECONDS = 25.0
BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 20261130
CZ_EDGES = ((0, 1), (1, 2), (2, 3), (2, 4))

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_parent() -> Any:
    name = "_echo_fez_parent"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PARENT_DIR / "stage_and_harvest_echo_fez.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def load_parent_manifest() -> Dict[str, Any]:
    manifest = json.loads((PARENT_DIR / "echo_fez_staging_manifest.json").read_text(encoding="utf-8"))
    qpy_path = PARENT_DIR / manifest["qpy_filename"]
    if _sha256(qpy_path) != manifest["qpy_sha256"]:
        raise RuntimeError("Frozen QPY SHA-256 does not match the parent manifest; refusing to continue")
    return manifest


def expected_approval(window: int, manifest: Mapping[str, Any]) -> str:
    return f"ECHO-CONF-W{window}:{manifest['qpy_sha256'][:16]}"


def calibration_score(cz_errors: Sequence[float], ro_errors: Sequence[float], sx_errors: Sequence[float]) -> float:
    """Parent formula: -(16 * mean CZ error + 5 * mean readout error + 20 * mean SX error)."""
    return float(-(16.0 * (sum(cz_errors) / 4.0) + 5.0 * float(np.mean(ro_errors)) + 20.0 * float(np.mean(sx_errors))))


def fresh_calibration_snapshot(backend: Any, manifest: Mapping[str, Any]) -> Dict[str, Any]:
    tgt = backend.target
    props = backend.properties()
    rows: List[Dict[str, Any]] = []
    for p in manifest["placements"]:
        qs = [int(q) for q in p["physical_qubits"]]
        cz = []
        for a, b in CZ_EDGES:
            inst = tgt["cz"].get((qs[a], qs[b])) or tgt["cz"].get((qs[b], qs[a]))
            if inst is None or inst.error is None:
                raise RuntimeError(f"Missing CZ calibration on edge {(qs[a], qs[b])}; refusing to score placement")
            cz.append(float(inst.error))
        ro = [float(props.readout_error(q)) for q in qs]
        sx = [float(props.gate_error("sx", [q])) for q in qs]
        rows.append(
            {
                "placement_id": int(p["placement_id"]),
                "physical_qubits": qs,
                "cz_error_sum": round(sum(cz), 6),
                "readout_error_mean": round(float(np.mean(ro)), 6),
                "readout_error_max": round(max(ro), 6),
                "sx_error_mean": round(float(np.mean(sx)), 6),
                "calibration_rank_score": round(calibration_score(cz, ro, sx), 6),
                "topology_degree_score": float(p["topology_degree_score"]),
            }
        )
    return {
        "backend": backend.name,
        "properties_last_update": props.last_update_date.isoformat() if props.last_update_date else None,
        "captured_utc": _utc_now().isoformat(),
        "placements": rows,
    }


def completed_windows() -> Dict[int, Dict[str, Any]]:
    out: Dict[int, Dict[str, Any]] = {}
    if not WINDOWS_DIR.is_dir():
        return out
    for d in sorted(WINDOWS_DIR.glob("W*")):
        rec = d / "window_record.json"
        if rec.is_file():
            data = json.loads(rec.read_text(encoding="utf-8"))
            if data.get("status") == "COMPLETE":
                out[int(data["window"])] = data
    return out


def spacing_gate(window: int, cal_last_update: Optional[str], now: dt.datetime, done: Mapping[int, Mapping[str, Any]]) -> List[str]:
    """Return a list of violations (empty list = gate passes)."""
    errs: List[str] = []
    if window < 1 or window > N_WINDOWS:
        errs.append(f"window must be 1..{N_WINDOWS}")
    if window in done:
        errs.append(f"W{window} is already COMPLETE; results are never overwritten")
    for w in range(1, window):
        if w not in done:
            errs.append(f"W{w} is not complete; windows run in order")
    if cal_last_update is None:
        errs.append("backend reported no calibration timestamp")
    for w, rec in done.items():
        if rec.get("calibration_last_update") == cal_last_update:
            errs.append(f"calibration cycle {cal_last_update} already used by W{w}")
    if done:
        last = max(dt.datetime.fromisoformat(r["submitted_utc"]) for r in done.values())
        hours = (now - last).total_seconds() / 3600.0
        if hours < MIN_SPACING_HOURS:
            errs.append(f"only {hours:.1f} h since the previous window (< {MIN_SPACING_HOURS} h)")
    return errs


def window_statistics(parent: Any, manifest: Mapping[str, Any], raw_counts: Mapping[str, Mapping[str, int]],
                      job_meta: Mapping[str, Any], raw_sha: str, fresh: Mapping[str, Any]) -> Dict[str, Any]:
    fresh_by_pid = {r["placement_id"]: r for r in fresh["placements"]}
    m_fresh = dict(manifest)
    m_fresh["placements"] = [dict(p, calibration_rank_score=fresh_by_pid[int(p["placement_id"])]["calibration_rank_score"])
                             for p in manifest["placements"]]
    primary = parent.analyze_harvested(m_fresh, raw_counts, job_meta, raw_sha)
    frozen = parent.analyze_harvested(manifest, raw_counts, job_meta, raw_sha)
    return {
        "delta_primary_vs_fresh_cal": primary["delta_spearman_echo_minus_best_comparator"],
        "delta_secondary_vs_frozen_cal": frozen["delta_spearman_echo_minus_best_comparator"],
        "spearman_echo": primary["spearman_echo"],
        "spearman_fresh_calibration": primary["spearman_calibration"],
        "spearman_frozen_calibration": frozen["spearman_calibration"],
        "spearman_topology": primary["spearman_topology"],
        "mean_identity_return": primary["mean_identity_return"],
        "mean_echo_return": primary["mean_echo_return"],
        "mean_overrot_return": primary["mean_overrot_return"],
        "execution_tier": primary["execution_tier"],
    }


def bootstrap_verdict(deltas: Sequence[float]) -> Dict[str, Any]:
    arr = np.asarray(deltas, dtype=float)
    n = int(arr.size)
    if n < N_WINDOWS:
        return {"n_windows": n, "verdict": f"INCOMPLETE (n = {n})", "mean_delta": float(arr.mean()) if n else None}
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    means = arr[rng.integers(0, n, size=(BOOTSTRAP_RESAMPLES, n))].mean(axis=1)
    lo, hi = (float(x) for x in np.percentile(means, [2.5, 97.5]))
    verdict = "SUPPORTED" if lo > 0 else "REFUTED" if hi < 0 else "INCONCLUSIVE"
    pos = int((arr > 0).sum())
    nonzero = int((arr != 0).sum())
    sign_p = float(stats.binomtest(pos, nonzero, 0.5).pvalue) if nonzero else 1.0
    return {"n_windows": n, "mean_delta": round(float(arr.mean()), 6), "ci95": [round(lo, 6), round(hi, 6)],
            "verdict": verdict, "sign_test_positive": pos, "sign_test_p_two_sided": round(sign_p, 6)}


def run_window(window: int, approve: Optional[str], dry_run: bool) -> Dict[str, Any]:
    from osiris_cli.ibm_credentials import connect_ibm_runtime_service, redact_ibm_job_metadata
    from qiskit import qpy

    parent = _load_parent()
    manifest = load_parent_manifest()
    prereg_sha = _sha256(HERE / "PRE_REGISTRATION.md")
    if not dry_run and approve != expected_approval(window, manifest):
        raise SystemExit(f"Operator approval missing or wrong; expected --approve {expected_approval(window, manifest)}")

    svc, cred_prov = connect_ibm_runtime_service()
    usage = svc.usage()
    remaining = float(usage.get("usage_remaining_seconds", 0))
    backend = svc.backend(manifest["backend"])
    fresh = fresh_calibration_snapshot(backend, manifest)
    now = _utc_now()
    errs = spacing_gate(window, fresh["properties_last_update"], now, completed_windows())
    if remaining < MIN_QUOTA_SECONDS:
        errs.append(f"quota gate: {remaining}s remaining < {MIN_QUOTA_SECONDS}s")

    report = {"protocol_id": PROTOCOL_ID, "window": window, "dry_run": dry_run, "quota_remaining_s": remaining,
              "calibration_last_update": fresh["properties_last_update"], "gate_violations": errs,
              "preregistration_md_sha256": prereg_sha, "qpy_sha256": manifest["qpy_sha256"],
              "credential_provenance": cred_prov}
    if dry_run or errs:
        report["status"] = "DRY_RUN" if dry_run and not errs else "BLOCKED"
        print(json.dumps(report, indent=2, sort_keys=True))
        return report

    wdir = WINDOWS_DIR / f"W{window}"
    prior_attempts: List[str] = []
    if (wdir / "window_record.json").is_file():
        prev = json.loads((wdir / "window_record.json").read_text(encoding="utf-8"))
        if prev.get("status") == "SUBMITTED":
            raise SystemExit(f"W{window} job {prev.get('job_id')} is still recorded as SUBMITTED; "
                             "harvest or resolve it before any resubmission (duplicate-execution guard)")
        prior_attempts = list(prev.get("prior_failed_job_ids", [])) + [prev.get("job_id")]
    report["prior_failed_job_ids"] = [j for j in prior_attempts if j]
    wdir.mkdir(parents=True, exist_ok=True)
    (wdir / "calibration_snapshot.json").write_text(json.dumps(fresh, indent=2, sort_keys=True), encoding="utf-8")

    from qiskit_ibm_runtime import SamplerV2
    with (PARENT_DIR / manifest["qpy_filename"]).open("rb") as f:
        circuits = qpy.load(f)
    sampler = SamplerV2(mode=backend)
    sampler.options.default_shots = int(manifest["shots_per_pub"])
    submitted = _utc_now()
    job = sampler.run(circuits)
    record = dict(report, status="SUBMITTED", job_id=job.job_id(), submitted_utc=submitted.isoformat())
    (wdir / "window_record.json").write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    print(f"[SUBMITTED] W{window} job {job.job_id()}", flush=True)

    while str(job.status()) not in ("DONE", "ERROR", "CANCELLED"):
        time.sleep(5.0)
    jmeta = redact_ibm_job_metadata(job)
    if str(job.status()) != "DONE":
        record.update(status="FAILED", job_metadata=jmeta)
        (wdir / "window_record.json").write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
        raise RuntimeError(f"W{window} job {job.job_id()} ended {job.status()}; rerun the same window")

    res = job.result()
    raw = {str(i): {str(k): int(v) for k, v in res[i].data.c.get_counts().items()} for i in range(len(circuits))}
    raw_gz = wdir / "raw_counts.json.gz"
    with gzip.open(raw_gz, "wb") as gz:
        gz.write(json.dumps(raw, sort_keys=True).encode("utf-8"))
    raw_sha = _sha256(raw_gz)
    stats_out = window_statistics(parent, manifest, raw, jmeta, raw_sha, fresh)
    record.update(status="COMPLETE", job_metadata=jmeta, raw_counts_gz_sha256=raw_sha,
                  quota_after_s=float(svc.usage().get("usage_remaining_seconds", 0)), results=stats_out)
    (wdir / "window_record.json").write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(stats_out, indent=2, sort_keys=True))
    return record


def analyze() -> Dict[str, Any]:
    done = completed_windows()
    primary = [done[w]["results"]["delta_primary_vs_fresh_cal"] for w in sorted(done)]
    secondary = [done[w]["results"]["delta_secondary_vs_frozen_cal"] for w in sorted(done)]
    out = {
        "schema": "osiris.echo_fez_confirm.results/1",
        "protocol_id": PROTOCOL_ID,
        "preregistration_md_sha256": _sha256(HERE / "PRE_REGISTRATION.md"),
        "windows": {f"W{w}": {"job_id": done[w]["job_id"], "delta_primary": done[w]["results"]["delta_primary_vs_fresh_cal"],
                              "delta_secondary": done[w]["results"]["delta_secondary_vs_frozen_cal"]} for w in sorted(done)},
        "primary_vs_fresh_calibration": bootstrap_verdict(primary),
        "secondary_vs_frozen_calibration": bootstrap_verdict(secondary),
        "pilot_windows_excluded": {"P1": "dc35e35s2omc738cvcug", "P2": "dc38nreq4uuc73a6g0k0"},
    }
    (HERE / "confirmatory_results.json").write_text(json.dumps(out, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(out, indent=2, sort_keys=True))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--submit", action="store_true")
    mode.add_argument("--analyze", action="store_true")
    ap.add_argument("--window", type=int)
    ap.add_argument("--approve", type=str)
    args = ap.parse_args()
    if args.analyze:
        analyze()
        return
    if args.window is None:
        ap.error("--window is required with --dry-run/--submit")
    run_window(args.window, args.approve, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
