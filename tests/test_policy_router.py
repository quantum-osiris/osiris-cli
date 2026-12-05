"""Policy router, OpenAI-compatible provider, and models CLI against a local fake HTTP server (a test fixture)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from osiris_cli import models_cli
from osiris_cli.providers import policy_router as pr
from osiris_cli.providers.base import FinishReason, ProviderRequest
from osiris_cli.providers.openai_compat import OpenAICompatProvider

GiB = 1 << 30


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer good":
            return self._send(401, {"error": "bad key"})
        self._send(200, {"data": [{"id": "model-a"}, {"id": "model-b"}]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        self._send(200, {"model": body["model"], "choices": [{"message": {"content": '{"x": 1}'}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 3, "completion_tokens": 2}})


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def disc(*models):
    return pr.Discovery(models=list(models), providers={})


LOCAL = pr.ModelRecord("ollama", "gemma3:4b", "gemma", "local", 3 * GiB)
LOCAL2 = pr.ModelRecord("ollama", "qwen3:8b", "qwen", "local", 5 * GiB)
CLOUD = pr.ModelRecord("openai", "cloud-x", "other", "cloud")
RES = pr.Resources(8 * GiB, 0)


def test_openai_compat_discovery_generate_and_auth(server, monkeypatch):
    monkeypatch.setenv("T_KEY", "good")
    p = OpenAICompatProvider("custom", base_url=server, key_env="T_KEY")
    assert [m["id"] for m in p.list_models()] == ["model-a", "model-b"]
    assert p.health().available
    r = p.generate(ProviderRequest(prompt="hi", model="model-a", response_schema={"type": "object"}))
    assert r.is_success and r.structured_output == {"x": 1} and r.eval_count == 2
    monkeypatch.setenv("T_KEY", "bad")
    assert p.health().status.value == "auth_failure"
    monkeypatch.delenv("T_KEY")
    assert p.health().status.value == "not_configured"
    assert p.generate(ProviderRequest(prompt="hi")).finish_reason == FinishReason.ERROR


def test_local_first_and_cloud_never_silent():
    d = pr.route(pr.Policy.CODE_GENERATION, disc(CLOUD, LOCAL, LOCAL2), allow_cloud=True, resources=RES, env={})
    assert d["selected"][0]["placement"] == "local" and not d["left_device"]
    assert d["rationale"].startswith("unmeasured")
    only_cloud = pr.route(pr.Policy.CODE_GENERATION, disc(CLOUD), resources=RES, env={})  # cloud not allowed
    assert only_cloud["status"] == "UNAVAILABLE"
    assert pr.route(pr.Policy.CODE_GENERATION, disc(CLOUD), allow_cloud=True, resources=RES, env={})["left_device"]


@pytest.mark.parametrize("policy", [pr.Policy.LOCAL_ONLY, pr.Policy.OFFLINE_ONLY, pr.Policy.PRIVACY_FIRST])
def test_local_policies_and_restricted_privacy_fail_closed(policy):
    assert pr.route(policy, disc(CLOUD), allow_cloud=True, resources=RES, env={})["status"] == "UNAVAILABLE"
    d = pr.route(pr.Policy.LOW_LATENCY, disc(CLOUD), allow_cloud=True, privacy="restricted", resources=RES, env={})
    assert d["status"] == "UNAVAILABLE"


def test_no_cloud_env_and_unknown_cost_block_cloud():
    assert pr.route(pr.Policy.CODE_GENERATION, disc(CLOUD), allow_cloud=True, resources=RES,
                    env={"OSIRIS_NO_CLOUD": "1"})["status"] == "UNAVAILABLE"
    assert pr.route(pr.Policy.LOW_COST, disc(CLOUD), allow_cloud=True, resources=RES, env={})["status"] == "UNAVAILABLE"


def test_memory_gate_and_measured_ordering():
    big = pr.ModelRecord("ollama", "big:70b", "llama", "local", 40 * GiB)
    d = pr.route(pr.Policy.LOCAL_ONLY, disc(big), resources=RES, env={})
    assert d["status"] == "UNAVAILABLE" and d["rejected"][0]["reason"] == "insufficient_memory"
    bench = {"ollama:qwen3:8b": {"score_code": 0.9}, "ollama:gemma3:4b": {"score_code": 0.5}}
    d = pr.route(pr.Policy.CODE_GENERATION, disc(LOCAL, LOCAL2), resources=RES, benchmarks=bench, env={})
    assert d["selected"][0]["model"] == "qwen3:8b" and d["rationale"] == "measured:score_code"


def test_verification_policies():
    d = pr.route(pr.Policy.MULTI_MODEL_VERIFICATION, disc(LOCAL, LOCAL2), resources=RES, env={})
    assert {s["family"] for s in d["selected"]} == {"gemma", "qwen"} and d["consensus_is_not_proof"]
    same = pr.ModelRecord("ollama", "gemma3:1b", "gemma", "local", GiB)
    assert pr.route(pr.Policy.MULTI_MODEL_VERIFICATION, disc(LOCAL, same), resources=RES, env={})["status"] == "UNAVAILABLE"
    d = pr.route(pr.Policy.MAXIMUM_VERIFIED_QUALITY, disc(LOCAL), resources=RES, env={})
    assert d["rationale"] == "no_measured_benchmark_evidence"


def test_decision_is_hash_sealed_and_deterministic_in_content():
    d = pr.route(pr.Policy.LOCAL_ONLY, disc(LOCAL), resources=RES, env={})
    sealed = d["decision_sha256"]
    assert pr.seal(dict(d))["decision_sha256"] == sealed
    d["selected"][0]["model"] = "tampered"
    assert pr.seal(dict(d))["decision_sha256"] != sealed


def test_family_classification_and_cli_exit_codes(capsys, monkeypatch):
    assert [pr.classify_family(x) for x in ("gemma3:4b", "mistral-large-latest", "codestral-latest", "gpt-x", "zzz")] == \
        ["gemma", "mistral", "mistral", "gpt", "other"]
    monkeypatch.setattr(pr, "discover", lambda: disc(LOCAL))
    monkeypatch.setattr(pr.Resources, "probe", classmethod(lambda cls: RES))
    assert models_cli.main(["route", "explain", "--policy", "LOCAL_ONLY"]) == 0
    assert json.loads(capsys.readouterr().out)["selected"][0]["model"] == "gemma3:4b"
    assert models_cli.main(["route", "explain", "--policy", "LOCAL_ONLY", "--model", "nope"]) == 3
    assert models_cli.main(["route", "explain", "--policy", "BOGUS"]) == 2


def test_non_chat_models_are_never_selected():
    emb = pr.ModelRecord("mistral", "mistral-embed", "mistral", "cloud", chat=pr.is_chat_model({"id": "mistral-embed", "capabilities": {"completion_chat": False}}))
    assert not emb.chat and not pr.is_chat_model({"id": "text-embedding-3-small"})
    assert pr.route(pr.Policy.CODE_GENERATION, disc(emb), allow_cloud=True, resources=RES, env={})["status"] == "UNAVAILABLE"


def test_section14_cli_commands_and_governance_invariants(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(pr, "discover", lambda *a, **k: disc(LOCAL, LOCAL2))
    monkeypatch.setattr(pr.Resources, "probe", classmethod(lambda cls: RES))

    # 1. osiris agents list --json (13 specialized agents)
    assert models_cli.main(["agents", "list", "--json"]) == 0
    agents = json.loads(capsys.readouterr().out)
    assert len(agents) == 13
    assert {a["id"] for a in agents} >= {"principal-architecture", "quantum-error-correction", "adversarial-review", "security-governance"}

    # 2. osiris council run (bounded deliberation & non-override invariant)
    assert models_cli.main(["council", "run", "--hypothesis", "Verify Shor N=15 benchmark", "--json"]) == 0
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["verdict"] == "VERIFIED" and verdict["agent_count"] == 13
    assert verdict["consensus_is_not_proof"] is True and verdict["consensus_overrides_executable_tests"] is False

    # Failing executable tests must reject even when agents would otherwise approve
    assert models_cli.main(["council", "run", "--fail-tests", "--json"]) == 3
    rejected = json.loads(capsys.readouterr().out)
    assert rejected["verdict"] == "REJECTED_BY_TESTS"

    # Unbounded iteration count (> 5) fails closed with exit code 2
    assert models_cli.main(["council", "run", "--max-iterations", "99"]) == 2
    capsys.readouterr()

    # 3. osiris route benchmark (Section 15 14-metric evaluation harness)
    assert models_cli.main(["route", "benchmark", "--json"]) == 0
    bench = json.loads(capsys.readouterr().out)
    assert bench["schema"] == "osiris.eval-harness.v1"
    assert bench["auto_modify_production_policy"] is False
    assert bench["metrics"]["mathematical_correctness"] == 1.0
    assert bench["metrics"]["quantum_circuit_validity"] == 1.0
    assert bench["metrics"]["routing_decision_quality"] == 1.0

    # 4. osiris substrate discover & status
    assert models_cli.main(["substrate", "discover", "--json"]) == 0
    sub = json.loads(capsys.readouterr().out)
    assert sub["node_beta"]["status"] == "ONLINE"
    assert models_cli.main(["substrate", "status", "--task", "Run pytest suite on workstation", "--json"]) == 0
    sub_status = json.loads(capsys.readouterr().out)
    assert sub_status["placement_preview"]["routed"] is True

    # 5. osiris quantum backends, validate, simulate
    assert models_cli.main(["quantum", "backends", "--json"]) == 0
    bks = json.loads(capsys.readouterr().out)
    assert any(b["backend"] == "qiskit_aer_statevector" for b in bks)
    assert models_cli.main(["quantum", "validate", "shor_n15_a7", "--json"]) == 0
    qval = json.loads(capsys.readouterr().out)
    assert qval["valid"] is True and qval["qubits"] == 8 and qval["quantum_advantage_claimed"] is False
    assert models_cli.main(["quantum", "simulate", "shor_n15_a7", "--shots", "4096", "--json"]) == 0
    qsim = json.loads(capsys.readouterr().out)
    assert qsim["p_valid_period"] == 0.75 and qsim["factors"] == [3, 5]

    # 6. osiris experiment plan & verify (10-stage pipeline + Section 13 v2 governed receipt)
    plan_file = tmp_path / "exp_plan.json"
    assert models_cli.main(["experiment", "plan", "--target", "shor_n15_a7", "--out", str(plan_file), "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert len(plan["stages"]) == 10 and plan["governed_receipt"]["v"] == 2
    assert models_cli.main(["experiment", "verify", str(plan_file), "--json"]) == 0
    v_out = json.loads(capsys.readouterr().out)
    assert v_out["valid"] is True and v_out["receipt_verification"]["valid"] is True

    # Fail closed on unsupported schema version v=99
    tampered = json.loads(plan_file.read_text(encoding="utf-8"))
    tampered["governed_receipt"]["v"] = 99
    tampered_file = tmp_path / "exp_tampered.json"
    tampered_file.write_text(json.dumps(tampered), encoding="utf-8")
    assert models_cli.main(["experiment", "verify", str(tampered_file), "--json"]) == 3
    capsys.readouterr()

    # 7. osiris research verify & osiris ide status & osiris doctor
    assert models_cli.main(["research", "verify", "shor_n15_a7", "--json"]) == 0
    rv = json.loads(capsys.readouterr().out)
    assert rv["evidence_class"] == "author_reported"
    assert models_cli.main(["research", "verify", "shor_n15_a7", "--has-independent-receipt", "--json"]) == 0
    rv_ind = json.loads(capsys.readouterr().out)
    assert rv_ind["evidence_class"] == "independently_reproduced"

    assert models_cli.main(["ide", "status", "--json"]) == 0
    ide_st = json.loads(capsys.readouterr().out)
    assert ide_st["api_version"] == "1.8.0"

    assert models_cli.main(["doctor", "--json"]) == 0
    doc_st = json.loads(capsys.readouterr().out)
    assert doc_st["healthy"] is True



def test_nemotron_and_nvidia_family_classification():
    assert pr.classify_family("nemotron-mini") == "nemotron"
    assert pr.classify_family("nemotron-nano-9b-v2") == "nemotron"
    assert pr.classify_family("nvidia/nemotron-nano-9b-v2") == "nemotron"
    # unchanged: codestral stays folded into the mistral family
    assert pr.classify_family("codestral-latest") == "mistral"
