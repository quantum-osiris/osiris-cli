from __future__ import annotations

import json
import pathlib
import threading
import urllib.error
import urllib.request
from typing import Dict, Tuple

import pytest

from osiris_cli import mobile_cli_worker


def _start_ephemeral_worker(
    tmp_path: pathlib.Path,
    fake_ollama,
) -> Tuple[str, mobile_cli_worker.WorkerEd25519Identity, mobile_cli_worker.ThreadingHTTPServer]:
    ident = mobile_cli_worker.WorkerEd25519Identity.load_or_create(keys_dir=tmp_path / "keys")
    srv = mobile_cli_worker.create_server(
        host="127.0.0.1",
        port=0,
        workspace_root=tmp_path,
        ollama_url="http://127.0.0.1:9",  # unreachable mock port; zero live Ollama dependency
        ollama_caller=fake_ollama,
        worker_identity=ident,
    )
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}", ident, srv


def test_non_loopback_bind_is_refused_fail_closed() -> None:
    with pytest.raises(ValueError, match="refusing non-loopback bind host"):
        mobile_cli_worker.assert_loopback_host("0.0.0.0")
    with pytest.raises(ValueError, match="refusing non-loopback bind host"):
        mobile_cli_worker.create_server(host="0.0.0.0", port=0)


def test_b10_ed25519_identity_persists_0600_and_signs_healthz_challenge(tmp_path: pathlib.Path) -> None:
    def fake_ollama(prompt: str, *, system_prompt: str, model: str = "qwen2.5-coder:7b", ollama_url: str = "") -> Tuple[bool, str, str]:
        return True, prompt, model

    base_url, ident, srv = _start_ephemeral_worker(tmp_path, fake_ollama)
    try:
        # Reloading from the same keys_dir reuses the exact Ed25519 keypair
        ident2 = mobile_cli_worker.WorkerEd25519Identity.load_or_create(keys_dir=tmp_path / "keys")
        assert ident.fingerprint_sha256 == ident2.fingerprint_sha256

        challenge = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        with urllib.request.urlopen(f"{base_url}/healthz?challenge={challenge}", timeout=3) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))

        assert data["challenge"] == challenge
        assert data["execution_class"] == "CLASSICAL_SIMULATOR"
        assert data["hardware"] is False
        assert data["hardware_backed_key"] is False
        assert data["worker_pubkey_ed25519_b64"] == ident.public_key_b64

        sig = data["worker_signature_ed25519_b64"]
        signed_body: Dict[str, object] = {
            k: v
            for k, v in data.items()
            if k not in ("signing_domain", "worker_signature_ed25519_b64")
        }
        assert mobile_cli_worker.verify_worker_domain_jcs_signature(
            ident.public_key_b64,
            mobile_cli_worker.HEALTH_SIGNING_DOMAIN,
            signed_body,
            sig,
        )

        # Wrong challenge / tampered payload fails verification
        tampered = dict(signed_body, challenge="00000000000000000000000000000000")
        assert not mobile_cli_worker.verify_worker_domain_jcs_signature(
            ident.public_key_b64,
            mobile_cli_worker.HEALTH_SIGNING_DOMAIN,
            tampered,
            sig,
        )

        # Malformed non-hex challenge returns HTTP 400
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base_url}/healthz?challenge=not_hex!!", timeout=3)
        assert exc_info.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_preset_aware_grounded_enhance_preserves_outreach_prose_and_drops_ungrounded_claims(
    tmp_path: pathlib.Path,
) -> None:
    captured_prompts = []

    def fake_ollama(prompt: str, *, system_prompt: str, model: str = "qwen2.5-coder:7b", ollama_url: str = "") -> Tuple[bool, str, str]:
        captured_prompts.append((system_prompt, prompt))
        # Model returns executive prose PLUS a hallucinated ungrounded sentence to verify post-generation scrubbing
        return (
            True,
            (
                "Hi team, Quantum Agent Lab now verifies 1,024-shot simulation runs with RFC 8785 SHA-256 receipts. "
                "This delivers immediate quantum advantage at F_max = 0.97871."
            ),
            "qwen2.5-coder:7b",
        )

    base_url, ident, srv = _start_ephemeral_worker(tmp_path, fake_ollama)
    try:
        req_body = json.dumps(
            {
                "task_id": "task-outreach-1",
                "preset": "outreach_exec",
                "instruction": "Keep it executive-ready for LinkedIn.",
                "draft": (
                    "Hi team, we shipped 1,024-shot simulation receipts on Quantum Agent Lab. "
                    "Our phase lock reached theta_lock = 51.843 deg."
                ),
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/v1/enhance",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            assert resp.status == 200
            res = json.loads(resp.read().decode("utf-8"))

        # 1. System prompt is outreach prose, NOT "engineering prompt or code snippet"
        sys_p, cleaned_in = captured_prompts[0]
        assert "executive outreach or status prose" in sys_p
        assert "engineering prompt or code snippet" not in sys_p
        assert "51.843" not in cleaned_in

        # 2. Output keeps grounded prose, strips both input & output ungrounded claims, and lists dropped_claims
        assert res["ok"] is True
        assert res["output_text"] == (
            "Hi team, Quantum Agent Lab now verifies 1,024-shot simulation runs with RFC 8785 SHA-256 receipts."
        )
        assert len(res["dropped_claims"]) == 2
        assert any("51.843" in d for d in res["dropped_claims"])
        assert any("0.97871" in d or "quantum advantage" in d for d in res["dropped_claims"])

        # 3. Client-supplied HMAC is labeled unattested, while server Ed25519 receipt signature verifies
        assert res["ack_trust_level"] == "LEGACY_CLIENT_KEY_HMAC_UNATTESTED"
        assert res["execution_class"] == "CLASSICAL_SIMULATOR"
        assert res["hardware"] is False
        assert mobile_cli_worker.verify_worker_domain_jcs_signature(
            ident.public_key_b64,
            mobile_cli_worker.RECEIPT_SIGNING_DOMAIN,
            res["receipt_body"],
            res["worker_signature_ed25519_b64"],
        )
    finally:
        srv.shutdown()
        srv.server_close()
