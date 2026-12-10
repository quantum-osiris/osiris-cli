"""S117 WP-07: the calibration-aging design calculation and its deterministic gates.

These tests recompute the cheap parts of design_calc.json (cost model, development statistics, lagged pairs) and
exercise the gates. The full Monte Carlo is checked with `design_calc.py --check`, not here.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
CA = REPO / "experiments" / "calibration_aging"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, CA / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DC = _load("design_calc")
GATE = _load("protocol_gate")
DOC = json.loads((CA / "design_calc.json").read_text(encoding="utf-8"))
PROTOCOL = (CA / "PROTOCOL_CANDIDATE.md").read_text(encoding="utf-8")
PARAMS = json.loads(re.search(r"```json\n(\{.*?\})\n```", PROTOCOL, flags=re.S).group(1))


def test_cost_model_is_recomputed_from_the_cited_records():
    cost = DC.cost_model()
    assert cost == DOC["cost"]
    assert cost["n_observations"] == 13 and cost["max_abs_residual_s"] < 2.0
    for o in cost["observations"]:
        assert hashlib.sha256((REPO / o["path"]).read_bytes()).hexdigest() == o["sha256"]
        assert abs(o["residual_s"]) <= cost["max_abs_residual_s"]
    assert set(cost["excluded"]).isdisjoint(o["path"] for o in cost["observations"])
    assert DC.window_cost_s(cost, 10, 256) >= 19                  # every measured 61,440-shot window charged 19 s
    assert DC.window_cost_s(cost, 10, 64) == PARAMS["window_cost_s"]


def test_development_statistics_match_the_window_records():
    dev, windows, lag = DC.development()
    assert (dev, windows, lag) == (DOC["development_set"], DOC["development_windows"], DOC["lagged_snapshots"])
    assert len(dev["job_ids"]) == 7 and len(windows) == 6
    for w in windows:
        assert w["H1_delta"] == pytest.approx(w["stored_delta_primary"], abs=1e-6)
    assert np.mean([w["H1_delta"] for w in windows]) == pytest.approx(0.141414, abs=1e-6)
    assert lag["n_pairs"] == 21 and lag["label"].startswith("EXPLORATORY")
    ages = [w["frozen_snapshot_age_d"] for w in windows]
    assert min(ages) == pytest.approx(6.044, abs=1e-3) and max(ages) == pytest.approx(14.355, abs=1e-3)


def test_planning_values_follow_from_the_development_data():
    plan = DOC["planning"]
    h1 = plan["H1"]
    t80, n = plan["t_0.80"], plan["n_development_windows"]
    assert h1["planning_mean_lower80"] == pytest.approx(h1["development_mean"] - t80 * h1["development_sd"] / n ** 0.5,
                                                        abs=1e-5)
    assert DC.chi2_ppf(0.20, 5) == pytest.approx(2.342541, abs=1e-5)
    assert plan["H3"]["planning_mean_assumed"] == 0.0             # the post hoc positive mean is not credited
    assert isinstance(DOC["simulation"]["H4"], str) and DOC["simulation"]["H4"].startswith("NOT_PLANNABLE")


def test_the_simulation_is_seeded_and_the_null_holds_for_admissible_tests():
    a = DC.reject_rate(np.random.default_rng(1), 24, 0.0, 1.0, 0.0, 0.1, "block1", 0.025, reps=400)
    b = DC.reject_rate(np.random.default_rng(1), 24, 0.0, 1.0, 0.0, 0.1, "block1", 0.025, reps=400)
    assert a == b
    sim = DOC["simulation"]
    assert sim["admissible_tests"] == ["vif_t"]
    assert sim["type_I"]["n64_block1_phi0.3"] > 0.05            # per-window sign-flip is anti-conservative under AR(1)
    assert "ols_t" in sim["H2"]["admissible_tests"]


def test_protocol_parameters_match_the_calculation():
    assert PARAMS["design_calc_sha256"] == hashlib.sha256((CA / "design_calc.json").read_bytes()).hexdigest()
    chosen = next(d for d in DOC["designs"] if d["design"] == "shots64_alpha0.025_vif_t")
    assert chosen["admissible"] and chosen["windows_needed_per_processor"] == PARAMS["planned_windows_per_arm"]
    assert chosen["window_cost_s"] == PARAMS["window_cost_s"] and PARAMS["shots_per_pub"] == 64
    assert PARAMS["alpha_one_sided"] == DOC["simulation"]["alpha_fixed_sequence"]
    assert PARAMS["vif_phi"] == DOC["simulation"]["planning_phi"]
    assert GATE.protocol_status(PROTOCOL) == "CANDIDATE"
    tables = DC.tables_md(DOC)
    assert (CA / "DESIGN_TABLES.md").read_text(encoding="utf-8") == tables


def test_aging_schedule_is_stratified_and_seeded():
    s1 = GATE.aging_schedule(20261209, 112)
    assert s1 == GATE.aging_schedule(20261209, 112) != GATE.aging_schedule(1, 112)
    assert [sum(x["bin"] == b for x in s1) for b in range(4)] == [28, 28, 28, 28]
    assert all(0.5 <= x["age_d"] < 14.0 for x in s1)
    bins = [x["bin"] for x in s1]
    assert bins != sorted(bins)                                    # visited in random order, not by calendar


# ------------------------------------------------------------------ external timestamp gate

def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def frozen_repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    text = PROTOCOL.replace("- **Status:** CANDIDATE", "- **Status:** FROZEN", 1)
    (repo / "PROTOCOL.md").write_text(text, encoding="utf-8")
    _git(repo, "add", "PROTOCOL.md")
    _git(repo, "commit", "-q", "-m", "freeze")
    sha = _git(repo, "rev-parse", "HEAD")
    evidence = {"schema": GATE.EVIDENCE_SCHEMA, "kind": "github_pull_request",
                "api_url": "https://api.github.com/repos/quantum-osiris/osiris-cli/pulls/1",
                "server_timestamp": "2026-12-10T08:00:00Z", "captured_utc": "2026-12-10T08:05:00Z",
                "head_sha": sha, "protocol_path": "PROTOCOL.md",
                "protocol_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    return repo, evidence


def test_a_frozen_protocol_with_a_provider_timestamp_opens_staging(frozen_repo):
    repo, ev = frozen_repo
    assert GATE.external_timestamp_problems(ev, "2026-12-11T00:00:00Z", repo) == []
    assert GATE.confirmatory_window_problems("newjob", "2026-12-11T01:00:00Z", ev) == []


@pytest.mark.parametrize("change, code", [
    ({"kind": "git_commit"}, "SELF_REPORTED_TIMESTAMP:git_commit"),
    ({"kind": "git_committer_date"}, "SELF_REPORTED_TIMESTAMP:git_committer_date"),
    ({"kind": "tweet"}, "UNKNOWN_EVIDENCE_KIND:tweet"),
    ({"api_url": "https://example.com/repos/x/pulls/1"}, "API_HOST_MISMATCH:example.com"),
    ({"api_url": "http://api.github.com/repos/x/pulls/1"}, "API_URL_NOT_HTTPS"),
    ({"server_timestamp": "2026-12-11T00:00:00Z"}, "EXTERNAL_TIMESTAMP_NOT_BEFORE_STAGING"),
    ({"captured_utc": "2026-12-09T00:00:00Z"}, "CAPTURE_NOT_BETWEEN_SERVER_TIMESTAMP_AND_STAGING"),
    ({"captured_utc": "2026-12-12T00:00:00Z"}, "CAPTURE_NOT_BETWEEN_SERVER_TIMESTAMP_AND_STAGING"),
    ({"server_timestamp": "2026-12-10 08:00:00"}, "TIMESTAMP_UNPARSEABLE"),
    ({"head_sha": "abc1234"}, "HEAD_SHA_NOT_FULL"),
    ({"protocol_path": "../PROTOCOL.md"}, "PROTOCOL_PATH_INVALID"),
    ({"protocol_sha256": "0" * 64}, "PROTOCOL_HASH_MISMATCH"),
    ({"schema": "other/1"}, "EVIDENCE_SCHEMA"),
])
def test_bad_evidence_is_refused(frozen_repo, change, code):
    repo, ev = frozen_repo
    assert code in GATE.external_timestamp_problems(dict(ev, **change), "2026-12-11T00:00:00Z", repo)


def test_a_candidate_protocol_cannot_open_staging(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "PROTOCOL.md").write_text(PROTOCOL, encoding="utf-8")
    _git(repo, "add", "PROTOCOL.md")
    _git(repo, "commit", "-q", "-m", "candidate")
    ev = {"schema": GATE.EVIDENCE_SCHEMA, "kind": "github_actions_run",
          "api_url": "https://api.github.com/repos/x/y/actions/runs/1", "server_timestamp": "2026-12-10T08:00:00Z",
          "captured_utc": "2026-12-10T08:05:00Z", "head_sha": _git(repo, "rev-parse", "HEAD"),
          "protocol_path": "PROTOCOL.md", "protocol_sha256": hashlib.sha256(PROTOCOL.encode("utf-8")).hexdigest()}
    assert GATE.external_timestamp_problems(ev, "2026-12-11T00:00:00Z", repo) == ["PROTOCOL_NOT_FROZEN"]
    assert GATE.external_timestamp_problems("PASS", "2026-12-11T00:00:00Z") == ["EVIDENCE_NOT_AN_OBJECT"]


def test_development_windows_and_early_windows_cannot_confirm(frozen_repo):
    _, ev = frozen_repo
    for job in DOC["development_set"]["job_ids"]:
        assert any(p.startswith("DEVELOPMENT_DATA") for p in
                   GATE.confirmatory_window_problems(job, "2026-12-11T01:00:00Z", ev))
    assert GATE.confirmatory_window_problems("newjob", "2026-12-10T07:59:59Z", ev) == \
        ["SUBMITTED_BEFORE_EXTERNAL_TIMESTAMP"]
    assert GATE.development_job_ids() == DOC["development_set"]["job_ids"]
