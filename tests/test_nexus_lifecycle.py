"""S117 WP-10: the NEXUS request lifecycle, checked against a real response from the 8790 worker.

The Beta execution event is built from what `mobile_cli_worker` actually returned: run on 127.0.0.1 at an
ephemeral port, with a pinned Ed25519 identity and a stub model caller. All of this is workstation-only. No
Node Alpha device took part, so every trace's verification scope is WORKSTATION_ONLY.
"""
from __future__ import annotations

import base64
import copy
import json
import threading
import urllib.request

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from osiris_cli import mobile_cli_worker as worker
from osiris_cli.nexus_lifecycle import (
    NODE_ALPHA,
    NODE_BETA,
    build_trace,
    text_sha256,
    verify_trace,
)

INTENT = "tighten this sentence about the syndrome circuit"
INTENT_SHA = text_sha256(INTENT)


@pytest.fixture(scope="module")
def beta(tmp_path_factory):
    identity = worker.WorkerEd25519Identity(Ed25519PrivateKey.generate())
    client_priv = Ed25519PrivateKey.generate()
    client_pub_b64 = base64.b64encode(
        client_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode("ascii")

    def stub_model(prompt, *, system_prompt, model="qwen2.5-coder:7b", ollama_url=""):
        return True, f"Refined: {prompt}\n", model

    srv = worker.create_server(host="127.0.0.1", port=0, workspace_root=tmp_path_factory.mktemp("ws"),
                               ollama_url="http://127.0.0.1:9", ollama_caller=stub_model,
                               worker_identity=identity, trusted_client_keys={"fold8-nexus": client_pub_b64})
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    body = json.dumps({"task_id": "nexus-1", "intent_digest_sha256": INTENT_SHA,
                       "command": "/enhance " + INTENT}).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        **worker.sign_client_request_headers(
            client_priv,
            key_id="fold8-nexus",
            method="POST",
            route_path="/v1/cli/execute",
            raw_body=body,
        ),
    }
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/cli/execute", data=body,
                                 headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        out = json.loads(resp.read().decode("utf-8"))
    srv.shutdown()
    assert out["ok"] is True
    return identity, out


def alpha(stage, capability, t, **kw):
    return {"stage": stage, "node": NODE_ALPHA, "capability": capability, "substrate": "WORKSTATION_EMULATION",
            "at_ms": t, **kw}


def trace_from(out):
    out_sha = text_sha256(out["output_text"])
    return build_trace([
        alpha("USER_INTENT", "nexus_ime", 1000, intent_sha256=INTENT_SHA),
        alpha("AUTHORIZATION", "authorization_review", 1100, actor="user", decision="APPROVED",
              intent_sha256=INTENT_SHA),
        alpha("VERIFIED_TRANSPORT", "transport", 1200, direction="reverse", host="127.0.0.1", port=8790,
              listener_bind="127.0.0.1", request_signature_verified=True, intent_sha256=INTENT_SHA),
        {"stage": "COMPILER_OR_MODEL_EXECUTION", "node": NODE_BETA, "capability": "gpu_inference", "at_ms": 1300,
         "output_sha256": out_sha, "receipt_body": out["receipt_body"],
         "worker_signature_ed25519_b64": out["worker_signature_ed25519_b64"],
         "worker_pubkey_ed25519_b64": out["worker_pubkey_ed25519_b64"]},
        alpha("RESPONSE_VERIFICATION", "evidence_inspection", 1400, verified=True, output_sha256=out_sha,
              receipt_jcs_sha256=out["receipt_jcs_sha256"]),
        alpha("USER_PREVIEW", "nexus_ime", 1500, preview_sha256=out_sha),
        alpha("EXPLICIT_INSERTION", "nexus_ime", 1600, actor="user", action="EXPLICIT_TAP", inserted_sha256=out_sha),
        alpha("EVIDENCE_RECEIPT", "evidence_inspection", 1700),
    ])


def edit(trace, stage, **changes):
    t = copy.deepcopy(trace)
    for e in t["events"]:
        if e["stage"] == stage:
            e.update(changes)
    events = t["events"]
    return build_trace([*events[:-1], {k: v for k, v in events[-1].items() if k != "event_sha256s"}])


def test_a_real_worker_response_passes_and_stays_workstation_only(beta):
    identity, out = beta
    r = verify_trace(trace_from(out), pinned_beta_pubkey_b64=identity.public_key_b64)
    assert r["ok"], r["problems"]
    assert r["verification_scope"] == "WORKSTATION_ONLY" and r["physical_device_verified"] is False


def test_the_beta_key_must_be_pinned_and_must_match(beta):
    identity, out = beta
    t = trace_from(out)
    assert "BETA_KEY_NOT_PINNED" in verify_trace(t, pinned_beta_pubkey_b64=None)["problems"]
    other = worker.WorkerEd25519Identity(Ed25519PrivateKey.generate()).public_key_b64
    problems = verify_trace(t, pinned_beta_pubkey_b64=other)["problems"]
    assert {"RESPONSE_KEY_NOT_PINNED_KEY", "BETA_RECEIPT_SIGNATURE_INVALID"} <= set(problems)


def test_a_changed_receipt_or_output_is_caught(beta):
    identity, out = beta
    t = trace_from(out)
    body = dict(t["events"][3]["receipt_body"], output_sha256="0" * 64)
    p = verify_trace(edit(t, "COMPILER_OR_MODEL_EXECUTION", receipt_body=body),
                     pinned_beta_pubkey_b64=identity.public_key_b64)["problems"]
    assert {"BETA_RECEIPT_SIGNATURE_INVALID", "RECEIPT_OUTPUT_MISMATCH"} <= set(p)


@pytest.mark.parametrize("stage, changes, code", [
    ("AUTHORIZATION", {"actor": "model"}, "MODEL_OR_AGENT_CANNOT_AUTHORIZE"),
    ("AUTHORIZATION", {"intent_sha256": "1" * 64}, "AUTHORIZATION_NOT_BOUND_TO_INTENT"),
    ("VERIFIED_TRANSPORT", {"listener_bind": "0.0.0.0"}, "PUBLIC_LISTENER:0.0.0.0"),
    ("VERIFIED_TRANSPORT", {"port": 8765}, "TRANSPORT:refused port 8765"),
    ("VERIFIED_TRANSPORT", {"host": "192.168.1.20"}, "TRANSPORT:refused non-loopback host"),
    ("VERIFIED_TRANSPORT", {"request_signature_verified": False}, "REQUEST_SIGNATURE_NOT_VERIFIED"),
    ("USER_PREVIEW", {"preview_sha256": "2" * 64}, "PREVIEW_IS_NOT_THE_VERIFIED_OUTPUT"),
    ("EXPLICIT_INSERTION", {"actor": "model", "action": "AUTO_COMMIT"}, "INSERTION_NOT_EXPLICIT"),
    ("EXPLICIT_INSERTION", {"at_ms": 1500}, "INSERTION_NOT_AFTER_PREVIEW"),
    ("USER_PREVIEW", {"node": NODE_BETA, "capability": "nexus_ime"}, "ROLE:USER_PREVIEW:NODE_BETA:nexus_ime"),
    ("AUTHORIZATION", {"node": NODE_BETA, "capability": "orchestration"}, "ROLE:AUTHORIZATION"),
    ("USER_INTENT", {"substrate": None}, "SUBSTRATE_UNDECLARED:USER_INTENT"),
])
def test_each_rule_refuses(beta, stage, changes, code):
    identity, out = beta
    p = verify_trace(edit(trace_from(out), stage, **changes), pinned_beta_pubkey_b64=identity.public_key_b64)
    assert any(x.startswith(code) for x in p["problems"]), p["problems"]


def test_the_evidence_receipt_must_cover_every_event(beta):
    identity, out = beta
    t = trace_from(out)
    assert verify_trace(t, pinned_beta_pubkey_b64=identity.public_key_b64)["ok"]
    t["events"][1]["decision"] = "APPROVED_LATER_EDIT"                    # edited after sealing
    p = verify_trace(t, pinned_beta_pubkey_b64=identity.public_key_b64)["problems"]
    assert "EVIDENCE_RECEIPT_DOES_NOT_COVER_EVENTS" in p


def test_stage_order_is_exact(beta):
    identity, out = beta
    t = trace_from(out)
    t["events"] = [t["events"][0], t["events"][2], t["events"][1], *t["events"][3:]]
    assert verify_trace(t, pinned_beta_pubkey_b64=identity.public_key_b64)["problems"][0].startswith("STAGE_ORDER")
    assert verify_trace({"schema": "x"}, pinned_beta_pubkey_b64=None)["problems"] == ["TRACE_SCHEMA"]


def test_a_physical_device_claim_is_never_reported_as_verified(beta):
    identity, out = beta
    t = trace_from(out)
    for e in t["events"]:
        if e["node"] == NODE_ALPHA:
            e["substrate"] = "PHYSICAL_DEVICE"
    t = build_trace([*t["events"][:-1], {k: v for k, v in t["events"][-1].items() if k != "event_sha256s"}])
    r = verify_trace(t, pinned_beta_pubkey_b64=identity.public_key_b64)
    assert r["ok"] and r["verification_scope"] == "PHYSICAL_DEVICE_CLAIMED_UNVERIFIED"
    assert r["physical_device_verified"] is False


def test_alpha_local_execution_needs_no_beta_receipt():
    out_sha = text_sha256("local light-compiler output")
    t = build_trace([
        alpha("USER_INTENT", "research_intake", 1, intent_sha256=INTENT_SHA),
        alpha("AUTHORIZATION", "authorization_review", 2, actor="user", decision="APPROVED", intent_sha256=INTENT_SHA),
        alpha("VERIFIED_TRANSPORT", "transport", 3, direction="reverse", host="127.0.0.1", port=8790,
              listener_bind="127.0.0.1", request_signature_verified=True, intent_sha256=INTENT_SHA),
        alpha("COMPILER_OR_MODEL_EXECUTION", "light_compiler", 4, output_sha256=out_sha),
        alpha("RESPONSE_VERIFICATION", "evidence_inspection", 5, verified=True, output_sha256=out_sha),
        alpha("USER_PREVIEW", "nexus_ime", 6, preview_sha256=out_sha),
        alpha("EXPLICIT_INSERTION", "nexus_ime", 7, actor="user", action="EXPLICIT_TAP", inserted_sha256=out_sha),
        alpha("EVIDENCE_RECEIPT", "evidence_inspection", 8),
    ])
    r = verify_trace(t, pinned_beta_pubkey_b64=None)
    assert r["ok"] and r["execution_node"] == NODE_ALPHA, r["problems"]
    gpu = edit(t, "COMPILER_OR_MODEL_EXECUTION", capability="gpu_inference")   # Alpha has no GPU inference role
    assert any(x.startswith("ROLE:COMPILER_OR_MODEL_EXECUTION") for x in
               verify_trace(gpu, pinned_beta_pubkey_b64=None)["problems"])
