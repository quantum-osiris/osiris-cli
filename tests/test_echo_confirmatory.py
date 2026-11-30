"""Offline tests for experiments/echo_fez_confirmatory (no network, no QPU)."""

from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
RUNNER = REPO / "experiments" / "echo_fez_confirmatory" / "run_echo_confirmatory.py"
PARENT = REPO / "experiments" / "echo_fez_staged"


def _load():
    spec = importlib.util.spec_from_file_location("_echo_confirm_under_test", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_echo_confirm_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


rc = _load()
UTC = dt.timezone.utc


def test_frozen_bundle_hash_matches_parent_manifest():
    m = rc.load_parent_manifest()
    assert m["qpy_sha256"].startswith("538af9bec5fd1ab2")
    assert m["total_pubs"] == 240 and m["shots_per_pub"] == 256


def test_approval_string_binds_window_and_bundle():
    m = rc.load_parent_manifest()
    assert rc.expected_approval(3, m) == "ECHO-CONF-W3:538af9bec5fd1ab2"
    assert rc.expected_approval(3, m) != rc.expected_approval(4, m)


def test_calibration_score_reproduces_parent_frozen_scores():
    m = rc.load_parent_manifest()
    p0 = m["placements"][0]
    # Parent stores the sums/means; reconstruct with 4 equal CZ errors and 5 equal RO/SX errors.
    cz = [p0["cz_error_sum"] / 4.0] * 4
    s = rc.calibration_score(cz, [p0["readout_error_mean"]] * 5, [p0["sx_error_mean"]] * 5)
    assert s == pytest.approx(p0["calibration_rank_score"], abs=1e-5)


def _rec(w, last_update, submitted):
    return {"window": w, "status": "COMPLETE", "calibration_last_update": last_update, "submitted_utc": submitted.isoformat()}


def test_spacing_gate_passes_first_window():
    assert rc.spacing_gate(1, "2026-11-30T08:27:46-05:00", dt.datetime(2026, 11, 30, tzinfo=UTC), {}) == []


@pytest.mark.parametrize(
    "window,last_update,hours_after,expect",
    [
        (2, "cycle-A", 24, "already used by W1"),
        (2, "cycle-B", 6, "only 6.0 h"),
        (1, "cycle-B", 24, "already COMPLETE"),
        (3, "cycle-C", 24, "W2 is not complete"),
        (7, "cycle-C", 24, "window must be 1..6"),
        (2, None, 24, "no calibration timestamp"),
    ],
)
def test_spacing_gate_violations(window, last_update, hours_after, expect):
    t0 = dt.datetime(2026, 11, 30, 12, tzinfo=UTC)
    done = {1: _rec(1, "cycle-A", t0)}
    errs = rc.spacing_gate(window, last_update, t0 + dt.timedelta(hours=hours_after), done)
    assert any(expect in e for e in errs), errs


def test_bootstrap_requires_all_six_windows():
    assert rc.bootstrap_verdict([0.3, 0.4, 0.2])["verdict"] == "INCOMPLETE (n = 3)"


def test_bootstrap_verdicts():
    assert rc.bootstrap_verdict([0.3, 0.25, 0.4, 0.2, 0.35, 0.3])["verdict"] == "SUPPORTED"
    assert rc.bootstrap_verdict([-0.3, -0.25, -0.4, -0.2, -0.35, -0.3])["verdict"] == "REFUTED"
    assert rc.bootstrap_verdict([0.5, -0.4, 0.3, -0.5, 0.1, -0.2])["verdict"] == "INCONCLUSIVE"


def test_bootstrap_is_deterministic():
    d = [0.5, -0.06, 0.2, 0.1, 0.3, -0.1]
    assert rc.bootstrap_verdict(d) == rc.bootstrap_verdict(d)


def test_pilot_window_p1_reproduces_against_frozen_calibration():
    """Re-analysing pilot P1 raw counts with the frozen comparator must reproduce the published -0.060606."""
    pytest.importorskip("qiskit")
    parent = rc._load_parent()
    m = rc.load_parent_manifest()
    raw_gz = PARENT / "physical_echo_fez_raw_counts.json.gz"
    raw = json.loads(gzip.decompress(raw_gz.read_bytes()))
    sha = hashlib.sha256(raw_gz.read_bytes()).hexdigest()
    frozen_as_fresh = {"placements": [dict(p) for p in m["placements"]]}
    out = rc.window_statistics(parent, m, raw, {"job_id": "dc35e35s2omc738cvcug"}, sha, frozen_as_fresh)
    assert out["delta_secondary_vs_frozen_cal"] == pytest.approx(-0.060606, abs=1e-6)
    assert out["delta_primary_vs_fresh_cal"] == pytest.approx(-0.060606, abs=1e-6)
    assert out["spearman_echo"] == pytest.approx(0.721212, abs=1e-6)
    assert out["execution_tier"] == "HARDWARE_ATTESTED"
