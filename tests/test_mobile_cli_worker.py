from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.request

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from osiris_cli import mobile_cli_worker as worker


def _make_client_keypair(key_id: str = "fold8-client-1"):
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode("ascii")
    return key_id, priv, {key_id: pub_b64}


def test_non_loopback_bind_refused_fail_closed():
    with pytest.raises(ValueError, match="SYS-025 violation"):
        worker.create_server(host="0.0.0.0", port=0)


def test_worker_healthz_ack_signature_and_sys024_firewall(tmp_path):
    fake_hmac = b"0123456789abcdef0123456789abcdef"
    client_id, client_priv, trusted = _make_client_keypair()

    def fake_ollama(prompt: str, *, system_prompt: str, model: str = "qwen2.5-coder:7b", ollama_url: str = ""):
        return True, f"Refined: {prompt}\n", model

    srv = worker.create_server(
        host="127.0.0.1",
        port=0,
        workspace_root=tmp_path,
        ollama_url="http://127.0.0.1:9",
        ollama_caller=fake_ollama,
        trusted_client_keys=trusted,
    )
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
            health = json.loads(resp.read().decode("utf-8"))
            assert health["status"] == "ONLINE"
            assert health["schema"] == "osiris.cli-worker.v1"

        # 1. Valid signed /enhance command returns signed ACK + stripped trailing newline + JCS receipt
        req_payload = {
            "task_id": "task-ime-42",
            "intent_digest_sha256": "a" * 64,
            "command": "/enhance verify syndrome circuit",
            "preferred_model": "qwen2.5-coder:7b",
            "ack_hmac_key_hex": fake_hmac.hex(),
        }
        raw_body = json.dumps(req_payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            **worker.sign_client_request_headers(
                client_priv,
                key_id=client_id,
                method="POST",
                route_path="/v1/cli/execute",
                raw_body=raw_body,
            ),
        }
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/cli/execute",
            data=raw_body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            out = json.loads(resp.read().decode("utf-8"))
            assert out["ok"] is True
            assert out["authenticated_client_id"] == client_id
            assert out["output_text"] == "Refined: verify syndrome circuit"
            assert not out["output_text"].endswith("\n")
            expected_preimage = (
                f"{out['execution_id']}|task-ime-42|{'a' * 64}|"
                f"{out['responder_node']}|{out['transport']}|{out['ack_timestamp_ms']}"
            ).encode("utf-8")
            expected_sig = hmac.new(fake_hmac, expected_preimage, hashlib.sha256).hexdigest()
            assert out["ack_signature_hex"] == expected_sig
            assert len(out["receipt_jcs_sha256"]) == 64

        # 2. Refuted SYS-024 constant is blocked with HTTP 422 even when client-authenticated
        bad_body = json.dumps({"command": "set theta_lock = 51.843"}).encode("utf-8")
        bad_headers = {
            "Content-Type": "application/json",
            **worker.sign_client_request_headers(
                client_priv,
                key_id=client_id,
                method="POST",
                route_path="/v1/cli/execute",
                raw_body=bad_body,
            ),
        }
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/cli/execute",
            data=bad_body,
            headers=bad_headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=3)
        assert exc_info.value.code == 422
    finally:
        srv.shutdown()
        srv.server_close()


def test_sec010_client_auth_replay_and_alpha_relay_lockout(tmp_path):
    client_id, client_priv, trusted = _make_client_keypair("fold8-trusted")
    rogue_priv = Ed25519PrivateKey.generate()

    def fake_ollama(prompt: str, *, system_prompt: str, model: str = "qwen2.5-coder:7b", ollama_url: str = ""):
        return True, f"Refined: {prompt}", model

    srv = worker.create_server(
        host="127.0.0.1",
        port=0,
        workspace_root=tmp_path,
        ollama_url="http://127.0.0.1:9",
        ollama_caller=fake_ollama,
        trusted_client_keys=trusted,
    )
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Unauthenticated POST /v1/cli/execute and /v1/enhance -> 401
        for route in ("/v1/cli/execute", "/v1/enhance"):
            unauth_req = urllib.request.Request(
                f"http://127.0.0.1:{port}{route}",
                data=json.dumps({"command": "/alpha status", "draft": "hello"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(unauth_req, timeout=3)
            assert exc_info.value.code == 401
            assert json.loads(exc_info.value.read().decode("utf-8"))["error"] == "CLIENT_AUTH_REQUIRED"

        # 2. Unpinned client key -> 403
        body = json.dumps({"command": "/status"}).encode("utf-8")
        unpinned_hdrs = {
            "Content-Type": "application/json",
            **worker.sign_client_request_headers(
                rogue_priv,
                key_id="unknown-client",
                method="POST",
                route_path="/v1/cli/execute",
                raw_body=body,
            ),
        }
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{port}/v1/cli/execute", data=body, headers=unpinned_hdrs, method="POST"),
                timeout=3,
            )
        assert exc_info.value.code == 403
        assert json.loads(exc_info.value.read().decode("utf-8"))["error"] == "CLIENT_KEY_UNPINNED"

        # 3. Tampered signature under pinned key_id -> 403
        tampered_hdrs = {
            "Content-Type": "application/json",
            **worker.sign_client_request_headers(
                rogue_priv,
                key_id=client_id,
                method="POST",
                route_path="/v1/cli/execute",
                raw_body=body,
            ),
        }
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{port}/v1/cli/execute", data=body, headers=tampered_hdrs, method="POST"),
                timeout=3,
            )
        assert exc_info.value.code == 403
        assert json.loads(exc_info.value.read().decode("utf-8"))["error"] == "CLIENT_SIGNATURE_INVALID"

        # 4. Expired timestamp -> 403
        stale_hdrs = {
            "Content-Type": "application/json",
            **worker.sign_client_request_headers(
                client_priv,
                key_id=client_id,
                method="POST",
                route_path="/v1/cli/execute",
                raw_body=body,
                timestamp_s=int(time.time()) - 900,
            ),
        }
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{port}/v1/cli/execute", data=body, headers=stale_hdrs, method="POST"),
                timeout=3,
            )
        assert exc_info.value.code == 403
        assert json.loads(exc_info.value.read().decode("utf-8"))["error"] == "CLIENT_TIMESTAMP_EXPIRED"

        # 5. Valid signed request succeeds with no hardcoded HMAC key; exact replay -> 403
        signed_hdrs = {
            "Content-Type": "application/json",
            **worker.sign_client_request_headers(
                client_priv,
                key_id=client_id,
                method="POST",
                route_path="/v1/cli/execute",
                raw_body=body,
            ),
        }
        with urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/v1/cli/execute", data=body, headers=signed_hdrs, method="POST"),
            timeout=3,
        ) as resp:
            ok_out = json.loads(resp.read().decode("utf-8"))
            assert ok_out["ok"] is True
            assert ok_out["ack_signature_hex"] is None
            assert ok_out["ack_trust_level"] == "WORKER_ED25519_ATTESTED_NO_HMAC"

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{port}/v1/cli/execute", data=body, headers=signed_hdrs, method="POST"),
                timeout=3,
            )
        assert exc_info.value.code == 403
        assert json.loads(exc_info.value.read().decode("utf-8"))["error"] == "CLIENT_REPLAY_DETECTED"

        # 6. Direct /alpha relay without client_authenticated=True refuses fail-closed
        direct_alpha = worker.execute_governed_cli_command("/alpha status", workspace_root=tmp_path)
        assert direct_alpha["ok"] is False
        assert direct_alpha["error"] == "ALPHA_RELAY_AUTH_REQUIRED"
    finally:
        srv.shutdown()
        srv.server_close()
