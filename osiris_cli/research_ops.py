"""Multi-Agent Research Operations Coordinator, Shared Task Envelopes & Node Beta Resource Leases.

Implements the deterministic coordination substrate between Claude Code (Orchestrator) and
Antigravity / `agy` (Peer Executor) alongside Sprint 115 (`S115`) `WP0` baseline manifests:

1. 5-Line Intent Cards & Human-Approval Gate Cards (`osiris.research.intent.v1`, `osiris.research.gate.v1`).
2. Shared `.osiris/tasks/<id>.json` (`osiris.research.task.v1`) envelopes enforcing:
   - Single-owner conflict-free `allowed_write_paths` (Claude Code and `agy` never edit the same file concurrently).
   - Input SHA-256 verification before task activation / hand-off.
   - Bounded Auto-Enhance / Auto-Advance refinement loop (max 3 rounds; halts immediately on 2 identical errors).
   - Independent `Auditor` gate (`SYS-024` refuted-constant check, phantom-citation check, `SYS-025` `payload_gate` stub check).
3. `fcntl.flock`-synchronized Node Beta Resource Leases (`$OSIRIS_HOME/run/resource_leases.json`) preventing
   concurrent `pytest_full`, `next_build`, `ollama_pull`, and `gpu_training` RAM/VRAM exhaustion.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import payload_gate

from . import artifact_ingest, chain_lock, claims, living

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    _fcntl = None

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover - stdlib JCS fallback
    _rfc8785 = None

VALID_LIFECYCLE_STAGES = frozenset(
    {"design", "run", "hardware", "analyze", "publish", "code", "webapp"}
)
VALID_AGENT_ROLES = frozenset(
    {
        "orchestrator",
        "research_designer",
        "experiment_runner",
        "analyst",
        "author",
        "repo_engineer",
        "web_engineer_agy",
        "auditor",
    }
)
VALID_TASK_STATUSES = frozenset(
    {"PENDING", "IN_PROGRESS", "AUDITOR_REVIEW", "VERIFIED", "BLOCKED", "GATE_WAITING"}
)
VALID_GATE_CATEGORIES = frozenset(
    {
        "PHYSICAL_QPU_SPEND",
        "GIT_REMOTE_MUTATION",
        "PUBLIC_REPO_CREATION",
        "ZENODO_DOI_PUBLISH",
        "PRODUCTION_DEPLOY",
        "FROZEN_PREREGISTRATION_EDIT",
        "SECRET_ACCESS_OR_ROTATION",
    }
)
MAX_REFINEMENT_ROUNDS = 3

# Unhedged assertion patterns for SYS-024 refuted constants (allows negated/historical references).
_REFUTED_ASSERTION_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "THETA_LOCK_REFUTED_51_843",
        re.compile(
            r"(?<!not\s)(?<!never\s)(?<!refuted\s)(?:theta_lock|\u03b8_lock)\s*=\s*51\.843",
            re.IGNORECASE,
        ),
    ),
    (
        "F_MAX_REFUTED_0_97871",
        re.compile(
            r"(?<!not\s)(?<!never\s)(?<!refuted\s)F_max\s*=\s*0\.97871",
            re.IGNORECASE,
        ),
    ),
)
_NEGATION_CONTEXT_RE = re.compile(
    r"\b(?:refuted|retracted|disproved|historical|never|not\s+established|invalid|rejected)\b",
    re.IGNORECASE,
)


class ResearchOpsError(RuntimeError):
    """Base error for deterministic multi-agent research coordination violations."""


class TaskPathConflictError(ResearchOpsError):
    """Raised when two active tasks claim overlapping write paths."""


class TaskInputDigestMismatchError(ResearchOpsError):
    """Raised when an input artifact's on-disk SHA-256 diverges from its declared hand-off digest."""


class ResourceLeaseDeniedError(ResearchOpsError):
    """Raised when Node Beta/Alpha lacks RAM/VRAM or an exclusive workload lease is already held."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def jcs_canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    plain = dict(payload)
    if _rfc8785 is not None:
        return bytes(_rfc8785.dumps(plain))
    from .execution_capsule import jcs_canonicalize

    return jcs_canonicalize(plain).encode("utf-8")


def jcs_sha256_hex(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(jcs_canonical_bytes(payload)).hexdigest()


def sha256_file_streaming(path: Path | str, chunk_size: int = 65536) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


@contextlib.contextmanager
def _exclusive_lockfile(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _fcntl is not None:
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a+", encoding="utf-8") as fh:
            _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX)
            try:
                yield
            finally:
                _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
    else:  # pragma: no cover - non-POSIX fallback
        with chain_lock._sidecar_lock(str(lock_path), chain_lock.LOCK_TIMEOUT_S):
            yield


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass(frozen=True)
class IntentCard:
    goal: str
    lifecycle_stage: str
    target_repos_and_paths: Tuple[str, ...]
    gated_actions: Tuple[str, ...]
    assumptions: Tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.goal.strip():
            raise ValueError("IntentCard.goal must be non-empty")
        stages = [s.strip().lower() for s in self.lifecycle_stage.split("+") if s.strip()]
        if not stages or any(s not in VALID_LIFECYCLE_STAGES for s in stages):
            raise ValueError(
                f"Invalid lifecycle_stage {self.lifecycle_stage!r}; expected subset of {sorted(VALID_LIFECYCLE_STAGES)}"
            )
        if not self.target_repos_and_paths:
            raise ValueError("IntentCard.target_repos_and_paths must list confirmed targets")

    def format_card(self) -> str:
        targets = ", ".join(self.target_repos_and_paths)
        gates = ", ".join(self.gated_actions) if self.gated_actions else "none (local read/verify only)"
        assump = "; ".join(self.assumptions) if self.assumptions else "none"
        return "\n".join(
            [
                f"1. Goal: {self.goal.strip()}",
                f"2. Lifecycle stage: {self.lifecycle_stage.strip()}",
                f"3. Target repos and paths: {targets}",
                f"4. Gated actions involved: {gates}",
                f"5. Assumptions: {assump}",
            ]
        )


@dataclass(frozen=True)
class GateCard:
    gate_id: str
    category: str
    exact_command: str
    what_it_changes: str
    cost_or_reversibility: str
    evidence_dependencies: Tuple[str, ...]

    def __post_init__(self) -> None:
        if self.category not in VALID_GATE_CATEGORIES:
            raise ValueError(
                f"Invalid GateCard.category {self.category!r}; expected one of {sorted(VALID_GATE_CATEGORIES)}"
            )
        if not self.exact_command.strip():
            raise ValueError("GateCard.exact_command must be non-empty")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "category": self.category,
            "cost_or_reversibility": self.cost_or_reversibility,
            "evidence_dependencies": list(self.evidence_dependencies),
            "exact_command": self.exact_command,
            "gate_id": self.gate_id,
            "schema": "osiris.research.gate.v1",
            "status": "WAITING_OPERATOR_APPROVAL",
            "what_it_changes": self.what_it_changes,
        }

    def format_card(self) -> str:
        deps = ", ".join(self.evidence_dependencies) if self.evidence_dependencies else "none"
        return "\n".join(
            [
                f"[GATE {self.gate_id} · {self.category}] WAITING FOR HUMAN APPROVAL",
                f"  Command       : {self.exact_command}",
                f"  Changes       : {self.what_it_changes}",
                f"  Cost/Rollback : {self.cost_or_reversibility}",
                f"  Evidence      : {deps}",
            ]
        )


def _normalize_rel_or_abs_path(raw: str, workspace_root: Optional[Path]) -> str:
    p = Path(raw).expanduser()
    if workspace_root is not None and not p.is_absolute():
        return str((workspace_root / p).resolve())
    return str(p.resolve())


def _paths_overlap(path_a: str, path_b: str) -> bool:
    pa = Path(path_a)
    pb = Path(path_b)
    return pa == pb or pa.is_relative_to(pb) or pb.is_relative_to(pa)


@dataclass(frozen=True)
class AuditVerdict:
    passed: bool
    violations: Tuple[str, ...]
    checked_outputs: int
    auditor_receipt_sha256: str


class TaskCoordinator:
    """File-locked `.osiris/tasks/<id>.json` state machine enforcing single-owner writes and Auditor sign-off."""

    def __init__(
        self,
        *,
        osiris_home: Optional[Path | str] = None,
        workspace_root: Optional[Path | str] = None,
    ) -> None:
        self.state_root = artifact_ingest.resolve_state_root(osiris_home)
        self.tasks_dir = self.state_root / "tasks"
        self.workspace_root = Path(workspace_root).expanduser().resolve() if workspace_root else None
        self._lock_path = self.tasks_dir / ".coordinator.lock"

    def task_path(self, task_id: str) -> Path:
        if not re.match(r"^[A-Za-z0-9_.-]{1,80}$", task_id):
            raise ValueError(f"Invalid task_id {task_id!r}")
        return self.tasks_dir / f"{task_id}.json"

    def _write_task_unlocked(self, task: Dict[str, Any]) -> Dict[str, Any]:
        body = {k: v for k, v in task.items() if k != "envelope_sha256"}
        body["updated_at_utc"] = _utc_now()
        digest = jcs_sha256_hex(body)
        sealed = dict(body, envelope_sha256=digest)
        dest = self.task_path(str(sealed["id"]))
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}"
        canonical = jcs_canonical_bytes(sealed) + b"\n"
        with open(tmp, "wb") as fh:
            fh.write(canonical)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(dest))
        return sealed

    def load_task(self, task_id: str) -> Dict[str, Any]:
        p = self.task_path(task_id)
        if not p.is_file():
            raise FileNotFoundError(f"Task envelope not found: {p}")
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != "osiris.research.task.v1":
            raise ResearchOpsError(f"Malformed task envelope in {p}")
        recorded_sha = data.get("envelope_sha256")
        body = {k: v for k, v in data.items() if k != "envelope_sha256"}
        if recorded_sha != jcs_sha256_hex(body):
            raise ResearchOpsError(f"Task envelope integrity check failed for {task_id!r}")
        return data

    def list_tasks(self) -> List[Dict[str, Any]]:
        if not self.tasks_dir.is_dir():
            return []
        out: List[Dict[str, Any]] = []
        for p in sorted(self.tasks_dir.glob("*.json")):
            if p.name.startswith("."):
                continue
            out.append(self.load_task(p.stem))
        return out

    def create_task(
        self,
        *,
        task_id: str,
        owner: str,
        allowed_write_paths: Sequence[str],
        inputs: Sequence[Mapping[str, str]] = (),
        blocked_on: Sequence[str] = (),
        description: str = "",
    ) -> Dict[str, Any]:
        if owner not in VALID_AGENT_ROLES:
            raise ValueError(f"Unknown agent owner {owner!r}; expected one of {sorted(VALID_AGENT_ROLES)}")
        if owner == "auditor" and list(allowed_write_paths):
            raise ResearchOpsError("Role 'auditor' is strictly read-only and may not own allowed_write_paths")

        norm_writes: List[str] = []
        for wp in allowed_write_paths:
            denial = artifact_ingest.is_forbidden_secret_path(wp)
            if denial:
                raise ResearchOpsError(f"Refusing secret write path {wp!r}: {denial}")
            norm_writes.append(_normalize_rel_or_abs_path(wp, self.workspace_root))

        norm_inputs: List[Dict[str, str]] = []
        for item in inputs:
            ip = str(item["path"])
            isha = str(item["sha256"]).lower()
            denial = artifact_ingest.is_forbidden_secret_path(ip)
            if denial:
                raise ResearchOpsError(f"Refusing secret input path {ip!r}: {denial}")
            if not re.match(r"^[0-9a-f]{64}$", isha):
                raise ValueError(f"Input {ip!r} requires a 64-hex sha256 digest")
            norm_inputs.append({"path": _normalize_rel_or_abs_path(ip, self.workspace_root), "sha256": isha})

        with _exclusive_lockfile(self._lock_path):
            if self.task_path(task_id).exists():
                raise ResearchOpsError(f"Task {task_id!r} already exists")
            task: Dict[str, Any] = {
                "allowed_write_paths": norm_writes,
                "blocked_on": list(blocked_on),
                "description": description,
                "failure_history": [],
                "id": task_id,
                "inputs": norm_inputs,
                "outputs": [],
                "owner": owner,
                "receipts": [],
                "refinement_round": 0,
                "schema": "osiris.research.task.v1",
                "status": "GATE_WAITING" if blocked_on else "PENDING",
            }
            return self._write_task_unlocked(task)

    def start_task(self, task_id: str) -> Dict[str, Any]:
        """Verify dependencies, input SHA-256 hashes, and path-exclusivity, then mark IN_PROGRESS."""
        with _exclusive_lockfile(self._lock_path):
            task = self.load_task(task_id)
            for dep_id in task.get("blocked_on", []):
                dep = self.load_task(dep_id)
                if dep.get("status") != "VERIFIED":
                    raise ResearchOpsError(
                        f"Task {task_id!r} cannot start: dependency {dep_id!r} is {dep.get('status')!r} (requires VERIFIED)"
                    )

            # Verify input artifact hashes before hand-off execution
            for inp in task.get("inputs", []):
                ipath = Path(inp["path"])
                if not ipath.is_file():
                    raise TaskInputDigestMismatchError(f"Missing declared input file {str(ipath)!r}")
                actual_sha = sha256_file_streaming(ipath)
                if actual_sha != inp["sha256"]:
                    raise TaskInputDigestMismatchError(
                        f"Input SHA-256 mismatch on {ipath.name!r}: expected {inp['sha256']}, got {actual_sha}"
                    )

            # Single-owner conflict check against every other IN_PROGRESS task
            my_paths = task.get("allowed_write_paths", [])
            for other in self.list_tasks():
                if other["id"] == task_id or other.get("status") != "IN_PROGRESS":
                    continue
                for mp in my_paths:
                    for op in other.get("allowed_write_paths", []):
                        if _paths_overlap(mp, op):
                            raise TaskPathConflictError(
                                f"Task {task_id!r} ({task['owner']}) write path {mp!r} conflicts with active task "
                                f"{other['id']!r} ({other['owner']}) owning {op!r}"
                            )

            task["status"] = "IN_PROGRESS"
            return self._write_task_unlocked(task)

    def submit_for_audit(
        self,
        task_id: str,
        *,
        output_paths: Sequence[str],
        receipts: Sequence[Mapping[str, Any]] = (),
    ) -> Dict[str, Any]:
        """Hash outputs, verify every written output stays inside `allowed_write_paths`, and enter AUDITOR_REVIEW."""
        with _exclusive_lockfile(self._lock_path):
            task = self.load_task(task_id)
            if task.get("status") != "IN_PROGRESS":
                raise ResearchOpsError(f"Task {task_id!r} must be IN_PROGRESS to submit for audit")

            allowed = task.get("allowed_write_paths", [])
            sealed_outputs: List[Dict[str, str]] = []
            for raw_out in output_paths:
                denial = artifact_ingest.is_forbidden_secret_path(raw_out)
                if denial:
                    raise ResearchOpsError(f"Output {raw_out!r} violates secret policy: {denial}")
                resolved_out = _normalize_rel_or_abs_path(raw_out, self.workspace_root)
                if not any(_paths_overlap(resolved_out, ap) and Path(resolved_out).is_relative_to(Path(ap)) for ap in allowed):
                    raise TaskPathConflictError(
                        f"Task {task_id!r} wrote {resolved_out!r} outside allowed_write_paths {allowed}"
                    )
                if not Path(resolved_out).is_file():
                    raise FileNotFoundError(f"Declared output file does not exist: {resolved_out}")
                sealed_outputs.append(
                    {"path": resolved_out, "sha256": sha256_file_streaming(resolved_out)}
                )

            task["outputs"] = sealed_outputs
            task["receipts"] = list(task.get("receipts", [])) + [dict(r) for r in receipts]
            task["status"] = "AUDITOR_REVIEW"
            return self._write_task_unlocked(task)

    def record_verification_failure(self, task_id: str, error_signature: str) -> Dict[str, Any]:
        """Apply bounded refinement rules: block after 3 rounds or when the same error occurs twice."""
        norm_err = " ".join((error_signature or "unspecified_error").split())[:240]
        with _exclusive_lockfile(self._lock_path):
            task = self.load_task(task_id)
            history = list(task.get("failure_history", []))
            history.append(norm_err)
            rounds = int(task.get("refinement_round", 0)) + 1
            task["failure_history"] = history
            task["refinement_round"] = rounds
            same_error_count = sum(1 for item in history if item == norm_err)
            if same_error_count >= 2 or rounds >= MAX_REFINEMENT_ROUNDS:
                task["status"] = "BLOCKED"
            else:
                task["status"] = "IN_PROGRESS"
            return self._write_task_unlocked(task)

    def audit_task(
        self,
        task_id: str,
        *,
        report_text: str = "",
        retrieved_files: Sequence[str] = (),
        context_corpus_text: str = "",
    ) -> Tuple[AuditVerdict, Dict[str, Any]]:
        """Run independent Auditor checks (`SYS-024` refuted claims, phantom citations, `SYS-025` anti-stub)."""
        with _exclusive_lockfile(self._lock_path):
            task = self.load_task(task_id)
            if task.get("status") != "AUDITOR_REVIEW":
                raise ResearchOpsError(f"Task {task_id!r} must be in AUDITOR_REVIEW before auditing")

            violations: List[str] = []
            outputs = task.get("outputs", [])
            for out_entry in outputs:
                opath = Path(out_entry["path"])
                denial = artifact_ingest.is_forbidden_secret_path(opath)
                if denial:
                    violations.append(f"SYS-025 secret path violation on {opath.name}: {denial}")
                    continue
                if not opath.is_file():
                    violations.append(f"Missing output file: {opath}")
                    continue
                live_sha = sha256_file_streaming(opath)
                if live_sha != out_entry["sha256"]:
                    violations.append(
                        f"Output SHA-256 drifted before audit on {opath.name}: {live_sha} != {out_entry['sha256']}"
                    )
                if opath.suffix == ".py":
                    src = opath.read_text(encoding="utf-8")
                    stub_reason = payload_gate.check_payload(src)
                    if stub_reason:
                        violations.append(f"SYS-025 payload_gate rejected {opath.name}: {stub_reason}")

            # SYS-024 refuted-constant & phantom-citation audit on report_text (if provided)
            if report_text.strip():
                for line in report_text.splitlines():
                    for code, pat in _REFUTED_ASSERTION_PATTERNS:
                        if pat.search(line) and not _NEGATION_CONTEXT_RE.search(line):
                            violations.append(f"SYS-024 active assertion of refuted constant ({code}): {line.strip()[:120]}")
                known_files = list(retrieved_files) + [Path(o["path"]).name for o in outputs] + [
                    o["path"] for o in outputs
                ]
                ga = living.audit_mentor_reply(
                    report_text,
                    retrieved_files=known_files,
                    context_corpus_text=context_corpus_text or report_text,
                )
                if ga.phantom_files:
                    violations.append(f"SYS-024 phantom file citations: {', '.join(ga.phantom_files)}")
                # Cross-check against claims register
                for hit in claims.match(report_text):
                    if hit.verdict == "REFUTED" and not _NEGATION_CONTEXT_RE.search(report_text):
                        violations.append(f"SYS-024 unhedged reference to REFUTED claim {hit.id}")

            receipt_body = {
                "audited_at_utc": _utc_now(),
                "checked_outputs": len(outputs),
                "passed": len(violations) == 0,
                "schema": "osiris.research.audit.v1",
                "task_id": task_id,
                "violations": violations,
            }
            receipt_sha = jcs_sha256_hex(receipt_body)
            verdict = AuditVerdict(
                passed=len(violations) == 0,
                violations=tuple(violations),
                checked_outputs=len(outputs),
                auditor_receipt_sha256=receipt_sha,
            )

            task["receipts"] = list(task.get("receipts", [])) + [
                dict(receipt_body, receipt_sha256=receipt_sha)
            ]
            if verdict.passed:
                task["status"] = "VERIFIED"
                updated = self._write_task_unlocked(task)
            else:
                # Bounce back to owner (not operator) under bounded refinement rules
                err_sig = "; ".join(violations)[:240]
                history = list(task.get("failure_history", []))
                history.append(err_sig)
                rounds = int(task.get("refinement_round", 0)) + 1
                task["failure_history"] = history
                task["refinement_round"] = rounds
                same_cnt = sum(1 for item in history if item == err_sig)
                task["status"] = "BLOCKED" if (same_cnt >= 2 or rounds >= MAX_REFINEMENT_ROUNDS) else "IN_PROGRESS"
                updated = self._write_task_unlocked(task)
            return verdict, updated


@dataclass(frozen=True)
class WorkloadSpec:
    name: str
    min_ram_gib: float
    min_vram_mib: int
    exclusive_groups: Tuple[str, ...]


WORKLOAD_PROFILES: Dict[str, WorkloadSpec] = {
    "pytest_full": WorkloadSpec("pytest_full", min_ram_gib=3.0, min_vram_mib=0, exclusive_groups=("heavy_cpu",)),
    "next_build": WorkloadSpec("next_build", min_ram_gib=3.0, min_vram_mib=0, exclusive_groups=("heavy_cpu",)),
    "ollama_pull": WorkloadSpec("ollama_pull", min_ram_gib=1.2, min_vram_mib=0, exclusive_groups=("ollama_io",)),
    "ollama_heavy_inference": WorkloadSpec(
        "ollama_heavy_inference", min_ram_gib=2.0, min_vram_mib=3072, exclusive_groups=("gpu_vram",)
    ),
    "gpu_training": WorkloadSpec(
        "gpu_training", min_ram_gib=4.0, min_vram_mib=6144, exclusive_groups=("heavy_cpu", "gpu_vram")
    ),
}


def probe_node_resources() -> Dict[str, Any]:
    """Read live `/proc/meminfo` and optional `nvidia-smi` telemetry without failing when GPU is absent."""
    mem_total_gib: Optional[float] = None
    mem_avail_gib: Optional[float] = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                mem_total_gib = round(int(line.split()[1]) / (1024.0 * 1024.0), 2)
            elif line.startswith("MemAvailable:"):
                mem_avail_gib = round(int(line.split()[1]) / (1024.0 * 1024.0), 2)
    except (OSError, ValueError, IndexError):
        pass

    gpu_name: Optional[str] = None
    vram_total_mib = 0
    vram_free_mib = 0
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            proc = subprocess.run(
                [smi, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                first = proc.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in first.split(",")]
                if len(parts) >= 3:
                    gpu_name = parts[0]
                    vram_total_mib = int(float(parts[1]))
                    vram_free_mib = int(float(parts[2]))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    is_termux = os.path.exists("/data/data/com.termux/files")
    arch = platform.machine().lower()
    substrate = "NODE_ALPHA_EDGE" if (is_termux or arch in ("aarch64", "arm64")) else "NODE_BETA_WORKSTATION"
    return {
        "architecture": arch,
        "gpu_name": gpu_name,
        "mem_available_gib": mem_avail_gib,
        "mem_total_gib": mem_total_gib,
        "probed_at_utc": _utc_now(),
        "substrate": substrate,
        "vram_free_mib": vram_free_mib,
        "vram_total_mib": vram_total_mib,
    }


@dataclass(frozen=True)
class ResourceLease:
    lease_id: str
    workload: str
    holder: str
    pid: int
    exclusive_groups: Tuple[str, ...]
    expires_epoch_s: float


class ResourceLeaseManager:
    """`fcntl.flock`-guarded workload lease registry preventing concurrent RAM/VRAM exhaustion on Node Beta."""

    def __init__(
        self,
        *,
        osiris_home: Optional[Path | str] = None,
        resource_probe_fn: Callable[[], Dict[str, Any]] = probe_node_resources,
    ) -> None:
        self.state_root = artifact_ingest.resolve_state_root(osiris_home)
        self.leases_path = self.state_root / "run" / "resource_leases.json"
        self._lock_path = self.state_root / "run" / "resource_leases.lock"
        self._probe_fn = resource_probe_fn

    def _load_active_unlocked(self, now_s: float) -> List[Dict[str, Any]]:
        if not self.leases_path.is_file():
            return []
        try:
            raw = json.loads(self.leases_path.read_text(encoding="utf-8"))
            entries = raw.get("leases", []) if isinstance(raw, dict) else []
        except (OSError, ValueError):
            entries = []
        kept: List[Dict[str, Any]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            exp = float(item.get("expires_epoch_s", 0.0))
            pid = int(item.get("pid", -1))
            if exp > now_s and _pid_alive(pid):
                kept.append(item)
        return kept

    def _save_unlocked(self, leases: List[Dict[str, Any]]) -> None:
        self.leases_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.leases_path.parent / f".{self.leases_path.name}.tmp.{os.getpid()}"
        payload = {"leases": leases, "schema": "osiris.resource.leases.v1", "updated_at_utc": _utc_now()}
        data = jcs_canonical_bytes(payload) + b"\n"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(self.leases_path))

    def acquire(
        self,
        workload: str,
        *,
        holder: str,
        ttl_seconds: float = 900.0,
        pid: Optional[int] = None,
    ) -> ResourceLease:
        spec = WORKLOAD_PROFILES.get(workload)
        if spec is None:
            raise ValueError(f"Unknown workload profile {workload!r}; expected one of {sorted(WORKLOAD_PROFILES)}")

        telemetry = self._probe_fn()
        avail_ram = telemetry.get("mem_available_gib")
        if avail_ram is not None and float(avail_ram) < spec.min_ram_gib:
            raise ResourceLeaseDeniedError(
                f"Insufficient available RAM for {workload!r}: {avail_ram} GiB < {spec.min_ram_gib} GiB floor"
            )
        free_vram = int(telemetry.get("vram_free_mib", 0) or 0)
        if spec.min_vram_mib > 0 and free_vram < spec.min_vram_mib:
            raise ResourceLeaseDeniedError(
                f"Insufficient free GPU VRAM for {workload!r}: {free_vram} MiB < {spec.min_vram_mib} MiB floor"
            )

        now_s = time.time()
        owner_pid = os.getpid() if pid is None else int(pid)
        with _exclusive_lockfile(self._lock_path):
            active = self._load_active_unlocked(now_s)
            wanted_groups = set(spec.exclusive_groups)
            for existing in active:
                overlap = wanted_groups.intersection(existing.get("exclusive_groups", []))
                if overlap:
                    raise ResourceLeaseDeniedError(
                        f"Workload {workload!r} blocked by active lease {existing.get('lease_id')!r} "
                        f"({existing.get('workload')} held by {existing.get('holder')}, pid={existing.get('pid')}) "
                        f"on resource group(s) {sorted(overlap)}"
                    )
            lease_id = f"lease-{uuid.uuid4().hex[:12]}"
            exp_s = round(now_s + float(ttl_seconds), 3)
            record = {
                "exclusive_groups": list(spec.exclusive_groups),
                "expires_epoch_s": exp_s,
                "holder": holder,
                "lease_id": lease_id,
                "pid": owner_pid,
                "workload": workload,
            }
            active.append(record)
            self._save_unlocked(active)
            return ResourceLease(
                lease_id=lease_id,
                workload=workload,
                holder=holder,
                pid=owner_pid,
                exclusive_groups=spec.exclusive_groups,
                expires_epoch_s=exp_s,
            )

    def release(self, lease_id: str) -> bool:
        now_s = time.time()
        with _exclusive_lockfile(self._lock_path):
            active = self._load_active_unlocked(now_s)
            remaining = [item for item in active if item.get("lease_id") != lease_id]
            self._save_unlocked(remaining)
            return len(remaining) < len(active)

    @contextlib.contextmanager
    def lease(
        self,
        workload: str,
        *,
        holder: str,
        ttl_seconds: float = 900.0,
    ) -> Iterator[ResourceLease]:
        acquired = self.acquire(workload, holder=holder, ttl_seconds=ttl_seconds)
        try:
            yield acquired
        finally:
            self.release(acquired.lease_id)


def build_wp0_baseline_manifest(
    repo_root: Path | str,
    *,
    tracked_files: Sequence[str] = (
        "osiris_termux_console.py",
        "osiris_cli/artifact_ingest.py",
        "osiris_cli/exec_kernel.py",
        "osiris_cli/living.py",
        "osiris_cli/ollama_bootstrap.py",
        "osiris_cli/providers/ollama_compat.py",
        "osiris_cli/providers/qpu_contract.py",
    ),
) -> Dict[str, Any]:
    """Build an immutable RFC 8785 `WP0` baseline manifest binding git identity, digests, and node telemetry."""
    root = Path(repo_root).expanduser().resolve()

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else "unknown"

    digests: Dict[str, str] = {}
    for rel in sorted(tracked_files):
        fp = root / rel
        if fp.is_file():
            digests[rel] = sha256_file_streaming(fp)

    body: Dict[str, Any] = {
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "created_at_utc": _utc_now(),
        "head_sha": _git("rev-parse", "HEAD"),
        "python_version": sys.version.split()[0],
        "repo_root": str(root),
        "resources": probe_node_resources(),
        "schema": "osiris.s115.wp0.baseline.v1",
        "source_digests": digests,
    }
    body["manifest_sha256"] = jcs_sha256_hex(body)
    return body
