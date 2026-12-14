"""Durable lease runtime: acquisition, fencing, heartbeat, attenuation and recovery.

The store is operational state under ``$OSIRIS_HOME/run/subagent_leases.json``; it is not a
second evidence ledger. Task receipts keep their historical bytes. A lease that is lost
while its effects are uncertain becomes UNKNOWN/RECONCILING; it is never retried until
``reconcile`` records evidence.

Enforcement is at the boundary that mutates or dispatches:
  * ``FencedFileWriter`` checks the token immediately before an atomic write;
  * ``LeaseBoundKernel`` checks before and after ``exec_kernel.run``;
  * ``LeaseBoundTaskGraph`` checks before ``TaskGraphEngine.execute_node``.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ..research_ops import ResearchOpsError, ResourceLeaseManager, _exclusive_lockfile
from .lease_contract import (
    FencingViolation,
    LeaseError,
    LeaseRecord,
    on_lease_loss,
    write_with_token,
)
from .lease_contract import (
    cancel as cancel_record,
)
from .lease_contract import (
    heartbeat as heartbeat_record,
)
from .lease_contract import (
    reconcile as reconcile_record,
)
from .lease_contract import (
    transfer as transfer_record,
)

SCHEMA = "osiris.subagent-leases/v1"
DEFAULT_HEARTBEAT_TIMEOUT_S = 60


def _state_root(root: Any = None) -> Path:
    if root is not None:
        return Path(root).expanduser().resolve()
    env = os.environ.get("OSIRIS_HOME")
    return (Path(env).expanduser() if env else Path.home() / ".osiris").resolve()


def _now(now_epoch_s: Optional[int] = None) -> int:
    return int(time.time()) if now_epoch_s is None else int(now_epoch_s)


class LeaseStore:
    def __init__(self, state_root: Any = None, *, heartbeat_timeout_s: int = DEFAULT_HEARTBEAT_TIMEOUT_S) -> None:
        self.root = _state_root(state_root)
        self.run_dir = self.root / "run"
        self.path = self.run_dir / "subagent_leases.json"
        self._lock_path = self.run_dir / "subagent_leases.lock"
        if not isinstance(heartbeat_timeout_s, int) or heartbeat_timeout_s <= 0:
            raise LeaseError("BAD_HEARTBEAT_TIMEOUT", "heartbeat_timeout_s must be positive")
        self.heartbeat_timeout_s = heartbeat_timeout_s

    # ---------------------------------------------------------------- persistence

    def _load(self) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LeaseError("CORRUPT_LEASE_STORE", f"cannot read {self.path}: {exc}") from None
        records = raw.get("records", []) if isinstance(raw, dict) else []
        if not isinstance(records, list):
            raise LeaseError("CORRUPT_LEASE_STORE", "records must be a list")
        cleaned = [dict(item) for item in records if isinstance(item, dict)]
        if len(cleaned) != len(records):
            raise LeaseError("CORRUPT_LEASE_STORE", "a lease record is not an object")
        self._validate_records(cleaned)
        return cleaned

    @staticmethod
    def _validate_records(records: Sequence[Dict[str, Any]]) -> None:
        lease_ids = set()
        tokens = set()
        for item in records:
            lease_id = item.get("lease_id")
            token = item.get("fencing_token")
            if not isinstance(lease_id, str) or not lease_id:
                raise LeaseError("CORRUPT_LEASE_STORE", "a lease record has no lease_id")
            if lease_id in lease_ids:
                raise LeaseError("CORRUPT_LEASE_STORE", f"duplicate lease_id {lease_id!r}")
            lease_ids.add(lease_id)
            if not isinstance(token, int) or isinstance(token, bool) or token <= 0:
                raise LeaseError("CORRUPT_LEASE_STORE", f"lease {lease_id!r} has a bad token")
            key = (item.get("task_id"), token)
            if key in tokens:
                raise LeaseError("CORRUPT_LEASE_STORE", f"duplicate fencing token {token} for {key[0]!r}")
            tokens.add(key)

    def _save(self, records: List[Dict[str, Any]]) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        payload = {"schema": SCHEMA, "records": records, "updated_epoch_s": _now()}
        tmp = self.run_dir / (".subagent_leases." + str(os.getpid()) + ".tmp")
        data = json.dumps(payload, sort_keys=True, indent=2) + "\n"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    def _mutate(self, fn: Any) -> Any:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        with _exclusive_lockfile(self._lock_path):
            records = self._load()
            outcome = fn(records)
            self._save(records)
            return outcome

    # ---------------------------------------------------------------- queries

    def get(self, lease_id: str) -> LeaseRecord:
        for item in self._load():
            if item.get("lease_id") == lease_id:
                return LeaseRecord.from_dict(item)
        raise LeaseError("NO_LEASE", f"no lease {lease_id!r}")

    def records(self) -> List[Dict[str, Any]]:
        return self._load()

    # ---------------------------------------------------------------- lifecycle

    def acquire(self, *, task_id: str, worker_id: str, agent_id: str, node: str, substrate: str,
                source_revision: str, policy_sha256: str, grant_digest: str, intent_digest: str,
                worktree: str, ttl_s: int, spawn_budget: int = 1, memory_budget_mb: int = 512,
                output_budget_bytes: int = 1_048_576, wall_budget_ms: int = 300_000,
                now_epoch_s: Optional[int] = None, parent_lease_id: str = "") -> Dict[str, Any]:
        """Acquire a logical lease. The caller cannot choose its token or state."""
        now = _now(now_epoch_s)
        if ttl_s <= 0:
            raise LeaseError("BAD_TTL", "ttl_s must be positive")

        def mutate(records: List[Dict[str, Any]]) -> Dict[str, Any]:
            active = [r for r in records
                      if r.get("task_id") == task_id and r.get("state") == "ACTIVE"
                      and int(r.get("expires_epoch_s", 0)) > now]
            if active:
                current = LeaseRecord.from_dict(active[0])
                if current.worker_id == worker_id:
                    return {"record": current.to_dict(), "idempotent": True}
                raise LeaseError("LEASE_HELD", f"task {task_id!r} is held by {current.worker_id!r}")
            tokens = [int(r.get("fencing_token", 0)) for r in records if r.get("task_id") == task_id]
            previous = max(tokens) if tokens else 0
            prior = [r for r in records if r.get("task_id") == task_id]
            parent = prior[-1].get("lease_id", "") if prior else ""
            record = LeaseRecord(
                schema="osiris.subagent-lease/v1",
                lease_id="lease-" + hashlib.sha256(
                    f"{task_id}:{worker_id}:{now}:{previous + 1}".encode("utf-8")).hexdigest()[:16],
                task_id=task_id, worker_id=worker_id, agent_id=agent_id,
                node=node, substrate=substrate, source_revision=source_revision,
                policy_sha256=policy_sha256, grant_digest=grant_digest, intent_digest=intent_digest,
                fencing_token=previous + 1, parent_fencing_token=previous,
                issued_epoch_s=now, heartbeat_epoch_s=now, expires_epoch_s=now + ttl_s,
                spawn_budget=spawn_budget, memory_budget_mb=memory_budget_mb,
                output_budget_bytes=output_budget_bytes, wall_budget_ms=wall_budget_ms,
                worktree=worktree, state="ACTIVE", cancellation_requested=False,
                cancellation_reason="", reconciliation_id="", reconciliation_evidence_sha256="",
                parent_lease_id=parent_lease_id or parent,
            )
            records.append(record.to_dict())
            return {"record": record.to_dict(), "idempotent": False}

        return self._mutate(mutate)

    def heartbeat(self, lease_id: str, *, fencing_token: int, extend_s: int,
                  now_epoch_s: Optional[int] = None) -> LeaseRecord:
        now = _now(now_epoch_s)

        def mutate(records: List[Dict[str, Any]]) -> LeaseRecord:
            for index, item in enumerate(records):
                if item.get("lease_id") == lease_id:
                    renewed = heartbeat_record(LeaseRecord.from_dict(item), fencing_token=fencing_token,
                                               now_epoch_s=now, extend_s=extend_s)
                    records[index] = renewed.to_dict()
                    return renewed
            raise LeaseError("NO_LEASE", f"no lease {lease_id!r}")

        return self._mutate(mutate)

    def transfer(self, lease_id: str, *, new_token: int, worker_id: str, agent_id: str,
                 now_epoch_s: Optional[int] = None) -> LeaseRecord:
        now = _now(now_epoch_s)

        def mutate(records: List[Dict[str, Any]]) -> LeaseRecord:
            for index, item in enumerate(records):
                if item.get("lease_id") == lease_id:
                    taken = transfer_record(LeaseRecord.from_dict(item), new_token=new_token,
                                            worker_id=worker_id, agent_id=agent_id, now_epoch_s=now)
                    records[index] = taken.to_dict()
                    return taken
            raise LeaseError("NO_LEASE", f"no lease {lease_id!r}")

        return self._mutate(mutate)

    def cancel(self, lease_id: str, *, reason: str, now_epoch_s: Optional[int] = None) -> LeaseRecord:
        now = _now(now_epoch_s)

        def mutate(records: List[Dict[str, Any]]) -> LeaseRecord:
            for index, item in enumerate(records):
                if item.get("lease_id") == lease_id:
                    cancelled = cancel_record(LeaseRecord.from_dict(item), reason=reason, now_epoch_s=now)
                    records[index] = cancelled.to_dict()
                    return cancelled
            raise LeaseError("NO_LEASE", f"no lease {lease_id!r}")

        return self._mutate(mutate)

    def complete(self, lease_id: str, *, fencing_token: int, outcome: str,
                 evidence_sha256: str, now_epoch_s: Optional[int] = None) -> LeaseRecord:
        now = _now(now_epoch_s)

        def mutate(records: List[Dict[str, Any]]) -> LeaseRecord:
            for index, item in enumerate(records):
                if item.get("lease_id") == lease_id:
                    record = LeaseRecord.from_dict(item)
                    write_with_token(record, fencing_token=fencing_token, now_epoch_s=now)
                    data = record.to_dict()
                    data.update(state="RELEASED", last_outcome=outcome,
                                last_outcome_evidence_sha256=evidence_sha256,
                                heartbeat_epoch_s=max(record.heartbeat_epoch_s, now))
                    done = LeaseRecord(**data)
                    records[index] = done.to_dict()
                    return done
            raise LeaseError("NO_LEASE", f"no lease {lease_id!r}")

        return self._mutate(mutate)

    def check_writer(self, lease_id: str, *, fencing_token: int,
                     now_epoch_s: Optional[int] = None) -> LeaseRecord:
        record = self.get(lease_id)
        write_with_token(record, fencing_token=fencing_token, now_epoch_s=_now(now_epoch_s))
        return record

    def fenced_mutation(self, lease_id: str, *, fencing_token: int,
                        now_epoch_s: Optional[int], mutate: Any) -> Any:
        """Validate the token and run ``mutate(record)`` while holding the store lock.

        A transfer, cancel or recovery cannot interleave between validation and the
        mutation. The mutation is the protected resource boundary.
        """
        now = _now(now_epoch_s)

        def op(records: List[Dict[str, Any]]) -> Any:
            for item in records:
                if item.get("lease_id") == lease_id:
                    record = LeaseRecord.from_dict(item)
                    write_with_token(record, fencing_token=fencing_token, now_epoch_s=now)
                    return mutate(record)
            raise LeaseError("NO_LEASE", f"no lease {lease_id!r}")

        return self._mutate(op)

    def recover(self, *, now_epoch_s: Optional[int] = None) -> int:
        """Expire silent ACTIVE leases into UNKNOWN/RECONCILING. Never into FAILED."""
        now = _now(now_epoch_s)

        def mutate(records: List[Dict[str, Any]]) -> int:
            changed = 0
            for index, item in enumerate(records):
                if item.get("state") != "ACTIVE":
                    continue
                record = LeaseRecord.from_dict(item)
                expired = now >= record.expires_epoch_s
                silent = now - record.heartbeat_epoch_s > self.heartbeat_timeout_s
                if expired or silent:
                    lost = on_lease_loss(record, now_epoch_s=now, effects_uncertain=True,
                                         reconciliation_available=True)
                    records[index] = lost.to_dict()
                    changed += 1
            return changed

        return self._mutate(mutate)

    def reconcile(self, lease_id: str, *, outcome: str, evidence_sha256: str,
                  now_epoch_s: Optional[int] = None) -> LeaseRecord:
        now = _now(now_epoch_s)

        def mutate(records: List[Dict[str, Any]]) -> LeaseRecord:
            for index, item in enumerate(records):
                if item.get("lease_id") == lease_id:
                    done = reconcile_record(LeaseRecord.from_dict(item), outcome=outcome,
                                            evidence_sha256=evidence_sha256, now_epoch_s=now)
                    records[index] = done.to_dict()
                    return done
            raise LeaseError("NO_LEASE", f"no lease {lease_id!r}")

        return self._mutate(mutate)

    def attenuate(self, parent_lease_id: str, *, fencing_token: int, task_id: str, worker_id: str,
                  agent_id: str, ttl_s: int, spawn_budget: int, memory_budget_mb: int,
                  output_budget_bytes: int, wall_budget_ms: int,
                  now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        """Create a child lease whose budgets cannot exceed the parent's remaining authority."""
        now = _now(now_epoch_s)
        parent = self.check_writer(parent_lease_id, fencing_token=fencing_token, now_epoch_s=now)
        if parent.spawn_budget < 2:
            raise LeaseError("SPAWN_BUDGET_EXHAUSTED", "the parent has no child slot")
        if spawn_budget > parent.spawn_budget - 1:
            raise LeaseError("BUDGET_ATTENUATION", "child spawn_budget exceeds the parent")
        for name, value, limit in (("memory_budget_mb", memory_budget_mb, parent.memory_budget_mb),
                                   ("output_budget_bytes", output_budget_bytes, parent.output_budget_bytes),
                                   ("wall_budget_ms", wall_budget_ms, parent.wall_budget_ms)):
            if value > limit:
                raise LeaseError("BUDGET_ATTENUATION", f"child {name} exceeds the parent")
        return self.acquire(
            task_id=task_id, worker_id=worker_id, agent_id=agent_id,
            node=parent.node, substrate=parent.substrate, source_revision=parent.source_revision,
            policy_sha256=parent.policy_sha256, grant_digest=parent.grant_digest,
            intent_digest=parent.intent_digest, worktree=parent.worktree, ttl_s=ttl_s,
            spawn_budget=spawn_budget, memory_budget_mb=memory_budget_mb,
            output_budget_bytes=output_budget_bytes, wall_budget_ms=wall_budget_ms,
            now_epoch_s=now, parent_lease_id=parent_lease_id,
        )


class FencedFileWriter:
    """Atomic writes gated by the lease's current fencing token.

    Validation and the write happen under the store lock, so a transfer cannot interleave
    between the two.
    """

    def __init__(self, store: LeaseStore, root: Any) -> None:
        self.store = store
        self.root = Path(root).expanduser().resolve()

    def write(self, *, lease_id: str, fencing_token: int, path: Any, data: bytes,
              now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        target = Path(path).expanduser().resolve()
        if target != self.root and self.root not in target.parents:
            raise LeaseError("OUTSIDE_ROOT", f"{target} is outside {self.root}")

        def mutate(_record: Any) -> Dict[str, Any]:
            _atomic_write(target, data)
            return {"path": str(target), "sha256": hashlib.sha256(data).hexdigest()}

        return self.store.fenced_mutation(lease_id, fencing_token=fencing_token,
                                          now_epoch_s=now_epoch_s, mutate=mutate)


class FencedArtifactPromotion:
    """Promote a staged subprocess output into authoritative state under the current token.

    A subprocess cannot fence its own writes. It writes to a staging directory; only this
    fenced promotion moves the bytes into the protected root, and a stale token is refused.
    """

    def __init__(self, store: LeaseStore, root: Any) -> None:
        self.store = store
        self.root = Path(root).expanduser().resolve()

    def promote(self, *, lease_id: str, fencing_token: int, staging_path: Any, target_path: Any,
                now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        staging = Path(staging_path).expanduser().resolve()
        target = Path(target_path).expanduser().resolve()
        if target != self.root and self.root not in target.parents:
            raise LeaseError("OUTSIDE_ROOT", f"{target} is outside {self.root}")
        if not staging.is_file():
            raise LeaseError("NO_STAGING", f"staging file {staging} does not exist")
        data = staging.read_bytes()

        def mutate(_record: Any) -> Dict[str, Any]:
            _atomic_write(target, data)
            return {"path": str(target), "sha256": hashlib.sha256(data).hexdigest()}

        result = self.store.fenced_mutation(lease_id, fencing_token=fencing_token,
                                            now_epoch_s=now_epoch_s, mutate=mutate)
        staging.unlink()
        return result


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".lease-tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)


class LeaseBoundKernel:
    """Run the execution kernel only while the lease is current; a lost lease is UNKNOWN."""

    def __init__(self, store: LeaseStore, *, resource_leases: Optional[ResourceLeaseManager] = None) -> None:
        self.store = store
        self.resource_leases = resource_leases

    def run(self, *, lease_id: str, fencing_token: int, now_epoch_s: Optional[int] = None,
            workload: Optional[str] = None, workload_ttl_s: int = 900, **kernel_kwargs: Any) -> Dict[str, Any]:
        from .. import exec_kernel

        self.store.check_writer(lease_id, fencing_token=fencing_token, now_epoch_s=now_epoch_s)
        lease_ctx = None
        if workload:
            manager = self.resource_leases or ResourceLeaseManager(osiris_home=self.store.root)
            try:
                lease_ctx = manager.lease(workload, holder=lease_id, ttl_seconds=workload_ttl_s)
                lease_ctx.__enter__()
            except ResearchOpsError as exc:
                return {"lease_state": "LEASE_DENIED", "result": None, "reason": str(exc)}
        try:
            result = exec_kernel.run(**kernel_kwargs)
        finally:
            if lease_ctx is not None:
                lease_ctx.__exit__(None, None, None)
        try:
            self.store.check_writer(lease_id, fencing_token=fencing_token, now_epoch_s=now_epoch_s)
        except LeaseError as exc:
            return {"lease_state": "UNKNOWN", "result": result,
                    "reason": f"lease changed during the effect: {exc.code}", "retry": False}
        return {"lease_state": "ACTIVE", "result": result, "retry": True}


class LeaseBoundTaskGraph:
    """Check the lease before dispatching a task-graph node; never retry on a lost lease."""

    def __init__(self, engine: Any, store: LeaseStore) -> None:
        self.engine = engine
        self.store = store

    def execute_node(self, graph_id: str, node_id: str, *, lease_id: str, fencing_token: int,
                     now_epoch_s: Optional[int] = None, **kwargs: Any) -> Dict[str, Any]:
        self.store.check_writer(lease_id, fencing_token=fencing_token, now_epoch_s=now_epoch_s)
        try:
            result = self.engine.execute_node(graph_id, node_id, **kwargs)
        except FencingViolation as exc:
            return {"lease_state": "UNKNOWN", "result": exc.result,
                    "reason": f"lease changed during execute_node: {exc.code}", "retry": False}
        try:
            self.store.check_writer(lease_id, fencing_token=fencing_token, now_epoch_s=now_epoch_s)
        except LeaseError as exc:
            return {"lease_state": "UNKNOWN", "result": result,
                    "reason": f"lease changed during execute_node: {exc.code}", "retry": False}
        return {"lease_state": "ACTIVE", "result": result, "retry": True}


class LeaseBoundWorkPackage:
    """Check the lease around a work-package operation; a lost lease is UNKNOWN, not retried."""

    def __init__(self, registry: Any, store: LeaseStore) -> None:
        self.registry = registry
        self.store = store

    def run(self, task_id: str, name: str, argv: Any, *, lease_id: str, fencing_token: int,
            now_epoch_s: Optional[int] = None, **kwargs: Any) -> Dict[str, Any]:
        self.store.check_writer(lease_id, fencing_token=fencing_token, now_epoch_s=now_epoch_s)
        result = self.registry.run_and_record(task_id, name, argv, **kwargs)
        try:
            self.store.check_writer(lease_id, fencing_token=fencing_token, now_epoch_s=now_epoch_s)
        except LeaseError as exc:
            return {"lease_state": "UNKNOWN", "status": "UNKNOWN", "registry_result": result,
                    "reason": f"lease changed during the operation: {exc.code}", "retry": False}
        return {"lease_state": "ACTIVE", "status": result.get("status"), "registry_result": result,
                "retry": True}
