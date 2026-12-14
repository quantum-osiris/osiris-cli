"""Durable work-package state on top of the existing `research_ops.TaskCoordinator` task envelopes.

A long agent session can be cut off at any point (a usage limit, a killed process, a WSL restart). So every
work package (WP) keeps its state in the existing flock-locked, atomically written and JCS-sealed task envelope
`$OSIRIS_HOME/tasks/<task_id>.json` (`osiris.research.task.v1`), under one added key, `work_package`
(`osiris.work-package.v1`). This is not a second store. The block holds the following:

- **Identity:** repository, branch, worktree, `base_sha`, `head_sha` and the remote PR. Values are always read
  from git, never typed in by hand.
- **Progress:** `completed_steps`, `next_step`, `blockers`, `authorization_required`, `acceptance_tests` and
  `artifact_hashes`.
- **Operations:** one receipt per expensive operation.
  - **Before it starts:** `run_and_record` persists the command, its working directory and the acceptance
    criteria, with status `STARTED` and the worker pid.
  - **Execution:** the command goes through `osiris_cli.exec_kernel.run`, which classifies it, scrubs the
    environment, mints and verifies a single-use grant, enforces the substrate horizon, writes an artifact
    hash and appends one exec-journal receipt. `origin="model"` cannot run an ASK command without an
    explicit operator `confirm`; a DENY is recorded as `DENIED`, never as a pass.
  - **Afterwards:** it records the real exit code, the duration, pytest counts if any, and the sha256 of the
    complete log. The log is kept under `$OSIRIS_HOME/tasks/logs/<task_id>/`, not in a scratchpad.
  - **Duplicates:** an operation whose name is already `STARTED` by a live pid is refused.
  - **Interruptions:** `reconcile` marks a `STARTED` operation whose pid is gone as `INTERRUPTED`.
- **Remote integration:** `reconcile` re-reads git (is `head_sha` an ancestor of `origin/main`? does the
  worktree still exist and is it dirty?) and records what it saw.

Work-package status (`WP_STATUSES`) is separate from the envelope's own status, which follows these rules:

| work package | envelope |
|---|---|
| PENDING | PENDING |
| IN_PROGRESS | IN_PROGRESS |
| BLOCKED | BLOCKED |
| AWAITING_AUTHORIZATION | GATE_WAITING |
| INTEGRATED | AUDITOR_REVIEW |
| SUPERSEDED | BLOCKED |

`VERIFIED` stays reserved for the independent `audit_task` path.

Durable execution (S118 P1) adds four things to the same block:

- **Dependencies.** `depends_on` lists task ids. `runnable()` orders packages so dependencies come first. A package
  is runnable only when every dependency is INTEGRATED, nothing waits on authorization, no blocker is open, no
  operation is running, and no other live worker holds it. A dependency cycle is reported, never broken.
- **Claims.** `agent` is a proposed assignment. A worker accepts the work with `claim()`, which records its agent,
  pid and host. A claim by a live process on this host excludes other agents, from the package itself and from any
  active package whose `allowed_write_paths` overlap it. A claim whose process is gone can be taken over; the old
  claim moves to `claim_history`. A claim from another host cannot be checked and is treated as live.
- **Resumption.** `resume_operation()` reconciles first, then re-runs the last INTERRUPTED, FAILED, TIMED_OUT or
  LEASE_DENIED attempt of an operation. It reuses the recorded argv, cwd, acceptance, timeout and lease, and
  persists the attempt the same way `run_and_record` does.
- **Bounded retries.** These follow research_ops' refinement rule. An operation gets at most
  MAX_REFINEMENT_ROUNDS attempts, interruptions included, and two identical failures stop it at once. In either case
  the package becomes BLOCKED with the reason as a blocker. `resolve_blocker()` closes a blocker with a note and
  keeps it in `resolutions`. Nothing here clears `authorization_required`: that takes the operator, outside this
  module.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from .exec_kernel import (
    ExecJournal,
    canon,
    default_artifacts_dir,
    default_journal_path,
    time_limit,
)
from .exec_kernel import (
    run as kernel_run,
)
from .exec_policy import Classification, CommandRequest, load_policy
from .orchestration.lease_contract import LeaseError, LeaseRecord, on_lease_loss
from .orchestration.lease_runtime import LeaseStore
from .research_ops import (
    MAX_REFINEMENT_ROUNDS,
    ResearchOpsError,
    ResourceLeaseManager,
    TaskCoordinator,
    _exclusive_lockfile,
    _paths_overlap,
    _pid_alive,
    _utc_now,
)

SCHEMA = "osiris.work-package.v1"
WP_STATUSES = ("PENDING", "IN_PROGRESS", "BLOCKED", "AWAITING_AUTHORIZATION", "INTEGRATED", "SUPERSEDED")
_ENVELOPE_STATUS = {"PENDING": "PENDING", "IN_PROGRESS": "IN_PROGRESS", "BLOCKED": "BLOCKED",
                    "AWAITING_AUTHORIZATION": "GATE_WAITING", "INTEGRATED": "AUDITOR_REVIEW",
                    "SUPERSEDED": "BLOCKED"}
_LIST_FIELDS = ("completed_steps", "acceptance_tests", "artifact_hashes", "blockers", "authorization_required",
                "depends_on")
FINAL_STATUSES = ("INTEGRATED", "SUPERSEDED")
RETRYABLE = ("INTERRUPTED", "FAILED", "TIMED_OUT", "LEASE_DENIED")
MAX_ATTEMPTS = MAX_REFINEMENT_ROUNDS
_UNSET: Any = object()
_SCALAR_FIELDS = ("repository", "branch", "worktree", "base_sha", "head_sha", "next_step", "pr", "agent")
_PYTEST_SUMMARY = re.compile(r"^(?:=+ )?((?:\d+ [a-z]+(?:, )?)+) in [0-9.]+s", re.M)
_PYTEST_COUNT = re.compile(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|deselected)")


class WorkPackageError(ResearchOpsError):
    """Raised instead of recording a state transition that is not supported by evidence."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """Read-only git observation. This is a probe, not an execution path for work."""
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=120)


def git_observation(worktree: Path, main_ref: str = "origin/main") -> Dict[str, Any]:
    """What git says about a worktree right now (no fetch; call `git fetch` first for fresh remote state)."""
    wt = Path(worktree)
    if not (wt / ".git").exists():
        return {"worktree_exists": False}
    head = _git(wt, "rev-parse", "HEAD").stdout.strip()
    main = _git(wt, "rev-parse", main_ref).stdout.strip()
    anc = _git(wt, "merge-base", "--is-ancestor", head, main_ref).returncode == 0 if head and main else None
    dirty = [ln for ln in _git(wt, "status", "--porcelain").stdout.splitlines() if ln.strip()]
    return {"worktree_exists": True, "branch": _git(wt, "branch", "--show-current").stdout.strip() or None,
            "head_sha": head or None, "main_ref": main_ref, "main_sha": main or None,
            "head_in_main": anc, "dirty_paths": dirty[:50], "dirty_count": len(dirty),
            "observed_utc": _utc_now()}


def pytest_counts(text: str) -> Optional[Dict[str, int]]:
    """Counts from the last pytest summary line, or None if there is none."""
    lines = [m.group(1) for m in _PYTEST_SUMMARY.finditer(text)]
    if not lines:
        return None
    return {k.rstrip("s") if k.startswith("error") else k: int(n) for n, k in _PYTEST_COUNT.findall(lines[-1])}


class WorkPackageRegistry:
    def __init__(self, coordinator: Optional[TaskCoordinator] = None, *,
                 exec_journal: Optional[ExecJournal] = None,
                 artifacts_dir: Optional[Any] = None,
                 lease_store: Optional[LeaseStore] = None) -> None:
        self.coord = coordinator or TaskCoordinator()
        self.logs_root = self.coord.tasks_dir / "logs"
        # One canonical journal for every effectful operation. Tests redirect it with
        # OSIRIS_EXEC_JOURNAL; production uses ~/.osiris/exec_journal.jsonl.
        self.exec_journal = exec_journal if exec_journal is not None else ExecJournal(default_journal_path())
        self.artifacts_dir = Path(artifacts_dir) if artifacts_dir is not None else Path(default_artifacts_dir())
        self.lease_store = lease_store if lease_store is not None else LeaseStore(self.coord.state_root)

    # ------------------------------------------------------------------ envelope access

    def _mutate(self, task_id: str, fn: Any) -> Dict[str, Any]:
        with _exclusive_lockfile(self.coord._lock_path):
            task = self.coord.load_task(task_id)
            wp = dict(task.get("work_package") or {})
            fn(task, wp)
            task["work_package"] = wp
            return self.coord._write_task_unlocked(task)

    def ensure(self, task_id: str, *, wp_id: str, owner_role: str, description: str,
               allowed_write_paths: Sequence[str], repository: str, agent: str = "claude") -> Dict[str, Any]:
        """Create the envelope and its work-package block if absent; idempotent otherwise."""
        try:
            task = self.coord.load_task(task_id)
        except FileNotFoundError:
            task = self.coord.create_task(task_id=task_id, owner=owner_role, description=description,
                                          allowed_write_paths=allowed_write_paths)
        if task.get("work_package"):
            return task

        def init(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            wp.update({"schema": SCHEMA, "id": wp_id, "agent": agent, "repository": repository,
                       "status": "PENDING", "operations": [], "observations": [],
                       **{f: [] for f in _LIST_FIELDS},
                       **{f: None for f in _SCALAR_FIELDS if f not in ("repository", "agent")}})
        return self._mutate(task_id, init)

    def get(self, task_id: str) -> Dict[str, Any]:
        return self.coord.load_task(task_id)

    def update(self, task_id: str, *, status: Optional[str] = None, append: Optional[Mapping[str, Any]] = None,
               **scalars: Any) -> Dict[str, Any]:
        """Set scalar fields, append to list fields, and/or change status, atomically."""
        if status is not None and status not in WP_STATUSES:
            raise WorkPackageError(f"unknown work-package status {status!r}; expected one of {WP_STATUSES}")
        bad = set(scalars) - set(_SCALAR_FIELDS)
        if bad:
            raise WorkPackageError(f"unknown work-package fields {sorted(bad)}")
        bad_lists = set(append or {}) - set(_LIST_FIELDS)
        if bad_lists:
            raise WorkPackageError(f"unknown work-package list fields {sorted(bad_lists)}")
        for key in ("base_sha", "head_sha"):
            if scalars.get(key) is not None and not re.fullmatch(r"[0-9a-f]{40}", str(scalars[key])):
                raise WorkPackageError(f"{key} must be a full 40-hex git SHA read from git, got {scalars[key]!r}")
        if scalars.get("worktree") is not None and not os.path.isabs(str(scalars["worktree"])):
            # reconcile() re-reads git there; a relative path would be resolved against whatever
            # directory the reader happens to run in (S118 P1: /reconcile, /resume).
            raise WorkPackageError(f"worktree must be an absolute path, got {scalars['worktree']!r}")

        def mut(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            if not wp:
                raise WorkPackageError(f"{task_id} has no work_package block; call ensure() first")
            wp.update(scalars)
            for k, items in (append or {}).items():
                vals = items if isinstance(items, list) else [items]
                wp[k] = list(wp.get(k) or []) + [v for v in vals if v not in (wp.get(k) or [])]
            if status is not None:
                wp["status"] = status
                t["status"] = _ENVELOPE_STATUS[status]
        return self._mutate(task_id, mut)

    # ------------------------------------------------------------------ operations

    def run_and_record(self, task_id: str, name: str, argv: Sequence[str], *, cwd: Path,
                       acceptance: str, env: Optional[Mapping[str, str]] = None, timeout: float = 3600.0,
                       lease_workload: Optional[str] = None, agent: Optional[str] = None,
                       origin: str = "model",
                       confirm: Optional[Callable[[str, Classification], bool]] = None,
                       lease_store: Optional[LeaseStore] = None,
                       lease_id: Optional[str] = None,
                       fencing_token: Optional[int] = None,
                       now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        """Persist intent, run `argv` through the execution kernel, persist the result.

        The kernel is the only path that spawns a process: it classifies the argv, scrubs the
        environment, mints and verifies a single-use grant, enforces the substrate horizon,
        captures an artifact hash and appends one exec-journal receipt. `origin="model"` (the
        default) can never run an ASK command without an explicit `confirm` callback, and a
        DENY stays a DENIED operation with no exit code.

        With `agent`, the run is refused while another agent holds a live claim on the package.
        Every operation also acquires or validates a `LeaseStore` fencing token before spawning
        and re-verifies it immediately after execution so stale/expired leases turn into `UNKNOWN`
        rather than a false pass.
        """
        if (lease_id is not None) != (fencing_token is not None):
            raise WorkPackageError("lease_id and integer fencing_token are required together")
        if fencing_token is not None and (not isinstance(fencing_token, int) or isinstance(fencing_token, bool)):
            raise WorkPackageError("fencing_token must be an integer")

        active_store = lease_store if lease_store is not None else self.lease_store
        explicit_lease_record: Optional[LeaseRecord] = None
        if lease_id is not None and fencing_token is not None:
            explicit_lease_record = active_store.check_writer(
                lease_id, fencing_token=fencing_token, now_epoch_s=now_epoch_s
            )

        log_dir = self.logs_root / task_id
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:60]
        log_path = log_dir / f"{stamp}-{safe}.log"
        effective_timeout = time_limit(timeout)
        receipt: Dict[str, Any] = {
            "name": name, "argv": list(argv), "cwd": str(cwd), "acceptance": acceptance,
            "status": "STARTED", "started_utc": _utc_now(), "pid": os.getpid(), "log": str(log_path),
            "timeout_s": timeout, "effective_timeout_s": effective_timeout,
            "lease_workload": lease_workload, "agent": agent, "origin": origin,
        }

        auto_lease_denied: Optional[str] = None
        active_lease_id: Optional[str] = None
        active_fencing_token: Optional[int] = None
        auto_acquired = False

        if explicit_lease_record is not None:
            active_lease_id = explicit_lease_record.lease_id
            active_fencing_token = explicit_lease_record.fencing_token
            receipt["lease"] = {
                "lease_id": explicit_lease_record.lease_id,
                "fencing_token": explicit_lease_record.fencing_token,
                "issued_epoch_s": explicit_lease_record.issued_epoch_s,
                "expires_epoch_s": explicit_lease_record.expires_epoch_s,
                "state": "ACTIVE",
                "auto_acquired": False,
            }
        elif not env:
            try:
                _, pol_sha = load_policy()
            except Exception:
                pol_sha = "0" * 64
            intent_sha = hashlib.sha256(
                canon(
                    {
                        "task_id": task_id,
                        "name": name,
                        "argv": [str(tok) for tok in argv],
                        "cwd": str(cwd),
                    }
                ).encode("utf-8")
            ).hexdigest()
            grant_sha = hashlib.sha256(f"{origin}:{task_id}:{name}".encode("utf-8")).hexdigest()
            worktree_str = str(Path(cwd).expanduser().resolve())
            if not worktree_str.startswith("/") or worktree_str == "/":
                worktree_str = str(self.coord.state_root)
            ttl_s = max(60, int(effective_timeout) + 60)
            substrate = "termux" if os.environ.get("TERMUX_VERSION") else "wsl2"
            try:
                acq = active_store.acquire(
                    task_id=f"wp:{task_id}:{name}",
                    worker_id=f"wp-{agent or 'worker'}-{os.getpid()}-{int(time.time() * 1000)}",
                    agent_id=str(agent or "work-package-worker"),
                    node="beta",
                    substrate=substrate,
                    source_revision="UNKNOWN",
                    policy_sha256=pol_sha if re.fullmatch(r"[0-9a-f]{64}", pol_sha) else ("0" * 64),
                    grant_digest=grant_sha,
                    intent_digest=intent_sha,
                    worktree=worktree_str,
                    ttl_s=ttl_s,
                    now_epoch_s=now_epoch_s,
                )["record"]
                active_lease_id = str(acq["lease_id"])
                active_fencing_token = int(acq["fencing_token"])
                auto_acquired = True
                receipt["lease"] = {
                    "lease_id": active_lease_id,
                    "fencing_token": active_fencing_token,
                    "issued_epoch_s": int(acq["issued_epoch_s"]),
                    "expires_epoch_s": int(acq["expires_epoch_s"]),
                    "state": "ACTIVE",
                    "auto_acquired": True,
                }
            except LeaseError as exc:
                auto_lease_denied = f"LEASE_DENIED: {exc}"
                receipt["lease"] = {
                    "lease_id": None,
                    "fencing_token": None,
                    "state": "LEASE_DENIED",
                    "reason": str(exc),
                    "auto_acquired": True,
                }

        def start(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            held = wp.get("claim")
            if agent is not None and held and held.get("agent") != agent and _claim_live(held):
                raise WorkPackageError(f"{task_id} is claimed by {held['agent']} (pid {held['pid']} on "
                                       f"{held['host']}); {agent} may not run operations on it")
            receipt["attempt"] = 1 + sum(1 for op in wp.get("operations") or [] if op.get("name") == name)
            for op in wp.get("operations") or []:
                if op.get("name") == name and op.get("status") == "STARTED" and _pid_alive(int(op.get("pid", 0))):
                    raise WorkPackageError(f"operation {name!r} is already running (pid {op['pid']})")
            wp["operations"] = list(wp.get("operations") or []) + [receipt]
        try:
            self._mutate(task_id, start)
        except BaseException:
            if auto_acquired and active_lease_id is not None:
                try:
                    active_store.cancel(
                        active_lease_id, reason="operation refused before start", now_epoch_s=now_epoch_s
                    )
                except Exception:
                    pass
            raise

        def finish(result: Dict[str, Any]) -> None:
            def mut(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
                ops = list(wp.get("operations") or [])
                for op in reversed(ops):
                    if op.get("name") == name and op.get("started_utc") == receipt["started_utc"]:
                        op.update(result)
                        break
                wp["operations"] = ops
            self._mutate(task_id, mut)

        if env:
            receipt.update({
                "status": "DENIED", "exit_code": None, "finished_utc": _utc_now(),
                "denied_reason": "env overrides are not forwarded through the execution kernel; "
                                 "use the scrubbed inherited environment",
                "kernel": {"decision": "DENY", "reasons": ["env override refused"]},
            })
            log_path.write_text(receipt["denied_reason"] + "\n", encoding="utf-8")
            receipt["log_sha256"] = hashlib.sha256(log_path.read_bytes()).hexdigest()
            finish(dict(receipt))
            return dict(receipt)

        t0 = time.monotonic()
        lease_ctx = None
        kernel_result = None
        failure: Optional[str] = auto_lease_denied
        if failure is None:
            try:
                if active_lease_id is not None and active_fencing_token is not None:
                    active_store.check_writer(
                        active_lease_id, fencing_token=active_fencing_token, now_epoch_s=now_epoch_s
                    )
                if lease_workload:
                    lease_ctx = ResourceLeaseManager(osiris_home=self.coord.state_root).lease(
                        lease_workload, holder=f"{task_id}:{name}", ttl_seconds=effective_timeout + 300)
                    lease_ctx.__enter__()
                kernel_result = kernel_run(
                    CommandRequest(argv=tuple(str(token) for token in argv), cwd=str(cwd),
                                   origin=origin, timeout_s=effective_timeout, root=str(cwd)),
                    confirm=confirm,
                    journal=self.exec_journal,
                    artifacts_dir=self.artifacts_dir,
                )
            except ResearchOpsError as exc:
                failure = f"LEASE_DENIED: {exc}"
            except LeaseError as exc:
                failure = f"LEASE_DENIED: {exc}"
            except Exception as exc:  # noqa: BLE001 - a terminal receipt is mandatory
                failure = f"ERROR: {type(exc).__name__}: {str(exc)[:200]}"
            finally:
                if lease_ctx is not None:
                    lease_ctx.__exit__(None, None, None)

        if failure is not None:
            outcome, exit_code = ("LEASE_DENIED" if failure.startswith("LEASE_DENIED") else "ERROR"), None
            log_text = failure + "\n"
            kernel_meta: Dict[str, Any] = {"decision": outcome, "reasons": [failure]}
        else:
            assert kernel_result is not None
            exit_code = kernel_result.exit_code
            if kernel_result.decision in ("DENY", "ASK_DECLINED"):
                outcome = "DENIED"
            elif kernel_result.decision == "ERROR":
                outcome = "ERROR"
            elif kernel_result.decision == "TIMEOUT" or kernel_result.timed_out:
                outcome = "TIMED_OUT"
            elif exit_code == 0:
                outcome = "PASSED"
            else:
                outcome = "FAILED"
            log_text = (
                f"argv: {list(argv)}\ncwd: {cwd}\n"
                f"kernel_decision: {kernel_result.decision}\n"
                f"kernel_reasons: {'; '.join(kernel_result.reasons)}\n"
                f"grant_id: {kernel_result.grant_id}\n"
                f"kernel_receipt_id: {kernel_result.receipt_id}\n"
                f"--- stdout ---\n{kernel_result.stdout_view}\n"
                f"--- stderr ---\n{kernel_result.stderr_view}\n"
            )
            if kernel_result.combined_tail and kernel_result.combined_tail not in log_text:
                log_text += f"--- combined tail ---\n{kernel_result.combined_tail}\n"
            kernel_meta = {
                "decision": kernel_result.decision,
                "receipt_id": kernel_result.receipt_id,
                "grant_id": kernel_result.grant_id,
                "reasons": list(kernel_result.reasons),
                "containment_level": kernel_result.containment_level,
                "artifact_sha256": kernel_result.artifact_sha256,
                "combined_sha256": kernel_result.combined_sha256,
                "combined_bytes": kernel_result.combined_bytes,
                "timed_out": kernel_result.timed_out,
                "truncated": kernel_result.truncated,
            }

        log_path.write_text(log_text, encoding="utf-8")
        data = log_path.read_bytes()
        log_sha = hashlib.sha256(data).hexdigest()

        lease_meta = dict(receipt.get("lease") or {})
        if active_lease_id is not None and active_fencing_token is not None:
            try:
                active_store.check_writer(
                    active_lease_id, fencing_token=active_fencing_token, now_epoch_s=now_epoch_s
                )
            except LeaseError as lease_exc:
                if lease_exc.code == "LEASE_EXPIRED":
                    try:
                        active_store.recover(now_epoch_s=now_epoch_s)
                    except Exception:
                        pass
                outcome = "UNKNOWN"
                lease_meta.update(
                    {
                        "state": "UNKNOWN",
                        "violation_code": lease_exc.code,
                        "reason": lease_exc.message,
                    }
                )
            else:
                if auto_acquired:
                    lease_outcome = (
                        "VERIFIED"
                        if outcome == "PASSED"
                        else ("CANCELLED" if outcome == "DENIED" else "FAILED")
                    )
                    ev_sha = str(kernel_meta.get("artifact_sha256") or log_sha)
                    if not re.fullmatch(r"[0-9a-f]{64}", ev_sha):
                        ev_sha = log_sha
                    try:
                        active_store.complete(
                            active_lease_id,
                            fencing_token=active_fencing_token,
                            outcome=lease_outcome,
                            evidence_sha256=ev_sha,
                            now_epoch_s=now_epoch_s,
                        )
                        lease_meta.update({"state": "RELEASED", "outcome": lease_outcome})
                    except LeaseError as lease_exc:
                        outcome = "UNKNOWN"
                        lease_meta.update(
                            {
                                "state": "UNKNOWN",
                                "violation_code": lease_exc.code,
                                "reason": lease_exc.message,
                            }
                        )
                else:
                    lease_meta.update({"state": "ACTIVE", "verified": outcome == "PASSED"})

        result: Dict[str, Any] = {
            "status": outcome, "exit_code": exit_code, "finished_utc": _utc_now(),
            "duration_s": round(time.monotonic() - t0, 1),
            "log_sha256": log_sha,
            "pytest": pytest_counts(log_text[-20000:]),
            "kernel": kernel_meta,
        }
        if lease_meta:
            result["lease"] = lease_meta
        if failure is not None:
            result["denied_reason" if outcome == "LEASE_DENIED" else "error"] = failure
        finish(result)
        return {**receipt, **result}

    def reconcile(self, task_id: str, worktree: Optional[Path] = None) -> Dict[str, Any]:
        """Mark dead STARTED operations INTERRUPTED, transition their orphan LeaseStore entries
        into RECONCILING, and record a fresh git observation."""
        orphan_lease_ids: List[str] = []

        def mut(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            for op in wp.get("operations") or []:
                if op.get("status") == "STARTED" and not _pid_alive(int(op.get("pid", 0))):
                    lid = (op.get("lease") or {}).get("lease_id")
                    if isinstance(lid, str) and lid:
                        orphan_lease_ids.append(lid)
                        op["lease"] = {**dict(op.get("lease") or {}), "state": "RECONCILING"}
                    op.update({"status": "INTERRUPTED", "exit_code": None, "finished_utc": None,
                               "noted_utc": _utc_now()})
            wt = worktree or (Path(wp["worktree"]) if wp.get("worktree") else None)
            if wt is not None:
                obs = git_observation(wt)
                wp["observations"] = (list(wp.get("observations") or []) + [obs])[-20:]
                if obs.get("head_sha"):
                    wp["head_sha"] = obs["head_sha"]
        updated = self._mutate(task_id, mut)
        if orphan_lease_ids:
            now = int(time.time())
            def _recover_orphans(records: List[Dict[str, Any]]) -> None:
                for idx, item in enumerate(records):
                    if item.get("lease_id") in orphan_lease_ids and item.get("state") == "ACTIVE":
                        rec = LeaseRecord.from_dict(item)
                        lost = on_lease_loss(
                            rec,
                            now_epoch_s=max(now, rec.issued_epoch_s + 1),
                            effects_uncertain=True,
                            reconciliation_available=True,
                        )
                        records[idx] = lost.to_dict()
            try:
                self.lease_store._mutate(_recover_orphans)
            except Exception:
                pass
        return updated


    # ------------------------------------------------------------------ durable execution (S118 P1)

    def claim(self, task_id: str, agent: str, *, pid: Optional[int] = None) -> Dict[str, Any]:
        """Accept the work: record agent, pid and host. Refused while another live worker holds the package
        or an overlapping write scope."""
        if not agent or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,63}", agent):
            raise WorkPackageError(f"agent must be a short identifier, got {agent!r}")
        holder = {"agent": agent, "pid": os.getpid() if pid is None else int(pid), "host": socket.gethostname(),
                  "claimed_utc": _utc_now()}

        def mut(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            if not wp:
                raise WorkPackageError(f"{task_id} has no work_package block; call ensure() first")
            if wp.get("status") in FINAL_STATUSES:
                raise WorkPackageError(f"{task_id} is {wp['status']}; there is nothing left to claim")
            cur = wp.get("claim")
            if cur and cur.get("agent") != agent and _claim_live(cur):
                raise WorkPackageError(f"{task_id} is claimed by {cur['agent']} (pid {cur['pid']} on {cur['host']})")
            mine = t.get("allowed_write_paths") or []
            for other in self.coord.list_tasks():
                owp = other.get("work_package") or {}
                oc = owp.get("claim")
                if (other["id"] == task_id or not oc or oc.get("agent") == agent
                        or owp.get("status") in FINAL_STATUSES or not _claim_live(oc)):
                    continue
                for a in mine:
                    for b in other.get("allowed_write_paths") or []:
                        if _paths_overlap(a, b):
                            raise WorkPackageError(f"write scope {a!r} overlaps {b!r} of {other['id']}, claimed by "
                                                   f"{oc['agent']}")
            if cur and cur.get("agent") != agent:
                wp["claim_history"] = (list(wp.get("claim_history") or [])
                                       + [{**cur, "ended_utc": _utc_now(), "ended": "process gone; taken over"}])[-20:]
            wp["claim"] = holder
            wp["agent"] = agent
        return self._mutate(task_id, mut)

    def release(self, task_id: str, agent: str) -> Dict[str, Any]:
        """Give the package back. Only the claiming agent may release it."""
        def mut(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            cur = wp.get("claim")
            if not cur:
                raise WorkPackageError(f"{task_id} is not claimed")
            if cur.get("agent") != agent:
                raise WorkPackageError(f"{task_id} is claimed by {cur['agent']}, not {agent}")
            wp["claim_history"] = (list(wp.get("claim_history") or [])
                                   + [{**cur, "ended_utc": _utc_now(), "ended": "released"}])[-20:]
            wp["claim"] = None
        return self._mutate(task_id, mut)

    def resolve_blocker(self, task_id: str, blocker: str, note: str) -> Dict[str, Any]:
        """Close an open blocker. It moves to `resolutions` with the note; it is never deleted."""
        if not note.strip():
            raise WorkPackageError("a resolution needs a note saying what resolved it")

        def mut(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            open_ = list(wp.get("blockers") or [])
            if blocker not in open_:
                raise WorkPackageError(f"{task_id} has no open blocker {blocker!r}")
            open_.remove(blocker)
            wp["blockers"] = open_
            wp["resolutions"] = list(wp.get("resolutions") or []) + [
                {"field": "blockers", "item": blocker, "note": note, "resolved_utc": _utc_now()}]
        return self._mutate(task_id, mut)

    def runnable(self) -> List[Dict[str, Any]]:
        """Every active package in dependency order, with the reasons it cannot be picked up now."""
        tasks = {t["id"]: t for t in self.coord.list_tasks() if t.get("work_package")}
        order: List[str] = []
        state: Dict[str, str] = {}
        cyclic: set = set()

        def visit(tid: str, path: List[str]) -> None:
            if state.get(tid) == "done":
                return
            if state.get(tid) == "visiting":
                cyclic.update(path[path.index(tid):])
                return
            state[tid] = "visiting"
            for dep in (tasks[tid]["work_package"].get("depends_on") or []) if tid in tasks else []:
                if dep in tasks:
                    visit(dep, path + [dep])
            state[tid] = "done"
            order.append(tid)

        for tid in sorted(tasks):
            visit(tid, [tid])
        out: List[Dict[str, Any]] = []
        for tid in order:
            wp = tasks[tid]["work_package"]
            if wp.get("status") in FINAL_STATUSES:
                continue
            reasons: List[str] = []
            if tid in cyclic:
                reasons.append("dependency cycle")
            for dep in wp.get("depends_on") or []:
                d = tasks.get(dep)
                if d is None:
                    reasons.append(f"depends on unknown {dep}")
                elif d["work_package"].get("status") != "INTEGRATED":
                    reasons.append(f"waits on {dep} ({d['work_package'].get('status')})")
            if wp.get("status") not in ("PENDING", "IN_PROGRESS"):
                reasons.append(f"status {wp.get('status')}")
            if wp.get("authorization_required"):
                reasons.append("needs operator authorization")
            if wp.get("blockers"):
                reasons.append(f"{len(wp['blockers'])} open blockers")
            running = [op["name"] for op in wp.get("operations") or []
                       if op.get("status") == "STARTED" and _pid_alive(int(op.get("pid", 0) or 0))]
            if running:
                reasons.append(f"running: {', '.join(running)}")
            held = wp.get("claim")
            out.append({"id": tid, "runnable": not reasons, "reasons": reasons,
                        "claimed_by": held["agent"] if held and _claim_live(held) else None,
                        "next_step": wp.get("next_step")})
        return out

    def resume_operation(self, task_id: str, name: Optional[str] = None, *, agent: Optional[str] = None,
                         lease_workload: Any = _UNSET,
                         confirm: Optional[Callable[[str, Classification], bool]] = None,
                         origin: Optional[str] = None) -> Dict[str, Any]:
        """Re-run the last unfinished attempt of an operation (the last operation when `name` is None)."""
        self.reconcile(task_id)
        wp = self.get(task_id).get("work_package") or {}
        if wp.get("status") not in ("PENDING", "IN_PROGRESS"):
            raise WorkPackageError(f"{task_id} is {wp.get('status')}; only PENDING or IN_PROGRESS work is resumed")
        ops = [op for op in wp.get("operations") or [] if name is None or op.get("name") == name]
        if not ops:
            raise WorkPackageError(f"{task_id} has no operation{' ' + repr(name) if name else ''} to resume")
        last = ops[-1]
        op_name = last["name"]
        if last.get("status") == "STARTED":
            raise WorkPackageError(f"{op_name} is still running (pid {last.get('pid')})")
        if last.get("status") not in RETRYABLE:
            raise WorkPackageError(f"{op_name} ended {last.get('status')}; there is nothing to resume")
        attempts = [op for op in wp.get("operations") or [] if op.get("name") == op_name]
        failed = [op for op in attempts if op.get("status") == "FAILED"]
        reason = None
        if len(attempts) >= MAX_ATTEMPTS:
            reason = f"{op_name}: {len(attempts)} attempts used (limit {MAX_ATTEMPTS})"
        elif len(failed) >= 2 and _failure_signature(failed[-1]) == _failure_signature(failed[-2]):
            reason = f"{op_name}: the same failure twice ({_failure_signature(failed[-1])})"
        if reason:
            self.update(task_id, status="BLOCKED", append={"blockers": [reason]})
            raise WorkPackageError(f"not resumed: {reason}; {task_id} is now BLOCKED")
        if lease_workload is _UNSET:
            if "lease_workload" not in last:
                raise WorkPackageError(f"{op_name}'s receipt predates lease recording; pass the lease explicitly "
                                       f"(lease_workload='pytest_full' for a full suite, or None)")
            lease_workload = last["lease_workload"]
        return self.run_and_record(task_id, op_name, last["argv"], cwd=Path(last["cwd"]),
                                   acceptance=last.get("acceptance") or "", timeout=float(last.get("timeout_s", 3600.0)),
                                   lease_workload=lease_workload, agent=agent,
                                   origin=origin if origin is not None else str(last.get("origin") or "model"),
                                   confirm=confirm)


def _claim_live(claim: Mapping[str, Any]) -> bool:
    """A claim on this host is live while its process runs. One from another host cannot be checked: live."""
    if claim.get("host") != socket.gethostname():
        return True
    return _pid_alive(int(claim.get("pid", 0) or 0))


def _failure_signature(op: Mapping[str, Any]) -> str:
    return f"{op.get('status')} exit={op.get('exit_code')} pytest={json.dumps(op.get('pytest'), sort_keys=True)}"


def _summary(task: Mapping[str, Any]) -> str:
    wp = task.get("work_package") or {}
    last = (wp.get("operations") or [{}])[-1]
    return (f"{task['id']:<24} {wp.get('status', '-'):<22} head={str(wp.get('head_sha'))[:10]} "
            f"next={wp.get('next_step')!r} last_op={last.get('name')}:{last.get('status')}:{last.get('exit_code')}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Show, schedule, claim and resume durable work packages.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sh = sub.add_parser("show")
    sh.add_argument("task_id")
    rc = sub.add_parser("reconcile")
    rc.add_argument("task_id")
    sub.add_parser("next", help="active packages in dependency order, and why each is or is not runnable")
    for name in ("claim", "release"):
        c = sub.add_parser(name)
        c.add_argument("task_id")
        c.add_argument("--agent", required=True)
    rs = sub.add_parser("resume", help="re-run an interrupted or failed operation (bounded)")
    rs.add_argument("task_id")
    rs.add_argument("--op", help="operation name (default: the last operation)")
    rs.add_argument("--agent")
    lease = rs.add_mutually_exclusive_group()
    lease.add_argument("--lease", help="resource lease workload, for receipts that predate lease recording")
    lease.add_argument("--no-lease", action="store_true", help="run without a lease (receipts that predate it)")
    dp = sub.add_parser("depend", help="record that a package depends on others")
    dp.add_argument("task_id")
    dp.add_argument("depends_on", nargs="+")
    rb = sub.add_parser("resolve-blocker")
    rb.add_argument("task_id")
    rb.add_argument("blocker")
    rb.add_argument("--note", required=True)
    a = ap.parse_args(argv)
    reg = WorkPackageRegistry()
    try:
        if a.cmd == "next":
            for row in reg.runnable():
                state = "RUNNABLE" if row["runnable"] else "waiting: " + "; ".join(row["reasons"])
                who = f" [claimed by {row['claimed_by']}]" if row["claimed_by"] else ""
                print(f"{row['id']:<24} {state}{who}")
            return 0
        if a.cmd in ("claim", "release"):
            t = getattr(reg, a.cmd)(a.task_id, a.agent)
            print(_summary(t))
            return 0
        if a.cmd == "resume":
            kw: Dict[str, Any] = {}
            if a.lease or a.no_lease:
                kw["lease_workload"] = a.lease
            r = reg.resume_operation(a.task_id, a.op, agent=a.agent, **kw)
            print(f"{r['name']} attempt {r.get('attempt')}: {r['status']} exit={r['exit_code']} log={r['log']}")
            return 0 if r["status"] == "PASSED" else 1
        if a.cmd == "depend":
            print(_summary(reg.update(a.task_id, append={"depends_on": list(a.depends_on)})))
            return 0
        if a.cmd == "resolve-blocker":
            print(_summary(reg.resolve_blocker(a.task_id, a.blocker, a.note)))
            return 0
    except WorkPackageError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    if a.cmd == "list":
        for t in reg.coord.list_tasks():
            if t.get("work_package"):
                print(_summary(t))
        return 0
    if a.cmd == "show":
        json.dump(reg.get(a.task_id), sys.stdout, indent=2)
        print()
        return 0
    print(_summary(reg.reconcile(a.task_id)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
