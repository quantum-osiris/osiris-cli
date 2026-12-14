"""P0 regression suite: durable admission hardening, provider migration, atomic LeaseStore fencing,
and end-to-end governed engineering execution (P0-A, P0-B, P0-C, P0-D).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest

from osiris_cli import (
    code_critic,
    editor_assist,
    ide_api,
    living,
    mobile_cli_worker,
    quantinuum_gate,
)
from osiris_cli.code_agent import CodeAgent
from osiris_cli.exec_kernel import ExecJournal, canon
from osiris_cli.orchestration import council
from osiris_cli.orchestration import inference_gateway as ig
from osiris_cli.orchestration import model_router as mr
from osiris_cli.orchestration.lease_contract import FencingViolation, LeaseError
from osiris_cli.orchestration.lease_runtime import LeaseStore
from osiris_cli.orchestration.model_eligibility import Observation
from osiris_cli.providers import registry as provider_registry
from osiris_cli.research_ops import TaskCoordinator
from osiris_cli.task_graph import TaskGraphEngine, TaskGraphError
from osiris_cli.task_receipts import TaskReceiptLedger, build_transition_body
from osiris_cli.work_packages import WorkPackageError, WorkPackageRegistry

SECRET = b"p0-broker-secret-32-bytes-minimum!"
MODEL = "gemma3:1b"
CRITIC_MODEL = "llama3.2:3b"
DIGEST = "97558784bdc9175075a72655bf360b15da17df6b3b9e5182af9f8c0c8e58ba7c"
CRITIC_DIGEST = "a80c4f17acd55265feec403c7aef86be0c25983ab279d83f3bcd3abbcb5b8b72"
GOLDEN_V1_0_SHA256 = "ce186f90e8844959223862dbe6ad6f00f03c438ec3b4c20a9465a6872f8e714c"
REV = "acf41056e7952e16fb4b553c89d3742ddd83fd9e"


def _obs(
    kind: str,
    *,
    model: str = MODEL,
    digest: str = DIGEST,
    at: int = 1000,
    task_family: str = "code",
    **kw: Any,
) -> Observation:
    data: Dict[str, Any] = {
        "kind": kind,
        "model": model,
        "digest": digest,
        "observed_epoch_s": at,
        "evidence_sha256": hashlib.sha256(f"{kind}:{model}:{digest}:{at}".encode("utf-8")).hexdigest(),
        "source": "probe",
    }
    if kind == "benchmark":
        data.update(
            {
                "source": "bench",
                "task_family": task_family,
                "verdict": "PASS",
                "evaluator_revision": "p0-bench/1",
                "task_manifest_sha256": "c" * 64,
                "runner_sha256": "d" * 64,
                "sample_count": 4,
                "passed_count": 4,
            }
        )
    data.update(kw)
    return Observation(**data)


def _operational_obs(model: str = MODEL, digest: str = DIGEST, at: int = 1000) -> List[Observation]:
    return [
        _obs("installation", model=model, digest=digest, at=at),
        _obs("service", model=model, digest=digest, at=at),
        _obs("inference", model=model, digest=digest, at=at),
        _obs("benchmark", model=model, digest=digest, at=at),
    ]


def _start_loopback_ollama_stub(
    handler_fn: Callable[[BaseHTTPRequestHandler, str, bytes], None],
) -> Tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            handler_fn(self, "GET", b"")

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b""
            handler_fn(self, "POST", raw)

        def log_message(self, *_args: Any) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# ── P0-B: Durable, thread-safe & restart-safe AdmissionBroker + hardened LocalOllamaTransport ──


def test_p0b_durable_restart_safe_and_thread_safe_token_replay_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    osiris_home = tmp_path / "osiris_home"
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))

    b1 = ig.local_broker(SECRET, max_tokens=2048, max_wall_s=120, token_ttl_s=60)
    store_file = osiris_home / "run" / "consumed_admission_tokens.json"
    assert b1.store_path == store_file

    req_old = ig.AdmissionRequest(
        capability="QUALIFICATION",
        provider="ollama",
        endpoint="http://127.0.0.1:11434",
        model=MODEL,
        digest=DIGEST,
        task_family="code",
        max_tokens=64,
        max_wall_s=30,
    )
    tok_old = b1.issue(req_old, [_obs("installation", at=900), _obs("service", at=900)], now_epoch_s=900)
    b1.consume(tok_old, req_old, now_epoch_s=910)
    assert store_file.is_file()
    assert stat.S_IMODE(store_file.stat().st_mode) == 0o600

    # Concurrent race on a fresh operational token at now=1000 (tok_old expired at 960 -> must be pruned!)
    req_live = ig.AdmissionRequest(
        capability="OPERATIONAL",
        provider="ollama",
        endpoint="http://127.0.0.1:11434",
        model=MODEL,
        digest=DIGEST,
        task_family="code",
        max_tokens=128,
        max_wall_s=30,
    )
    tok_live = b1.issue(req_live, _operational_obs(at=1000), now_epoch_s=1000)
    barrier = threading.Barrier(8)

    def _contend(_idx: int) -> str:
        barrier.wait()
        try:
            b1.consume(tok_live, req_live, now_epoch_s=1000)
            return "CONSUMED"
        except ig.AdmissionError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_contend, range(8)))
    assert outcomes.count("CONSUMED") == 1
    assert outcomes.count("TOKEN_REPLAYED") == 7

    persisted = json.loads(store_file.read_text(encoding="utf-8"))
    assert persisted["schema"] == ig.CONSUMED_TOKENS_SCHEMA
    assert tok_old.token_id not in persisted["tokens"]  # expired token cleanly pruned
    assert tok_live.token_id in persisted["tokens"]
    assert len(persisted["tokens"][tok_live.token_id]["digest"]) == 64

    # Simulate process restart: brand-new broker instance with empty in-memory _used set
    b2 = ig.local_broker(SECRET, max_tokens=2048, max_wall_s=120, token_ttl_s=60)
    assert len(b2._used) == 0
    with pytest.raises(ig.AdmissionError) as exc_ver:
        b2.verify(tok_live, req_live, now_epoch_s=1010)
    assert exc_ver.value.code == "TOKEN_REPLAYED"
    with pytest.raises(ig.AdmissionError) as exc_con:
        b2.consume(tok_live, req_live, now_epoch_s=1010)
    assert exc_con.value.code == "TOKEN_REPLAYED"

    # Corrupt persisted token file -> fail closed
    store_file.write_text("{corrupt-json", encoding="utf-8")
    os.chmod(store_file, 0o600)
    tok_after = b2.issue(req_live, _operational_obs(at=1015), now_epoch_s=1015)
    with pytest.raises(ig.AdmissionError) as exc_corrupt:
        b2.consume(tok_after, req_live, now_epoch_s=1015)
    assert exc_corrupt.value.code == "CORRUPT_TOKEN_STORE"


def test_p0b_local_ollama_transport_loopback_redirect_proxy_budget_and_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "home"))
    # Poison ambient HTTP/HTTPS proxy to prove ProxyHandler({}) prevents proxy hijacking on loopback
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    broker = ig.local_broker(SECRET, max_tokens=2048, max_wall_s=120, token_ttl_s=60)
    gateway = ig.InferenceGateway(broker)

    for bad_ep in (
        "http://10.0.0.5:11434",
        "https://evil.example:11434",
        "http://user:secret@127.0.0.1:11434",
        "ftp://127.0.0.1:11434",
    ):
        with pytest.raises(ig.AdmissionError) as exc_ep:
            ig.LocalOllamaTransport(broker, gateway, endpoint=bad_ep)
        assert exc_ep.value.code == "EGRESS_DENIED"

    seen_payloads: List[Dict[str, Any]] = []
    mode = {"redirect": True}

    def _handle(h: BaseHTTPRequestHandler, method: str, raw: bytes) -> None:
        if mode["redirect"]:
            h.send_response(302)
            h.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        payload = json.loads(raw.decode("utf-8"))
        seen_payloads.append(payload)
        resp = {
            "model": MODEL,
            "done": True,
            "eval_count": 12,
            "prompt_eval_count": 18,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "calc.py"}}}
                ],
            },
        }
        body = json.dumps(resp).encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv, endpoint = _start_loopback_ollama_stub(_handle)
    try:
        transport = ig.LocalOllamaTransport(broker, gateway, endpoint=endpoint)
        now = int(time.time())
        obs = _operational_obs(at=now)

        # 1. 302 redirect on loopback is blocked fail-closed with EGRESS_DENIED
        redir_out = transport.chat(
            model=MODEL,
            digest=DIGEST,
            messages=[{"role": "user", "content": "ping"}],
            observations=obs,
            capability="OPERATIONAL",
            max_tokens=96,
            timeout_s=10,
            now_epoch_s=now,
        )
        assert redir_out["ok"] is False
        assert "EGRESS_DENIED" in redir_out["error"]
        assert "HTTP redirect refused" in redir_out["error"]

        # 2. Valid loopback chat forwards max_tokens (num_predict) and tools, returning tool_calls
        mode["redirect"] = False
        tool_spec = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a workspace file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ]
        ok_out = transport.chat(
            model=MODEL,
            digest=DIGEST,
            messages=[{"role": "user", "content": "read calc.py"}],
            observations=obs,
            capability="OPERATIONAL",
            max_tokens=96,
            timeout_s=10,
            tools=tool_spec,
            now_epoch_s=now,
        )
        assert ok_out["ok"] is True, ok_out
        assert seen_payloads[-1]["options"]["num_predict"] == 96
        assert seen_payloads[-1]["tools"] == tool_spec
        assert ok_out["result"]["tool_calls"][0]["function"]["name"] == "read_file"
        assert ok_out["admission"]["token_id"].startswith("adm-")
    finally:
        srv.shutdown()
        srv.server_close()


def test_p0b_stream_chat_single_token_wall_budget_and_model_identity_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    osiris_home = tmp_path / "home"
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))
    broker = ig.local_broker(SECRET, max_tokens=2048, max_wall_s=120, token_ttl_s=60)
    gateway = ig.InferenceGateway(broker)
    scenario = {"kind": "ok"}

    def _handle(h: BaseHTTPRequestHandler, _method: str, _raw: bytes) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "application/x-ndjson")
        h.end_headers()
        if scenario["kind"] == "ok":
            lines = [
                {"model": MODEL, "message": {"content": "governed "}, "done": False},
                {"model": MODEL, "message": {"content": "stream"}, "done": False},
                {"model": MODEL, "message": {"content": ""}, "done": True, "done_reason": "stop", "eval_count": 2},
            ]
            for item in lines:
                h.wfile.write((json.dumps(item) + "\n").encode("utf-8"))
                h.wfile.flush()
        elif scenario["kind"] == "mismatch":
            h.wfile.write((json.dumps({"model": MODEL, "message": {"content": "ok "}, "done": False}) + "\n").encode())
            h.wfile.flush()
            h.wfile.write(
                (json.dumps({"model": "spoofed:7b", "message": {"content": "bad"}, "done": False}) + "\n").encode()
            )
            h.wfile.flush()
        elif scenario["kind"] == "missing_model":
            h.wfile.write((json.dumps({"message": {"content": "anonymous"}, "done": True}) + "\n").encode())
            h.wfile.flush()
        elif scenario["kind"] == "slow":
            h.wfile.write((json.dumps({"model": MODEL, "message": {"content": "tick "}, "done": False}) + "\n").encode())
            h.wfile.flush()
            time.sleep(1.35)
            try:
                h.wfile.write((json.dumps({"model": MODEL, "message": {"content": "late"}, "done": True}) + "\n").encode())
                h.wfile.flush()
            except OSError:
                pass

    srv, endpoint = _start_loopback_ollama_stub(_handle)
    try:
        transport = ig.LocalOllamaTransport(broker, gateway, endpoint=endpoint)
        now = int(time.time())
        obs = _operational_obs(at=now)

        # 1. Valid stream consumes 1 token and verifies model identity on every chunk
        stream = transport.stream_chat(
            model=MODEL,
            digest=DIGEST,
            messages=[{"role": "user", "content": "hello"}],
            observations=obs,
            capability="OPERATIONAL",
            max_tokens=32,
            timeout_s=10,
            now_epoch_s=now,
        )
        chunks = list(stream)
        assert "".join(c.text for c in chunks) == "governed stream"
        assert stream.last_done is not None and stream.last_done["done_reason"] == "stop"
        consumed_data = json.loads((osiris_home / "run" / "consumed_admission_tokens.json").read_text(encoding="utf-8"))
        assert stream.admission["token_id"] in consumed_data["tokens"]

        # 2. Mid-stream model identity mismatch -> MODEL_IDENTITY_UNVERIFIED
        scenario["kind"] = "mismatch"
        with pytest.raises(ig.AdmissionError) as exc_id:
            list(
                transport.stream_chat(
                    model=MODEL,
                    digest=DIGEST,
                    messages=[{"role": "user", "content": "hello"}],
                    observations=obs,
                    capability="OPERATIONAL",
                    max_tokens=32,
                    timeout_s=10,
                    now_epoch_s=now,
                )
            )
        assert exc_id.value.code == "MODEL_IDENTITY_UNVERIFIED"

        # 3. Omitted model field in live NDJSON chunk -> MODEL_IDENTITY_UNVERIFIED
        scenario["kind"] = "missing_model"
        with pytest.raises(ig.AdmissionError) as exc_missing:
            list(
                transport.stream_chat(
                    model=MODEL,
                    digest=DIGEST,
                    messages=[{"role": "user", "content": "hello"}],
                    observations=obs,
                    capability="OPERATIONAL",
                    max_tokens=32,
                    timeout_s=10,
                    now_epoch_s=now,
                )
            )
        assert exc_missing.value.code == "MODEL_IDENTITY_UNVERIFIED"

        # 4. Wall-clock budget enforced across stream iteration -> WALL_BUDGET_EXCEEDED
        scenario["kind"] = "slow"
        with pytest.raises(ig.AdmissionError) as exc_wall:
            list(
                transport.stream_chat(
                    model=MODEL,
                    digest=DIGEST,
                    messages=[{"role": "user", "content": "hello"}],
                    observations=obs,
                    capability="OPERATIONAL",
                    max_tokens=32,
                    timeout_s=1,
                    now_epoch_s=now,
                )
            )
        assert exc_wall.value.code == "WALL_BUDGET_EXCEEDED"
    finally:
        srv.shutdown()
        srv.server_close()


# ── P0-A: Router admission, migrated direct callers, no silent substitution or mock fallback ──


def test_p0a_router_and_migrated_callers_mint_admission_tokens_and_refuse_substitution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    osiris_home = tmp_path / "home"
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))

    def _handle(h: BaseHTTPRequestHandler, method: str, raw: bytes) -> None:
        if method == "GET" and h.path == "/api/tags":
            body = json.dumps(
                {
                    "models": [
                        {"name": MODEL, "digest": DIGEST, "capabilities": ["completion", "tools"]},
                        {"name": CRITIC_MODEL, "digest": CRITIC_DIGEST, "capabilities": ["completion"]},
                    ]
                }
            ).encode("utf-8")
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return
        if method == "GET" and h.path == "/api/ps":
            body = json.dumps({"models": []}).encode("utf-8")
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return
        payload = json.loads(raw.decode("utf-8"))
        req_model = payload["model"]
        if payload.get("stream"):
            h.send_response(200)
            h.send_header("Content-Type", "application/x-ndjson")
            h.end_headers()
            h.wfile.write((json.dumps({"model": req_model, "message": {"content": "mentor-ok"}, "done": False}) + "\n").encode())
            h.wfile.write((json.dumps({"model": req_model, "message": {"content": ""}, "done": True, "done_reason": "stop"}) + "\n").encode())
            h.wfile.flush()
            return
        if req_model == CRITIC_MODEL:
            reply_text = '{"verdict": "APPROVE", "reasons": ["minimal governed change"]}'
        else:
            reply_text = 'OPENQASM 2.0;\ninclude "qelib1.inc";\nqreg q[2];\ncreg c[2];\nh q[0];\ncx q[0], q[1];\nmeasure q[0] -> c[0];\n'
        body = json.dumps(
            {
                "model": req_model,
                "done": True,
                "eval_count": 10,
                "prompt_eval_count": 10,
                "message": {"role": "assistant", "content": reply_text},
            }
        ).encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv, endpoint = _start_loopback_ollama_stub(_handle)
    try:
        monkeypatch.setenv("OLLAMA_HOST", endpoint)
        now = int(time.time())

        # 1. model_router.route default production _call_ollama mints & consumes an OPERATIONAL token
        text, rec = mr.route(
            "AURA",
            "You are AURA.",
            "Propose a read-only check.",
            routes={"AURA": [f"ollama:{MODEL}"]},
            eligibility={
                "observations": [o.to_dict() for o in _operational_obs(at=now)],
                "now_epoch_s": now,
                "required_state": "BENCHMARKED",
                "task_family": "code",
            },
        )
        assert "OPENQASM" in text
        assert rec["admission"]["capability"] == "OPERATIONAL"
        assert rec["admission"]["token_id"].startswith("adm-")

        # 2. mobile_cli_worker.call_local_ollama refuses silent substitution and non-loopback URLs
        ok_non_lb, msg_non_lb, _ = mobile_cli_worker.call_local_ollama(
            "refine draft", system_prompt="sys", model=MODEL, ollama_url="http://192.168.1.9:11434"
        )
        assert ok_non_lb is False and "EGRESS_DENIED" in msg_non_lb

        ok_missing, msg_missing, chosen_missing = mobile_cli_worker.call_local_ollama(
            "refine draft", system_prompt="sys", model="qwen2.5-coder:7b", ollama_url=endpoint
        )
        assert ok_missing is False
        assert chosen_missing == "qwen2.5-coder:7b"
        assert "MODEL_NOT_INSTALLED" in msg_missing and "no other model was substituted" in msg_missing

        ok_live, text_live, chosen_live = mobile_cli_worker.call_local_ollama(
            "refine draft", system_prompt="sys", model=MODEL, ollama_url=endpoint
        )
        assert ok_live is True and chosen_live == MODEL and "OPENQASM" in text_live

        # 3. CodeAgent._ollama_chat, code_critic.ollama_critic_chat, OllamaMentor.stream, quantinuum_gate._try_ollama_propose
        ws = tmp_path / "ws"
        ws.mkdir()
        agent = CodeAgent(root=str(ws), model=MODEL, out=lambda _: None)
        agent.resolved_digest = DIGEST
        ca_out = agent._ollama_chat([{"role": "user", "content": "hi"}], [], MODEL)
        assert "error" not in ca_out and "OPENQASM" in ca_out["content"]

        cc_out = code_critic.ollama_critic_chat(
            [{"role": "user", "content": "review"}], [], CRITIC_MODEL, digest=CRITIC_DIGEST
        )
        assert "error" not in cc_out and "APPROVE" in cc_out["content"]

        mentor = living.OllamaMentor(base=endpoint, model=MODEL)
        assert "".join(mentor.stream([{"role": "user", "content": "hi"}])) == "mentor-ok"

        # Verify quantinuum_gate._try_ollama_propose also routes through governed admission
        with pytest.MonkeyPatch.context() as mp:
            orig_chat = mr.admitted_ollama_chat
            mp.setattr(
                mr,
                "admitted_ollama_chat",
                lambda **kw: orig_chat(**{**kw, "endpoint": endpoint}),
            )
            qasm_prop = quantinuum_gate._try_ollama_propose("Bell pair with mid-circuit measure", MODEL)
        assert qasm_prop is not None and qasm_prop.startswith("OPENQASM 2.0;")

        # Verify tokens were durably persisted across all governed calls
        consumed = json.loads((osiris_home / "run" / "consumed_admission_tokens.json").read_text(encoding="utf-8"))
        assert len(consumed["tokens"]) >= 6

        # 4. providers.registry.get_active_provider refuses silent mock fallback when live is required
        provider_registry.reset_active_provider()
        monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")
        monkeypatch.setenv("OSIRIS_GEMMA_MOCK", "0")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="refusing silent mock fallback"):
            provider_registry.get_active_provider()
        with pytest.raises(RuntimeError, match="refusing silent mock fallback"):
            provider_registry.get_active_provider("gemma")
        monkeypatch.setenv("OSIRIS_MODEL_PROVIDER", "unknown_provider_xyz")
        with pytest.raises(ValueError, match="Unknown OSIRIS_MODEL_PROVIDER"):
            provider_registry.get_active_provider()
        monkeypatch.delenv("OSIRIS_MODEL_PROVIDER", raising=False)
        provider_registry.reset_active_provider()
    finally:
        srv.shutdown()
        srv.server_close()


def test_p0a_p0c_editor_assist_and_ide_api_eligibility_and_fenced_1_1_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    osiris_home = tmp_path / "osiris_home"
    osiris_home.mkdir()
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))
    routes_file = tmp_path / "routes.json"
    routes_file.write_text(
        json.dumps(
            {
                "EDITOR": [f"ollama:{MODEL}"],
                "AURA": [f"ollama:{MODEL}"],
                "AIDEN": [f"ollama:{MODEL}"],
                "IRIS": [f"ollama:{MODEL}"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OSIRIS_MODEL_ROUTES", str(routes_file))

    # 1. When Ollama is unreachable (127.0.0.1:9), editor_assist.assist and ide_api.agent_task fail closed cleanly (no TypeError!)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")
    bell = "organism B { gene g() on a, b { helix a; bond a, b; cleave a -> x; } genome { g() @ [0, 1]; } }"
    unavail_assist = editor_assist.assist(
        {"action": "explain_selection", "source": bell, "selection": "helix a;"}
    )
    assert unavail_assist["status"] == "UNAVAILABLE"
    assert unavail_assist["applied"] is False
    assert unavail_assist["route"]["status"] in ("MODEL_UNAVAILABLE", "NO_ELIGIBLE_MODEL")

    workdir = tmp_path / "repo"
    workdir.mkdir()
    (workdir / "seed.txt").write_text("alpha\n", encoding="utf-8")

    backend = ide_api.Backend(
        gateway_factory=lambda: None,
        slice_receipts=str(tmp_path / "slice.jsonl"),
        examples_dir="",
        task_workdir=str(workdir),
    )
    failed_council = backend.agent_task({"objective": "Inspect seed.txt before patching"})
    assert failed_council["decision"] == "FAILED"
    assert failed_council["authority"]["executed"] is False
    assert failed_council["failed_routes"]["AURA"]["status"] in ("MODEL_UNAVAILABLE", "NO_ELIGIBLE_MODEL")

    # 2. Bring up loopback Ollama stub; without inference readiness observation, still fails closed with NO_ELIGIBLE_MODEL!
    def _handle(h: BaseHTTPRequestHandler, method: str, raw: bytes) -> None:
        if method == "GET" and h.path == "/api/tags":
            body = json.dumps({"models": [{"name": MODEL, "digest": DIGEST}]}).encode("utf-8")
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return
        if method == "GET" and h.path == "/api/ps":
            body = json.dumps({"models": []}).encode("utf-8")
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return
        payload = json.loads(raw.decode("utf-8"))
        sys_text = " ".join(m.get("content", "") for m in payload.get("messages", []) if m.get("role") == "system")
        if "AIDEN" in sys_text:
            content = "Proposal is properly scoped and read-only.\nVERDICT: PROCEED"
        elif "IRIS" in sys_text:
            content = "Objective: inspect seed.txt. AURA proposes cat check. AIDEN concurs. Next: operator review."
        else:
            content = "1. Read seed.txt to confirm baseline contents. Risk: none."
        body = json.dumps(
            {"model": MODEL, "done": True, "eval_count": 14, "prompt_eval_count": 20, "message": {"content": content}}
        ).encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv, endpoint = _start_loopback_ollama_stub(_handle)
    try:
        monkeypatch.setenv("OLLAMA_HOST", endpoint)
        ineligible_council = backend.agent_task({"objective": "Inspect seed.txt before patching"})
        assert ineligible_council["decision"] == "FAILED"
        assert ineligible_council["failed_routes"]["AURA"]["status"] == "NO_ELIGIBLE_MODEL"

        # 3. Record governed operational observations in $OSIRIS_HOME/model_observations.json -> both assist and agent_task succeed!
        now = int(time.time())
        (osiris_home / "model_observations.json").write_text(
            json.dumps({"observations": [o.to_dict() for o in _operational_obs(at=now)]}),
            encoding="utf-8",
        )
        ok_assist = editor_assist.assist(
            {"action": "explain_selection", "source": bell, "selection": "helix a;"}
        )
        assert ok_assist["status"] == "ANSWERED"
        assert ok_assist["route"]["resolved_model"] == MODEL
        assert ok_assist["route"]["admission"]["token_id"].startswith("adm-")

        ok_council = backend.agent_task({"objective": "Inspect seed.txt before patching"})
        assert ok_council["decision"] == "PENDING_HUMAN_APPROVAL"
        assert ok_council["aiden_verdict"] == "PROCEED"
        assert len(ok_council["agents"]) == 3
        assert all(a["route"]["admission"]["token_id"].startswith("adm-") for a in ok_council["agents"])

        # 4. POST /api/v1/tasks/node/run over HTTP acquires real LeaseStore lease & emits fenced 1.1 receipts
        httpd, tok = ide_api.serve(backend, port=0)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            port = httpd.server_address[1]

            def _api(method: str, path: str, body_obj: Any = None) -> Tuple[int, Dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                hdrs = {"Host": f"127.0.0.1:{port}", "X-OSIRIS-Token": tok}
                raw_b = None
                if body_obj is not None:
                    raw_b = json.dumps(body_obj).encode("utf-8")
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=raw_b, headers=hdrs)
                resp = conn.getresponse()
                parsed = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, parsed

            st, created = _api(
                "POST",
                "/api/v1/tasks/graph",
                {
                    "objective": "Fenced IDE API write + verify",
                    "origin": "human",
                    "nodes": [
                        {
                            "node_id": "write-1",
                            "kind": "write_file",
                            "target_path": "fenced.txt",
                            "content": "fenced-by-lease-store\n",
                            "acceptance_criteria": ["file_exists:fenced.txt"],
                        }
                    ],
                },
            )
            assert st == 200
            gid = created["graph"]["graph_id"]
            digest_w1 = created["graph"]["nodes"][0]["action_digest"]
            st, _ = _api(
                "POST",
                "/api/v1/tasks/node/approve",
                {"graph_id": gid, "node_id": "write-1", "action_digest": digest_w1, "session_id": "sess-p0"},
            )
            assert st == 200
            st, ran = _api("POST", "/api/v1/tasks/node/run", {"graph_id": gid, "node_id": "write-1"})
            assert st == 200 and ran["node"]["state"] == "VERIFIED"
            assert (workdir / "fenced.txt").read_text(encoding="utf-8") == "fenced-by-lease-store\n"

            st, events = _api("GET", "/api/v1/tasks/events")
            assert st == 200 and events["chain_valid"] is True
            v11_rows = [
                r for r in events["rows"]
                if r["body"]["task"]["graph_id"] == gid and r["body"]["receipt_version"] == "1.1"
            ]
            assert [r["body"]["lease"]["disposition"] for r in v11_rows] == [
                "EXECUTING",
                "VERIFYING",
                "VERIFIED",
            ]
            assert all(r["body"]["lease"]["fencing_token"] == 1 for r in v11_rows)
        finally:
            httpd.shutdown()
            httpd.server_close()
    finally:
        srv.shutdown()
        srv.server_close()


# ── P0-C: Atomic FencedFileWriter, mid-flight lease expiration -> FencingViolation/UNKNOWN, receipt downgrade defense ──


def test_p0c_atomic_fenced_write_midflight_lease_loss_receipt_downgrade_and_work_packages(
    tmp_path: Path,
) -> None:
    # 1. Historical v1.0 golden SHA-256 preserved byte-for-byte + downgrade & bad-version rejection
    v10 = build_transition_body(
        graph_id="graph-0123456789ab",
        node_id="node-1",
        state_before="AUTHORIZED",
        state_after="EXECUTING",
        actor_role="orchestrator",
        actor_origin="system",
        action_digest="a" * 64,
        reason="fixture",
        evidence_class="COMPUTED",
        hardware=False,
        recorded_ms=1700000000000,
        receipt_id="trcpt-0000000000000000",
    )
    assert hashlib.sha256(canon(v10).encode("utf-8")).hexdigest() == GOLDEN_V1_0_SHA256
    with pytest.raises(ValueError, match="unsupported receipt_version"):
        build_transition_body(
            graph_id="graph-0123456789ab",
            node_id="node-1",
            state_before=None,
            state_after="DRAFT",
            actor_role="orchestrator",
            actor_origin="system",
            action_digest="a" * 64,
            reason="bad",
            receipt_version="2.0",
        )
    ledger = TaskReceiptLedger(tmp_path / "downgrade.jsonl")
    v11 = build_transition_body(
        graph_id="graph-0123456789ab",
        node_id="node-1",
        state_before="AUTHORIZED",
        state_after="EXECUTING",
        actor_role="orchestrator",
        actor_origin="system",
        action_digest="a" * 64,
        reason="leased",
        lease={
            "lease_id": "lease-1",
            "fencing_token": 1,
            "execution_epoch": 1000,
            "grant_digest": "b" * 64,
            "input_manifest_sha256": "c" * 64,
            "artifact_sha256": None,
            "disposition": "EXECUTING",
        },
    )
    ledger.append(v11)
    with pytest.raises(ValueError, match="downgrade 1.1 -> 1.0"):
        ledger.append(v10)

    # 2. Atomic FencedFileWriter blocks stale worker mid-flight BEFORE disk mutation
    workdir = tmp_path / "ws"
    workdir.mkdir()
    target_file = workdir / "critical.py"
    target_file.write_text("ORIGINAL = True\n", encoding="utf-8")

    eng = TaskGraphEngine(
        graphs_dir=tmp_path / "graphs",
        receipts_path=tmp_path / "task_receipts.jsonl",
        exec_journal_path=tmp_path / "exec_journal.jsonl",
        artifacts_dir=tmp_path / "artifacts",
        default_workdir=str(workdir),
    )
    store = LeaseStore(tmp_path / "lease_home")

    g_write = eng.create_graph(
        objective="Fenced write race",
        origin="human",
        nodes=[
            {
                "node_id": "w1",
                "kind": "write_file",
                "target_path": "critical.py",
                "content": "OVERWRITTEN_BY_STALE_WORKER = True\n",
                "acceptance_criteria": ["file_exists:critical.py"],
            }
        ],
    )
    gid_w = g_write["graph"]["graph_id"]
    eng.approve_node(
        gid_w,
        "w1",
        action_digest=g_write["graph"]["nodes"][0]["action_digest"],
        actor_origin="human",
        session_id="sess-1",
    )
    l_write = store.acquire(
        task_id=f"{gid_w}:w1",
        worker_id="worker-1",
        agent_id="agent-1",
        node="beta",
        substrate="wsl2",
        source_revision=REV,
        policy_sha256=g_write["graph"]["nodes"][0]["policy_sha256"],
        grant_digest="b" * 64,
        intent_digest=g_write["graph"]["nodes"][0]["action_digest"],
        worktree=str(workdir),
        ttl_s=300,
        now_epoch_s=1000,
    )["record"]

    def _steal_lease_before_write(_path: Path) -> None:
        store.transfer(
            l_write["lease_id"], new_token=2, worker_id="worker-2", agent_id="agent-2", now_epoch_s=1001
        )

    with pytest.raises(FencingViolation) as exc_fw:
        eng.execute_node(
            gid_w,
            "w1",
            lease_store=store,
            lease_id=l_write["lease_id"],
            fencing_token=1,
            now_epoch_s=1000,
            pre_write_hook=_steal_lease_before_write,
        )
    assert isinstance(exc_fw.value, LeaseError)
    assert exc_fw.value.code == "STALE_FENCING_TOKEN"
    assert exc_fw.value.disposition == "UNKNOWN"
    # File on disk MUST remain untouched!
    assert target_file.read_text(encoding="utf-8") == "ORIGINAL = True\n"
    assert eng.get_graph(gid_w)["graph"]["nodes"][0]["state"] == "UNKNOWN"

    # 3. Mid-flight lease expiration during run_command -> FencingViolation / UNKNOWN + LeaseStore RECONCILING + downstream blocked
    g_cmd = eng.create_graph(
        objective="Mid-flight lease expiry during command",
        origin="human",
        nodes=[
            {
                "node_id": "cmd-1",
                "kind": "run_command",
                "argv": [sys.executable, "-c", "import time; time.sleep(1.2); print('done')"],
                "acceptance_criteria": ["exit_code_zero"],
            },
            {
                "node_id": "cmd-2",
                "kind": "run_command",
                "argv": ["ls"],
                "depends_on": ["cmd-1"],
                "acceptance_criteria": ["exit_code_zero"],
            },
        ],
    )
    gid_c = g_cmd["graph"]["graph_id"]
    eng.approve_node(
        gid_c,
        "cmd-1",
        action_digest=g_cmd["graph"]["nodes"][0]["action_digest"],
        actor_origin="human",
        session_id="sess-2",
    )
    now_real = int(time.time())
    l_cmd = store.acquire(
        task_id=f"{gid_c}:cmd-1",
        worker_id="worker-short-ttl",
        agent_id="agent-1",
        node="beta",
        substrate="wsl2",
        source_revision=REV,
        policy_sha256=g_cmd["graph"]["nodes"][0]["policy_sha256"],
        grant_digest="b" * 64,
        intent_digest=g_cmd["graph"]["nodes"][0]["action_digest"],
        worktree=str(workdir),
        ttl_s=1,
        now_epoch_s=now_real,
    )["record"]

    with pytest.raises(FencingViolation) as exc_exp:
        eng.execute_node(
            gid_c,
            "cmd-1",
            lease_store=store,
            lease_id=l_cmd["lease_id"],
            fencing_token=l_cmd["fencing_token"],
        )
    assert exc_exp.value.code == "LEASE_EXPIRED"
    assert exc_exp.value.disposition == "UNKNOWN"
    node_c1 = eng.get_graph(gid_c)["graph"]["nodes"][0]
    assert node_c1["state"] == "UNKNOWN"
    assert store.get(l_cmd["lease_id"]).state == "RECONCILING"
    c1_rows = [r for r in eng.receipts.rows(graph_id=gid_c) if r["body"]["task"]["node_id"] == "cmd-1"]
    assert c1_rows[-1]["body"]["receipt_version"] == "1.1"
    assert c1_rows[-1]["body"]["lease"]["disposition"] == "UNKNOWN"
    with pytest.raises(TaskGraphError) as exc_dep:
        eng.execute_node(gid_c, "cmd-2")
    assert exc_dep.value.code == "DEPENDENCY_NOT_VERIFIED"

    # 4. WorkPackageRegistry records LeaseStore fencing tokens and refuses automatic resume on UNKNOWN
    wp_reg = WorkPackageRegistry(
        TaskCoordinator(osiris_home=tmp_path / "wp_home"),
        exec_journal=ExecJournal(tmp_path / "wp_exec.jsonl"),
        artifacts_dir=tmp_path / "wp_artifacts",
    )
    wp_reg.ensure(
        "WP-P0",
        wp_id="WP-P0",
        owner_role="repo_engineer",
        description="Fenced work package",
        allowed_write_paths=["critical.py"],
        repository="osiris-cli",
    )
    wp_reg.update("WP-P0", status="IN_PROGRESS")
    wp_ok = wp_reg.run_and_record(
        "WP-P0",
        "check",
        ["git", "--version"],
        cwd=workdir,
        acceptance="exit 0",
        origin="human",
        confirm=lambda *_a, **_k: True,
    )
    assert wp_ok["status"] == "PASSED"
    assert wp_ok["lease"]["fencing_token"] == 1
    assert wp_ok["lease"]["state"] == "RELEASED"

    # Explicit lease lost mid-flight during WorkPackageRegistry.run_and_record -> UNKNOWN, non-retryable
    now_wp = int(time.time())
    wp_lease = wp_reg.lease_store.acquire(
        task_id="wp:WP-P0:sleep_op",
        worker_id="wp-w1",
        agent_id="agent-1",
        node="beta",
        substrate="wsl2",
        source_revision="UNKNOWN",
        policy_sha256="a" * 64,
        grant_digest="b" * 64,
        intent_digest="c" * 64,
        worktree=str(workdir),
        ttl_s=1,
        now_epoch_s=now_wp,
    )["record"]
    wp_lost = wp_reg.run_and_record(
        "WP-P0",
        "sleep_op",
        [sys.executable, "-c", "import time; time.sleep(1.2)"],
        cwd=workdir,
        acceptance="exit 0",
        origin="human",
        confirm=lambda *_a, **_k: True,
        lease_id=wp_lease["lease_id"],
        fencing_token=wp_lease["fencing_token"],
    )
    assert wp_lost["status"] == "UNKNOWN"
    assert wp_lost["lease"]["state"] == "UNKNOWN"
    with pytest.raises(WorkPackageError, match="ended UNKNOWN; there is nothing to resume"):
        wp_reg.resume_operation("WP-P0", "sleep_op", confirm=lambda *_a, **_k: True)


# ── P0-D: End-to-end governed engineering loop on a real buggy Python snippet ──


def test_p0d_end_to_end_governed_engineering_loop_on_buggy_python_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    osiris_home = tmp_path / "osiris_home"
    osiris_home.mkdir()
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))

    repo = tmp_path / "buggy_project"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "OSIRIS Test"], check=True)

    buggy_src = (
        "def weighted_mean(values, weights):\n"
        "    if not values or len(values) != len(weights):\n"
        "        raise ValueError('mismatched inputs')\n"
        "    total_weight = sum(weights)\n"
        "    if total_weight <= 0:\n"
        "        raise ValueError('weights must sum to positive')\n"
        "    # BUG: divides by len(values) instead of total_weight\n"
        "    return sum(v * w for v, w in zip(values, weights)) / len(values)\n"
    )
    fixed_src = buggy_src.replace("/ len(values)", "/ total_weight")
    test_src = (
        "import pytest\n"
        "from stats_math import weighted_mean\n\n"
        "def test_weighted_mean_exact():\n"
        "    assert weighted_mean([10.0, 20.0], [1.0, 3.0]) == 17.5\n"
        "    with pytest.raises(ValueError):\n"
        "        weighted_mean([1.0], [0.0])\n"
    )
    (repo / "stats_math.py").write_text(buggy_src, encoding="utf-8")
    (repo / "test_stats_math.py").write_text(test_src, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "seed buggy stats_math"], check=True)
    head_rev = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()

    # Start governed local Ollama stub serving MODEL (proposer/council) and CRITIC_MODEL (independent critic)
    def _handle(h: BaseHTTPRequestHandler, method: str, raw: bytes) -> None:
        if method == "GET" and h.path == "/api/tags":
            body = json.dumps(
                {
                    "models": [
                        {"name": MODEL, "digest": DIGEST},
                        {"name": CRITIC_MODEL, "digest": CRITIC_DIGEST},
                    ]
                }
            ).encode("utf-8")
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return
        if method == "GET" and h.path == "/api/ps":
            body = json.dumps({"models": []}).encode("utf-8")
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return
        payload = json.loads(raw.decode("utf-8"))
        req_model = payload["model"]
        sys_msg = " ".join(m.get("content", "") for m in payload.get("messages", []) if m.get("role") == "system")
        if req_model == CRITIC_MODEL:
            text = '{"verdict": "APPROVE", "reasons": ["divides by total_weight without touching tests"]}'
        elif "AIDEN" in sys_msg:
            text = "Proposal fixes denominator to total_weight and verifies via pytest.\nVERDICT: PROCEED"
        elif "IRIS" in sys_msg:
            text = "Objective: fix weighted_mean denominator. AURA proposes dividing by total_weight. AIDEN approves."
        else:
            text = (
                "1. Inspect failing test_stats_math.py.\n"
                "2. Patch stats_math.py to divide by total_weight.\n"
                "3. Verify with pytest -q test_stats_math.py.\n"
                "Risk: zero-weight inputs already guarded."
            )
        body = json.dumps(
            {"model": req_model, "done": True, "eval_count": 24, "prompt_eval_count": 32, "message": {"content": text}}
        ).encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv, endpoint = _start_loopback_ollama_stub(_handle)
    try:
        monkeypatch.setenv("OLLAMA_HOST", endpoint)
        routes_file = tmp_path / "routes.json"
        routes_file.write_text(
            json.dumps(
                {
                    "AURA": [f"ollama:{MODEL}"],
                    "AIDEN": [f"ollama:{MODEL}"],
                    "IRIS": [f"ollama:{MODEL}"],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("OSIRIS_MODEL_ROUTES", str(routes_file))
        now = int(time.time())
        all_obs = _operational_obs(MODEL, DIGEST, at=now) + _operational_obs(CRITIC_MODEL, CRITIC_DIGEST, at=now)
        (osiris_home / "model_observations.json").write_text(
            json.dumps({"observations": [o.to_dict() for o in all_obs]}),
            encoding="utf-8",
        )

        eng = TaskGraphEngine(
            graphs_dir=tmp_path / "graphs",
            receipts_path=tmp_path / "task_receipts.jsonl",
            exec_journal_path=tmp_path / "exec_journal.jsonl",
            artifacts_dir=tmp_path / "artifacts",
            default_workdir=str(repo),
        )
        store = LeaseStore(osiris_home)

        # Step 1 (Inspect): Reproduce initial pytest failure via leased TaskGraph node
        inspect_g = eng.create_graph(
            objective="Reproduce weighted_mean bug",
            origin="model",
            workdir=str(repo),
            nodes=[
                {
                    "node_id": "repro-1",
                    "kind": "run_command",
                    "argv": ["pytest", "-q", "test_stats_math.py"],
                    "acceptance_criteria": ["exit_code_zero"],
                }
            ],
        )
        inspect_gid = inspect_g["graph"]["graph_id"]
        if inspect_g["graph"]["nodes"][0]["state"] == "AWAITING_APPROVAL":
            eng.approve_node(
                inspect_gid,
                "repro-1",
                action_digest=inspect_g["graph"]["nodes"][0]["action_digest"],
                actor_origin="human",
                session_id="operator-session-p0d-repro",
            )
        l_repro = store.acquire(
            task_id=f"{inspect_gid}:repro-1",
            worker_id="eng-loop-inspector",
            agent_id="osiris-engineer",
            node="beta",
            substrate="wsl2",
            source_revision=head_rev,
            policy_sha256=inspect_g["graph"]["nodes"][0]["policy_sha256"],
            grant_digest="a" * 64,
            intent_digest=inspect_g["graph"]["nodes"][0]["action_digest"],
            worktree=str(repo),
            ttl_s=120,
            now_epoch_s=now,
        )["record"]
        repro_res = eng.execute_node(
            inspect_gid,
            "repro-1",
            lease_store=store,
            lease_id=l_repro["lease_id"],
            fencing_token=l_repro["fencing_token"],
            now_epoch_s=now,
        )
        # Buggy code fails pytest -> verifier honestly records FAILED!
        assert repro_res["node"]["state"] == "FAILED"
        assert repro_res["node"]["exit_code"] != 0

        # Step 2 (Propose + Council + Deterministic/Independent Model Critic):
        elig_ctx = mr.discover_eligibility_context(task_family="code", now_epoch_s=now)
        council_res = council.run_task(
            "Fix weighted_mean denominator in stats_math.py without modifying test_stats_math.py",
            context=buggy_src,
            receipts_path=str(tmp_path / "council_receipts.jsonl"),
            claims=[],
            eligibility=elig_ctx,
        )
        assert council_res["decision"] == "PENDING_HUMAN_APPROVAL"
        assert council_res["authority"]["executed"] is False

        proposal = {
            "rel_path": "stats_math.py",
            "before_content": buggy_src,
            "content": fixed_src,
            "diff": "-    return sum(v * w for v, w in zip(values, weights)) / len(values)\n"
                    "+    return sum(v * w for v, w in zip(values, weights)) / total_weight\n",
        }
        critic_res = code_critic.critique(
            "Fix weighted_mean denominator in stats_math.py",
            [proposal],
            accept="pytest -q test_stats_math.py",
            critic_model=CRITIC_MODEL,
            author_model=MODEL,
        )
        assert critic_res["verdict"] == "PASS", critic_res
        assert critic_res["model_review"]["verdict"] == "APPROVE"

        # Step 3 (Approved Leased Fenced Patch -> Separate-Process Pytest Verification -> Verified 1.1 Receipts):
        fix_g = eng.create_graph(
            objective="Apply fenced fix to stats_math.py and verify with pytest",
            origin="model",
            workdir=str(repo),
            nodes=[
                {
                    "node_id": "patch-1",
                    "kind": "write_file",
                    "target_path": "stats_math.py",
                    "content": fixed_src,
                    "acceptance_criteria": ["file_exists:stats_math.py"],
                },
                {
                    "node_id": "verify-2",
                    "kind": "run_command",
                    "argv": ["pytest", "-q", "test_stats_math.py"],
                    "depends_on": ["patch-1"],
                    "acceptance_criteria": ["exit_code_zero", "stdout_contains:1 passed"],
                },
            ],
        )
        fix_gid = fix_g["graph"]["graph_id"]
        patch_node = fix_g["graph"]["nodes"][0]
        verify_node = fix_g["graph"]["nodes"][1]
        assert patch_node["state"] == "AWAITING_APPROVAL"

        eng.approve_node(
            fix_gid,
            "patch-1",
            action_digest=patch_node["action_digest"],
            actor_origin="human",
            session_id="operator-session-p0d",
        )
        if verify_node["state"] == "AWAITING_APPROVAL":
            eng.approve_node(
                fix_gid,
                "verify-2",
                action_digest=verify_node["action_digest"],
                actor_origin="human",
                session_id="operator-session-p0d",
            )

        l_patch = store.acquire(
            task_id=f"{fix_gid}:patch-1",
            worker_id="eng-loop-writer",
            agent_id="osiris-engineer",
            node="beta",
            substrate="wsl2",
            source_revision=head_rev,
            policy_sha256=patch_node["policy_sha256"],
            grant_digest=hashlib.sha256(b"operator-session-p0d").hexdigest(),
            intent_digest=patch_node["action_digest"],
            worktree=str(repo),
            ttl_s=120,
            now_epoch_s=now,
        )["record"]
        patch_exec = eng.execute_node(
            fix_gid,
            "patch-1",
            lease_store=store,
            lease_id=l_patch["lease_id"],
            fencing_token=l_patch["fencing_token"],
            now_epoch_s=now,
        )
        assert patch_exec["node"]["state"] == "VERIFIED"
        store.complete(
            l_patch["lease_id"],
            fencing_token=l_patch["fencing_token"],
            outcome="VERIFIED",
            evidence_sha256=patch_exec["node"]["artifact_sha256"],
            now_epoch_s=now,
        )

        l_verify = store.acquire(
            task_id=f"{fix_gid}:verify-2",
            worker_id="eng-loop-verifier",
            agent_id="osiris-engineer",
            node="beta",
            substrate="wsl2",
            source_revision=head_rev,
            policy_sha256=verify_node["policy_sha256"],
            grant_digest="e" * 64,
            intent_digest=verify_node["action_digest"],
            worktree=str(repo),
            ttl_s=120,
            now_epoch_s=now,
        )["record"]
        verify_exec = eng.execute_node(
            fix_gid,
            "verify-2",
            lease_store=store,
            lease_id=l_verify["lease_id"],
            fencing_token=l_verify["fencing_token"],
            now_epoch_s=now,
        )
        assert verify_exec["node"]["state"] == "VERIFIED"
        assert verify_exec["graph"]["status"] == "VERIFIED"
        assert (repo / "stats_math.py").read_text(encoding="utf-8") == fixed_src

        # Cross-ledger verification across task_receipts.jsonl and exec_journal.jsonl
        chains_ok, receipt_count, chain_err = eng.verify_chains()
        assert chains_ok is True and chain_err == "" and receipt_count >= 10
        fix_rows = eng.receipts.rows(graph_id=fix_gid)
        v11_verified = [
            r for r in fix_rows
            if r["body"]["receipt_version"] == "1.1"
            and r["body"]["task"]["state_after"] == "VERIFIED"
            and r["body"]["lease"]["disposition"] == "VERIFIED"
        ]
        assert {r["body"]["task"]["node_id"] for r in v11_verified} == {"patch-1", "verify-2"}
        assert all(len(r["body"]["lease"]["artifact_sha256"]) == 64 for r in v11_verified)
    finally:
        srv.shutdown()
        srv.server_close()


def test_p0d_osiris_code_cli_fenced_lease_and_midflight_loss_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify production `osiris code` CLI routing, FencedFileWriter lease enforcement,
    Python triple-quote text tool-call parsing, and mid-flight lease loss -> UNKNOWN."""
    from osiris_cli import code_agent, code_task, osiris_repl
    from osiris_cli.code_runs import RunStore
    from osiris_cli.pqc_enclave import load_or_onboard

    # 1. Python triple-quoted text tool call parses cleanly via safe ast.literal_eval fallback
    triple_text = (
        '{"name": "write_file", "arguments": {"path": "m.py", '
        '"content": """def f(x):\n    return x + 1\n"""}}'
    )
    parsed_calls = code_agent.parse_text_tool_calls(triple_text)
    assert len(parsed_calls) == 1
    assert parsed_calls[0]["function"]["name"] == "write_file"
    assert "return x + 1" in parsed_calls[0]["function"]["arguments"]["content"]

    # 2. `osiris code --list` routes through `osiris_repl.main` to `code_task.main`
    runs_dir = tmp_path / "runs"
    with pytest.raises(SystemExit) as exc_list:
        osiris_repl.main(["code", "--list", "--runs-dir", str(runs_dir)])
    assert exc_list.value.code == 0

    # 3. `code_task.run_task` acquires a LeaseStore lease, writes via FencedFileWriter,
    #    and transitions to UNKNOWN (not VERIFIED) if the lease is transferred mid-verification.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "bit_vote.py").write_text(
        "def vote(a, b, c):\n    return (a & b) | (b & c)\n",
        encoding="utf-8",
    )
    (repo / "test_bit_vote.py").write_text(
        "from bit_vote import vote\n\ndef test_vote():\n    assert vote(1, 0, 1) == 1\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    enclave_dir = tmp_path / "enclave"
    load_or_onboard(str(enclave_dir), confirm=lambda _p: True, out=lambda _m: None)

    fixed_code = "def vote(a, b, c):\n    return (a & b) | (b & c) | (a & c)\n"
    step = {"n": 0}

    def fake_chat(_messages: Any, _tools: Any, _model: Any) -> Dict[str, Any]:
        step["n"] += 1
        if step["n"] == 1:
            return {
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "write_file",
                            "arguments": {"path": "bit_vote.py", "content": fixed_code},
                        }
                    }
                ],
                "tokens": 20,
            }
        return {"content": "Patched vote()", "tool_calls": [], "tokens": 10}

    store = RunStore(str(runs_dir))
    summary_ok = code_task.run_task(
        "Fix vote(1, 0, 1) in bit_vote.py",
        root=str(repo),
        accept=f"{sys.executable} -m pytest -q test_bit_vote.py",
        approve_writes=True,
        chat=fake_chat,
        store=store,
        enclave_dir=str(enclave_dir),
        receipts=str(tmp_path / "receipts.jsonl"),
        out=lambda _m: None,
    )
    assert summary_ok["disposition"] == "VERIFIED", summary_ok
    assert summary_ok["lease"]["fencing_token"] == 1
    assert summary_ok["lease"]["disposition"] == "VERIFIED"
    assert summary_ok["applied"][0]["lease_id"] == summary_ok["lease"]["lease_id"]

    # Now reset repo to buggy HEAD state and revoke the lease mid-verification -> must end UNKNOWN!
    (repo / "bit_vote.py").write_text(
        "def vote(a, b, c):\n    return (a & b) | (b & c)\n",
        encoding="utf-8",
    )

    step["n"] = 0
    real_verify = code_task.verify_applied

    def hijack_lease_during_verify(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        res = real_verify(*args, **kwargs)
        lease_store = code_task._lease_store_for_run_store(store)
        active = [r for r in lease_store.records() if r["state"] == "ACTIVE"]
        assert len(active) == 1
        lease_store.cancel(active[0]["lease_id"], reason="simulated mid-flight lease revocation")
        return res

    monkeypatch.setattr(code_task, "verify_applied", hijack_lease_during_verify)
    summary_lost = code_task.run_task(
        "Fix vote(1, 0, 1) in bit_vote.py under mid-flight lease loss",
        root=str(repo),
        accept=f"{sys.executable} -m pytest -q test_bit_vote.py",
        approve_writes=True,
        chat=fake_chat,
        store=store,
        enclave_dir=str(enclave_dir),
        receipts=str(tmp_path / "receipts.jsonl"),
        out=lambda _m: None,
    )
    assert summary_lost["state"] == "BLOCKED"
    assert summary_lost["disposition"] == "UNKNOWN"
    assert code_task.exit_code(summary_lost) == 1

