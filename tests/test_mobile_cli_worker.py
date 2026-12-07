from __future__ import annotations

import hashlib
import hmac
import json
import threading
import urllib.error
import urllib.request

import pytest

from osiris_cli import mobile_cli_worker as worker


def test_non_loopback_bind_refused_fail_closed():
    with pytest.raises(ValueError, match="SYS-025 violation"):
        worker.create_server(host="0.0.0.0", port=0)


def test_worker_healthz_ack_signature_and_sys024_firewall(tmp_path):
    fake_hmac = b"0123456789abcdef0123456789abcdef"

    def fake_ollama(prompt: str, *, system_prompt: str, model: str = "qwen2.5-coder:7b", ollama_url: str = ""):
        return True, f"Refined: {prompt}\n", model

    srv = worker.create_server(
        host="127.0.0.1",
        port=0,
        workspace_root=tmp_path,
        ollama_url="http://127.0.0.1:9",
        ollama_caller=fake_ollama,
    )
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
            health = json.loads(resp.read().decode("utf-8"))
            assert health["status"] == "ONLINE"
            assert health["schema"] == "osiris.cli-worker.v1"

        # 1. Valid /enhance command returns signed ACK + stripped trailing newline + JCS receipt
        req_payload = {
            "task_id": "task-ime-42",
            "intent_digest_sha256": "a" * 64,
            "command": "/enhance verify syndrome circuit",
            "preferred_model": "qwen2.5-coder:7b",
            "ack_hmac_key_hex": fake_hmac.hex(),
        }
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/cli/execute",
            data=json.dumps(req_payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            out = json.loads(resp.read().decode("utf-8"))
            assert out["ok"] is True
            assert out["output_text"] == "Refined: verify syndrome circuit"
            assert not out["output_text"].endswith("\n")
            expected_preimage = (
                f"{out['execution_id']}|task-ime-42|{'a' * 64}|"
                f"{out['responder_node']}|{out['transport']}|{out['ack_timestamp_ms']}"
            ).encode("utf-8")
            expected_sig = hmac.new(fake_hmac, expected_preimage, hashlib.sha256).hexdigest()
            assert out["ack_signature_hex"] == expected_sig
            assert len(out["receipt_jcs_sha256"]) == 64

        # 2. Refuted SYS-024 constant is blocked with HTTP 422
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/cli/execute",
            data=json.dumps({"command": "set theta_lock = 51.843"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=3)
        assert exc_info.value.code == 422
    finally:
        srv.shutdown()
        srv.server_close()
