"""ACT-17/18: one signed inference-admission boundary and capability classes."""

import ast
import os

import pytest

from osiris_cli.orchestration import inference_gateway as ig
from osiris_cli.orchestration.model_eligibility import Observation

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = "gemma3:4b"
DIGEST = "sha-gemma"
ENDPOINT = "http://127.0.0.1:11434"
SECRET = b"x" * 32


def obs(kind, *, model=MODEL, digest=DIGEST, at=1000, **kw):
    data = dict(kind=kind, model=model, digest=digest, observed_epoch_s=at,
                evidence_sha256="b" * 64, source="probe")
    data.update(kw)
    if kind == "benchmark":
        data.setdefault("verdict", "PASS")
        data.setdefault("evaluator_revision", "bench-eval/1")
        data.setdefault("task_manifest_sha256", "c" * 64)
        data.setdefault("runner_sha256", "d" * 64)
        data.setdefault("task_family", "code")
        data.setdefault("sample_count", 5)
        data.setdefault("passed_count", 4)
    return Observation(**data)


def qualification_obs():
    return [obs("installation"), obs("service")]


def operational_obs():
    return qualification_obs() + [obs("inference"), obs("benchmark")]


def request(capability="OPERATIONAL", **kw):
    data = dict(capability=capability, provider="ollama", endpoint=ENDPOINT, model=MODEL,
                digest=DIGEST, task_family="code", max_tokens=128, max_wall_s=30)
    data.update(kw)
    return ig.AdmissionRequest(**data)


def broker():
    return ig.AdmissionBroker(SECRET, max_tokens=2048, max_wall_s=300, token_ttl_s=60)


def test_qualification_is_admitted_before_a_benchmark_but_operational_is_not():
    b = broker()
    token = b.issue(request("QUALIFICATION"), qualification_obs(), now_epoch_s=1000)
    assert token.capability == "QUALIFICATION"
    with pytest.raises(ig.AdmissionError) as exc:
        b.issue(request("OPERATIONAL"), qualification_obs(), now_epoch_s=1000)
    assert exc.value.code == "NOT_ELIGIBLE"
    assert b.issue(request("OPERATIONAL"), operational_obs(), now_epoch_s=1000).capability == "OPERATIONAL"


def test_benchmark_needs_inference_readiness_and_a_frozen_manifest():
    b = broker()
    with pytest.raises(ig.AdmissionError):
        b.issue(request("BENCHMARK", manifest_sha256="c" * 64), qualification_obs(), now_epoch_s=1000)
    ready = qualification_obs() + [obs("inference")]
    token = b.issue(request("BENCHMARK", manifest_sha256="c" * 64), ready, now_epoch_s=1000)
    assert token.manifest_sha256 == "c" * 64
    with pytest.raises(ig.AdmissionError) as exc:
        b.issue(request("BENCHMARK"), ready, now_epoch_s=1000)
    assert exc.value.code == "BAD_MANIFEST"


def test_promotion_needs_an_operator_grant():
    b = broker()
    with pytest.raises(ig.AdmissionError) as exc:
        b.issue(request("PROMOTION", manifest_sha256="c" * 64), operational_obs(), now_epoch_s=1000)
    assert exc.value.code == "PROMOTION_NOT_AUTHORIZED"
    with pytest.raises(ig.AdmissionError):
        b.issue(request("PROMOTION", manifest_sha256="c" * 64), operational_obs(), now_epoch_s=1000,
                operator_grant={"promoted_by": "model", "grant_id": "g"})
    token = b.issue(request("PROMOTION", manifest_sha256="c" * 64), operational_obs(), now_epoch_s=1000,
                    operator_grant={"promoted_by": "operator", "grant_id": "g"})
    assert token.capability == "PROMOTION"


def test_cloud_and_remote_endpoints_are_refused():
    with pytest.raises(ig.AdmissionError) as exc:
        ig.AdmissionRequest(capability="OPERATIONAL", provider="gemini", endpoint="https://example.test",
                            model=MODEL, digest=DIGEST, task_family="code", max_tokens=1, max_wall_s=1)
    assert exc.value.code == "EGRESS_DENIED"
    with pytest.raises(ig.AdmissionError) as exc:
        ig.AdmissionRequest(capability="DISCOVERY", provider="ollama", endpoint="http://10.0.0.5:11434",
                            model="*", digest="*", task_family="", max_tokens=1, max_wall_s=1)
    assert exc.value.code == "EGRESS_DENIED"


def test_a_token_from_another_broker_is_forged():
    token = broker().issue(request("QUALIFICATION"), qualification_obs(), now_epoch_s=1000)
    other = ig.AdmissionBroker(b"y" * 32)
    with pytest.raises(ig.AdmissionError) as exc:
        other.verify(token, request("QUALIFICATION"), now_epoch_s=1000)
    assert exc.value.code == "FORGED_TOKEN"


def test_a_tampered_token_is_forged():
    b = broker()
    token = b.issue(request("QUALIFICATION"), qualification_obs(), now_epoch_s=1000)
    data = token.to_dict()
    data["digest"] = "other"
    tampered = ig.AdmissionToken(**data)
    with pytest.raises(ig.AdmissionError) as exc:
        b.verify(tampered, request("QUALIFICATION", digest="other"), now_epoch_s=1000)
    assert exc.value.code == "FORGED_TOKEN"


def test_a_token_is_bound_to_the_request():
    b = broker()
    token = b.issue(request("QUALIFICATION"), qualification_obs(), now_epoch_s=1000)
    base = dict(capability="QUALIFICATION", provider="ollama", endpoint=ENDPOINT, model=MODEL,
                digest=DIGEST, task_family="code", max_tokens=128, max_wall_s=30)
    for field, value in (("model", "other"), ("digest", "other"), ("task_family", "claims"),
                         ("max_tokens", 999), ("capability", "OPERATIONAL")):
        data = dict(base)
        data[field] = value
        bad = ig.AdmissionRequest(**data)
        with pytest.raises(ig.AdmissionError) as exc:
            b.verify(token, bad, now_epoch_s=1000)
        assert exc.value.code in ("TOKEN_MISMATCH", "NOT_ELIGIBLE", "TOKEN_EXPIRED")


def test_a_token_is_one_time_and_expires():
    b = broker()
    token = b.issue(request("QUALIFICATION"), qualification_obs(), now_epoch_s=1000)
    b.consume(token, request("QUALIFICATION"), now_epoch_s=1000)
    with pytest.raises(ig.AdmissionError) as exc:
        b.consume(token, request("QUALIFICATION"), now_epoch_s=1000)
    assert exc.value.code == "TOKEN_REPLAYED"
    fresh = b.issue(request("QUALIFICATION"), qualification_obs(), now_epoch_s=1000)
    with pytest.raises(ig.AdmissionError) as exc:
        b.verify(fresh, request("QUALIFICATION"), now_epoch_s=1060)
    assert exc.value.code == "TOKEN_EXPIRED"


def test_the_gateway_calls_once_and_records_the_admission():
    b = broker()
    gateway = ig.InferenceGateway(b)
    token = b.issue(request("QUALIFICATION"), qualification_obs(), now_epoch_s=1000)
    calls = []

    def call():
        calls.append(True)
        return "answer"

    out = gateway.dispatch(token, request("QUALIFICATION"), call, now_epoch_s=1000)
    assert out["ok"] is True and out["result"] == "answer" and calls == [True]
    assert out["admission"]["token_id"] == token.token_id
    with pytest.raises(ig.AdmissionError):
        gateway.dispatch(token, request("QUALIFICATION"), call, now_epoch_s=1000)


def test_the_gateway_does_not_retry_a_failed_call():
    b = broker()
    gateway = ig.InferenceGateway(b)
    token = b.issue(request("QUALIFICATION"), qualification_obs(), now_epoch_s=1000)
    calls = []

    def fail():
        calls.append(True)
        raise RuntimeError("provider down")

    out = gateway.dispatch(token, request("QUALIFICATION"), fail, now_epoch_s=1000)
    assert out["ok"] is False and calls == [True]
    assert "provider down" in out["error"]


def test_operational_requires_benchmarked_evidence():
    b = broker()
    with pytest.raises(ig.AdmissionError) as exc:
        b.issue(request("OPERATIONAL"), qualification_obs(), now_epoch_s=1000)
    assert exc.value.code == "NOT_ELIGIBLE"
    # A benchmark for another family does not qualify this family.
    with pytest.raises(ig.AdmissionError):
        b.issue(request("OPERATIONAL"), qualification_obs() + [obs("inference"), obs("benchmark", task_family="claims")],
                now_epoch_s=1000)


def test_the_module_is_offline():
    path = os.path.join(BIN, "osiris_cli", "orchestration", "inference_gateway.py")
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    banned = {"socket", "urllib", "http", "requests", "subprocess", "multiprocessing"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "urllib.parse":
                continue
            assert module.split(".")[0] not in banned
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "eval", "exec"}


def qualification_manifest():
    import json

    path = os.path.join(BIN, "docs", "architecture", "MODEL_QUALIFICATION_V1.json")
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def test_qualification_plans_one_bounded_token_per_prompt():
    b = broker()
    runner = ig.QualificationRunner(b, ig.InferenceGateway(b))
    planned = runner.plan(qualification_manifest(), model=MODEL, digest=DIGEST,
                          observations=qualification_obs(), now_epoch_s=1000)
    assert len(planned) == 5
    assert all(token.capability == "QUALIFICATION" for _prompt, _request, token in planned)
    assert all(_request.manifest_sha256 == qualification_manifest()["task_manifest_sha256"]
               for _prompt, _request, _token in planned)


def test_qualification_runs_sequentially_and_checks_model_identity():
    b = broker()
    runner = ig.QualificationRunner(b, ig.InferenceGateway(b))
    calls = []

    def call(text):
        calls.append(text)
        return {"model": MODEL, "text": "READY", "telemetry": {"warm_latency_ms": 1}}

    out = runner.run(qualification_manifest(), model=MODEL, digest=DIGEST,
                     observations=qualification_obs(), call=call, now_epoch_s=1000)
    assert out["complete"] is True and out["promotion"] is False
    assert len(out["tasks"]) == 5 and len(calls) == 5
    assert all(task["model_identity"] == MODEL for task in out["tasks"])

    def wrong_identity(text):
        return {"model": "someone-else", "text": "x"}

    bad = runner.run(qualification_manifest(), model=MODEL, digest=DIGEST,
                     observations=qualification_obs(), call=wrong_identity, now_epoch_s=1000)
    assert bad["complete"] is False
    assert all(task["ok"] is False for task in bad["tasks"])


def test_qualification_refuses_sensitive_prompts_cloud_and_missing_evidence():
    b = broker()
    runner = ig.QualificationRunner(b, ig.InferenceGateway(b))
    manifest = qualification_manifest()
    sensitive = dict(manifest)
    sensitive["prompts"] = [dict(prompt) for prompt in manifest["prompts"]]
    sensitive["prompts"][0]["sensitive"] = True
    with pytest.raises(ig.AdmissionError) as exc:
        runner.plan(sensitive, model=MODEL, digest=DIGEST, observations=qualification_obs(),
                    now_epoch_s=1000)
    assert exc.value.code == "BAD_MANIFEST"
    cloud = dict(manifest)
    cloud["provider"] = dict(manifest["provider"], cloud_allowed=True)
    with pytest.raises(ig.AdmissionError) as exc:
        runner.plan(cloud, model=MODEL, digest=DIGEST, observations=qualification_obs(),
                    now_epoch_s=1000)
    assert exc.value.code == "EGRESS_DENIED"
    with pytest.raises(ig.AdmissionError) as exc:
        runner.plan(manifest, model=MODEL, digest=DIGEST, observations=[], now_epoch_s=1000)
    assert exc.value.code == "NOT_ELIGIBLE"
