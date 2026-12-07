#!/usr/bin/env python3
"""
OSIRIS Dual-Substrate Loopback CLI Worker (`127.0.0.1:8790`)
============================================================
Serves governed, authenticated CLI & local GPU LLM requests initiated from
Node Alpha (`org.osiris.android` NEXUS Edge AI Keyboard) over ADB reverse
tunnel `127.0.0.1:8790 -> 127.0.0.1:8790`.

Invariants:
- Binds strictly to `127.0.0.1` (refuses non-loopback hosts fail-closed).
- Screens inputs & outputs through `SYS-024` refuted-constant checks and
  `SYS-025` command allowlists (never executes arbitrary shell strings).
- Emits `VerifiedRuntimeAck`-compatible HMAC-SHA256 signatures and RFC 8785
  (`rfc8785.dumps`) canonical JSON receipt digests.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import pathlib
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover - stdlib JCS fallback
    _rfc8785 = None

from osiris_cli import edge_ipc_client

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
DEFAULT_PORT = 8790
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_WORKSPACE_ROOT = pathlib.Path(
    os.environ.get("OSIRIS_WORKSPACE_ROOT", os.path.expanduser("~/src/quantum-osiris"))
)

REFUTED_LITERALS = (
    "51.843",
    "46.979",
    "46.98 μs",
    "46.98 us",
    "2.176435e-8",
    "0.97871",
    "0.7734",
)


def assert_loopback_host(host: str) -> str:
    cleaned = host.strip()
    if cleaned not in LOOPBACK_HOSTS:
        raise ValueError(f"SYS-025 violation: refusing non-loopback bind host '{cleaned}'")
    return cleaned


def contains_refuted_claim(text: str) -> Optional[str]:
    lowered = text.lower()
    for token in REFUTED_LITERALS:
        if token.lower() in lowered:
            return token
    return None


def compute_runtime_ack_signature(
    hmac_key: bytes,
    execution_id: str,
    task_id: str,
    intent_digest_sha256: str,
    runtime_node_id: str,
    transport: str,
    ack_timestamp_ms: int,
) -> str:
    preimage = (
        f"{execution_id}|{task_id}|{intent_digest_sha256}|"
        f"{runtime_node_id}|{transport}|{ack_timestamp_ms}"
    ).encode("utf-8")
    return hmac.new(hmac_key, preimage, hashlib.sha256).hexdigest()


def compute_jcs_receipt_sha256(receipt_body: Dict[str, Any]) -> str:
    if _rfc8785 is not None:
        canonical = bytes(_rfc8785.dumps(receipt_body))
    else:
        from .execution_capsule import jcs_canonicalize

        canonical = jcs_canonicalize(receipt_body).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def probe_local_ollama(ollama_url: str = DEFAULT_OLLAMA_URL, timeout: float = 2.0) -> Dict[str, Any]:
    url = f"{ollama_url.rstrip('/')}/api/tags"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
                return {"online": True, "models": models}
    except Exception as exc:
        if edge_ipc_client._can_use_wsl_curl_bridge(url):
            try:
                code, body = edge_ipc_client._wsl_curl_request("GET", url, timeout=timeout)
                if code == 200:
                    data = json.loads(body)
                    models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
                    return {"online": True, "models": models}
            except Exception:
                pass
        return {"online": False, "models": [], "error": str(exc)}
    return {"online": False, "models": []}


def call_local_ollama(
    prompt: str,
    *,
    system_prompt: str,
    model: str = "qwen2.5-coder:7b",
    ollama_url: str = DEFAULT_OLLAMA_URL,
    timeout: float = 45.0,
) -> Tuple[bool, str, str]:
    info = probe_local_ollama(ollama_url=ollama_url, timeout=2.0)
    installed = info.get("models", [])
    chosen = model
    if installed and chosen not in installed:
        coder = next((m for m in installed if "coder" in m.lower()), None)
        chosen = coder or installed[0]
    body = json.dumps(
        {
            "model": chosen,
            "system": system_prompt,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.2, "num_predict": 512},
        }
    ).encode("utf-8")
    gen_url = f"{ollama_url.rstrip('/')}/api/generate"
    req = urllib.request.Request(
        gen_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            text = str(parsed.get("response", "")).strip()
            return True, text, chosen
    except Exception as exc:
        if edge_ipc_client._can_use_wsl_curl_bridge(gen_url):
            try:
                code, resp_body = edge_ipc_client._wsl_curl_request(
                    "POST",
                    gen_url,
                    headers={"Content-Type": "application/json"},
                    data=body,
                    timeout=timeout,
                )
                if code == 200:
                    parsed = json.loads(resp_body)
                    return True, str(parsed.get("response", "")).strip(), chosen
            except Exception:
                pass
        return False, f"Ollama generation failed: {exc}", chosen


def summarize_workspace_git(workspace_root: pathlib.Path) -> str:
    repos = ("osiris-android", "osiris-edge-bridge", "osiris-cli", "osiris-governance", "quantum-ide")
    lines: List[str] = []
    for name in repos:
        repo_dir = workspace_root / name
        if not (repo_dir / ".git").exists():
            continue
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "status", "-sb"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        status_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        branch = status_lines[0].removeprefix("## ") if status_lines else "unknown"
        dirty_count = max(0, len(status_lines) - 1)
        lines.append(f"{name}: {branch} (modified={dirty_count})")
    return "\n".join(lines) if lines else "No canonical repositories located."


def execute_governed_cli_command(
    raw_command: str,
    *,
    preferred_model: str = "qwen2.5-coder:7b",
    workspace_root: pathlib.Path = DEFAULT_WORKSPACE_ROOT,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    ollama_caller: Optional[Callable[..., Tuple[bool, str, str]]] = None,
) -> Dict[str, Any]:
    text = raw_command.strip()
    if not text:
        return {
            "ok": False,
            "error": "EMPTY_COMMAND",
            "output_text": "No command or prompt provided.",
            "model_used": "deterministic-kernel",
        }

    bad_claim = contains_refuted_claim(text)
    if bad_claim:
        return {
            "ok": False,
            "error": f"SYS_024_REFUTED_CONSTANT:{bad_claim}",
            "output_text": f"Blocked by SYS-024 Claims Firewall (refuted constant '{bad_claim}').",
            "model_used": "sys024-firewall",
        }

    caller = ollama_caller or call_local_ollama
    lower = text.lower()

    if lower == "/status" or lower.startswith("/status "):
        ol = probe_local_ollama(ollama_url=ollama_url)
        alpha = edge_ipc_client.check_bridge_health(timeout=1.8)
        models_str = ", ".join(ol.get("models", [])[:4]) or "none"
        alpha_model = alpha.get("details", {}).get("active_model", "offline")
        out = (
            f"OSIRIS Dual-Substrate Status\n"
            f"• Node Beta (WSL2 RTX 5070 Ti): ONLINE | Ollama={ol.get('online')} [{models_str}]\n"
            f"• Node Alpha (Fold8 Edge :8080): {alpha.get('status')} | model={alpha_model}"
        )
        return {"ok": True, "output_text": out, "model_used": "deterministic-status"}

    if lower == "/ledger" or lower.startswith("/ledger "):
        ready = edge_ipc_client.check_ledger_readiness(timeout=2.5)
        det = ready.get("details", {})
        out = (
            f"OSIRIS Ledger Verification\n"
            f"• Alpha Edge Ledger: {ready.get('status')} | valid={ready.get('chain_valid')} "
            f"| rows={det.get('rows', 0)} | head={str(det.get('head_hash', 'n/a'))[:16]}"
        )
        return {"ok": True, "output_text": out, "model_used": "deterministic-ledger"}

    if lower in ("/diff", "/repo") or lower.startswith(("/diff ", "/repo ")):
        out = "OSIRIS Workspace Status:\n" + summarize_workspace_git(workspace_root)
        return {"ok": True, "output_text": out, "model_used": "deterministic-git"}

    if lower == "/sync" or lower.startswith("/sync "):
        pinned = edge_ipc_client.load_pinned_node_identity()
        fp = (pinned or {}).get("fingerprint_sha256", "unpinned")[:16]
        wifi_state = pathlib.Path.home() / ".osiris" / "state" / "adb_wifi_target"
        tls_ep = wifi_state.read_text(encoding="utf-8").strip() if wifi_state.exists() else "usb-primary"
        out = f"osiris.sync.v1 Ready • Alpha key={fp} • transport={tls_ep}"
        return {"ok": True, "output_text": out, "model_used": "deterministic-sync"}

    if lower.startswith(("/alpha ", "@alpha ")):
        alpha_prompt = text.split(" ", 1)[1].strip() if " " in text else "status"
        res = edge_ipc_client.send_osiris_intent(alpha_prompt, stream_stdout=False, timeout=20.0)
        if res.get("ok"):
            pieces: List[str] = []
            for ch in res.get("chunks", []):
                if isinstance(ch, dict):
                    delta = (
                        ch.get("choices", [{}])[0].get("delta", {}).get("content")
                        if ch.get("choices")
                        else ch.get("content") or ch.get("status") or ch.get("text")
                    )
                    if delta:
                        pieces.append(str(delta))
            joined = "".join(pieces).strip() or f"Alpha attested ({res.get('attestation_check')})"
            return {
                "ok": True,
                "output_text": joined.rstrip("\r\n"),
                "model_used": f"alpha-edge ({res.get('attestation_check')})",
            }
        return {
            "ok": False,
            "error": str(res.get("error", "ALPHA_BRIDGE_FAILED")),
            "output_text": f"Alpha bridge error: {res.get('error')}",
            "model_used": "alpha-edge",
        }

    if lower.startswith("/enhance"):
        draft = text[len("/enhance") :].strip() or " clarify engineering intent"
        sys_prompt = (
            "Rewrite the user's draft into a concise, unambiguous engineering prompt or code snippet. "
            "Output ONLY the improved text with no surrounding commentary, no markdown code fences unless "
            "already present, and no trailing newline."
        )
        ok, reply, used = caller(draft, system_prompt=sys_prompt, model=preferred_model, ollama_url=ollama_url)
        clean_reply = reply.rstrip("\r\n")
        if contains_refuted_claim(clean_reply):
            return {
                "ok": False,
                "error": "SYS_024_OUTPUT_BLOCKED",
                "output_text": "Model output blocked by SYS-024 Claims Firewall.",
                "model_used": used,
            }
        return {"ok": ok, "output_text": clean_reply, "model_used": used}

    prompt_body = text[len("/ask") :].strip() if lower.startswith("/ask") else text
    sys_prompt = (
        "You are OSIRIS CLI on Node Beta (RTX 5070 Ti). Respond concisely with accurate systems, "
        "Kotlin, Python, or OpenQASM 3 engineering guidance. Never cite refuted constants."
    )
    ok, reply, used = caller(prompt_body, system_prompt=sys_prompt, model=preferred_model, ollama_url=ollama_url)
    clean_reply = reply.rstrip("\r\n")
    if contains_refuted_claim(clean_reply):
        return {
            "ok": False,
            "error": "SYS_024_OUTPUT_BLOCKED",
            "output_text": "Model output blocked by SYS-024 Claims Firewall.",
            "model_used": used,
        }
    return {"ok": ok, "output_text": clean_reply, "model_used": used}


def build_worker_handler(
    *,
    workspace_root: pathlib.Path = DEFAULT_WORKSPACE_ROOT,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    ollama_caller: Optional[Callable[..., Tuple[bool, str, str]]] = None,
):
    class CliWorkerHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] == "/healthz":
                ol = probe_local_ollama(ollama_url=ollama_url, timeout=1.2)
                self._send_json(
                    200,
                    {
                        "status": "ONLINE",
                        "schema": "osiris.cli-worker.v1",
                        "node_id": "node_beta_rtx5070ti",
                        "ollama_online": ol.get("online", False),
                        "models": ol.get("models", []),
                    },
                )
                return
            self._send_json(404, {"error": "NOT_FOUND"})

        def do_POST(self) -> None:
            if self.path.split("?", 1)[0] != "/v1/cli/execute":
                self._send_json(404, {"error": "NOT_FOUND"})
                return
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 65536:
                self._send_json(413, {"ok": False, "error": "PAYLOAD_BOUNDS_EXCEEDED"})
                return
            raw_body = self.rfile.read(length)
            try:
                req = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError:
                self._send_json(400, {"ok": False, "error": "INVALID_JSON"})
                return

            task_id = str(req.get("task_id") or f"task-{uuid.uuid4().hex[:12]}")
            intent_digest = str(req.get("intent_digest_sha256") or hashlib.sha256(raw_body).hexdigest())
            command = str(req.get("command") or "")
            preferred_model = str(req.get("preferred_model") or "qwen2.5-coder:7b")
            ack_key_hex = str(req.get("ack_hmac_key_hex") or "")
            hmac_key = bytes.fromhex(ack_key_hex) if len(ack_key_hex) >= 32 else b"osiris-loopback-ack-default-key!"

            exec_id = f"exec-beta-{uuid.uuid4().hex[:12]}"
            ack_ts_ms = int(time.time() * 1000)
            responder_node = "node_beta_rtx5070ti"
            transport = "adb_reverse_loopback_8790"
            ack_sig = compute_runtime_ack_signature(
                hmac_key=hmac_key,
                execution_id=exec_id,
                task_id=task_id,
                intent_digest_sha256=intent_digest,
                runtime_node_id=responder_node,
                transport=transport,
                ack_timestamp_ms=ack_ts_ms,
            )

            result = execute_governed_cli_command(
                command,
                preferred_model=preferred_model,
                workspace_root=workspace_root,
                ollama_url=ollama_url,
                ollama_caller=ollama_caller,
            )
            output_text = str(result.get("output_text", ""))
            receipt_obj = {
                "schema": "osiris.cli-worker-receipt.v1",
                "execution_id": exec_id,
                "task_id": task_id,
                "intent_digest_sha256": intent_digest,
                "output_sha256": hashlib.sha256(output_text.encode("utf-8")).hexdigest(),
                "responder_node": responder_node,
                "execution_class": "CLASSICAL_SIMULATOR",
                "model_used": str(result.get("model_used", "deterministic")),
                "ok": bool(result.get("ok", False)),
                "timestamp_ms": ack_ts_ms,
            }
            receipt_hash = compute_jcs_receipt_sha256(receipt_obj)
            status_code = 200 if result.get("ok") else 422
            self._send_json(
                status_code,
                {
                    "ok": bool(result.get("ok", False)),
                    "error": result.get("error"),
                    "execution_id": exec_id,
                    "task_id": task_id,
                    "intent_digest_sha256": intent_digest,
                    "responder_node": responder_node,
                    "transport": transport,
                    "ack_timestamp_ms": ack_ts_ms,
                    "ack_signature_hex": ack_sig,
                    "output_text": output_text,
                    "model_used": receipt_obj["model_used"],
                    "execution_class": receipt_obj["execution_class"],
                    "receipt_jcs_sha256": receipt_hash,
                },
            )

    return CliWorkerHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    workspace_root: pathlib.Path = DEFAULT_WORKSPACE_ROOT,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    ollama_caller: Optional[Callable[..., Tuple[bool, str, str]]] = None,
) -> ThreadingHTTPServer:
    safe_host = assert_loopback_host(host)
    handler = build_worker_handler(
        workspace_root=workspace_root,
        ollama_url=ollama_url,
        ollama_caller=ollama_caller,
    )
    return ThreadingHTTPServer((safe_host, port), handler)


def main() -> int:
    parser = argparse.ArgumentParser(description="OSIRIS Loopback Mobile CLI Worker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    srv = create_server(host=args.host, port=args.port)
    print(f"[osiris-cli-worker] Listening on http://{args.host}:{args.port} (loopback-only)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
