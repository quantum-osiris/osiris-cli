"""Governed research lifecycle on the existing L0-L8 runtime (S117 WP-09).

This adds no store and no engine. It reuses what is already there:

- **Item state:** one `research_lifecycle` block on the existing `research_ops.TaskCoordinator` envelope
  (`$OSIRIS_HOME/tasks/<item>.json`, flock-locked, JCS-sealed).
- **Receipts:** every transition, every refusal and every model proposal is appended to the existing
  hash-chained task receipt ledger (`task_receipts.TaskReceiptLedger`, exec-canon-1, fsync per append), with
  `graph_id = item id`. The vocabulary is `task_receipts.EVIDENCE_CLASSES`.
- **SYS-021:** the execution-authorizing transition (G2_STAGED -> G3_AUTHORIZED) presents an owner-signed grant to
  `grants.authorize`, bound to the staged bundle's digest. The grant is consumed once, and its CONSUMED entry in
  the authorization ledger is referenced from the receipt. Every other transition's authorization is its row in
  `RULES` (the policy grant), recorded in its receipt.
- **SYS-024:** `claims_gate.scan_text` must find nothing in the claims text before CLAIMS_FIREWALL.
- **SYS-025:** every staged source must pass `payload_gate.check_payload` before G2_STAGED.

Every transition needs all of the following, and a missing one refuses it:

- **Verified input state:** the sealed envelope, its sha256 as the caller saw it, the expected `from_state`, and
  agreement with the last receipt in the ledger.
- **Explicit authority:** an `Authority` whose kind is permitted by the rule.
- **Policy version:** exactly `POLICY_VERSION`.
- **Artifact hashes:** the sha256 of every required artifact. Any document supplied must hash to its listed value.
- **Authorization:** the policy rule, plus the SYS-021 grant where the rule needs one.
- **Evidence classification:** a class the rule permits.
- **A receipt:** appended before the envelope changes.

What it refuses:

- **Unauthorized promotion:** an authority, evidence class or transition the rule does not list.
- **Grant replay:** a grant id already used by any item, or already consumed in the SYS-021 ledger.
- **Simulator results for a hardware item:** HARVESTED for a hardware target needs HARDWARE_ATTESTED evidence and
  provider job ids.
- **A changed preregistration:** its hash is frozen at G1 and compared at every later transition that names it.
- **Model status changes:** `authority.kind == "model"` never transitions. `propose()` records a PREVIEW
  receipt and leaves the state unchanged.
- **Stale calibration:** for hardware targets, at G3 and again at EXECUTING.
- **Invalid compilation evidence:** a compilation receipt without `ok: true`, or one whose hash does not match.

A refusal appends a REFUSED receipt and leaves the envelope unchanged.

Order inside one transition, all under the coordinator lock: checks, then grant consumption (last, so a refusal
never burns a grant), then the receipt append, then the envelope write. `verify_item` replays the receipts and
checks that the envelope agrees with them.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

import payload_gate
from osiris_cli import claims_gate, grants
from osiris_cli.research_ops import TaskCoordinator, _exclusive_lockfile, jcs_sha256_hex
from osiris_cli.task_receipts import EVIDENCE_CLASSES, TaskReceiptLedger, build_transition_body

SCHEMA = "osiris.research.lifecycle.v1"
POLICY_VERSION = "research-lifecycle/1"
NODE_ID = "research_lifecycle"

FORWARD = ("INTAKE", "G0_DESIGN", "G1_INDEPENDENT_REVIEW", "G2_STAGED", "G3_AUTHORIZED", "EXECUTING", "HARVESTED",
           "ANALYZED", "VERIFIED", "CLAIMS_FIREWALL", "ARCHIVED")
EXCEPTIONAL = ("BLOCKED", "REJECTED", "FAILED", "CANCELED", "EXPIRED", "INCONCLUSIVE")
STATES = FORWARD + EXCEPTIONAL
ACTIVE = FORWARD[:-1]                                 # every forward state except ARCHIVED
EXECUTION_TARGETS = ("hardware", "simulator")
AUTHORITY_KINDS = ("operator", "independent_reviewer", "deterministic_code", "auditor", "model")
REVIEWER_KINDS = ("human", "organization", "independent_agent")
CALIBRATION_MAX_AGE_S = 24 * 3600
AUTHORIZED_TO_EXECUTING_MAX_S = 3600
GRANT_SCOPE_PREFIX = "research.execute:"
NO_RESUME_INTO = ("G3_AUTHORIZED", "EXECUTING")      # a consumed grant is never reused after a block

ENVELOPE_STATUS = {
    **{s: "IN_PROGRESS" for s in ("INTAKE", "G0_DESIGN", "EXECUTING", "HARVESTED", "ANALYZED", "VERIFIED",
                                  "CLAIMS_FIREWALL")},
    **{s: "GATE_WAITING" for s in ("G1_INDEPENDENT_REVIEW", "G2_STAGED", "G3_AUTHORIZED")},
    "ARCHIVED": "AUDITOR_REVIEW",                     # the envelope's VERIFIED stays reserved for audit_task
    **{s: "BLOCKED" for s in EXCEPTIONAL},
}
_HEX64 = re.compile(r"[0-9a-f]{64}")
_UTC = "%Y-%m-%dT%H:%M:%SZ"


class LifecycleError(RuntimeError):
    """The lifecycle could not be read or written (not a refusal: refusals are Decisions)."""


@dataclass(frozen=True)
class Authority:
    kind: str
    id: str
    context_id: str

    def __post_init__(self) -> None:
        if self.kind not in AUTHORITY_KINDS:
            raise ValueError(f"authority kind {self.kind!r} not in {AUTHORITY_KINDS}")
        if not self.id.strip() or not self.context_id.strip():
            raise ValueError("authority id and context_id must be non-empty")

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
    ("VERIFIED", "CLAIMS_FIREWALL"): _r(["deterministic_code"], ["claims_text"]),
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


def document_sha256(doc: Any) -> str:
    """sha256 of a document as the lifecycle hashes it: bytes as is, str as UTF-8, anything else as RFC 8785 JCS."""
    if isinstance(doc, bytes):
        return hashlib.sha256(doc).hexdigest()
    if isinstance(doc, str):
        return hashlib.sha256(doc.encode("utf-8")).hexdigest()
    if isinstance(doc, Mapping):
        return jcs_sha256_hex(doc)
    return jcs_sha256_hex({"value": doc})


def _parse_utc(text: Any) -> Optional[float]:
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text, _UTC).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


class ResearchLifecycle:
    """Deterministic research lifecycle over TaskCoordinator envelopes and the task receipt ledger."""

    def __init__(self, *, osiris_home: Optional[Path | str] = None, receipts_path: Optional[Path | str] = None,
                 authorization_ledger_path: Optional[Path | str] = None,
                 authorizer: Optional[Callable[..., Any]] = None, clock: Callable[[], float] = time.time) -> None:
        self.coord = TaskCoordinator(osiris_home=osiris_home)
        home = self.coord.state_root
        self.receipts = TaskReceiptLedger(receipts_path if receipts_path is not None
                                          else (home / "task_receipts.jsonl" if osiris_home is not None else None))
        self.auth_ledger = str(authorization_ledger_path if authorization_ledger_path is not None
                               else (home / "authorization_ledger.jsonl" if osiris_home is not None
                                     else grants.LEDGER_PATH))
        self.authorizer = authorizer or functools.partial(grants.authorize, ledger_path=self.auth_ledger)
        self.clock = clock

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

    def _used_grant_ids(self) -> set:
        out = set()
        for row in self.receipts.rows():
            g = (row.get("body") or {}).get("grant") or {}
            if g.get("kind") == "SYS021_GRANT" and g.get("grant_id"):
                out.add(g["grant_id"])
        return out

    def _consumed_hash(self, grant_id: str) -> Optional[str]:
        try:
            with open(self.auth_ledger, encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    e = json.loads(line)
                    if e.get("kind") == grants.CONSUMED and (e.get("payload") or {}).get("grant_id") == grant_id:
                        return str(e.get("hash"))
        except (OSError, ValueError):
            return None
        return None

    # ------------------------------------------------------------------ writing

    def _append(self, *, item_id: str, before: Optional[str], after: str, authority: Dict[str, str],
                outcome: str, evidence_class: str, reason: str, action: Dict[str, Any],
                checks: Sequence[str], grant: Optional[Dict[str, Any]] = None,
                auth_hash: Optional[str] = None, artifact_hashes: Optional[Mapping[str, str]] = None,
                model_route: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body = build_transition_body(
            graph_id=item_id, node_id=NODE_ID, state_before=before, state_after=after,
            actor_role=authority["kind"], actor_origin=f"{authority['id']}@{authority['context_id']}",
            action_digest=jcs_sha256_hex(action), reason=reason, model_route=model_route, grant=grant,
            refs={"authorization_ledger_hash": auth_hash,
                  "artifact_sha256": jcs_sha256_hex(dict(artifact_hashes)) if artifact_hashes else None},
            verification={"lifecycle": SCHEMA, "policy_version": POLICY_VERSION, "outcome": outcome,
                          "checks": list(checks), "artifact_hashes": dict(artifact_hashes or {}),
                          "authority": dict(authority)},
            evidence_class=evidence_class, hardware=evidence_class == "HARDWARE_ATTESTED",
            recorded_ms=int(self.clock() * 1000))
        return self.receipts.append(body)

    def create_item(self, item_id: str, *, title: str, execution_target: str, authority: Authority,
                    owner_role: str = "research_designer", allowed_write_paths: Sequence[str] = ()
                    ) -> Dict[str, Any]:
        if execution_target not in EXECUTION_TARGETS:
            raise ValueError(f"execution_target must be one of {EXECUTION_TARGETS}")
        if authority.kind != "operator":
            raise ValueError("only an operator opens a research item")
        with _exclusive_lockfile(self.coord._lock_path):
            if self.coord.task_path(item_id).exists():
                raise LifecycleError(f"{item_id} already exists")
        self.coord.create_task(task_id=item_id, owner=owner_role, allowed_write_paths=list(allowed_write_paths),
                               description=title)
        with _exclusive_lockfile(self.coord._lock_path):
            env = self.coord.load_task(item_id)
            row = self._append(item_id=item_id, before=None, after="INTAKE", authority=authority.to_dict(),
                               outcome="TRANSITIONED", evidence_class="STATIC_RECORD", reason=f"intake: {title}",
                               action={"create": item_id, "execution_target": execution_target},
                               checks=["operator opened the item"])
            env["research_lifecycle"] = {
                "schema": SCHEMA, "policy_version": POLICY_VERSION, "state": "INTAKE",
                "execution_target": execution_target, "contexts": [authority.context_id],
                "last_receipt_hash": row["hash"],
                "history": [{"from": None, "to": "INTAKE", "receipt_hash": row["hash"], "seq": row["seq"]}],
            }
            env["status"] = ENVELOPE_STATUS["INTAKE"]
            return self.coord._write_task_unlocked(env)

    def propose(self, item_id: str, *, model_id: str, context_id: str, proposal: str,
                suggested_to_state: Optional[str] = None) -> Dict[str, Any]:
        """Record a model's proposal. It never changes the state."""
        with _exclusive_lockfile(self.coord._lock_path):
            state = self.load(item_id)["research_lifecycle"]["state"]
            return self._append(item_id=item_id, before=state, after=state,
                                authority={"kind": "model", "id": model_id, "context_id": context_id},
                                outcome="PROPOSAL", evidence_class="PREVIEW",
                                reason=f"MODEL_PROPOSAL (cannot change state): {proposal}"[:500],
                                action={"proposal_sha256": document_sha256(proposal),
                                        "suggested_to_state": suggested_to_state},
                                checks=["model proposals are recorded, never applied"],
                                model_route={"model": model_id})

    def transition(self, req: TransitionRequest) -> Decision:
        with _exclusive_lockfile(self.coord._lock_path):
            try:
                env = self.load(req.item_id)
            except Exception as e:                    # unreadable or broken seal: nothing can be verified
                return Decision(False, (f"ENVELOPE_UNVERIFIABLE:{type(e).__name__}",), None)
            lc = env["research_lifecycle"]
            codes, checks = self._check(req, env, lc)
            grant_rec: Optional[Dict[str, Any]] = None
            auth_hash: Optional[str] = None
            rule = self._rule(req, lc)
            if not codes and rule is not None and rule.needs_grant:
                grant_rec, auth_hash, gcodes = self._consume_grant(req, lc)
                codes += gcodes
                checks.append("SYS-021 grant consumed once")
            action = {"item": req.item_id, "from": req.from_state, "to": req.to_state,
                      "input_envelope_sha256": req.input_envelope_sha256, "evidence_class": req.evidence_class,
                      "artifact_hashes": dict(req.artifact_hashes), "policy_version": req.policy_version}
            auth = req.authority.to_dict()
            if codes:
                row = self._append(item_id=req.item_id, before=lc["state"], after=lc["state"], authority=auth,
                                   outcome="REFUSED", evidence_class="STATIC_RECORD",
                                   reason="REFUSED: " + "; ".join(codes), action=action, checks=codes,
                                   artifact_hashes=_safe_hashes(req.artifact_hashes))
                return Decision(False, tuple(codes), row)
            policy_grant = {"kind": "POLICY_RULE", "rule": f"{req.from_state}->{req.to_state}",
                            "policy_version": POLICY_VERSION}
            row = self._append(item_id=req.item_id, before=req.from_state, after=req.to_state, authority=auth,
                               outcome="TRANSITIONED", evidence_class=req.evidence_class,
                               reason=req.reason or f"{req.from_state} -> {req.to_state}", action=action,
                               checks=checks, grant=grant_rec or policy_grant, auth_hash=auth_hash,
                               artifact_hashes=req.artifact_hashes)
            self._apply(req, lc, row, grant_rec)
            env["status"] = ENVELOPE_STATUS[req.to_state]
            return Decision(True, (), row, self.coord._write_task_unlocked(env))

    # ------------------------------------------------------------------ checks

    def _rule(self, req: TransitionRequest, lc: Mapping[str, Any]) -> Optional[Rule]:
        if lc["state"] == "BLOCKED" and req.from_state == "BLOCKED":
            target = lc.get("blocked_from")
            if target in NO_RESUME_INTO:
                target = "G2_STAGED"
            return RESUME_RULE if req.to_state == target else None
        return RULES.get((req.from_state, req.to_state))

    def _check(self, req: TransitionRequest, env: Mapping[str, Any], lc: Mapping[str, Any]
               ) -> Tuple[List[str], List[str]]:
        codes: List[str] = []
        checks: List[str] = []
        if req.policy_version != POLICY_VERSION:
            codes.append(f"POLICY_VERSION_MISMATCH:{req.policy_version}")
        if req.authority.kind == "model":
            codes.append("MODEL_CANNOT_TRANSITION")
        if req.input_envelope_sha256 != env.get("envelope_sha256"):
            codes.append("STALE_INPUT_STATE")
        if req.from_state != lc["state"]:
            codes.append(f"FROM_STATE_MISMATCH:{lc['state']}")
        last = self._rows(req.item_id, "TRANSITIONED")
        if not last or last[-1]["hash"] != lc.get("last_receipt_hash") or \
                last[-1]["body"]["task"]["state_after"] != lc["state"]:
            codes.append("RECEIPT_CHAIN_MISMATCH")
        if codes:
            return codes, checks
        checks.append("input state verified (seal, envelope sha, from_state, last receipt)")

        rule = self._rule(req, lc)
        if rule is None:
            return [f"TRANSITION_NOT_ALLOWED:{req.from_state}->{req.to_state}"], checks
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
        frozen = lc.get("preregistration_sha256")
        if frozen and "preregistration" in req.artifact_hashes and req.artifact_hashes["preregistration"] != frozen:
            codes.append("PREREGISTRATION_MUTATED")
        if codes:
            return codes, checks
        checks.append(f"rule {req.from_state}->{req.to_state}: authority, evidence class, artifact hashes")
        codes += self._specific(req, lc, checks)
        return codes, checks

    def _doc(self, req: TransitionRequest, name: str, codes: List[str]) -> Any:
        if name not in req.documents:
            codes.append(f"DOCUMENT_REQUIRED:{name}")
            return None
        return req.documents[name]

    def _calibration(self, req: TransitionRequest, lc: Mapping[str, Any], codes: List[str], checks: List[str]
                     ) -> None:
        if lc["execution_target"] != "hardware":
            return
        cal = self._doc(req, "calibration", codes)
        if cal is None:
            return
        t = _parse_utc(cal.get("captured_utc") if isinstance(cal, Mapping) else None)
        now = self.clock()
        if t is None:
            codes.append("CALIBRATION_TIMESTAMP_UNPARSEABLE")
        elif t > now + 60:
            codes.append("CALIBRATION_FROM_FUTURE")
        elif now - t > lc.get("calibration_max_age_s", CALIBRATION_MAX_AGE_S):
            codes.append(f"STALE_CALIBRATION:{int(now - t)}s")
        else:
            checks.append(f"calibration age {int(now - t)} s within limit")

    def _specific(self, req: TransitionRequest, lc: Mapping[str, Any], checks: List[str]) -> List[str]:
        codes: List[str] = []
        pair = (req.from_state, req.to_state)
        if req.to_state == "BLOCKED" and not req.reason.strip():
            codes.append("REASON_REQUIRED")
        if pair == ("G1_INDEPENDENT_REVIEW", "G2_STAGED"):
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
            elif review is not None:
                codes.append("REVIEW_NOT_AN_OBJECT")
            comp = self._doc(req, "compilation_receipt", codes)
            if comp is not None and not (isinstance(comp, Mapping) and comp.get("ok") is True
                                         and isinstance(comp.get("schema"), str)):
                codes.append("INVALID_COMPILATION_EVIDENCE")
            sources = self._doc(req, "staged_sources", codes)
            if sources is not None:
                if not isinstance(sources, Mapping) or not sources:
                    codes.append("STAGED_SOURCES_EMPTY")
                else:
                    for name, src in sorted(sources.items()):
                        why = payload_gate.check_payload(src) if isinstance(src, str) else "not source text"
                        if why is not None:
                            codes.append(f"SYS025_PAYLOAD_REJECTED:{name}")
            if not codes:
                checks += ["independent review PASS", "compilation receipt ok", "SYS-025 payload gate passed"]
        elif pair == ("G2_STAGED", "G3_AUTHORIZED"):
            if req.artifact_hashes.get("staged_bundle") != lc.get("staged_bundle_sha256"):
                codes.append("STAGED_BUNDLE_CHANGED")
            if req.grant is None:
                codes.append("GRANT_REQUIRED")
            self._calibration(req, lc, codes, checks)
        elif pair == ("G3_AUTHORIZED", "EXECUTING"):
            if req.artifact_hashes.get("staged_bundle") != lc.get("staged_bundle_sha256"):
                codes.append("STAGED_BUNDLE_CHANGED")
            age = self.clock() - lc.get("authorized_at_ms", 0) / 1000
            if age > AUTHORIZED_TO_EXECUTING_MAX_S:
                codes.append(f"AUTHORIZATION_EXPIRED:{int(age)}s")
            self._calibration(req, lc, codes, checks)
        elif pair == ("EXECUTING", "HARVESTED"):
            raw = self._doc(req, "raw_results", codes)
            if lc["execution_target"] == "hardware":
                if req.evidence_class != "HARDWARE_ATTESTED":
                    codes.append("SIMULATOR_CANNOT_SATISFY_HARDWARE")
                jobs = raw.get("provider_job_ids") if isinstance(raw, Mapping) else None
                if not (isinstance(jobs, list) and jobs and all(isinstance(j, str) and j for j in jobs)):
                    codes.append("HARDWARE_JOB_IDS_MISSING")
            elif req.evidence_class == "HARDWARE_ATTESTED":
                codes.append("HARDWARE_CLAIM_FOR_SIMULATOR_TARGET")
        elif pair in (("ANALYZED", "VERIFIED"), ("ANALYZED", "INCONCLUSIVE")):
            analyst = lc.get("analysis_authority") or {}
            if req.authority.id == analyst.get("id") or req.authority.context_id == analyst.get("context_id"):
                codes.append("AUDITOR_NOT_INDEPENDENT")
        elif pair == ("VERIFIED", "CLAIMS_FIREWALL"):
            text = self._doc(req, "claims_text", codes)
            if isinstance(text, str):
                hits = claims_gate.scan_text(text)
                codes += [f"SYS024_CLAIMS_FIREWALL_HIT:{h.constant_id}:line{h.line_no}" for h in hits]
                if not hits:
                    checks.append("SYS-024 claims firewall: no unretracted constants")
            elif text is not None:
                codes.append("CLAIMS_TEXT_NOT_TEXT")
        return codes

    def _consume_grant(self, req: TransitionRequest, lc: Mapping[str, Any]
                       ) -> Tuple[Optional[Dict[str, Any]], Optional[str], List[str]]:
        assert req.grant is not None
        try:
            with open(req.grant.grant_path, "rb") as fh:
                grant_id = hashlib.sha256(fh.read()).hexdigest()
        except OSError as e:
            return None, None, [f"GRANT_UNREADABLE:{type(e).__name__}"]
        if grant_id in self._used_grant_ids():
            return None, None, ["GRANT_REPLAY"]
        scope = GRANT_SCOPE_PREFIX + req.item_id
        decision = self.authorizer(req.grant.grant_path, lc["staged_bundle_sha256"], scope,
                                   signature_path=req.grant.signature_path)
        if not decision:
            return None, None, [f"GRANT_REFUSED:{getattr(decision, 'reason', 'refused')}"[:300]]
        rec = getattr(decision, "record", None) or {}
        if rec.get("grant_id") != grant_id:
            return None, None, ["GRANT_ID_MISMATCH"]
        consumed = self._consumed_hash(grant_id)
        if consumed is None:
            return None, None, ["AUTHORIZATION_LEDGER_REF_MISSING"]
        return ({"kind": "SYS021_GRANT", "grant_id": grant_id, "scope": scope,
                 "payload_digest": lc["staged_bundle_sha256"], "consumption": "CONSUMED",
                 "expires_at": str(rec.get("expires_at"))}, consumed, [])

    def _apply(self, req: TransitionRequest, lc: Dict[str, Any], row: Mapping[str, Any],
               grant_rec: Optional[Mapping[str, Any]]) -> None:
        pair = (req.from_state, req.to_state)
        if pair == ("G0_DESIGN", "G1_INDEPENDENT_REVIEW"):
            lc["preregistration_sha256"] = req.artifact_hashes["preregistration"]
        elif pair == ("G1_INDEPENDENT_REVIEW", "G2_STAGED"):
            lc["staged_bundle_sha256"] = req.artifact_hashes["staged_bundle"]
        elif pair == ("G2_STAGED", "G3_AUTHORIZED"):
            lc["grant_id"] = (grant_rec or {}).get("grant_id")
            lc["authorized_at_ms"] = row["body"]["timestamps"]["recorded_ms"]
        elif pair == ("HARVESTED", "ANALYZED"):
            lc["analysis_authority"] = req.authority.to_dict()
        if req.to_state == "BLOCKED":
            lc["blocked_from"] = req.from_state
        elif req.from_state == "BLOCKED":
            lc.pop("blocked_from", None)
        if req.authority.context_id not in lc["contexts"]:
            lc["contexts"].append(req.authority.context_id)
        lc["state"] = req.to_state
        lc["last_receipt_hash"] = row["hash"]
        lc["history"].append({"from": req.from_state, "to": req.to_state, "receipt_hash": row["hash"],
                              "seq": row["seq"]})

    # ------------------------------------------------------------------ verification

    def verify_item(self, item_id: str) -> Dict[str, Any]:
        """Replay the item's TRANSITIONED receipts and compare them with the envelope."""
        problems: List[str] = []
        ok_chain, n, err = self.receipts.verify()
        if not ok_chain:
            problems.append(f"RECEIPT_CHAIN_BROKEN:{err}")
        try:
            lc = self.load(item_id)["research_lifecycle"]
        except Exception as e:
            return {"ok": False, "problems": problems + [f"ENVELOPE_UNVERIFIABLE:{type(e).__name__}"]}
        rows = self._rows(item_id, "TRANSITIONED")
        state: Optional[str] = None
        blocked_from: Optional[str] = None
        for i, row in enumerate(rows):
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
        if state != lc["state"]:
            problems.append(f"ENVELOPE_STATE_DISAGREES:{lc['state']}!={state}")
        if [h["receipt_hash"] for h in lc["history"]] != [r["hash"] for r in rows]:
            problems.append("ENVELOPE_HISTORY_DISAGREES")
        return {"ok": not problems, "state": lc["state"], "transitions": len(rows), "receipts_checked": n,
                "problems": problems}


def _safe_hashes(h: Mapping[str, Any]) -> Dict[str, str]:
    return {str(k): str(v) for k, v in h.items()}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Research lifecycle: show or verify an item (read-only)")
    ap.add_argument("action", choices=["show", "verify"])
    ap.add_argument("item_id")
    ap.add_argument("--osiris-home")
    args = ap.parse_args(argv)
    lc = ResearchLifecycle(osiris_home=args.osiris_home)
    if args.action == "show":
        print(json.dumps(lc.load(args.item_id)["research_lifecycle"], indent=2, sort_keys=True))
        return 0
    result = lc.verify_item(args.item_id)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
