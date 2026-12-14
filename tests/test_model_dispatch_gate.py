"""ACT-10: governed model dispatch cannot omit eligibility.

The low-level provider classes remain for tests and non-governed tools; the router is the
governed path and now requires a context. Missing or malformed evidence is denied before a
model is called.
"""

import inspect

import pytest

from osiris_cli.orchestration import council
from osiris_cli.orchestration import model_eligibility as me
from osiris_cli.orchestration import model_router as mr


def obs(kind, model="gemma3:4b", digest="sha-gemma", at=1000, valid=True):
    return me.Observation(kind=kind, model=model, digest=digest, observed_epoch_s=at,
                          evidence_sha256="b" * 64, source="probe", valid=valid).to_dict()


def context(*, cloud=False, now=1000, service_at=1000, service_valid=True):
    return {
        "observations": [
            obs("installation"),
            obs("service", at=service_at, valid=service_valid),
            obs("inference"),
        ],
        "now_epoch_s": now,
        "cloud_allowed": cloud,
        "task_family": "code",
    }


def kit(installed=None):
    calls = []

    def call_ollama(model, system, prompt, max_tokens, temperature):
        calls.append(model)
        return {"text": "answer", "model": model}

    return calls, {
        "routes": {"AURA": ["ollama:gemma3:4b", "gemini"]},
        "installed": lambda: installed if installed is not None else {"gemma3:4b": "sha-gemma"},
        "call_ollama": call_ollama,
        "call_gemini": lambda *a, **k: (_ for _ in ()).throw(AssertionError("cloud called")),
    }


def test_the_eligibility_parameter_is_required_not_optional():
    parameter = inspect.signature(mr.route).parameters["eligibility"]
    assert parameter.default is inspect.Parameter.empty
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


def test_a_missing_context_is_denied_before_a_model_call():
    calls, kw = kit()
    with pytest.raises(mr.EligibilityContextError) as exc:
        mr.route("AURA", "S", "P", eligibility=None, **kw)
    assert exc.value.route["status"] == "ELIGIBILITY_INVALID"
    assert exc.value.route["code"] == "ELIGIBILITY_REQUIRED"
    assert calls == []


def test_a_malformed_context_is_denied_before_a_model_call():
    calls, kw = kit()
    with pytest.raises(mr.EligibilityContextError) as exc:
        mr.route("AURA", "S", "P", eligibility={"observations": []}, **kw)
    assert exc.value.route["code"] == "ELIGIBILITY_MALFORMED"
    assert calls == []


def test_a_stale_service_denial_calls_no_model():
    calls, kw = kit()
    with pytest.raises(mr.RouteUnavailable) as exc:
        mr.route("AURA", "S", "P", eligibility=context(now=1400, service_at=1000), **kw)
    assert exc.value.route["status"] == "NO_ELIGIBLE_MODEL"
    assert exc.value.route["attempts"][0]["status"] == "INELIGIBLE"
    assert "STALE" in exc.value.route["attempts"][0]["reason"]
    assert calls == []


def test_a_failed_service_denial_calls_no_model():
    calls, kw = kit()
    with pytest.raises(mr.RouteUnavailable) as exc:
        mr.route("AURA", "S", "P", eligibility=context(service_valid=False), **kw)
    assert exc.value.route["status"] == "NO_ELIGIBLE_MODEL"
    assert calls == []


def test_the_context_cannot_widen_cloud_allowed_false():
    calls, kw = kit(installed={})
    with pytest.raises(mr.RouteUnavailable) as exc:
        mr.route("AURA", "S", "P", cloud_allowed=False, eligibility=context(cloud=True), **kw)
    assert exc.value.route["attempts"][1]["status"] == "NOT_PERMITTED"
    assert calls == []


def test_cloud_still_needs_both_the_caller_and_the_context():
    calls, kw = kit(installed={})
    kw["call_gemini"] = lambda *a, **k: {"text": "cloud", "model": "vertex:m"}
    text, record = mr.route("AURA", "S", "P", cloud_allowed=True,
                            eligibility=context(cloud=True), **kw)
    assert text == "cloud" and record["left_device"] is True
    with pytest.raises(mr.RouteUnavailable):
        mr.route("AURA", "S", "P", cloud_allowed=True, eligibility=context(cloud=False), **kw)


def test_the_council_default_path_fails_closed_without_a_context(tmp_path):
    out = council.run_task("Plan a Bell baseline", receipts_path=str(tmp_path / "a.jsonl"), claims=[])
    assert out["decision"] == "FAILED" and out["agents"] == []
    assert out["authority"]["executed"] is False
    assert out["failed_routes"]["AURA"]["status"] == "ELIGIBILITY_INVALID"


def test_the_council_default_path_carries_the_context(tmp_path):
    seen = []

    def fake_route(role, system, prompt, *, cloud_allowed=False, eligibility=None, **kw):
        seen.append((role, cloud_allowed, eligibility is not None))
        text = "Reviewed.\nVERDICT: PROCEED" if role == "AIDEN" else f"{role} proposes a simulator run."
        return text, {"policy": mr.POLICY_VERSION, "runtime": "ollama", "requested_model": "m",
                      "resolved_model": "m", "resolved_digest": "d", "left_device": False,
                      "fallback_used": False, "attempts": []}

    import osiris_cli.orchestration.model_router as router
    original = router.route
    router.route = fake_route
    try:
        out = council.run_task("Plan", receipts_path=str(tmp_path / "b.jsonl"), claims=[],
                               eligibility=context())
    finally:
        router.route = original
    assert out["decision"] in ("APPROVED", "REVISED", "REJECTED", "QUARANTINED", "FAILED",
                               "PENDING_HUMAN_APPROVAL")
    assert [item[0] for item in seen] == ["AURA", "AIDEN", "IRIS"]
    assert all(item[2] for item in seen)
