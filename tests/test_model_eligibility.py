"""ACT-04: offline model eligibility, pure observations, no Ollama and no promotion.

Every observation is injected. Nothing here starts a process, opens a socket or reads
~/.osiris.
"""

import ast
import os

import pytest

from osiris_cli.orchestration import model_eligibility as me
from osiris_cli.orchestration import model_router as mr

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIGEST = "a" * 64
EVIDENCE = "b" * 64
NOW = 1100


def ob(kind, **kw):
    data = dict(kind=kind, model="gemma3:4b", digest=DIGEST, observed_epoch_s=1000,
                evidence_sha256=EVIDENCE, source="probe")
    data.update(kw)
    if kind == "benchmark":
        data.setdefault("verdict", "PASS")
        data.setdefault("evaluator_revision", "bench-eval/1")
        data.setdefault("task_manifest_sha256", "c" * 64)
        data.setdefault("runner_sha256", "d" * 64)
        data.setdefault("task_family", "code")
        data.setdefault("sample_count", 5)
        data.setdefault("passed_count", 4)
    if kind == "promotion":
        data.setdefault("source", "promotion")
        data.setdefault("promoted_by", "operator")
        data.setdefault("grant_id", "grant-1")
        data.setdefault("expires_epoch_s", 20000)
        data.setdefault("task_family", "code")
    return me.Observation(**data)


def ladder(model="gemma3:4b", digest=DIGEST, *, promoted=True, **kw):
    items = [
        ob("installation", model=model, digest=digest),
        ob("service", model=model, digest=digest),
        ob("inference", model=model, digest=digest),
        ob("benchmark", model=model, digest=digest, **kw),
    ]
    if promoted:
        items.append(ob("promotion", model=model, digest=digest))
    return items


def test_full_ladder_reaches_promoted():
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", ladder(), now_epoch_s=NOW,
                          required_state="PROMOTED")
    assert verdict.eligible is True and verdict.outcome == "ELIGIBLE"
    assert verdict.state == "PROMOTED"
    assert verdict.missing_kinds == () and verdict.stale_kinds == ()


def test_installation_only_is_unknown_not_eligible():
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", [ob("installation")], now_epoch_s=NOW)
    assert verdict.eligible is False and verdict.outcome == "UNKNOWN"
    assert verdict.state == "INSTALLED"
    assert set(verdict.missing_kinds) == {"service", "inference"}


def test_service_failure_is_ineligible():
    observations = [ob("installation"), ob("service", valid=False, detail="connection refused")]
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", observations, now_epoch_s=NOW)
    assert verdict.eligible is False and verdict.outcome == "INELIGIBLE"
    assert "connection refused" in " ".join(verdict.reasons)


def test_stale_service_is_stale():
    observations = [ob("installation"), ob("service", observed_epoch_s=1000), ob("inference")]
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", observations, now_epoch_s=1000 + 301)
    assert verdict.eligible is False and verdict.outcome == "STALE"
    assert "service" in verdict.stale_kinds


def test_digest_mismatch_is_ineligible():
    observations = ladder(digest="f" * 64)
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", observations, now_epoch_s=NOW)
    assert verdict.eligible is False and verdict.outcome == "INELIGIBLE"
    assert "does not match" in " ".join(verdict.reasons)


def test_benchmark_needs_the_minimum_samples():
    observations = ladder(sample_count=me.MIN_BENCH_SAMPLES - 1, passed_count=1)
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", observations, now_epoch_s=NOW,
                          required_state="BENCHMARKED")
    assert verdict.eligible is False and verdict.outcome == "INSUFFICIENT_EVIDENCE"


def test_a_failed_benchmark_is_ineligible():
    observations = ladder(verdict="FAIL", passed_count=1)
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", observations, now_epoch_s=NOW,
                          required_state="BENCHMARKED")
    assert verdict.eligible is False and verdict.outcome == "INELIGIBLE"


def test_an_inconclusive_benchmark_is_insufficient_evidence():
    observations = ladder(verdict="INCONCLUSIVE")
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", observations, now_epoch_s=NOW,
                          required_state="BENCHMARKED")
    assert verdict.eligible is False and verdict.outcome == "INSUFFICIENT_EVIDENCE"


def test_a_benchmark_for_another_family_is_insufficient():
    observations = ladder(task_family="claims")
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", observations, now_epoch_s=NOW,
                          required_state="BENCHMARKED")
    assert verdict.eligible is False and verdict.outcome == "INSUFFICIENT_EVIDENCE"


def test_an_agent_cannot_promote_a_model():
    with pytest.raises(me.EligibilityError) as exc:
        ob("promotion", promoted_by="model", grant_id="grant-x")
    assert exc.value.code == "AGENT_PROMOTION"


def test_an_expired_promotion_is_stale():
    observations = ladder()
    observations[-1] = ob("promotion", observed_epoch_s=1000, expires_epoch_s=1050)
    verdict = me.evaluate("gemma3:4b", DIGEST, "code", observations, now_epoch_s=NOW,
                          required_state="PROMOTED")
    assert verdict.eligible is False and verdict.outcome == "STALE"


def test_selection_returns_no_eligible_model_when_only_cloud_is_offered():
    selection = me.select_model([me.Candidate("gemini-x", "e" * 64, runtime="gemini")],
                                "code", [], now_epoch_s=NOW)
    assert selection.selected is None and selection.outcome == "NO_ELIGIBLE_MODEL"
    assert selection.evaluations[0].outcome == "INELIGIBLE"


def test_selection_prefers_the_higher_rung_then_the_name():
    observations = ladder("qwen3:8b") + ladder("gemma3:4b", promoted=False)
    selection = me.select_model([me.Candidate("gemma3:4b", DIGEST), me.Candidate("qwen3:8b", DIGEST)],
                                "code", observations, now_epoch_s=NOW, required_state="BENCHMARKED")
    assert selection.outcome == "ELIGIBLE" and selection.selected == "qwen3:8b"


def test_observation_roundtrip_and_unknown_field():
    item = ob("installation")
    assert me.Observation.from_dict(item.to_dict()).to_dict() == item.to_dict()
    bad = item.to_dict()
    bad["trusted"] = True
    with pytest.raises(me.EligibilityError) as exc:
        me.Observation.from_dict(bad)
    assert exc.value.code == "UNKNOWN_FIELD"


def test_observation_digest_is_stable_and_rfc8785():
    item = ob("installation")
    assert me.observation_digest(item) == me.observation_digest(item)
    assert me.observation_digest(item).startswith("sha256:")


def test_the_module_is_pure():
    path = os.path.join(BIN, "osiris_cli", "orchestration", "model_eligibility.py")
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    banned = {"socket", "urllib", "http", "requests", "subprocess", "multiprocessing"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "eval", "exec"}


def test_the_router_skips_an_ineligible_model_and_tries_the_next():
    observations = ladder("qwen3:8b") + [ob("installation", model="gemma3:4b")]
    calls = []

    def call_ollama(model, system, prompt, max_tokens, temperature):
        calls.append(model)
        return {"text": "answer", "model": model}

    text, record = mr.route(
        "AURA", "s", "p",
        routes={"AURA": ["ollama:gemma3:4b", "ollama:qwen3:8b"]},
        installed=lambda: {"gemma3:4b": DIGEST, "qwen3:8b": DIGEST},
        call_ollama=call_ollama,
        eligibility={"observations": observations, "now_epoch_s": NOW},
    )
    assert text == "answer" and calls == ["qwen3:8b"]
    assert record["attempts"][0]["status"] == "INELIGIBLE"
    assert record["attempts"][0]["eligibility_outcome"] == "UNKNOWN"


def test_evidence_router_filters_without_reordering():
    from osiris_cli.evidence_router import ModelCandidateScore, filter_ranked_by_eligibility

    def score(model):
        return ModelCandidateScore(
            model=model, provider="ollama", family=model.split(":")[0], param_b=4.0, role="code",
            total_score=0.5, role_prior=0.5, bench_bonus=0.0, calibration_adj=0.0, latency_adj=0.0,
            substrate_adj=0.0, verified_passes=0, scored_candidates=0, wilson_lb=0.0,
            overconfidence=None, median_latency_s=None, demoted=False, reasons=(),
        )

    observations = ladder("qwen3:8b") + [ob("installation", model="gemma3:4b")]
    kept = filter_ranked_by_eligibility(
        [score("gemma3:4b"), score("qwen3:8b")], task_family="code",
        observations=observations, digests={"gemma3:4b": DIGEST, "qwen3:8b": DIGEST},
        now_epoch_s=NOW, required_state="INFERENCE_READY",
    )
    assert [item.model for item in kept] == ["qwen3:8b"]
