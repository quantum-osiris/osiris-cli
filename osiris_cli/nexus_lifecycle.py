"""NEXUS dual-substrate request lifecycle: one checkable contract over the existing pieces (S117 WP-10).

One NEXUS request is a trace of eight events, in this order:

    USER_INTENT -> AUTHORIZATION -> VERIFIED_TRANSPORT -> COMPILER_OR_MODEL_EXECUTION
      -> RESPONSE_VERIFICATION -> USER_PREVIEW -> EXPLICIT_INSERTION -> EVIDENCE_RECEIPT

`verify_trace` checks a trace with deterministic code and calls the existing implementations rather than
restating them:

- **Transport:** `architecture.substrate_topology.validate_tunnel`. Loopback only, listed ports only, and 8765 is
  never allowed.
- **Beta response signature:** `mobile_cli_worker.verify_worker_domain_jcs_signature` (Ed25519 over the
  RFC 8785 JCS receipt, domain `OSIRIS-BETA-RECEIPT-V1`). The key is the **pinned** Beta key. A key that arrives
  inside the response is never trusted, because that would be trust on first use.
- **Node roles:** `NODE_ROLES` below. A stage runs only on a node holding a capability the stage accepts.

Rules a trace must satisfy:

- **Authorization:** given by the user and bound to the intent hash. A model cannot authorize.
- **Listeners:** the execution listener is bound to 127.0.0.1. Public exposure is refused.
- **Preview:** what is previewed is exactly the verified output.
- **Insertion:** an explicit user action, after the preview, inserting exactly the previewed bytes. Nothing is
  inserted automatically.
- **Evidence receipt:** lists the JCS sha256 of every earlier event, in order.

On substrate claims:

- A trace from a workstation (`substrate: WORKSTATION_EMULATION`) never yields a physical-device claim.
- `PHYSICAL_DEVICE` on an Alpha event is reported as `PHYSICAL_DEVICE_CLAIMED_UNVERIFIED`. This module has no
  way to verify a device, so it never reports one as verified.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

from osiris_cli.architecture.substrate_topology import validate_tunnel
from osiris_cli.mobile_cli_worker import (
    RECEIPT_SIGNING_DOMAIN,
    compute_jcs_receipt_sha256,
    jcs_canonical_bytes,
    verify_worker_domain_jcs_signature,
)

TRACE_SCHEMA = "osiris.nexus.request_trace.v1"
STAGES = ("USER_INTENT", "AUTHORIZATION", "VERIFIED_TRANSPORT", "COMPILER_OR_MODEL_EXECUTION",
          "RESPONSE_VERIFICATION", "USER_PREVIEW", "EXPLICIT_INSERTION", "EVIDENCE_RECEIPT")
NODE_ALPHA, NODE_BETA = "NODE_ALPHA", "NODE_BETA"
NODE_ROLES: Dict[str, frozenset] = {
    NODE_ALPHA: frozenset({"nexus_ime", "light_compiler", "local_inference", "research_intake",
                           "authorization_review", "evidence_inspection", "transport"}),
    NODE_BETA: frozenset({"canonical_compilation", "gpu_inference", "simulation", "statistics",
                          "governed_execution", "orchestration", "transport", "evidence_inspection"}),
}
STAGE_CAPABILITIES: Dict[str, frozenset] = {
    "USER_INTENT": frozenset({"nexus_ime", "research_intake"}),
    "AUTHORIZATION": frozenset({"authorization_review"}),
    "VERIFIED_TRANSPORT": frozenset({"transport"}),
    "COMPILER_OR_MODEL_EXECUTION": frozenset({"light_compiler", "local_inference", "canonical_compilation",
                                              "gpu_inference", "simulation", "statistics", "governed_execution"}),
    "RESPONSE_VERIFICATION": frozenset({"evidence_inspection"}),
    "USER_PREVIEW": frozenset({"nexus_ime"}),
    "EXPLICIT_INSERTION": frozenset({"nexus_ime"}),
    "EVIDENCE_RECEIPT": frozenset({"evidence_inspection"}),
}
SUBSTRATES = ("PHYSICAL_DEVICE", "WORKSTATION_EMULATION")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def event_sha256(event: Mapping[str, Any]) -> str:
    return hashlib.sha256(jcs_canonical_bytes(dict(event))).hexdigest()


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hex(v: Any) -> bool:
    return isinstance(v, str) and bool(_HEX64.fullmatch(v))


def verify_trace(trace: Mapping[str, Any], *, pinned_beta_pubkey_b64: Optional[str]) -> Dict[str, Any]:
    """Check one request trace. Returns {"ok", "problems", "verification_scope", ...}; never raises on bad input."""
    p: List[str] = []
    if not isinstance(trace, Mapping) or trace.get("schema") != TRACE_SCHEMA:
        return {"ok": False, "problems": ["TRACE_SCHEMA"], "verification_scope": "NONE"}
    events: Sequence[Mapping[str, Any]] = trace.get("events") or []
    if [e.get("stage") for e in events] != list(STAGES):
        return {"ok": False, "problems": ["STAGE_ORDER: expected exactly " + " -> ".join(STAGES)],
                "verification_scope": "NONE"}
    ev = {e["stage"]: e for e in events}

    last_ms = None
    for e in events:
        node, cap, st = e.get("node"), e.get("capability"), e["stage"]
        if node not in NODE_ROLES or cap not in NODE_ROLES[node] or cap not in STAGE_CAPABILITIES[st]:
            p.append(f"ROLE:{st}:{node}:{cap}")
        if node == NODE_ALPHA and e.get("substrate") not in SUBSTRATES:
            p.append(f"SUBSTRATE_UNDECLARED:{st}")
        t = e.get("at_ms")
        if not isinstance(t, int) or (last_ms is not None and t < last_ms):
            p.append(f"TIME_ORDER:{st}")
        last_ms = t if isinstance(t, int) else last_ms

    intent = ev["USER_INTENT"]
    if not _hex(intent.get("intent_sha256")):
        p.append("INTENT_HASH")

    auth = ev["AUTHORIZATION"]
    if auth.get("actor") != "user":
        p.append("MODEL_OR_AGENT_CANNOT_AUTHORIZE" if auth.get("actor") in ("model", "agent") else "AUTHORIZER")
    if auth.get("decision") != "APPROVED":
        p.append("NOT_APPROVED")
    if auth.get("intent_sha256") != intent.get("intent_sha256"):
        p.append("AUTHORIZATION_NOT_BOUND_TO_INTENT")

    tr = ev["VERIFIED_TRANSPORT"]
    ok_tunnel, why = validate_tunnel(str(tr.get("direction")), tr.get("port"), str(tr.get("host")))
    if not ok_tunnel:
        p.append(f"TRANSPORT:{why}")
    if tr.get("listener_bind") != "127.0.0.1":
        p.append(f"PUBLIC_LISTENER:{tr.get('listener_bind')}")
    if tr.get("request_signature_verified") is not True:
        p.append("REQUEST_SIGNATURE_NOT_VERIFIED")
    if tr.get("intent_sha256") != intent.get("intent_sha256"):
        p.append("TRANSPORT_NOT_BOUND_TO_INTENT")

    ex = ev["COMPILER_OR_MODEL_EXECUTION"]
    out_sha = ex.get("output_sha256")
    if not _hex(out_sha):
        p.append("OUTPUT_HASH")

    rv = ev["RESPONSE_VERIFICATION"]
    if ex.get("node") == NODE_BETA:
        body, sig = ex.get("receipt_body"), ex.get("worker_signature_ed25519_b64")
        if not pinned_beta_pubkey_b64:
            p.append("BETA_KEY_NOT_PINNED")
        elif ex.get("worker_pubkey_ed25519_b64") not in (None, pinned_beta_pubkey_b64):
            p.append("RESPONSE_KEY_NOT_PINNED_KEY")
        if not isinstance(body, Mapping) or not isinstance(sig, str):
            p.append("BETA_RECEIPT_MISSING")
        else:
            if pinned_beta_pubkey_b64 and not verify_worker_domain_jcs_signature(
                    pinned_beta_pubkey_b64, RECEIPT_SIGNING_DOMAIN, dict(body), sig):
                p.append("BETA_RECEIPT_SIGNATURE_INVALID")
            if body.get("output_sha256") != out_sha:
                p.append("RECEIPT_OUTPUT_MISMATCH")
            if body.get("intent_digest_sha256") != intent.get("intent_sha256"):
                p.append("RECEIPT_NOT_BOUND_TO_INTENT")
            if body.get("hardware") is not False and body.get("execution_class") != "HARDWARE_ATTESTED":
                p.append("RECEIPT_HARDWARE_CLAIM")
            if rv.get("receipt_jcs_sha256") != compute_jcs_receipt_sha256(dict(body)):
                p.append("VERIFICATION_NAMES_ANOTHER_RECEIPT")
    if rv.get("verified") is not True or rv.get("output_sha256") != out_sha:
        p.append("RESPONSE_NOT_VERIFIED")

    pv, ins = ev["USER_PREVIEW"], ev["EXPLICIT_INSERTION"]
    if pv.get("preview_sha256") != out_sha:
        p.append("PREVIEW_IS_NOT_THE_VERIFIED_OUTPUT")
    if ins.get("actor") != "user" or ins.get("action") != "EXPLICIT_TAP":
        p.append("INSERTION_NOT_EXPLICIT")
    if ins.get("inserted_sha256") != pv.get("preview_sha256"):
        p.append("INSERTED_BYTES_DIFFER_FROM_PREVIEW")
    if isinstance(ins.get("at_ms"), int) and isinstance(pv.get("at_ms"), int) and ins["at_ms"] <= pv["at_ms"]:
        p.append("INSERTION_NOT_AFTER_PREVIEW")

    rec = ev["EVIDENCE_RECEIPT"]
    if rec.get("event_sha256s") != [event_sha256(e) for e in events[:-1]]:
        p.append("EVIDENCE_RECEIPT_DOES_NOT_COVER_EVENTS")

    alpha = [e.get("substrate") for e in events if e.get("node") == NODE_ALPHA]
    if "WORKSTATION_EMULATION" in alpha or not alpha:
        scope = "WORKSTATION_ONLY"
    else:
        scope = "PHYSICAL_DEVICE_CLAIMED_UNVERIFIED"
    return {"ok": not p, "problems": p, "verification_scope": scope, "physical_device_verified": False,
            "execution_node": ex.get("node"), "events": len(events)}


def build_trace(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Seal the first seven events with an EVIDENCE_RECEIPT event that lists their JCS hashes."""
    *body, last = events
    last = dict(last, event_sha256s=[event_sha256(e) for e in body])
    return {"schema": TRACE_SCHEMA, "events": [*body, last]}
