"""Governed research lifecycle on the existing L0-L8 runtime (S117 WP-09, hardened under S118).

This adds no store and no engine. It reuses what is already there:

- **Item state:** one `research_lifecycle` block on the existing `research_ops.TaskCoordinator` envelope
  (`$OSIRIS_HOME/tasks/<item>.json`, flock-locked, JCS-sealed).
- **Receipts:** every transition, refusal, model proposal, intent and recovery is appended to the existing
  hash-chained task receipt ledger (`task_receipts.TaskReceiptLedger`, exec-canon-1, fsync per append), with
  `graph_id = item id`. The vocabulary is `task_receipts.EVIDENCE_CLASSES`.
- **SYS-021:** G2_STAGED -> G3_AUTHORIZED consumes an owner-signed grant through `grants.authorize`. The grant's
  payload digest is `authorization_digest(item)`, which covers the staged bundle, preregistration, review and
  compilation hashes together, so the owner's signature binds exactly what was reviewed and staged.
- **SYS-024:** `claims_gate.scan_research_claims` must find nothing in the claims text before CLAIMS_FIREWALL.
- **SYS-025:** every staged source must pass `payload_gate.check_payload` before G2_STAGED.

Trust model (S118 adversarial review)
-------------------------------------

A document hash establishes integrity, not authenticity, and a provider job id does not establish physical
execution. Every piece of evidence is therefore recorded with an assurance level:

- ASSERTED: the caller supplied it; the lifecycle checked its shape and bound its hash.
- AUTHENTICATED: an evidence adapter verified it against a trust root that the caller does not control.

A hardware item needs AUTHENTICATED evidence for the review, compilation, calibration, the preregistration's
independently observable timestamp, provider execution and the audit. One adapter ships here: `SshSignedDocument`,
for OpenSSH-signed reviews and audits from signers enrolled in `governance/research_reviewers`. No trusted adapter
exists in the tree for compilation, calibration, preregistration timestamps or provider execution. Until the code
that constructs the lifecycle supplies them, a hardware item cannot leave G1_INDEPENDENT_REVIEW. That code is the
trust boundary: an adapter passed to the constructor is trusted.

Authorities (kind, id, context) are declared by the caller and recorded as ASSERTED. Only the SYS-021 grant is
SIGNED. For a hardware item, reviewer and auditor independence is decided on verified key fingerprints, which must
not belong to the operator's trust root. For a simulator item it rests on declared context ids, and the receipt
says ASSERTED.

An unkeyed hash chain shows integrity, not authenticity: whoever can write a ledger can rewrite and rehash it.
`verify_item` replays every receipt into the envelope and cross-checks the SYS-021 authorization ledger. It also
checks operator-signed checkpoints (`checkpoint_statement`). Without one, it reports the item UNANCHORED.

Crash consistency: the receipt is the commit point. A transition's receipt carries the exact envelope update and is
appended before the envelope is written. A grant-consuming transition first appends an INTENT receipt. After a
crash, transitions refuse with RECOVERY_REQUIRED until `recover_item` has completed or aborted the interrupted
transition from the receipts and the authorization ledger.

Every transition needs all of the following:

- an intact receipt chain;
- the sealed envelope, and its sha256 as the caller saw it;
- the expected from_state;
- an envelope equal to the replay of its receipts;
- a permitted authority kind;
- exactly POLICY_VERSION;
- the sha256 of every required artifact, and of the frozen preregistration on every forward step after G1;
- the rule's authorization;
- a permitted evidence class;
- a receipt.

A refusal appends a REFUSED receipt and leaves the envelope unchanged. Nothing is appended to a broken chain.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

import payload_gate
from osiris_cli import claims_gate, grants
from osiris_cli.research_ops import (
    ResearchOpsError,
    TaskCoordinator,
    _exclusive_lockfile,
    jcs_canonical_bytes,
    jcs_sha256_hex,
)
from osiris_cli.task_receipts import EVIDENCE_CLASSES, TaskReceiptLedger, build_transition_body

SCHEMA = "osiris.research.lifecycle.v2"
POLICY_VERSION = "research-lifecycle/2"
NODE_ID = "research_lifecycle"
AUTHORIZATION_SCHEMA = "osiris.research.authorization.v1"
CHECKPOINT_SCHEMA = "osiris.research.checkpoint.v1"

FORWARD = ("INTAKE", "G0_DESIGN", "G1_INDEPENDENT_REVIEW", "G2_STAGED", "G3_AUTHORIZED", "EXECUTING", "HARVESTED",
           "ANALYZED", "VERIFIED", "CLAIMS_FIREWALL", "ARCHIVED")
EXCEPTIONAL = ("BLOCKED", "REJECTED", "FAILED", "CANCELED", "EXPIRED", "INCONCLUSIVE")
STATES = FORWARD + EXCEPTIONAL
ACTIVE = FORWARD[:-1]                                 # every forward state except ARCHIVED
STOP_STATES = ("BLOCKED", "CANCELED", "EXPIRED", "FAILED", "REJECTED")   # stopping never needs the preregistration
EXECUTION_TARGETS = ("hardware", "simulator")
AUTHORITY_KINDS = ("operator", "independent_reviewer", "deterministic_code", "auditor", "model")
REVIEWER_KINDS = ("human", "organization", "independent_agent")
CALIBRATION_MAX_AGE_S = 24 * 3600
AUTHORIZED_TO_EXECUTING_MAX_S = 3600
GRANT_SCOPE_PREFIX = "research.execute:"
NO_RESUME_INTO = ("G3_AUTHORIZED", "EXECUTING")      # a consumed grant is never reused after a block

ASSERTED, AUTHENTICATED, SIGNED = "ASSERTED", "AUTHENTICATED", "SIGNED"
EVIDENCE_KINDS = ("review", "compilation", "calibration", "preregistration_timestamp", "provider_execution", "audit")
UNVERIFIED_CODE = {"review": "REVIEW_UNAUTHENTICATED", "audit": "AUDIT_UNAUTHENTICATED",
                   "compilation": "COMPILATION_UNVERIFIED", "calibration": "CALIBRATION_UNVERIFIED",
                   "preregistration_timestamp": "PREREGISTRATION_TIMESTAMP_UNVERIFIED",
                   "provider_execution": "PROVIDER_EXECUTION_UNVERIFIED"}
SIGNED_DOCUMENTS = {"review": "review_response", "audit": "verification_report"}
REVIEW_NAMESPACE = "osiris-research-review"
AUDIT_NAMESPACE = "osiris-research-audit"
CHECKPOINT_NAMESPACE = "osiris-research-checkpoint"
REVIEWER_SIGNERS = os.path.join(grants.REPO, "governance", "research_reviewers")   # absent until enrolled

ENVELOPE_STATUS = {
    **{s: "IN_PROGRESS" for s in ("INTAKE", "G0_DESIGN", "EXECUTING", "HARVESTED", "ANALYZED", "VERIFIED",
                                  "CLAIMS_FIREWALL")},
    **{s: "GATE_WAITING" for s in ("G1_INDEPENDENT_REVIEW", "G2_STAGED", "G3_AUTHORIZED")},
    "ARCHIVED": "AUDITOR_REVIEW",                     # the envelope's VERIFIED stays reserved for audit_task
    **{s: "BLOCKED" for s in EXCEPTIONAL},
}
_HEX64 = re.compile(r"[0-9a-f]{64}")
_UTC = "%Y-%m-%dT%H:%M:%SZ"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+/-]{0,127}")      # no spaces and no "@": origins are id@context
_KEY_TYPE = re.compile(r"(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp\d+|sk-[A-Za-z0-9@.-]+)")


class LifecycleError(RuntimeError):
    """The lifecycle could not be read or written (not a refusal: refusals are Decisions)."""


@dataclass(frozen=True)
class Authority:
    """Who asks for a transition. Declared by the caller, so recorded as ASSERTED."""

    kind: str
    id: str
    context_id: str

    def __post_init__(self) -> None:
        if self.kind not in AUTHORITY_KINDS:
            raise ValueError(f"authority kind {self.kind!r} not in {AUTHORITY_KINDS}")
        for name in ("id", "context_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not _ID.fullmatch(value):
                raise ValueError(f"authority {name} must match {_ID.pattern} (no spaces, no '@')")

    def to_dict(self) -> Dict[str, str]:
        return {"kind": self.kind, "id": self.id, "context_id": self.context_id}


@dataclass(frozen=True)
class GrantPresentation:
    grant_path: str
    signature_path: Optional[str] = None


@dataclass(frozen=True)
class TransitionRequest:
    item_id: str
    from_state: str
    to_state: str
    authority: Authority
    policy_version: str
    input_envelope_sha256: str
    evidence_class: str
    artifact_hashes: Mapping[str, str] = field(default_factory=dict)
    documents: Mapping[str, Any] = field(default_factory=dict)
    grant: Optional[GrantPresentation] = None
    reason: str = ""
    signatures: Mapping[str, str] = field(default_factory=dict)   # document name -> armored OpenSSH signature


@dataclass(frozen=True)
class Rule:
    authorities: FrozenSet[str]
    artifacts: Tuple[str, ...] = ()
    evidence: FrozenSet[str] = frozenset({"STATIC_RECORD"})
    needs_grant: bool = False


@dataclass(frozen=True)
class Decision:
    ok: bool
    codes: Tuple[str, ...]
    receipt: Optional[Dict[str, Any]]
    envelope: Optional[Dict[str, Any]] = None

    def __bool__(self) -> bool:
        return self.ok


@dataclass(frozen=True)
class EvidenceVerdict:
    """An evidence adapter's answer. `facts` are what the adapter verified, never what the caller claimed."""

    ok: bool
    detail: str
    facts: Mapping[str, Any] = field(default_factory=dict)


EvidenceAdapter = Callable[[Any, Mapping[str, Any]], EvidenceVerdict]


@dataclass
class _Evidence:
    assurance: Dict[str, str] = field(default_factory=dict)
    facts: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def _r(auth: Sequence[str], arts: Sequence[str] = (), ev: Sequence[str] = ("STATIC_RECORD",), grant: bool = False
       ) -> Rule:
    return Rule(frozenset(auth), tuple(arts), frozenset(ev), grant)


RULES: Dict[Tuple[str, str], Rule] = {
    ("INTAKE", "G0_DESIGN"): _r(["operator"], ["intake_card"]),
    ("G0_DESIGN", "G1_INDEPENDENT_REVIEW"): _r(["operator"], ["preregistration"]),
    ("G1_INDEPENDENT_REVIEW", "G2_STAGED"): _r(["operator"], ["preregistration", "review_response", "staged_bundle",
                                                             "staged_sources", "compilation_receipt"]),
    ("G2_STAGED", "G3_AUTHORIZED"): _r(["operator"], ["preregistration", "staged_bundle"], grant=True),
    ("G3_AUTHORIZED", "EXECUTING"): _r(["deterministic_code"], ["staged_bundle"]),
    ("EXECUTING", "HARVESTED"): _r(["deterministic_code"], ["raw_results"],
                                   ["HARDWARE_ATTESTED", "SIMULATED", "SYNDROME_SIMULATED"]),
    ("HARVESTED", "ANALYZED"): _r(["deterministic_code"], ["preregistration", "analysis"], ["COMPUTED"]),
    ("ANALYZED", "VERIFIED"): _r(["auditor"], ["verification_report"], ["COMPUTED"]),
    ("ANALYZED", "INCONCLUSIVE"): _r(["auditor"], ["verification_report"], ["COMPUTED"]),
    ("VERIFIED", "CLAIMS_FIREWALL"): _r(["deterministic_code"], ["claims_text", "analysis"]),
    ("CLAIMS_FIREWALL", "ARCHIVED"): _r(["operator"], ["archive_manifest"]),
    ("G1_INDEPENDENT_REVIEW", "REJECTED"): _r(["operator"], ["review_response"]),
    ("G2_STAGED", "EXPIRED"): _r(["operator", "deterministic_code"]),
    ("G3_AUTHORIZED", "EXPIRED"): _r(["operator", "deterministic_code"]),
    ("EXECUTING", "FAILED"): _r(["operator", "deterministic_code"]),
    **{(s, "BLOCKED"): _r(["operator", "deterministic_code"]) for s in ACTIVE},
    **{(s, "CANCELED"): _r(["operator"]) for s in ACTIVE},
    **{(s, "ARCHIVED"): _r(["operator"], ["archive_manifest"])
       for s in ("REJECTED", "FAILED", "CANCELED", "EXPIRED", "INCONCLUSIVE")},
}
RESUME_RULE = _r(["operator"])                       # BLOCKED -> the state it was blocked from (see NO_RESUME_INTO)


# ---------------------------------------------------------------------------------------------- documents and keys

def document_bytes(doc: Any) -> bytes:
    """The bytes a document is hashed and signed as: bytes as is, str as UTF-8, anything else as RFC 8785 JCS."""
    if isinstance(doc, bytes):
        return doc
    if isinstance(doc, str):
        return doc.encode("utf-8")
    if isinstance(doc, Mapping):
        return jcs_canonical_bytes(doc)
    return jcs_canonical_bytes({"value": doc})


def document_sha256(doc: Any) -> str:
    return hashlib.sha256(document_bytes(doc)).hexdigest()


def _parse_utc(text: Any) -> Optional[float]:
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text, _UTC).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def ssh_key_fingerprint(blob_b64: str) -> Optional[str]:
    """OpenSSH's SHA256 fingerprint of a public key blob, as `ssh-keygen -l` prints it."""
    try:
        raw = base64.b64decode(blob_b64, validate=True)
    except ValueError:
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")


def allowed_signer_fingerprints(path: str) -> FrozenSet[str]:
    """Fingerprints of every key in an allowed_signers file; empty if it cannot be read."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    found = set()
    for line in text.splitlines():
        tokens = line.split()
        if not tokens or tokens[0].startswith("#"):
            continue
        for i, token in enumerate(tokens[:-1]):
            if _KEY_TYPE.fullmatch(token):
                fp = ssh_key_fingerprint(tokens[i + 1])
                if fp:
                    found.add(fp)
                break
    return frozenset(found)


def _verify_ssh(data: bytes, signature: str, allowed_signers: str, principal: str, namespace: str
                ) -> Tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="osiris-sig-") as d:
        path = os.path.join(d, "document.sig")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(signature)
        return grants.verify_signature(data, path, allowed_signers, principal=principal, namespace=namespace)


def _signer_id(role: str) -> Callable[[Any], Optional[str]]:
    def get(doc: Any) -> Optional[str]:
        who = doc.get(role) if isinstance(doc, Mapping) else None
        return who.get("id") if isinstance(who, Mapping) else None
    return get


class SshSignedDocument:
    """Evidence adapter: AUTHENTICATED when `ssh-keygen -Y verify` accepts the document's signature for the signer
    the document names, in this namespace, against this allowed_signers file. The operator's own principal never
    counts as an independent signer."""

    def __init__(self, namespace: str, allowed_signers: str, principal_of: Callable[[Any], Optional[str]]) -> None:
        self.namespace, self.allowed_signers, self.principal_of = namespace, allowed_signers, principal_of

    def __call__(self, doc: Any, context: Mapping[str, Any]) -> EvidenceVerdict:
        signature = context.get("signature")
        if not isinstance(signature, str) or "BEGIN SSH SIGNATURE" not in signature:
            return EvidenceVerdict(False, "no OpenSSH signature was supplied")
        principal = self.principal_of(doc)
        if not isinstance(principal, str) or not _ID.fullmatch(principal):
            return EvidenceVerdict(False, "the document names no valid signer id")
        if principal == grants.PRINCIPAL:
            return EvidenceVerdict(False, f"{principal!r} is the operator's principal")
        ok, detail = _verify_ssh(document_bytes(doc), signature, self.allowed_signers, principal, self.namespace)
        if not ok:
            return EvidenceVerdict(False, detail)
        return EvidenceVerdict(True, f"{self.namespace} signature by {principal}",
                               {"signer": principal, "key_fingerprint": detail})


def _plain_facts(facts: Mapping[str, Any]) -> Dict[str, Any]:
    """Facts as receipts can hold them: str, int, bool, and lists of str (receipts are float-free)."""
    out: Dict[str, Any] = {}
    for k, v in facts.items():
        if isinstance(v, (str, bool)) or (isinstance(v, int) and not isinstance(v, bool)):
            out[str(k)] = v
        elif isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
            out[str(k)] = list(v)
    return out


def _short(text: Any, n: int = 120) -> str:
    return " ".join(str(text).split())[:n]


def _authorization_digest(item_id: str, lc: Mapping[str, Any]) -> str:
    return jcs_sha256_hex({
        "schema": AUTHORIZATION_SCHEMA, "policy_version": POLICY_VERSION, "item": item_id,
        "execution_target": lc.get("execution_target"), "staged_bundle_sha256": lc.get("staged_bundle_sha256"),
        "preregistration_sha256": lc.get("preregistration_sha256"), "review_sha256": lc.get("review_sha256"),
        "compilation_sha256": lc.get("compilation_sha256")})


# ---------------------------------------------------------------------------------------------- the lifecycle

class ResearchLifecycle:
    """Deterministic research lifecycle over TaskCoordinator envelopes and the task receipt ledger.

    `authorizer` is called as authorizer(grant_path, payload_digest, scope, signature_path=..., ledger_path=...);
    the ledger path is always this lifecycle's, so the consumption lands where `verify_item` looks for it.
    """

    def __init__(self, *, osiris_home: Optional[Path | str] = None, receipts_path: Optional[Path | str] = None,
                 authorization_ledger_path: Optional[Path | str] = None,
                 authorizer: Optional[Callable[..., Any]] = None, clock: Callable[[], float] = time.time,
                 evidence_adapters: Optional[Mapping[str, EvidenceAdapter]] = None,
                 operator_allowed_signers: Optional[str] = None,
                 reviewer_allowed_signers: Optional[str] = None) -> None:
        self.coord = TaskCoordinator(osiris_home=osiris_home)
        home = self.coord.state_root
        self.receipts = TaskReceiptLedger(receipts_path if receipts_path is not None
                                          else (home / "task_receipts.jsonl" if osiris_home is not None else None))
        self.auth_ledger = str(authorization_ledger_path if authorization_ledger_path is not None
                               else (home / "authorization_ledger.jsonl" if osiris_home is not None
                                     else grants.LEDGER_PATH))
        self.authorizer = authorizer or grants.authorize
        self.clock = clock
        self.operator_signers = operator_allowed_signers or grants.ALLOWED_SIGNERS
        reviewers = reviewer_allowed_signers or REVIEWER_SIGNERS
        self.adapters: Dict[str, EvidenceAdapter] = {
            "review": SshSignedDocument(REVIEW_NAMESPACE, reviewers, _signer_id("reviewer")),
            "audit": SshSignedDocument(AUDIT_NAMESPACE, reviewers, _signer_id("auditor")),
        }
        self.adapters.update(evidence_adapters or {})
        unknown = set(self.adapters) - set(EVIDENCE_KINDS)
        if unknown:
            raise ValueError(f"unknown evidence adapter kinds {sorted(unknown)}; expected {EVIDENCE_KINDS}")

    # ------------------------------------------------------------------ reading

    def load(self, item_id: str) -> Dict[str, Any]:
        env = self.coord.load_task(item_id)           # verifies the JCS seal
        if not isinstance(env.get("research_lifecycle"), dict):
            raise LifecycleError(f"{item_id} is a task envelope without a research lifecycle")
        return env

    def _rows(self, item_id: str, outcome: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = []
        for row in self.receipts.rows(graph_id=item_id):
            body = row.get("body") or {}
            ver = body.get("verification") or {}
            if (body.get("task") or {}).get("node_id") != NODE_ID or ver.get("lifecycle") != SCHEMA:
                continue
            if outcome is None or ver.get("outcome") == outcome:
                rows.append(row)
        return rows

    @staticmethod
    def _transitions(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        return [r for r in rows if r["body"]["verification"].get("outcome") == "TRANSITIONED"]  # type: ignore

    @staticmethod
    def _pending_intent(rows: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
        resolved = {(r["body"].get("verification") or {}).get("resolves_intent") for r in rows}
        for r in reversed(rows):
            if r["body"]["verification"].get("outcome") == "INTENT" and r["hash"] not in resolved:
                return r
        return None

    def _used_grant_ids(self) -> set:
        out = set()
        for row in self.receipts.rows():
            g = (row.get("body") or {}).get("grant") or {}
            if g.get("kind") == "SYS021_GRANT" and g.get("consumption") == "CONSUMED" and g.get("grant_id"):
                out.add(g["grant_id"])
        return out

    def _auth_rows(self) -> List[Dict[str, Any]]:
        """The SYS-021 authorization ledger, chain-verified, or LifecycleError."""
        try:
            with open(self.auth_ledger, "rb") as fh:
                rows, why = grants._read_chain(fh)
        except FileNotFoundError:
            return []
        except OSError as e:
            raise LifecycleError(f"authorization ledger unreadable ({e.strerror})") from e
        if rows is None:
            raise LifecycleError(f"authorization ledger: {why}")
        return rows

    @staticmethod
    def _consumption(grant_id: str, auth_rows: Sequence[Mapping[str, Any]]
                     ) -> Tuple[Optional[Mapping[str, Any]], Optional[Mapping[str, Any]]]:
        granted = consumed = None
        for e in auth_rows:
            if (e.get("payload") or {}).get("grant_id") != grant_id:
                continue
            if e.get("kind") == grants.GRANTED:
                granted = e
            elif e.get("kind") == grants.CONSUMED:
                consumed = e
        return granted, consumed

    @staticmethod
    def _commit(lc: Dict[str, Any], row: Mapping[str, Any]) -> None:
        """Apply one TRANSITIONED receipt to a lifecycle block. The receipt carries the exact update."""
        body = row["body"]
        ver = body["verification"]
        update = ver.get("lifecycle_update") or {}
        lc.update(update.get("set") or {})
        for key in update.get("unset") or ():
            lc.pop(key, None)
        contexts = lc.setdefault("contexts", [])
        context = ver["authority"]["context_id"]
        if context not in contexts:
            contexts.append(context)
        lc["state"] = body["task"]["state_after"]
        lc["last_receipt_hash"] = row["hash"]
        lc.setdefault("history", []).append({"from": body["task"]["state_before"], "to": lc["state"],
                                             "receipt_hash": row["hash"], "seq": row["seq"]})

    def _replay(self, transitions: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        lc: Dict[str, Any] = {}
        for row in transitions:
            self._commit(lc, row)
        return lc

    def authorization_digest(self, item_id: str) -> str:
        """The payload digest the owner signs to authorize this item's execution (from G2_STAGED)."""
        lc = self.load(item_id)["research_lifecycle"]
        if lc["state"] != "G2_STAGED":
            raise LifecycleError(f"{item_id} is {lc['state']}; the authorization digest exists at G2_STAGED")
        return _authorization_digest(item_id, lc)

    def checkpoint_statement(self, item_id: str) -> Dict[str, Any]:
        """A statement the operator signs (namespace osiris-research-checkpoint) to anchor the chain here."""
        lc = self.load(item_id)["research_lifecycle"]
        trans = self._transitions(self._rows(item_id))
        last = trans[-1]
        return {"schema": CHECKPOINT_SCHEMA, "item": item_id, "seq": last["seq"], "receipt_hash": last["hash"],
                "state": lc["state"], "transitions": len(trans)}

    # ------------------------------------------------------------------ writing

    def _append(self, *, item_id: str, before: Optional[str], after: str, authority: Mapping[str, str],
                outcome: str, evidence_class: str, reason: str, action: Mapping[str, Any],
                checks: Sequence[str], grant: Optional[Mapping[str, Any]] = None,
                auth_hash: Optional[str] = None, artifact_hashes: Optional[Mapping[str, str]] = None,
                model_route: Optional[Dict[str, Any]] = None, extra: Optional[Mapping[str, Any]] = None,
                recorded_ms: Optional[int] = None) -> Dict[str, Any]:
        body = build_transition_body(
            graph_id=item_id, node_id=NODE_ID, state_before=before, state_after=after,
            actor_role=authority["kind"], actor_origin=f"{authority['id']}@{authority['context_id']}",
            action_digest=jcs_sha256_hex(dict(action)), reason=reason, model_route=model_route,
            grant=dict(grant) if grant else None,
            refs={"authorization_ledger_hash": auth_hash,
                  "artifact_sha256": jcs_sha256_hex(dict(artifact_hashes)) if artifact_hashes else None},
            verification={"lifecycle": SCHEMA, "policy_version": POLICY_VERSION, "outcome": outcome,
                          "checks": list(checks), "artifact_hashes": dict(artifact_hashes or {}),
                          "authority": dict(authority), **dict(extra or {})},
            evidence_class=evidence_class, hardware=evidence_class == "HARDWARE_ATTESTED",
            recorded_ms=recorded_ms if recorded_ms is not None else int(self.clock() * 1000))
        return self.receipts.append(body)

    def _require_chain(self) -> None:
        ok, _, err = self.receipts.verify()
        if not ok:
            raise LifecycleError(f"receipt chain broken ({err}); nothing will be appended to it")

    def create_item(self, item_id: str, *, title: str, execution_target: str, authority: Authority,
                    owner_role: str = "research_designer", allowed_write_paths: Sequence[str] = ()
                    ) -> Dict[str, Any]:
        if execution_target not in EXECUTION_TARGETS:
            raise ValueError(f"execution_target must be one of {EXECUTION_TARGETS}")
        if authority.kind != "operator":
            raise ValueError("only an operator opens a research item")
        if not isinstance(item_id, str) or not _ID.fullmatch(item_id):
            raise ValueError(f"item id must match {_ID.pattern}")
        try:
            self.coord.create_task(task_id=item_id, owner=owner_role, allowed_write_paths=list(allowed_write_paths),
                                   description=title)
        except ResearchOpsError as e:
            # A crash between creating the envelope and its INTAKE receipt leaves an envelope with no lifecycle
            # and no receipts; the same request adopts it. Anything else already exists.
            with _exclusive_lockfile(self.coord._lock_path):
                env = self.coord.load_task(item_id)
                if "research_lifecycle" in env or self._rows(item_id) or env.get("description") != title:
                    raise LifecycleError(f"{item_id} already exists") from e
        with _exclusive_lockfile(self.coord._lock_path):
            env = self.coord.load_task(item_id)
            if "research_lifecycle" in env:
                raise LifecycleError(f"{item_id} already exists")
            if self._rows(item_id):
                raise LifecycleError(f"{item_id} has receipts but no lifecycle block; run recover_item")
            self._require_chain()
            update = {"set": {"schema": SCHEMA, "policy_version": POLICY_VERSION,
                              "execution_target": execution_target}, "unset": []}
            row = self._append(item_id=item_id, before=None, after="INTAKE", authority=authority.to_dict(),
                               outcome="TRANSITIONED", evidence_class="STATIC_RECORD", reason=f"intake: {title}",
                               action={"create": item_id, "execution_target": execution_target},
                               checks=["operator opened the item"],
                               extra={"authority_assurance": ASSERTED, "lifecycle_update": update})
            lc: Dict[str, Any] = {}
            self._commit(lc, row)
            env["research_lifecycle"] = lc
            env["status"] = ENVELOPE_STATUS["INTAKE"]
            return self.coord._write_task_unlocked(env)

    def propose(self, item_id: str, *, model_id: str, context_id: str, proposal: str,
                suggested_to_state: Optional[str] = None) -> Dict[str, Any]:
        """Record a model's proposal. It never changes the state."""
        who = Authority("model", model_id, context_id)
        with _exclusive_lockfile(self.coord._lock_path):
            self._require_chain()
            state = self.load(item_id)["research_lifecycle"]["state"]
            return self._append(item_id=item_id, before=state, after=state, authority=who.to_dict(),
                                outcome="PROPOSAL", evidence_class="PREVIEW",
                                reason=f"MODEL_PROPOSAL (cannot change state): {proposal}"[:500],
                                action={"proposal_sha256": document_sha256(proposal),
                                        "suggested_to_state": suggested_to_state},
                                checks=["model proposals are recorded, never applied"],
                                model_route={"model": model_id}, extra={"authority_assurance": ASSERTED})

    def transition(self, req: TransitionRequest) -> Decision:
        with _exclusive_lockfile(self.coord._lock_path):
            try:
                env = self.load(req.item_id)
            except Exception as e:                    # unreadable or broken seal: nothing can be verified
                return Decision(False, (f"ENVELOPE_UNVERIFIABLE:{type(e).__name__}",), None)
            ok, _, err = self.receipts.verify()
            if not ok:                                # never extend a broken chain, not even with a refusal
                return Decision(False, (_short(f"RECEIPT_CHAIN_BROKEN:{err}", 300),), None)
            lc = env["research_lifecycle"]
            rows = self._rows(req.item_id)
            codes, checks, ev = self._check(req, env, lc, rows)
            rule = self._rule(req, lc)
            action = {"item": req.item_id, "from": req.from_state, "to": req.to_state,
                      "input_envelope_sha256": req.input_envelope_sha256, "evidence_class": req.evidence_class,
                      "artifact_hashes": {str(k): str(v) for k, v in req.artifact_hashes.items()},
                      "policy_version": req.policy_version}
            auth = req.authority.to_dict()
            extra = {"authority_assurance": ASSERTED, "evidence_assurance": dict(ev.assurance),
                     "evidence_facts": dict(ev.facts)}
            if codes or rule is None:
                return self._refuse(req, lc, auth, action, codes or ["TRANSITION_NOT_ALLOWED"], extra)
            now_ms = int(self.clock() * 1000)
            update = self._update(req, ev)
            if rule.needs_grant:
                return self._authorize(req, env, lc, auth, action, checks, extra, update, now_ms)
            policy_grant = {"kind": "POLICY_RULE", "rule": f"{req.from_state}->{req.to_state}",
                            "policy_version": POLICY_VERSION}
            row = self._append(item_id=req.item_id, before=req.from_state, after=req.to_state, authority=auth,
                               outcome="TRANSITIONED", evidence_class=req.evidence_class,
                               reason=req.reason or f"{req.from_state} -> {req.to_state}", action=action,
                               checks=checks, grant=policy_grant, artifact_hashes=req.artifact_hashes,
                               extra={**extra, "lifecycle_update": update}, recorded_ms=now_ms)
            self._commit(lc, row)
            env["status"] = ENVELOPE_STATUS[req.to_state]
            return Decision(True, (), row, self.coord._write_task_unlocked(env))

    def _refuse(self, req: TransitionRequest, lc: Mapping[str, Any], auth: Mapping[str, str],
                action: Mapping[str, Any], codes: Sequence[str], extra: Mapping[str, Any]) -> Decision:
        row = self._append(item_id=req.item_id, before=lc["state"], after=lc["state"], authority=auth,
                           outcome="REFUSED", evidence_class="STATIC_RECORD", reason="REFUSED: " + "; ".join(codes),
                           action=action, checks=codes,
                           artifact_hashes={str(k): str(v) for k, v in req.artifact_hashes.items()}, extra=extra)
        return Decision(False, tuple(codes), row)

    # ------------------------------------------------------------------ SYS-021 authorization

    def _authorize(self, req: TransitionRequest, env: Dict[str, Any], lc: Dict[str, Any], auth: Mapping[str, str],
                   action: Mapping[str, Any], checks: List[str], extra: Mapping[str, Any],
                   update: Mapping[str, Any], now_ms: int) -> Decision:
        assert req.grant is not None
        try:
            auth_rows = self._auth_rows()
        except LifecycleError as e:
            return self._refuse(req, lc, auth, action, [_short(f"AUTHORIZATION_LEDGER_BROKEN:{e}", 200)], extra)
        sig_path = req.grant.signature_path or req.grant.grant_path + ".sig"
        try:
            grant_bytes = Path(req.grant.grant_path).read_bytes()
            sig_bytes = Path(sig_path).read_bytes()
        except OSError as e:
            return self._refuse(req, lc, auth, action, [f"GRANT_UNREADABLE:{type(e).__name__}"], extra)
        grant_id = hashlib.sha256(grant_bytes).hexdigest()
        if grant_id in self._used_grant_ids() or self._consumption(grant_id, auth_rows)[1] is not None:
            return self._refuse(req, lc, auth, action, ["GRANT_REPLAY"], extra)
        scope = GRANT_SCOPE_PREFIX + req.item_id
        digest = _authorization_digest(req.item_id, lc)
        pending = {"kind": "SYS021_GRANT", "grant_id": grant_id, "scope": scope, "payload_digest": digest,
                   "consumption": "PENDING"}
        intent = self._append(
            item_id=req.item_id, before=lc["state"], after=lc["state"], authority=auth, outcome="INTENT",
            evidence_class="STATIC_RECORD", reason=f"INTENT: consume SYS-021 grant {grant_id[:16]} for "
                                                   f"{req.from_state}->{req.to_state}",
            action=action, checks=checks, grant=pending,
            extra={**extra, "intent": {"to_state": req.to_state, "evidence_class": req.evidence_class,
                                       "reason": req.reason, "action": dict(action), "checks": list(checks),
                                       "artifact_hashes": {str(k): str(v) for k, v in req.artifact_hashes.items()},
                                       "lifecycle_update": dict(update)}})
        # The authorizer checks the very bytes whose id the INTENT recorded.
        with tempfile.TemporaryDirectory(prefix="osiris-grant-") as d:
            gp, sp = os.path.join(d, "grant.json"), os.path.join(d, "grant.json.sig")
            Path(gp).write_bytes(grant_bytes)
            Path(sp).write_bytes(sig_bytes)
            decision = self.authorizer(gp, digest, scope, signature_path=sp, ledger_path=self.auth_ledger)
        resolve = {**extra, "resolves_intent": intent["hash"]}
        if not decision:
            return self._refuse(req, lc, auth, action,
                                [_short(f"GRANT_REFUSED:{getattr(decision, 'reason', 'refused')}", 300)], resolve)
        record = dict(getattr(decision, "record", None) or {})
        try:
            granted, consumed = self._consumption(grant_id, self._auth_rows())
        except LifecycleError as e:
            return self._refuse(req, lc, auth, action, [_short(f"AUTHORIZATION_LEDGER_BROKEN:{e}", 200)], resolve)
        if record.get("grant_id") != grant_id or consumed is None:
            return self._refuse(req, lc, auth, action, ["AUTHORIZATION_LEDGER_REF_MISSING"], resolve)
        row = self._completion_row(req.item_id, intent, dict(granted["payload"]) if granted else record, consumed,
                                   now_ms, recovered=False)
        self._commit(lc, row)
        env["status"] = ENVELOPE_STATUS[row["body"]["task"]["state_after"]]
        return Decision(True, (), row, self.coord._write_task_unlocked(env))

    def _completion_row(self, item_id: str, intent: Mapping[str, Any], record: Mapping[str, Any],
                        consumed: Mapping[str, Any], recorded_ms: int, *, recovered: bool) -> Dict[str, Any]:
        ver = intent["body"]["verification"]
        it = ver["intent"]
        g = intent["body"]["grant"]
        fingerprint = str(record.get("key_fingerprint"))
        update = json.loads(json.dumps(it["lifecycle_update"]))
        update.setdefault("set", {}).update({
            "grant_id": g["grant_id"], "authorized_at_ms": int(recorded_ms),
            "grant_expires_at": str(record.get("expires_at")), "grant_signer_fingerprint": fingerprint})
        grant_rec = {"kind": "SYS021_GRANT", "grant_id": g["grant_id"], "scope": g["scope"],
                     "payload_digest": g["payload_digest"], "consumption": "CONSUMED",
                     "expires_at": str(record.get("expires_at")), "signer_fingerprint": fingerprint}
        extra = {"authority_assurance": f"{SIGNED}:{fingerprint}",
                 "evidence_assurance": ver.get("evidence_assurance") or {},
                 "evidence_facts": ver.get("evidence_facts") or {},
                 "lifecycle_update": update, "resolves_intent": intent["hash"]}
        if recovered:
            extra["recovered"] = True
        before = intent["body"]["task"]["state_before"]
        return self._append(item_id=item_id, before=before, after=it["to_state"], authority=ver["authority"],
                            outcome="TRANSITIONED", evidence_class=it["evidence_class"],
                            reason=it["reason"] or f"{before} -> {it['to_state']}", action=it["action"],
                            checks=list(it["checks"]) + ["SYS-021 grant consumed once"], grant=grant_rec,
                            auth_hash=consumed["hash"], artifact_hashes=it["artifact_hashes"], extra=extra,
                            recorded_ms=int(recorded_ms))

    # ------------------------------------------------------------------ checks

    def _rule(self, req: TransitionRequest, lc: Mapping[str, Any]) -> Optional[Rule]:
        if lc["state"] == "BLOCKED" and req.from_state == "BLOCKED":
            target = lc.get("blocked_from")
            if target in NO_RESUME_INTO:
                target = "G2_STAGED"
            return RESUME_RULE if req.to_state == target else None
        return RULES.get((req.from_state, req.to_state))

    def _check(self, req: TransitionRequest, env: Mapping[str, Any], lc: Mapping[str, Any],
               rows: Sequence[Mapping[str, Any]]) -> Tuple[List[str], List[str], _Evidence]:
        codes: List[str] = []
        checks: List[str] = []
        ev = _Evidence()
        if req.policy_version != POLICY_VERSION:
            codes.append(f"POLICY_VERSION_MISMATCH:{req.policy_version}")
        if req.authority.kind == "model":
            codes.append("MODEL_CANNOT_TRANSITION")
        if req.input_envelope_sha256 != env.get("envelope_sha256"):
            codes.append("STALE_INPUT_STATE")
        if req.from_state != lc["state"]:
            codes.append(f"FROM_STATE_MISMATCH:{lc['state']}")
        if self._pending_intent(rows) is not None:
            codes.append("RECOVERY_REQUIRED:interrupted authorization")
        trans = self._transitions(rows)
        history = [h.get("receipt_hash") for h in lc.get("history", [])]
        hashes = [r["hash"] for r in trans]
        if len(hashes) > len(history) and hashes[:len(history)] == history:
            codes.append("RECOVERY_REQUIRED:envelope behind receipts")
        elif self._replay(trans) != dict(lc):
            codes.append("RECEIPT_CHAIN_MISMATCH")
        if codes:
            return codes, checks, ev
        checks.append("input state verified (receipt chain, seal, envelope sha, from_state, receipt replay)")

        rule = self._rule(req, lc)
        if rule is None:
            return [f"TRANSITION_NOT_ALLOWED:{req.from_state}->{req.to_state}"], checks, ev
        if req.authority.kind not in rule.authorities:
            codes.append(f"AUTHORITY_NOT_PERMITTED:{req.authority.kind}")
        if req.evidence_class not in EVIDENCE_CLASSES or req.evidence_class not in rule.evidence:
            codes.append(f"EVIDENCE_CLASS_NOT_PERMITTED:{req.evidence_class}")
        for name in rule.artifacts:
            h = req.artifact_hashes.get(name)
            if h is None:
                codes.append(f"ARTIFACT_MISSING:{name}")
            elif not _HEX64.fullmatch(str(h)):
                codes.append(f"ARTIFACT_HASH_MALFORMED:{name}")
        for name, doc in req.documents.items():
            if req.artifact_hashes.get(name) != document_sha256(doc):
                codes.append(f"DOCUMENT_HASH_MISMATCH:{name}")
        for name in req.signatures:
            if name not in req.documents:
                codes.append(f"SIGNATURE_WITHOUT_DOCUMENT:{name}")
        frozen = lc.get("preregistration_sha256")
        given = req.artifact_hashes.get("preregistration")
        if frozen and given is not None and given != frozen:
            codes.append("PREREGISTRATION_MUTATED")
        elif frozen and given is None and req.to_state not in STOP_STATES and req.from_state not in EXCEPTIONAL:
            codes.append("PREREGISTRATION_OMITTED")
        if codes:
            return codes, checks, ev
        checks.append(f"rule {req.from_state}->{req.to_state}: authority, evidence class, artifact hashes")
        codes += self._specific(req, lc, checks, ev)
        return codes, checks, ev

    def _doc(self, req: TransitionRequest, name: str, codes: List[str]) -> Any:
        if name not in req.documents:
            codes.append(f"DOCUMENT_REQUIRED:{name}")
            return None
        return req.documents[name]

    def _evidence(self, kind: str, doc: Any, req: TransitionRequest, lc: Mapping[str, Any], codes: List[str],
                  ev: _Evidence, *, required: bool) -> Optional[EvidenceVerdict]:
        """Run the trusted adapter for this kind. Returns the verdict only when AUTHENTICATED."""
        if doc is None:
            return None                               # the missing document is already a refusal
        signed_name = SIGNED_DOCUMENTS.get(kind)
        signature = req.signatures.get(signed_name) if signed_name else None
        adapter = self.adapters.get(kind)
        if adapter is None or (signed_name and signature is None and not required):
            if required:
                why = "no trusted adapter" if adapter is None else "no signature supplied"
                codes.append(f"{UNVERIFIED_CODE[kind]}:{why}")
            else:
                ev.assurance[kind] = ASSERTED
            return None
        context = {"item_id": req.item_id, "kind": kind, "execution_target": lc["execution_target"],
                   "now": self.clock(), "signature": signature,
                   "staged_bundle_sha256": lc.get("staged_bundle_sha256") or req.artifact_hashes.get("staged_bundle"),
                   "preregistration_sha256": lc.get("preregistration_sha256"),
                   "document_sha256": document_sha256(doc)}
        try:
            verdict = adapter(doc, context)
        except Exception as e:                        # an adapter that fails is a refusal, never a pass
            verdict = EvidenceVerdict(False, f"adapter raised {type(e).__name__}")
        if not isinstance(verdict, EvidenceVerdict) or not verdict.ok:
            detail = verdict.detail if isinstance(verdict, EvidenceVerdict) else "adapter returned no verdict"
            codes.append(f"{UNVERIFIED_CODE[kind]}:{_short(detail)}")
            return None
        ev.assurance[kind] = AUTHENTICATED
        ev.facts[kind] = _plain_facts(verdict.facts)
        return verdict

    def _independent_key(self, verdict: EvidenceVerdict, code: str, codes: List[str]) -> None:
        operator_keys = allowed_signer_fingerprints(self.operator_signers)
        if not operator_keys:
            codes.append("OPERATOR_TRUST_ROOT_UNREADABLE")
        elif verdict.facts.get("key_fingerprint") in operator_keys:
            codes.append(code)

    def _calibration(self, req: TransitionRequest, lc: Mapping[str, Any], codes: List[str], checks: List[str],
                     ev: _Evidence) -> None:
        if lc["execution_target"] != "hardware":
            return
        cal = self._doc(req, "calibration", codes)
        verdict = self._evidence("calibration", cal, req, lc, codes, ev, required=True)
        if verdict is None:
            return
        backend = verdict.facts.get("backend")
        t = _parse_utc(verdict.facts.get("captured_utc"))       # the adapter's time, never the caller's
        if isinstance(cal, Mapping) and cal.get("backend") not in (None, backend):
            codes.append("CALIBRATION_FACTS_DISAGREE")
        if not isinstance(backend, str) or not backend:
            codes.append("CALIBRATION_BACKEND_UNKNOWN")
        elif lc.get("calibration_backend") and backend != lc["calibration_backend"]:
            codes.append("CALIBRATION_BACKEND_CHANGED")
        now = self.clock()
        if t is None:
            codes.append("CALIBRATION_TIMESTAMP_UNPARSEABLE")
        elif t > now + 60:
            codes.append("CALIBRATION_FROM_FUTURE")
        elif now - t > lc.get("calibration_max_age_s", CALIBRATION_MAX_AGE_S):
            codes.append(f"STALE_CALIBRATION:{int(now - t)}s")
        else:
            checks.append(f"calibration age {int(now - t)} s within limit (verified by adapter)")

    def _specific(self, req: TransitionRequest, lc: Mapping[str, Any], checks: List[str], ev: _Evidence
                  ) -> List[str]:
        codes: List[str] = []
        pair = (req.from_state, req.to_state)
        hardware = lc["execution_target"] == "hardware"
        if req.to_state == "BLOCKED" and not req.reason.strip():
            codes.append("REASON_REQUIRED")
        if pair == ("G0_DESIGN", "G1_INDEPENDENT_REVIEW"):
            self._doc(req, "preregistration", codes)  # the frozen hash must be of a document, not a bare claim
        elif pair == ("G1_INDEPENDENT_REVIEW", "G2_STAGED"):
            self._stage_checks(req, lc, codes, ev, hardware)
            if not codes:
                checks += ["independent review PASS", "compilation receipt bound to the staged bundle",
                           "SYS-025 payload gate passed"]
        elif pair == ("G2_STAGED", "G3_AUTHORIZED"):
            if req.artifact_hashes.get("staged_bundle") != lc.get("staged_bundle_sha256"):
                codes.append("STAGED_BUNDLE_CHANGED")
            if req.grant is None:
                codes.append("GRANT_REQUIRED")
            self._calibration(req, lc, codes, checks, ev)
            if hardware:
                stamp = self._doc(req, "preregistration_timestamp", codes)
                verdict = self._evidence("preregistration_timestamp", stamp, req, lc, codes, ev, required=True)
                if verdict is not None:
                    observed = _parse_utc(verdict.facts.get("observed_utc"))
                    if verdict.facts.get("sha256") != lc.get("preregistration_sha256"):
                        codes.append("PREREGISTRATION_TIMESTAMP_MISMATCH")
                    if observed is None:
                        codes.append("PREREGISTRATION_TIMESTAMP_UNPARSEABLE")
                    elif observed > self.clock():
                        codes.append("PREREGISTRATION_TIMESTAMP_FROM_FUTURE")
        elif pair == ("G3_AUTHORIZED", "EXECUTING"):
            if req.artifact_hashes.get("staged_bundle") != lc.get("staged_bundle_sha256"):
                codes.append("STAGED_BUNDLE_CHANGED")
            now = self.clock()
            authorized = lc.get("authorized_at_ms")
            if not isinstance(authorized, int):
                codes.append("AUTHORIZATION_MISSING")
            else:
                age = now - authorized / 1000
                if age < 0:
                    codes.append("CLOCK_REGRESSION")
                elif age > AUTHORIZED_TO_EXECUTING_MAX_S:
                    codes.append(f"AUTHORIZATION_EXPIRED:{int(age)}s")
            expires = _parse_utc(lc.get("grant_expires_at"))
            if expires is None:
                codes.append("GRANT_EXPIRY_UNKNOWN")
            elif now > expires:
                codes.append(f"GRANT_EXPIRED_BEFORE_EXECUTION:{lc.get('grant_expires_at')}")
            self._calibration(req, lc, codes, checks, ev)
        elif pair == ("EXECUTING", "HARVESTED"):
            self._harvest_checks(req, lc, codes, ev, hardware)
        elif pair in (("ANALYZED", "VERIFIED"), ("ANALYZED", "INCONCLUSIVE")):
            analyst = lc.get("analysis_authority") or {}
            if req.authority.id == analyst.get("id") or req.authority.context_id == analyst.get("context_id"):
                codes.append("AUDITOR_NOT_INDEPENDENT")
            report = self._doc(req, "verification_report", codes)
            verdict = self._evidence("audit", report, req, lc, codes, ev, required=hardware)
            if verdict is not None:
                self._independent_key(verdict, "AUDITOR_IS_OPERATOR_KEY", codes)
        elif pair == ("VERIFIED", "CLAIMS_FIREWALL"):
            text = self._doc(req, "claims_text", codes)
            analysis = self._doc(req, "analysis", codes)
            if analysis is not None and req.artifact_hashes.get("analysis") != lc.get("analysis_sha256"):
                codes.append("ANALYSIS_CHANGED")
            if isinstance(text, str) and analysis is not None:
                analysis_text = analysis if isinstance(analysis, str) else document_bytes(analysis).decode("utf-8")
                hits = claims_gate.scan_research_claims(text, execution_target=lc["execution_target"],
                                                        analysis_text=analysis_text)
                codes += [f"SYS024_CLAIMS_FIREWALL_HIT:{h.constant_id}:line{h.line_no}" for h in hits]
                if not hits:
                    checks.append("SYS-024 claims firewall: no retracted constants, overclaims or unmeasured numbers")
            elif text is not None and not isinstance(text, str):
                codes.append("CLAIMS_TEXT_NOT_TEXT")
        return codes

    def _stage_checks(self, req: TransitionRequest, lc: Mapping[str, Any], codes: List[str], ev: _Evidence,
                      hardware: bool) -> None:
        review = self._doc(req, "review_response", codes)
        if isinstance(review, Mapping):
            reviewer = review.get("reviewer") or {}
            if review.get("verdict") != "PASS":
                codes.append("REVIEW_NOT_PASS")
            if reviewer.get("kind") not in REVIEWER_KINDS:
                codes.append(f"REVIEWER_KIND_INVALID:{reviewer.get('kind')}")
            if not reviewer.get("context_id") or reviewer.get("context_id") in lc.get("contexts", []):
                codes.append("REVIEW_NOT_INDEPENDENT")
            if reviewer.get("kind") == "independent_agent" and not review.get("executable_artifacts"):
                codes.append("AGENT_REVIEW_WITHOUT_EXECUTABLE_ARTIFACTS")
            verdict = self._evidence("review", review, req, lc, codes, ev, required=hardware)
            if verdict is not None:
                self._independent_key(verdict, "REVIEWER_IS_OPERATOR_KEY", codes)
        elif review is not None:
            codes.append("REVIEW_NOT_AN_OBJECT")
        bundle = req.artifact_hashes.get("staged_bundle")
        comp = self._doc(req, "compilation_receipt", codes)
        if comp is not None:
            if not (isinstance(comp, Mapping) and comp.get("ok") is True and isinstance(comp.get("schema"), str)):
                codes.append("INVALID_COMPILATION_EVIDENCE")
            else:
                if comp.get("input_sha256") != bundle:
                    codes.append("COMPILATION_NOT_BOUND_TO_BUNDLE")
                if not _HEX64.fullmatch(str(comp.get("output_sha256", ""))):
                    codes.append("COMPILATION_OUTPUT_DIGEST_MISSING")
                if not (isinstance(comp.get("compiler"), str) and comp["compiler"].strip()):
                    codes.append("COMPILATION_COMPILER_MISSING")
                verdict = self._evidence("compilation", comp, req, lc, codes, ev, required=hardware)
                if verdict is not None and (verdict.facts.get("input_sha256") != bundle or
                                            verdict.facts.get("output_sha256") != comp.get("output_sha256")):
                    codes.append("COMPILATION_FACTS_DISAGREE")
        sources = self._doc(req, "staged_sources", codes)
        if sources is not None:
            if not isinstance(sources, Mapping) or not sources:
                codes.append("STAGED_SOURCES_EMPTY")
            else:
                for name, src in sorted(sources.items()):
                    why = payload_gate.check_payload(src) if isinstance(src, str) else "not source text"
                    if why is not None:
                        codes.append(f"SYS025_PAYLOAD_REJECTED:{name}")

    def _harvest_checks(self, req: TransitionRequest, lc: Mapping[str, Any], codes: List[str], ev: _Evidence,
                        hardware: bool) -> None:
        raw = self._doc(req, "raw_results", codes)
        if not hardware:
            if req.evidence_class == "HARDWARE_ATTESTED":
                codes.append("HARDWARE_CLAIM_FOR_SIMULATOR_TARGET")
            return
        if req.evidence_class != "HARDWARE_ATTESTED":
            codes.append("SIMULATOR_CANNOT_SATISFY_HARDWARE")
        jobs = raw.get("provider_job_ids") if isinstance(raw, Mapping) else None
        if not (isinstance(jobs, list) and jobs and all(isinstance(j, str) and j for j in jobs)):
            codes.append("HARDWARE_JOB_IDS_MISSING")
            return
        if req.evidence_class != "HARDWARE_ATTESTED":
            return
        verdict = self._evidence("provider_execution", raw, req, lc, codes, ev, required=True)
        if verdict is None:
            return
        facts = verdict.facts
        if sorted(set(facts.get("provider_job_ids") or [])) != sorted(set(jobs)):
            codes.append("PROVIDER_JOBS_DIFFER")
        if facts.get("bundle_sha256") != lc.get("staged_bundle_sha256"):
            codes.append("PROVIDER_BUNDLE_DIFFERS")
        if lc.get("calibration_backend") and facts.get("backend") != lc["calibration_backend"]:
            codes.append("PROVIDER_BACKEND_DIFFERS")
        submitted = _parse_utc(facts.get("submitted_utc"))
        lo = lc.get("authorized_at_ms")
        hi = _parse_utc(lc.get("grant_expires_at"))
        if submitted is None or not isinstance(lo, int) or hi is None or not (lo // 1000 <= submitted <= hi):
            codes.append("PROVIDER_SUBMISSION_OUTSIDE_AUTHORIZATION")

    @staticmethod
    def _update(req: TransitionRequest, ev: _Evidence) -> Dict[str, Any]:
        """The envelope fields this transition sets, recorded in its receipt before the envelope is written."""
        s: Dict[str, Any] = {}
        unset: List[str] = []
        pair = (req.from_state, req.to_state)
        h = req.artifact_hashes
        if pair == ("G0_DESIGN", "G1_INDEPENDENT_REVIEW"):
            s["preregistration_sha256"] = h["preregistration"]
        elif pair == ("G1_INDEPENDENT_REVIEW", "G2_STAGED"):
            s.update(staged_bundle_sha256=h["staged_bundle"], review_sha256=h["review_response"],
                     compilation_sha256=h["compilation_receipt"],
                     review_assurance=ev.assurance.get("review", ASSERTED))
            fp = ev.facts.get("review", {}).get("key_fingerprint")
            if fp:
                s["reviewer_fingerprint"] = fp
        elif pair == ("G2_STAGED", "G3_AUTHORIZED"):
            backend = ev.facts.get("calibration", {}).get("backend")
            if backend:
                s["calibration_backend"] = backend
        elif pair == ("HARVESTED", "ANALYZED"):
            s["analysis_authority"] = req.authority.to_dict()
            s["analysis_sha256"] = h["analysis"]
        if req.to_state == "BLOCKED":
            s["blocked_from"] = req.from_state
        elif req.from_state == "BLOCKED":
            unset.append("blocked_from")
        return {"set": s, "unset": unset}

    # ------------------------------------------------------------------ recovery

    def recover_item(self, item_id: str, *, authority: Authority) -> Dict[str, Any]:
        """Finish what a crash interrupted. Receipts are the commit point: the envelope is rolled forward to them,
        and an interrupted authorization is completed if its grant was consumed, otherwise aborted."""
        if authority.kind not in ("operator", "deterministic_code"):
            raise ValueError("recovery is run by the operator or deterministic code")
        with _exclusive_lockfile(self.coord._lock_path):
            self._require_chain()
            env = self.coord.load_task(item_id)       # a broken seal is not recoverable here
            rows = self._rows(item_id)
            trans = self._transitions(rows)
            current = env.get("research_lifecycle")
            history = [h.get("receipt_hash") for h in (current or {}).get("history", [])]
            if [r["hash"] for r in trans][:len(history)] != history:
                raise LifecycleError(f"{item_id}: the envelope history diverges from the receipts; "
                                     "an operator must decide")
            if not trans:
                return {"ok": True, "actions": [], "state": None,
                        "note": "no receipts: retry create_item with the same title to adopt the envelope"}
            lc = self._replay(trans)
            actions = [f"ROLLED_FORWARD:{len(trans) - len(history)}"] if len(trans) > len(history) else []
            intent = self._pending_intent(rows)
            who = authority.to_dict()
            if intent is not None:
                g = intent["body"]["grant"]
                granted, consumed = self._consumption(g["grant_id"], self._auth_rows())
                p = (consumed or {}).get("payload") or {}
                if consumed is not None and p.get("scope") == g["scope"] and \
                        p.get("payload_digest") == g["payload_digest"] and \
                        lc["state"] == intent["body"]["task"]["state_before"]:
                    t = grants._epoch(consumed.get("ts"))
                    record = dict((granted or {}).get("payload") or {})
                    row = self._completion_row(item_id, intent, record, consumed,
                                               int(t * 1000) if t is not None else int(self.clock() * 1000),
                                               recovered=True)
                    self._commit(lc, row)
                    actions.append("COMPLETED_AUTHORIZATION")
                else:
                    self._append(item_id=item_id, before=lc["state"], after=lc["state"], authority=who,
                                 outcome="ABORTED", evidence_class="STATIC_RECORD",
                                 reason="ABORTED: the grant was never consumed, so nothing was authorized",
                                 action={"aborts": intent["hash"]}, checks=["no AUTHORIZATION_CONSUMED for grant"],
                                 extra={"authority_assurance": ASSERTED, "resolves_intent": intent["hash"]})
                    actions.append("ABORTED_INTENT")
            if not actions:
                return {"ok": True, "actions": [], "state": lc["state"]}
            self._append(item_id=item_id, before=lc["state"], after=lc["state"], authority=who,
                         outcome="RECOVERED", evidence_class="STATIC_RECORD", reason="RECOVERED: " + ", ".join(actions),
                         action={"recover": item_id, "actions": actions}, checks=actions,
                         extra={"authority_assurance": ASSERTED})
            env["research_lifecycle"] = lc
            env["status"] = ENVELOPE_STATUS[lc["state"]]
            self.coord._write_task_unlocked(env)
            return {"ok": True, "actions": actions, "state": lc["state"]}

    # ------------------------------------------------------------------ verification

    def verify_item(self, item_id: str, *, checkpoints: Sequence[Mapping[str, Any]] = ()) -> Dict[str, Any]:
        """Replay the item's receipts into an envelope and compare; cross-check SYS-021; check checkpoints."""
        problems: List[str] = []
        ok_chain, n, err = self.receipts.verify()
        if not ok_chain:
            problems.append(f"RECEIPT_CHAIN_BROKEN:{err}")
        try:
            env = self.coord.load_task(item_id)
        except Exception as e:
            return {"ok": False, "problems": problems + [f"ENVELOPE_UNVERIFIABLE:{type(e).__name__}"]}
        lc = env.get("research_lifecycle")
        rows = self._rows(item_id)
        trans = self._transitions(rows)
        state: Optional[str] = None
        blocked_from: Optional[str] = None
        for i, row in enumerate(trans):
            t = row["body"]["task"]
            before, after = t["state_before"], t["state_after"]
            if before != state:
                problems.append(f"RECEIPT_{i}_STATE_BEFORE:{before}!={state}")
            legal = (before is None and after == "INTAKE" and i == 0) or (before, after) in RULES or (
                before == "BLOCKED" and after == ("G2_STAGED" if blocked_from in NO_RESUME_INTO else blocked_from))
            if not legal:
                problems.append(f"RECEIPT_{i}_ILLEGAL:{before}->{after}")
            if row["body"]["actor"]["role"] == "model":
                problems.append(f"RECEIPT_{i}_MODEL_TRANSITION")
            blocked_from = before if after == "BLOCKED" else (None if before == "BLOCKED" else blocked_from)
            state = after
        replayed = self._replay(trans)
        if lc is None:
            problems.append("ENVELOPE_WITHOUT_LIFECYCLE" + ("; run recover_item" if trans else ""))
        elif replayed != lc:
            history = [h.get("receipt_hash") for h in lc.get("history", [])]
            if len(trans) > len(history) and [r["hash"] for r in trans][:len(history)] == history:
                problems.append("RECOVERY_REQUIRED:envelope behind receipts")
            else:
                diff = sorted(k for k in set(replayed) | set(lc) if replayed.get(k) != lc.get(k))
                problems += [f"ENVELOPE_DISAGREES:{k}" for k in diff]
        intent = self._pending_intent(rows)
        if intent is not None:
            problems.append("RECOVERY_REQUIRED:interrupted authorization")
        try:
            auth = self._auth_rows()
        except LifecycleError as e:
            problems.append(_short(f"AUTHORIZATION_LEDGER_BROKEN:{e}", 200))
            auth = []
        by_hash = {e.get("hash"): e for e in auth}
        referenced = set()
        for i, row in enumerate(trans):
            g = row["body"].get("grant") or {}
            if g.get("kind") != "SYS021_GRANT":
                continue
            ref = row["body"]["refs"].get("authorization_ledger_hash")
            e = by_hash.get(ref) or {}
            p = e.get("payload") or {}
            if e.get("kind") != grants.CONSUMED or any(p.get(k) != g.get(k)
                                                       for k in ("grant_id", "scope", "payload_digest")):
                problems.append(f"RECEIPT_{i}_GRANT_NOT_IN_AUTHORIZATION_LEDGER")
            referenced.add(ref)
        pending_grant = (intent or {}).get("body", {}).get("grant", {}).get("grant_id") if intent else None
        for e in auth:
            p = e.get("payload") or {}
            if e.get("kind") == grants.CONSUMED and p.get("scope") == GRANT_SCOPE_PREFIX + item_id and \
                    e.get("hash") not in referenced and p.get("grant_id") != pending_grant:
                problems.append(f"CONSUMPTION_WITHOUT_RECEIPT:{str(p.get('grant_id'))[:16]}")
        anchored: Optional[int] = None
        for cp in checkpoints:
            why, seq = self._check_checkpoint(item_id, cp, trans)
            if why:
                problems.append(why)
            elif seq is not None:
                anchored = max(anchored or 0, seq)
        tail = trans[-1]["seq"] if trans else None
        if anchored is None:
            authenticity = ("UNANCHORED: an unkeyed hash chain shows integrity, not authenticity; whoever can "
                            "write the ledgers can rewrite and rehash them")
        else:
            authenticity = (f"ANCHORED to an operator-signed checkpoint at seq {anchored}"
                            + ("" if anchored == tail else f"; receipts after it (to seq {tail}) are unanchored"))
        assurance: Dict[str, int] = {}
        for row in trans:
            level = str(row["body"]["verification"].get("authority_assurance", ASSERTED)).split(":")[0]
            assurance[level] = assurance.get(level, 0) + 1
        return {"ok": not problems, "state": (lc or {}).get("state"), "transitions": len(trans),
                "receipts_checked": n, "problems": problems, "authenticity": authenticity,
                "authority_assurance": assurance,
                "evidence_assurance": {k: v for row in trans
                                       for k, v in (row["body"]["verification"].get("evidence_assurance") or {}).items()}}

    def _check_checkpoint(self, item_id: str, cp: Mapping[str, Any], trans: Sequence[Mapping[str, Any]]
                          ) -> Tuple[Optional[str], Optional[int]]:
        st = cp.get("statement") if isinstance(cp, Mapping) else None
        signature = cp.get("signature") if isinstance(cp, Mapping) else None
        if not isinstance(st, Mapping) or st.get("schema") != CHECKPOINT_SCHEMA or st.get("item") != item_id or \
                not isinstance(signature, str):
            return "CHECKPOINT_MALFORMED", None
        ok, _detail = _verify_ssh(document_bytes(st), signature, self.operator_signers, grants.PRINCIPAL,
                                  CHECKPOINT_NAMESPACE)
        if not ok:
            return "CHECKPOINT_SIGNATURE_INVALID", None
        match = [i for i, r in enumerate(trans) if r["seq"] == st.get("seq") and r["hash"] == st.get("receipt_hash")]
        if not match:
            return f"CHECKPOINT_NOT_IN_CHAIN:seq{st.get('seq')}", None
        i = match[0]
        if i + 1 != st.get("transitions") or trans[i]["body"]["task"]["state_after"] != st.get("state"):
            return f"CHECKPOINT_DISAGREES:seq{st.get('seq')}", None
        return None, int(st["seq"])


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Research lifecycle (read-only actions, plus recover)")
    ap.add_argument("action", choices=["show", "verify", "authorization-digest", "checkpoint", "recover"])
    ap.add_argument("item_id")
    ap.add_argument("--osiris-home")
    ap.add_argument("--checkpoint", action="append", default=[],
                    help="verify: a JSON file {statement, signature} (repeatable)")
    ap.add_argument("--operator-id", help="recover: who runs the recovery")
    ap.add_argument("--context-id", help="recover: the operator's context id")
    args = ap.parse_args(argv)
    lc = ResearchLifecycle(osiris_home=args.osiris_home)
    if args.action == "show":
        print(json.dumps(lc.load(args.item_id)["research_lifecycle"], indent=2, sort_keys=True))
        return 0
    if args.action == "authorization-digest":
        print(lc.authorization_digest(args.item_id))
        return 0
    if args.action == "checkpoint":                   # the exact bytes to sign
        sys.stdout.write(document_bytes(lc.checkpoint_statement(args.item_id)).decode("utf-8") + "\n")
        return 0
    if args.action == "recover":
        if not (args.operator_id and args.context_id):
            ap.error("recover needs --operator-id and --context-id")
        result = lc.recover_item(args.item_id, authority=Authority("operator", args.operator_id, args.context_id))
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    cps = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.checkpoint]
    result = lc.verify_item(args.item_id, checkpoints=cps)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
