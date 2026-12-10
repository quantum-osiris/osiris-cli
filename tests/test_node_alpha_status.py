"""P0-08: Node Alpha is UNAVAILABLE until, in this process, its transport answered and an
execution came back attested by the Alpha key pinned on this machine.

Configuration, a trust-store file, an unauthenticated /healthz "ONLINE" or a pairing from an
earlier session is never availability.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from osiris_cli import edge_ipc_client as eic
from osiris_cli import mobile_cli_worker
from osiris_cli.edge_router import OSIRISCommandRouter

RECEIPT = "ab" * 32


def _identity(key):
    raw = key.public_key().public_bytes_raw()
    return {"node_id": "node_alpha_test", "public_key_b64": base64.b64encode(raw).decode(),
            "fingerprint_sha256": hashlib.sha256(raw).hexdigest()}


def _attest(key, *, ts, response_sha256=RECEIPT, fingerprint=None):
    att = {"schema": eic.ATTESTATION_SCHEMA,
           "node_fingerprint_sha256": fingerprint or _identity(key)["fingerprint_sha256"],
           "request_sha256": hashlib.sha256(b"GET /v1/selftest/bell").hexdigest(),
           "request_timestamp": str(ts), "response_sha256": response_sha256}
    att["signature_b64"] = base64.b64encode(key.sign(eic._attestation_message(att))).decode()
    return att


class Bridge:
    """A local stand-in for the Edge Bridge: /healthz (unauthenticated) and an attested self-test."""

    def __init__(self, key, *, health=None, selftest=None):
        self.key, self.health, self.selftest = key, health, selftest
        bridge = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = {"/healthz": bridge.health, "/v1/selftest/bell": bridge.selftest}.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = json.dumps(body() if callable(body) else body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    monkeypatch.setattr(eic, "_can_use_wsl_curl_bridge", lambda url: False)
    eic.forget_session_attestations()
    yield
    eic.forget_session_attestations()


@pytest.fixture
def alpha_key():
    return ed25519.Ed25519PrivateKey.generate()


def _healthz(key):
    return {"status": "ONLINE", "node_id": "node_alpha_test",
            "node_fingerprint_sha256": _identity(key)["fingerprint_sha256"],
            "key_storage_tier": "SOFTWARE_APP_PRIVATE_FILE", "hardware_backed_key": False}


def _selftest(key, *, ts=None, parity=True, signer=None):
    return lambda: {"parity_ok": parity, "receipt_sha256": RECEIPT, "execution_class": "CLASSICAL_SIMULATOR",
                    "hardware": False, "osiris_attestation": _attest(signer or key, ts=ts or int(time.time()),
                                                                     fingerprint=_identity(key)["fingerprint_sha256"])}


@pytest.fixture
def pinned(tmp_path, alpha_key):
    ident = _identity(alpha_key)
    eic.pin_node_identity(ident, expected_fingerprint=ident["fingerprint_sha256"][:16], key_dir=tmp_path)
    return tmp_path


def test_nothing_listening_is_unavailable(tmp_path):
    st = eic.node_alpha_status(base_url="http://127.0.0.1:9", key_dir=tmp_path, timeout=0.5)
    assert st["status"] == "UNAVAILABLE" and st["transport"] == "UNREACHABLE"
    assert any("no bridge answered" in r for r in st["reasons"])
    assert any("no Node Alpha key is pinned" in r for r in st["reasons"])


def test_an_unauthenticated_healthz_online_is_not_availability(pinned, alpha_key):
    b = Bridge(alpha_key, health=_healthz(alpha_key))
    try:
        st = eic.node_alpha_status(base_url=b.url, key_dir=pinned)
    finally:
        b.close()
    assert st["transport"] == "REACHABLE" and st["responder_matches_pin"] is True
    assert st["status"] == "UNAVAILABLE" and st["authenticated_execution"] == "NOT_VERIFIED"
    assert st["key_storage_tier_claimed"] == "SOFTWARE_APP_PRIVATE_FILE" and st["hardware_backed_key_claimed"] is False
    assert "Node Alpha: UNAVAILABLE" in eic.node_alpha_line(st)


def test_node_betas_own_worker_on_the_port_is_not_node_alpha(pinned, alpha_key):
    b = Bridge(alpha_key, health={"schema": "osiris.cli-worker.v1", "status": "ONLINE",
                                  "node_id": "node_beta_rtx5070ti"})
    try:
        st = eic.node_alpha_status(base_url=b.url, key_dir=pinned)
    finally:
        b.close()
    assert st["status"] == "UNAVAILABLE" and any("Node Beta's own worker" in r for r in st["reasons"])


def test_a_bridge_holding_a_different_key_is_refused(pinned, alpha_key):
    other = ed25519.Ed25519PrivateKey.generate()
    b = Bridge(other, health=_healthz(other))
    try:
        st = eic.node_alpha_status(base_url=b.url, key_dir=pinned)
    finally:
        b.close()
    assert st["responder_matches_pin"] is False
    assert any("different key from the pinned" in r for r in st["reasons"])


def test_an_attested_self_test_makes_alpha_available_for_this_session_only(pinned, alpha_key):
    b = Bridge(alpha_key, health=_healthz(alpha_key), selftest=_selftest(alpha_key))
    try:
        res = eic.verify_execution(base_url=b.url, key_dir=pinned)
        assert res == {"verified": True, "reason": "ATTESTED", "receipt_sha256": RECEIPT,
                       "execution_class": "CLASSICAL_SIMULATOR", "hardware": False}
        st = eic.node_alpha_status(base_url=b.url, key_dir=pinned)
        assert st["status"] == "AVAILABLE" and st["authenticated_by"] == "bell self-test" and st["reasons"] == []
        # a new session knows nothing: availability is never carried over
        eic.forget_session_attestations()
        assert eic.node_alpha_status(base_url=b.url, key_dir=pinned)["status"] == "UNAVAILABLE"
    finally:
        b.close()


def test_attested_execution_does_not_survive_the_transport_going_away(pinned, alpha_key):
    b = Bridge(alpha_key, health=_healthz(alpha_key), selftest=_selftest(alpha_key))
    assert eic.verify_execution(base_url=b.url, key_dir=pinned)["verified"]
    url = b.url
    b.close()
    st = eic.node_alpha_status(base_url=url, key_dir=pinned, timeout=0.5)
    assert st["status"] == "UNAVAILABLE" and st["transport"] == "UNREACHABLE"


@pytest.mark.parametrize("selftest, reason", [
    (lambda k: _selftest(k, ts=int(time.time()) - 3600), "ATTESTATION_STALE"),
    (lambda k: _selftest(k, parity=False), "SELFTEST_PARITY_FAILED"),
    (lambda k: _selftest(k, signer=ed25519.Ed25519PrivateKey.generate()), "ATTESTATION_SIGNATURE_INVALID"),
])
def test_a_self_test_that_is_not_fresh_signed_and_correct_verifies_nothing(pinned, alpha_key, selftest, reason):
    b = Bridge(alpha_key, health=_healthz(alpha_key), selftest=selftest(alpha_key))
    try:
        res = eic.verify_execution(base_url=b.url, key_dir=pinned)
        assert res["verified"] is False and res["reason"].startswith(reason)
        assert eic.node_alpha_status(base_url=b.url, key_dir=pinned)["status"] == "UNAVAILABLE"
    finally:
        b.close()


def test_without_a_pin_nothing_can_be_verified(tmp_path, alpha_key):
    b = Bridge(alpha_key, health=_healthz(alpha_key), selftest=_selftest(alpha_key))
    try:
        assert eic.verify_execution(base_url=b.url, key_dir=tmp_path) == {
            "verified": False, "reason": "NO_PINNED_NODE_IDENTITY"}
    finally:
        b.close()


def test_bridge_status_reports_the_transport_and_alpha_separately(pinned, alpha_key, capsys):
    b = Bridge(alpha_key, health=_healthz(alpha_key), selftest=_selftest(alpha_key))
    try:
        assert OSIRISCommandRouter(["bridge", "status"], base_url=b.url, key_dir=pinned).route() == 0
        out = capsys.readouterr().out
        assert "Hardware Accelerated" not in out
        assert "transport: REACHABLE" in out and "Node Alpha: UNAVAILABLE" in out
        assert OSIRISCommandRouter(["bridge", "verify"], base_url=b.url, key_dir=pinned).route() == 0
        assert "Node Alpha: AVAILABLE" in capsys.readouterr().out
    finally:
        b.close()


def test_worker_status_never_calls_alpha_online_from_healthz(monkeypatch, pinned, alpha_key):
    b = Bridge(alpha_key, health=_healthz(alpha_key))
    monkeypatch.setenv("OSIRIS_BRIDGE_URL", b.url)
    monkeypatch.setenv("OSIRIS_EDGE_KEY_DIR", str(pinned))
    monkeypatch.setattr(mobile_cli_worker, "probe_local_ollama", lambda **k: {"online": False, "models": []})
    try:
        out = mobile_cli_worker.execute_governed_cli_command("/status")["output_text"]
    finally:
        b.close()
    assert "Node Alpha: UNAVAILABLE" in out and "ONLINE | model=" not in out
