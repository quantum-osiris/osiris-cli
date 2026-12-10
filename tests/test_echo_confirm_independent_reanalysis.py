"""Offline checks for the independent OSIRIS-ECHO-FEZ-CONFIRM re-analysis.

The statistical primitives are checked against textbook values; the end-to-end test re-derives the preregistered
verdict from the committed W1-W6 raw counts without importing the original runner. Nothing touches a backend.
"""

from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "experiments" / "echo_fez_confirmatory" / "independent_reanalysis.py"


def _load():
    spec = importlib.util.spec_from_file_location("_echo_independent", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


ri = _load()


def test_average_ranks_handles_ties() -> None:
    assert ri.average_ranks([10, 20, 20, 30]) == [1.0, 2.5, 2.5, 4.0]
    assert ri.average_ranks([3, 1, 2]) == [3.0, 1.0, 2.0]


def test_spearman_known_values() -> None:
    assert ri.spearman([1, 2, 3, 4, 5], [5, 6, 7, 8, 7]) == pytest.approx(0.8207826816681233)
    assert ri.spearman([1, 2, 3], [3, 2, 1]) == pytest.approx(-1.0)


def test_student_t_quantiles_match_tables() -> None:
    assert ri.t_quantile(0.975, 5) == pytest.approx(2.570582, abs=1e-6)
    assert ri.t_quantile(0.975, 30) == pytest.approx(2.042272, abs=1e-6)
    assert ri.t_cdf(0.0, 7) == pytest.approx(0.5)


def test_exact_sign_and_wilcoxon_tests() -> None:
    assert ri.sign_test_p([1, 1, 1, 1, 1, -1]) == (5, pytest.approx(14 / 64))
    assert ri.wilcoxon_exact_p([1, 2, 3, 4, 5, 6]) == pytest.approx(2 / 64)
    assert ri.wilcoxon_exact_p([-1, 2, 3, 4, 5, 6]) == pytest.approx(4 / 64)


def test_percentile_matches_numpy_linear() -> None:
    vals = sorted(np.random.default_rng(1).normal(size=101).tolist())
    for q in (2.5, 50.0, 97.5):
        assert ri.percentile_linear(vals, q) == pytest.approx(float(np.percentile(vals, q)))


def test_calibration_score_formula() -> None:
    assert ri.cal_score(0.04, 0.01, 0.001) == pytest.approx(-(16 * 0.01 + 5 * 0.01 + 20 * 0.001))


def test_reanalysis_reproduces_preregistered_verdict() -> None:
    out = ri.reanalyse(simulate=False)
    assert out["issues"] == []
    assert out["classification"]["protocol_verdict"] == "SUPPORTED"
    assert out["classification"]["secondary"] == "INCONCLUSIVE"
    assert out["classification"]["processor_independent_replication"] == "NO_EVIDENCE"
    prim = out["primary"]
    assert prim["mean"] == pytest.approx(0.141414, abs=1e-6)
    assert prim["seeded_ci"] == pytest.approx([0.024243, 0.230303], abs=1e-6)
    assert prim["exact_ci"] == pytest.approx([0.026263, 0.230303], abs=1e-6)
    assert prim["n_exact"] == 6 ** 6
    assert prim["t_ci"][0] < 0 < prim["t_ci"][1]
    assert prim["sign_positive"] == 5 and math.isclose(prim["sign_p"], 0.21875)
    assert math.isclose(prim["wilcoxon_p"], 0.09375)
    assert out["frozen_beats_fresh_windows"] == 5
    elig = out["eligibility"]
    assert elig["spacing_ok"] and elig["distinct_calibration_timestamps"] and elig["same_prereg_hash_all_windows"]
