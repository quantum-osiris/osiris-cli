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
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from .research_ops import (
    ResearchOpsError,
    ResourceLeaseManager,
    TaskCoordinator,
    _exclusive_lockfile,
    _pid_alive,
    _utc_now,
)

SCHEMA = "osiris.work-package.v1"
WP_STATUSES = ("PENDING", "IN_PROGRESS", "BLOCKED", "AWAITING_AUTHORIZATION", "INTEGRATED", "SUPERSEDED")
_ENVELOPE_STATUS = {"PENDING": "PENDING", "IN_PROGRESS": "IN_PROGRESS", "BLOCKED": "BLOCKED",
                    "AWAITING_AUTHORIZATION": "GATE_WAITING", "INTEGRATED": "AUDITOR_REVIEW",
                    "SUPERSEDED": "BLOCKED"}
_LIST_FIELDS = ("completed_steps", "acceptance_tests", "artifact_hashes", "blockers", "authorization_required")
_SCALAR_FIELDS = ("repository", "branch", "worktree", "base_sha", "head_sha", "next_step", "pr", "agent")
_PYTEST_SUMMARY = re.compile(r"^(?:=+ )?((?:\d+ [a-z]+(?:, )?)+) in [0-9.]+s", re.M)
_PYTEST_COUNT = re.compile(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|deselected)")


class WorkPackageError(ResearchOpsError):
    """Raised instead of recording a state transition that is not supported by evidence."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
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
    def __init__(self, coordinator: Optional[TaskCoordinator] = None) -> None:
        self.coord = coordinator or TaskCoordinator()
        self.logs_root = self.coord.tasks_dir / "logs"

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
                       lease_workload: Optional[str] = None) -> Dict[str, Any]:
        """Persist intent, run `argv` with output to a durable log, persist the result; return the receipt."""
        log_dir = self.logs_root / task_id
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:60]
        log_path = log_dir / f"{stamp}-{safe}.log"
        receipt = {"name": name, "argv": list(argv), "cwd": str(cwd), "acceptance": acceptance,
                   "status": "STARTED", "started_utc": _utc_now(), "pid": os.getpid(), "log": str(log_path)}

        def start(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            for op in wp.get("operations") or []:
                if op.get("name") == name and op.get("status") == "STARTED" and _pid_alive(int(op.get("pid", 0))):
                    raise WorkPackageError(f"operation {name!r} is already running (pid {op['pid']})")
            wp["operations"] = list(wp.get("operations") or []) + [receipt]
        self._mutate(task_id, start)

        t0 = time.monotonic()
        lease_ctx = None
        try:
            if lease_workload:
                lease_ctx = ResourceLeaseManager(osiris_home=self.coord.state_root).lease(
                    lease_workload, holder=f"{task_id}:{name}", ttl_seconds=timeout + 300)
                lease_ctx.__enter__()
            with open(log_path, "wb") as fh:
                proc = subprocess.run(list(argv), cwd=str(cwd), stdout=fh, stderr=subprocess.STDOUT,
                                      env={**os.environ, **(env or {})}, timeout=timeout)
            exit_code: Optional[int] = proc.returncode
            outcome = "PASSED" if proc.returncode == 0 else "FAILED"
        except subprocess.TimeoutExpired:
            exit_code, outcome = None, "TIMED_OUT"
        except ResearchOpsError as exc:
            exit_code, outcome = None, "LEASE_DENIED"
            log_path.write_text(f"{exc}\n", encoding="utf-8")
        finally:
            if lease_ctx is not None:
                lease_ctx.__exit__(None, None, None)
        data = log_path.read_bytes() if log_path.exists() else b""
        result = {"status": outcome, "exit_code": exit_code, "finished_utc": _utc_now(),
                  "duration_s": round(time.monotonic() - t0, 1), "log_sha256": hashlib.sha256(data).hexdigest(),
                  "pytest": pytest_counts(data.decode("utf-8", "replace")[-20000:])}

        def finish(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            ops = list(wp.get("operations") or [])
            for op in reversed(ops):
                if op.get("name") == name and op.get("started_utc") == receipt["started_utc"]:
                    op.update(result)
                    break
            wp["operations"] = ops
        self._mutate(task_id, finish)
        return {**receipt, **result}

    def reconcile(self, task_id: str, worktree: Optional[Path] = None) -> Dict[str, Any]:
        """Mark dead STARTED operations INTERRUPTED and record a fresh git observation."""
        def mut(t: Dict[str, Any], wp: Dict[str, Any]) -> None:
            for op in wp.get("operations") or []:
                if op.get("status") == "STARTED" and not _pid_alive(int(op.get("pid", 0))):
                    op.update({"status": "INTERRUPTED", "exit_code": None, "finished_utc": None,
                               "noted_utc": _utc_now()})
            wt = worktree or (Path(wp["worktree"]) if wp.get("worktree") else None)
            if wt is not None:
                obs = git_observation(wt)
                wp["observations"] = (list(wp.get("observations") or []) + [obs])[-20:]
                if obs.get("head_sha"):
                    wp["head_sha"] = obs["head_sha"]
        return self._mutate(task_id, mut)


def _summary(task: Mapping[str, Any]) -> str:
    wp = task.get("work_package") or {}
    last = (wp.get("operations") or [{}])[-1]
    return (f"{task['id']:<24} {wp.get('status', '-'):<22} head={str(wp.get('head_sha'))[:10]} "
            f"next={wp.get('next_step')!r} last_op={last.get('name')}:{last.get('status')}:{last.get('exit_code')}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Show and reconcile durable work-package state.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sh = sub.add_parser("show")
    sh.add_argument("task_id")
    rc = sub.add_parser("reconcile")
    rc.add_argument("task_id")
    a = ap.parse_args(argv)
    reg = WorkPackageRegistry()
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
