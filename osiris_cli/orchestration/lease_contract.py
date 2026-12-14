"""Versioned subagent lease contract: fencing, budgets, cancellation and recovery states.

This module is the contract and the enforcement primitive, not a scheduler. It does not
start workers, open listeners or touch the task-graph receipt schema. Activating it is a
separate, operator-approved migration; the compatibility vectors in
``tests/fixtures/subagent_lease/v1_vectors.json`` are the gate for that migration.

The rules that matter:

  * a writer presents the lease's current fencing token; a stale token is refused at the
    boundary (``write_with_token``), not merely logged;
  * a lease that is lost while its effects are uncertain enters UNKNOWN or RECONCILING,
    never FAILED; only reconciliation with evidence may end RECONCILED_FAILED;
  * a migrated v0 record is UNKNOWN, not ACTIVE, and cannot write until it is reconciled.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from typing import Any, Dict, Mapping

SCHEMA = "osiris.subagent-lease/v1"
COMPATIBILITY = {"min_reader": 1, "max_reader": 1, "min_writer": 1, "max_writer": 1}
STATES = (
    "ACTIVE",
    "RELEASED",
    "EXPIRED",
    "CANCELLED",
    "UNKNOWN",
    "RECONCILING",
    "RECONCILED_VERIFIED",
    "RECONCILED_FAILED",
)
NODES = ("alpha", "beta")
SUBSTRATES = ("termux", "wsl2", "windows")
_TERMINAL = frozenset({"RELEASED", "EXPIRED", "CANCELLED", "RECONCILED_VERIFIED", "RECONCILED_FAILED"})
_HEX64 = frozenset("0123456789abcdef")
_REVISION = re.compile(r"^[0-9a-f]{40}$")


class LeaseError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class FencingViolation(LeaseError):
    """Raised when a worker loses its lease or presents a stale fencing token at a mutation/commit boundary."""

    def __init__(self, code: str, message: str, *, disposition: str = "UNKNOWN", result: Any = None):
        super().__init__(code, message)
        self.disposition = disposition
        self.result = result


def _sha256(value: str, name: str) -> None:
    if not isinstance(value, str) or len(value) != 64 or not all(c in _HEX64 for c in value):
        raise LeaseError("BAD_DIGEST", f"{name} must be 64 lowercase hex characters")


def _nonempty(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise LeaseError("BAD_FIELD", f"{name} must be a non-empty string")


def _positive(value: Any, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise LeaseError("BAD_INT", f"{name} must be a positive integer")


@dataclass(frozen=True)
class LeaseRecord:
    schema: str
    lease_id: str
    task_id: str
    worker_id: str
    agent_id: str
    node: str
    substrate: str
    source_revision: str
    policy_sha256: str
    grant_digest: str
    intent_digest: str
    fencing_token: int
    parent_fencing_token: int
    issued_epoch_s: int
    heartbeat_epoch_s: int
    expires_epoch_s: int
    spawn_budget: int
    memory_budget_mb: int
    output_budget_bytes: int
    wall_budget_ms: int
    worktree: str
    state: str
    cancellation_requested: bool
    cancellation_reason: str
    reconciliation_id: str
    reconciliation_evidence_sha256: str
    last_outcome: str = ""
    last_outcome_evidence_sha256: str = ""
    parent_lease_id: str = ""

    def __post_init__(self) -> None:
        if self.schema != SCHEMA:
            raise LeaseError("BAD_SCHEMA", f"expected {SCHEMA}, got {self.schema!r}")
        for name in ("lease_id", "task_id", "worker_id", "agent_id"):
            _nonempty(getattr(self, name), name)
        if self.node not in NODES:
            raise LeaseError("BAD_NODE", f"node must be one of {NODES}")
        if self.substrate not in SUBSTRATES:
            raise LeaseError("BAD_SUBSTRATE", f"substrate must be one of {SUBSTRATES}")
        if self.source_revision != "UNKNOWN" and not _REVISION.match(self.source_revision or ""):
            raise LeaseError("BAD_REVISION", "source_revision must be 40 lowercase hex characters or UNKNOWN")
        _sha256(self.policy_sha256, "policy_sha256")
        _sha256(self.grant_digest, "grant_digest")
        _sha256(self.intent_digest, "intent_digest")
        _positive(self.fencing_token, "fencing_token")
        if not isinstance(self.parent_fencing_token, int) or isinstance(self.parent_fencing_token, bool) \
                or self.parent_fencing_token < 0:
            raise LeaseError("BAD_INT", "parent_fencing_token must be a non-negative integer")
        if self.parent_fencing_token >= self.fencing_token:
            raise LeaseError("BAD_FENCING_CHAIN", "parent_fencing_token must be lower than fencing_token")
        for name in ("issued_epoch_s", "heartbeat_epoch_s", "expires_epoch_s", "spawn_budget",
                     "memory_budget_mb", "output_budget_bytes", "wall_budget_ms"):
            _positive(getattr(self, name), name)
        if self.heartbeat_epoch_s < self.issued_epoch_s:
            raise LeaseError("BAD_HEARTBEAT", "heartbeat cannot precede issue")
        if self.expires_epoch_s <= self.issued_epoch_s:
            raise LeaseError("BAD_EXPIRY", "expiry must follow issue")
        if not isinstance(self.worktree, str) or not self.worktree.startswith("/") \
                or ".." in self.worktree.split("/") or self.worktree == "/":
            raise LeaseError("BAD_WORKTREE", "worktree must be an absolute path without traversal")
        if self.state not in STATES:
            raise LeaseError("BAD_STATE", f"state must be one of {STATES}")
        if not isinstance(self.cancellation_requested, bool):
            raise LeaseError("BAD_CANCEL", "cancellation_requested must be a bool")
        if self.cancellation_requested and not self.cancellation_reason.strip():
            raise LeaseError("BAD_CANCEL", "a cancellation needs a reason")
        if self.reconciliation_id and self.state not in ("RECONCILING", "RECONCILED_VERIFIED",
                                                         "RECONCILED_FAILED"):
            raise LeaseError("BAD_RECONCILIATION", "reconciliation_id is only valid while reconciling")
        if self.reconciliation_evidence_sha256:
            _sha256(self.reconciliation_evidence_sha256, "reconciliation_evidence_sha256")
        if self.last_outcome and self.last_outcome not in ("VERIFIED", "FAILED", "CANCELLED", "UNKNOWN"):
            raise LeaseError("BAD_OUTCOME", "last_outcome must be VERIFIED, FAILED, CANCELLED, UNKNOWN or empty")
        if self.last_outcome_evidence_sha256:
            _sha256(self.last_outcome_evidence_sha256, "last_outcome_evidence_sha256")

    def to_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "LeaseRecord":
        if not isinstance(data, Mapping):
            raise LeaseError("MALFORMED_LEASE", "a lease record must be an object")
        expected = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - expected)
        missing = sorted(expected - set(data))
        if unknown:
            raise LeaseError("UNKNOWN_FIELD", f"unexpected lease field(s): {unknown}")
        if missing:
            missing = [name for name in missing if name != "parent_lease_id"]
            if missing:
                raise LeaseError("MISSING_FIELD", f"missing lease field(s): {missing}")
        try:
            return cls(**{f.name: data.get(f.name, "") if f.name == "parent_lease_id" else data[f.name]
                          for f in fields(cls)})
        except TypeError as exc:
            raise LeaseError("MALFORMED_LEASE", str(exc)) from None


def validate_active(record: LeaseRecord, *, now_epoch_s: int) -> None:
    """An ACTIVE lease must be unexpired and not cancelled; otherwise it is not a writer."""
    _positive(now_epoch_s, "now_epoch_s")
    if record.state != "ACTIVE":
        raise LeaseError("LEASE_NOT_ACTIVE", f"lease is {record.state}, not ACTIVE")
    if record.cancellation_requested:
        raise LeaseError("LEASE_CANCELLED", record.cancellation_reason or "cancellation requested")
    if now_epoch_s >= record.expires_epoch_s:
        raise LeaseError("LEASE_EXPIRED", "lease has expired")


def write_with_token(record: LeaseRecord, *, fencing_token: int, now_epoch_s: int) -> None:
    """The boundary check: a writer with a stale token cannot act."""
    validate_active(record, now_epoch_s=now_epoch_s)
    if not isinstance(fencing_token, int) or isinstance(fencing_token, bool):
        raise LeaseError("BAD_TOKEN", "fencing_token must be an integer")
    if fencing_token != record.fencing_token:
        raise LeaseError("STALE_FENCING_TOKEN",
                         f"presented {fencing_token}, current {record.fencing_token}")


def heartbeat(record: LeaseRecord, *, fencing_token: int, now_epoch_s: int, extend_s: int) -> LeaseRecord:
    validate_active(record, now_epoch_s=now_epoch_s)
    if fencing_token != record.fencing_token:
        raise LeaseError("STALE_FENCING_TOKEN", "a heartbeat needs the current fencing token")
    _positive(extend_s, "extend_s")
    stamp = max(record.heartbeat_epoch_s, now_epoch_s)
    return _replace(record, heartbeat_epoch_s=stamp,
                    expires_epoch_s=max(record.expires_epoch_s, now_epoch_s + extend_s))


def transfer(record: LeaseRecord, *, new_token: int, worker_id: str, agent_id: str,
             now_epoch_s: int) -> LeaseRecord:
    """Hand a lease to a new owner with the next token; the old token is fenced out."""
    _positive(now_epoch_s, "now_epoch_s")
    if record.state in ("RELEASED", "CANCELLED", "RECONCILED_VERIFIED", "RECONCILED_FAILED"):
        raise LeaseError("LEASE_TERMINAL", f"lease is {record.state}")
    if new_token != record.fencing_token + 1:
        raise LeaseError("BAD_FENCING_CHAIN", "a takeover must use exactly the next token")
    _nonempty(worker_id, "worker_id")
    _nonempty(agent_id, "agent_id")
    return _replace(record, worker_id=worker_id, agent_id=agent_id, fencing_token=new_token,
                    parent_fencing_token=record.fencing_token, state="ACTIVE",
                    issued_epoch_s=now_epoch_s, heartbeat_epoch_s=now_epoch_s,
                    expires_epoch_s=max(record.expires_epoch_s, now_epoch_s + 1),
                    cancellation_requested=False, cancellation_reason="",
                    reconciliation_id="", reconciliation_evidence_sha256="")


def on_lease_loss(record: LeaseRecord, *, now_epoch_s: int, effects_uncertain: bool,
                  reconciliation_available: bool = False) -> LeaseRecord:
    """A lost lease is never silently FAILED. Uncertain effects go to UNKNOWN/RECONCILING."""
    _positive(now_epoch_s, "now_epoch_s")
    if record.state in _TERMINAL:
        raise LeaseError("LEASE_TERMINAL", f"lease is already {record.state}")
    if effects_uncertain:
        state = "RECONCILING" if reconciliation_available else "UNKNOWN"
        return _replace(record, state=state, heartbeat_epoch_s=max(record.heartbeat_epoch_s, now_epoch_s))
    return _replace(record, state="EXPIRED", heartbeat_epoch_s=max(record.heartbeat_epoch_s, now_epoch_s))


def begin_reconciliation(record: LeaseRecord, *, reconciliation_id: str, now_epoch_s: int) -> LeaseRecord:
    _nonempty(reconciliation_id, "reconciliation_id")
    if record.state not in ("UNKNOWN", "RECONCILING"):
        raise LeaseError("NOT_RECONCILABLE", f"lease is {record.state}")
    return _replace(record, state="RECONCILING", reconciliation_id=reconciliation_id,
                    heartbeat_epoch_s=max(record.heartbeat_epoch_s, now_epoch_s))


def reconcile(record: LeaseRecord, *, outcome: str, evidence_sha256: str, now_epoch_s: int) -> LeaseRecord:
    if record.state not in ("UNKNOWN", "RECONCILING"):
        raise LeaseError("NOT_RECONCILABLE", f"lease is {record.state}")
    if outcome not in ("VERIFIED", "FAILED", "CANCELLED"):
        raise LeaseError("BAD_OUTCOME", "reconciliation outcome must be VERIFIED, FAILED or CANCELLED")
    _sha256(evidence_sha256, "evidence_sha256")
    state = {"VERIFIED": "RECONCILED_VERIFIED", "FAILED": "RECONCILED_FAILED",
             "CANCELLED": "CANCELLED"}[outcome]
    return _replace(record, state=state, reconciliation_evidence_sha256=evidence_sha256,
                    last_outcome=outcome, last_outcome_evidence_sha256=evidence_sha256,
                    heartbeat_epoch_s=max(record.heartbeat_epoch_s, now_epoch_s))


def cancel(record: LeaseRecord, *, reason: str, now_epoch_s: int) -> LeaseRecord:
    _nonempty(reason, "reason")
    if record.state in _TERMINAL:
        raise LeaseError("LEASE_TERMINAL", f"lease is {record.state}")
    return _replace(record, state="CANCELLED", cancellation_requested=True,
                    cancellation_reason=reason, heartbeat_epoch_s=max(record.heartbeat_epoch_s, now_epoch_s))


def migrate_v0_to_v1(data: Mapping[str, Any]) -> LeaseRecord:
    """A legacy record becomes an UNKNOWN v1 lease; it cannot write until reconciled."""
    if not isinstance(data, Mapping):
        raise LeaseError("MALFORMED_LEASE", "a legacy lease must be an object")
    required = ("lease_id", "task_id", "worker_id", "expires_epoch_s", "worktree")
    missing = [name for name in required if name not in data]
    if missing:
        raise LeaseError("MISSING_FIELD", f"legacy lease is missing {missing}")
    expires = int(data["expires_epoch_s"])
    issued = int(data.get("issued_epoch_s") or max(1, expires - 1))
    return LeaseRecord(
        schema=SCHEMA, lease_id=str(data["lease_id"]), task_id=str(data["task_id"]),
        worker_id=str(data["worker_id"]), agent_id=str(data.get("agent_id") or "legacy"),
        node=str(data.get("node") or "beta"), substrate=str(data.get("substrate") or "wsl2"),
        source_revision=str(data.get("source_revision") or "UNKNOWN"),
        policy_sha256=str(data.get("policy_sha256") or "0" * 64),
        grant_digest=str(data.get("grant_digest") or "0" * 64),
        intent_digest=str(data.get("intent_digest") or "0" * 64),
        fencing_token=1, parent_fencing_token=0,
        issued_epoch_s=issued, heartbeat_epoch_s=issued,
        expires_epoch_s=int(data["expires_epoch_s"]),
        spawn_budget=int(data.get("spawn_budget") or 1),
        memory_budget_mb=int(data.get("memory_budget_mb") or 1),
        output_budget_bytes=int(data.get("output_budget_bytes") or 1),
        wall_budget_ms=int(data.get("wall_budget_ms") or 1),
        worktree=str(data["worktree"]), state="UNKNOWN",
        cancellation_requested=False, cancellation_reason="",
        reconciliation_id="", reconciliation_evidence_sha256="",
    )


def _replace(record: LeaseRecord, **changes: Any) -> LeaseRecord:
    data = record.to_dict()
    data.update(changes)
    return LeaseRecord(**data)
