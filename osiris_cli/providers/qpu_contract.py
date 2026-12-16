"""Provider-neutral Quantum Execution Boundary (`QpuBackend` & `GovernedQpuGateway`).

Unifies validation, cost estimation, dry-run simulation, and human- + budget-gated
submission across BlueQubit (`0.19.1b1`), IBM Quantum (`qiskit-ibm-runtime` `0.50+`
`IBMQuantumComputeService` / `server_side` semantics), IonQ (API `v0.4`, `optimization_level <= 1`),
and Quantinuum Nexus (`qnexus==0.51.4`).

Invariants (C08, C10, SYS-021):
1. `dry_run=True` is the fail-closed default across every backend.
2. Every receipt carries one of the 4 canonical execution classes:
   `EDGE_MOBILE`, `CLASSICAL_SIMULATOR`, `HARDWARE_EMULATOR`, or `PHYSICAL_QPU`.
   Simulator runs (`hardware=False`) are NEVER labelled `PHYSICAL_QPU`.
3. Any live `PHYSICAL_QPU` or paid `HARDWARE_EMULATOR` dispatch requires an HMAC-bound
   operator grant covering all mutable execution parameters, target allowlist match
   (where an explicitly empty `frozenset()` denies all physical targets), shot ceiling
   check, USD budget check, and IBM Open Plan seconds check inside a single exclusive
   `fcntl.flock`-locked RFC 8785 hash-chained ledger transaction.
4. `provider_job_id` is `None` unless returned by an actual live provider SDK call;
   local/staged identifiers use `local_execution_id` and `staging_id`.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import math
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import (
    Any,
    BinaryIO,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
)

from .. import chain_lock

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    _fcntl = None

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover - stdlib JCS fallback
    _rfc8785 = None

GENESIS_HASH = "0" * 64
ESTIMATE_SOURCE_EMBEDDED_HEURISTIC = "EMBEDDED_CONTRACT_HEURISTIC_NOT_LIVE_QUOTE"
DEFAULT_ALLOWED_PHYSICAL_TARGETS: FrozenSet[str] = frozenset(
    {"ibm_fez", "ibm_marrakesh", "quantum", "ionq_qpu.aria-1", "H2-1"}
)
_QASM_RE = re.compile(r"OPENQASM\s+[23](?:\.\d+)?\s*;", re.IGNORECASE)


class ExecutionClass(str, Enum):
    EDGE_MOBILE = "EDGE_MOBILE"
    CLASSICAL_SIMULATOR = "CLASSICAL_SIMULATOR"
    HARDWARE_EMULATOR = "HARDWARE_EMULATOR"
    PHYSICAL_QPU = "PHYSICAL_QPU"


class QpuLifecycleState(str, Enum):
    VALIDATED_DRY_RUN = "VALIDATED_DRY_RUN"
    LOCAL_SIMULATED = "LOCAL_SIMULATED"
    AUTHORIZED_STAGED = "AUTHORIZED_STAGED"
    DISPATCH_IN_FLIGHT = "DISPATCH_IN_FLIGHT"
    UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED = "UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED"
    PROVIDER_CONFIRMED = "PROVIDER_CONFIRMED"
    RECONCILED_NOT_SUBMITTED = "RECONCILED_NOT_SUBMITTED"
    DENIED = "DENIED"


_DISPOSITION_TO_LIFECYCLE: Dict[str, QpuLifecycleState] = {
    "DRY_RUN_VALIDATED": QpuLifecycleState.VALIDATED_DRY_RUN,
    "SIMULATOR_ACCEPTED": QpuLifecycleState.LOCAL_SIMULATED,
    "AUTHORIZED_STAGED": QpuLifecycleState.AUTHORIZED_STAGED,
    "DISPATCH_IN_FLIGHT": QpuLifecycleState.DISPATCH_IN_FLIGHT,
    "UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED": QpuLifecycleState.UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED,
    "PROVIDER_CONFIRMED": QpuLifecycleState.PROVIDER_CONFIRMED,
    "RECONCILED_NOT_SUBMITTED": QpuLifecycleState.RECONCILED_NOT_SUBMITTED,
    "DENIED": QpuLifecycleState.DENIED,
}


class QpuGovernanceDeniedError(RuntimeError):
    """Fail-closed error raised when a QPU or paid emulator submission violates C08/C10 policy."""

    def __init__(self, message: str, *, reason_code: str, receipt_sha256: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.receipt_sha256 = receipt_sha256


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def jcs_canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    plain = dict(payload)
    if _rfc8785 is not None:
        return bytes(_rfc8785.dumps(plain))
    from ..execution_capsule import jcs_canonicalize

    return jcs_canonicalize(plain).encode("utf-8")


def jcs_sha256_hex(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(jcs_canonical_bytes(payload)).hexdigest()


def mint_qpu_operator_grant(
    *,
    secret: bytes,
    provider: str,
    target_backend: str,
    qasm_sha256: str,
    shots: int,
    max_cost_usd: float,
    expires_at_epoch_s: int,
    optimization_level: int = 1,
    noise_model_enabled: bool = False,
    dry_run: bool = False,
    max_runtime_seconds: Optional[float] = None,
) -> str:
    """Mint an HMAC-SHA256 single-use operator grant binding every mutable execution parameter."""
    norm_provider = provider.strip().lower()
    noise_flag = "1" if bool(noise_model_enabled) else "0"
    dry_flag = "1" if bool(dry_run) else "0"
    rt_field = "none" if max_runtime_seconds is None else f"{max_runtime_seconds:.2f}"
    msg = (
        f"osiris.qpu.grant.v2|{norm_provider}|{target_backend}|{qasm_sha256}|{shots}|"
        f"{int(optimization_level)}|{noise_flag}|{dry_flag}|{max_cost_usd:.4f}|{rt_field}|{expires_at_epoch_s}"
    )
    sig = hmac.new(secret, msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"qpugrant1:{expires_at_epoch_s}:{max_cost_usd:.4f}:{rt_field}:{sig}"


def verify_qpu_operator_grant(
    token: str,
    *,
    secret: bytes,
    provider: str,
    target_backend: str,
    qasm_sha256: str,
    shots: int,
    now_epoch_s: int,
    optimization_level: int = 1,
    noise_model_enabled: bool = False,
    dry_run: bool = False,
    estimated_runtime_seconds: Optional[float] = None,
) -> Tuple[bool, str, float]:
    """Verify grant format, expiry, HMAC parameter binding, and optional runtime ceiling."""
    parts = token.split(":")
    if len(parts) != 5 or parts[0] != "qpugrant1":
        return False, "MALFORMED_GRANT", 0.0
    try:
        exp_s = int(parts[1])
        grant_max_usd = float(parts[2])
    except ValueError:
        return False, "MALFORMED_GRANT_FIELDS", 0.0
    if not math.isfinite(grant_max_usd) or grant_max_usd < 0:
        return False, "MALFORMED_GRANT_FIELDS", 0.0

    rt_raw = parts[3]
    grant_max_rt: Optional[float]
    if rt_raw == "none":
        grant_max_rt = None
    else:
        try:
            grant_max_rt = float(rt_raw)
        except ValueError:
            return False, "MALFORMED_GRANT_FIELDS", 0.0
        if not math.isfinite(grant_max_rt) or grant_max_rt <= 0 or f"{grant_max_rt:.2f}" != rt_raw:
            return False, "MALFORMED_GRANT_FIELDS", 0.0

    if now_epoch_s > exp_s:
        return False, "GRANT_EXPIRED", 0.0

    expected = mint_qpu_operator_grant(
        secret=secret,
        provider=provider,
        target_backend=target_backend,
        qasm_sha256=qasm_sha256,
        shots=shots,
        max_cost_usd=grant_max_usd,
        expires_at_epoch_s=exp_s,
        optimization_level=optimization_level,
        noise_model_enabled=noise_model_enabled,
        dry_run=dry_run,
        max_runtime_seconds=grant_max_rt,
    )
    if not hmac.compare_digest(token, expected):
        return False, "GRANT_SIGNATURE_MISMATCH", 0.0

    if (
        grant_max_rt is not None
        and estimated_runtime_seconds is not None
        and estimated_runtime_seconds > grant_max_rt
    ):
        return False, "GRANT_RUNTIME_CAP_EXCEEDED", 0.0
    return True, "OK", grant_max_usd


def _grant_digest(token: str) -> str:
    """Ledgers record this digest, never the bearer grant token itself."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_finite_nonneg_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val)) and float(val) >= 0.0


@dataclass(frozen=True)
class QpuLedgerVerification:
    ok: bool
    reason_code: str
    entries: int
    head_sha256: str
    spent_budget_usd: float
    spent_open_plan_seconds: float
    consumed_grants: FrozenSet[str]
    unresolved_uncertain_runs: FrozenSet[str] = frozenset()
    detail: str = ""


def verify_qpu_gateway_ledger_bytes(raw: bytes) -> QpuLedgerVerification:
    """Verify JSON syntax, RFC 8785 canonical serialization, `seq`, and `prev_hash` chain continuity."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return QpuLedgerVerification(
            ok=False,
            reason_code="LEDGER_UNREADABLE",
            entries=0,
            head_sha256=GENESIS_HASH,
            spent_budget_usd=0.0,
            spent_open_plan_seconds=0.0,
            consumed_grants=frozenset(),
            detail=f"UTF-8 decode failed: {exc}",
        )

    expected_seq = 1
    expected_prev = GENESIS_HASH
    spent_usd = 0.0
    spent_open_plan_s = 0.0
    consumed: set[str] = set()
    uncertain_runs: set[str] = set()
    reconciled_refunds: Dict[str, Tuple[float, float]] = {}
    in_flight_costs: Dict[str, Tuple[float, float]] = {}

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except ValueError as exc:
            return QpuLedgerVerification(
                ok=False,
                reason_code="LEDGER_UNREADABLE",
                entries=expected_seq - 1,
                head_sha256=expected_prev,
                spent_budget_usd=round(spent_usd, 4),
                spent_open_plan_seconds=round(spent_open_plan_s, 2),
                consumed_grants=frozenset(consumed),
                detail=f"line {line_no} invalid JSON: {exc}",
            )
        if not isinstance(row, dict):
            return QpuLedgerVerification(
                ok=False,
                reason_code="LEDGER_UNREADABLE",
                entries=expected_seq - 1,
                head_sha256=expected_prev,
                spent_budget_usd=round(spent_usd, 4),
                spent_open_plan_seconds=round(spent_open_plan_s, 2),
                consumed_grants=frozenset(consumed),
                detail=f"line {line_no} is not a JSON object",
            )

        if row.get("schema") != "osiris.qpu.gateway.v1":
            return QpuLedgerVerification(
                ok=False,
                reason_code="LEDGER_CHAIN_TAMPERED",
                entries=expected_seq - 1,
                head_sha256=expected_prev,
                spent_budget_usd=round(spent_usd, 4),
                spent_open_plan_seconds=round(spent_open_plan_s, 2),
                consumed_grants=frozenset(consumed),
                detail=f"line {line_no} unexpected schema {row.get('schema')!r}",
            )
        if row.get("seq") != expected_seq or row.get("prev_hash") != expected_prev:
            return QpuLedgerVerification(
                ok=False,
                reason_code="LEDGER_CHAIN_TAMPERED",
                entries=expected_seq - 1,
                head_sha256=expected_prev,
                spent_budget_usd=round(spent_usd, 4),
                spent_open_plan_seconds=round(spent_open_plan_s, 2),
                consumed_grants=frozenset(consumed),
                detail=f"line {line_no} broken seq/prev_hash continuity",
            )

        canonical_str = jcs_canonical_bytes(row).decode("utf-8")
        if canonical_str != raw_line:
            return QpuLedgerVerification(
                ok=False,
                reason_code="LEDGER_CHAIN_TAMPERED",
                entries=expected_seq - 1,
                head_sha256=expected_prev,
                spent_budget_usd=round(spent_usd, 4),
                spent_open_plan_seconds=round(spent_open_plan_s, 2),
                consumed_grants=frozenset(consumed),
                detail=f"line {line_no} non-canonical RFC 8785 bytes",
            )

        cost_val = row.get("estimated_cost_usd", 0.0)
        rt_val = row.get("estimated_runtime_seconds", 0.0)
        if not _is_finite_nonneg_number(cost_val) or not _is_finite_nonneg_number(rt_val):
            return QpuLedgerVerification(
                ok=False,
                reason_code="LEDGER_CHAIN_TAMPERED",
                entries=expected_seq - 1,
                head_sha256=expected_prev,
                spent_budget_usd=round(spent_usd, 4),
                spent_open_plan_seconds=round(spent_open_plan_s, 2),
                consumed_grants=frozenset(consumed),
                detail=f"line {line_no} invalid numeric spend field",
            )

        disp = row.get("disposition")
        run_id_val = str(row.get("run_id", ""))
        is_ibm_hw = str(row.get("provider", "")).lower() == "ibm" and row.get("hardware") is True
        if disp in ("AUTHORIZED_STAGED", "DISPATCH_IN_FLIGHT"):
            spent_usd += float(cost_val)
            if is_ibm_hw:
                spent_open_plan_s += float(rt_val)
            grant_sha = row.get("grant_sha256")
            if isinstance(grant_sha, str) and grant_sha:
                consumed.add(grant_sha)
            if disp == "AUTHORIZED_STAGED" and run_id_val:
                in_flight_costs[run_id_val] = (float(cost_val), float(rt_val) if is_ibm_hw else 0.0)
            if disp == "DISPATCH_IN_FLIGHT" and run_id_val:
                uncertain_runs.add(run_id_val)
                if run_id_val not in in_flight_costs:
                    in_flight_costs[run_id_val] = (float(cost_val), float(rt_val) if is_ibm_hw else 0.0)
        elif disp == "UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED" and run_id_val:
            uncertain_runs.add(run_id_val)
        elif disp == "PROVIDER_CONFIRMED" and run_id_val:
            uncertain_runs.discard(run_id_val)
        elif disp == "RECONCILED_NOT_SUBMITTED" and run_id_val:
            uncertain_runs.discard(run_id_val)
            if run_id_val in in_flight_costs and run_id_val not in reconciled_refunds:
                c_ref, rt_ref = in_flight_costs[run_id_val]
                reconciled_refunds[run_id_val] = (c_ref, rt_ref)
                spent_usd = max(0.0, spent_usd - c_ref)
                spent_open_plan_s = max(0.0, spent_open_plan_s - rt_ref)

        expected_prev = hashlib.sha256(raw_line.encode("utf-8")).hexdigest()
        expected_seq += 1

    return QpuLedgerVerification(
        ok=True,
        reason_code="OK",
        entries=expected_seq - 1,
        head_sha256=expected_prev,
        spent_budget_usd=round(spent_usd, 4),
        spent_open_plan_seconds=round(spent_open_plan_s, 2),
        consumed_grants=frozenset(consumed),
        unresolved_uncertain_runs=frozenset(uncertain_runs),
    )


def verify_qpu_gateway_ledger(ledger_path: Path | str) -> QpuLedgerVerification:
    """Verify an on-disk QPU audit ledger's RFC 8785 hash chain and fold cumulative quota spend."""
    p = Path(ledger_path)
    if not p.exists():
        return QpuLedgerVerification(
            ok=True,
            reason_code="OK",
            entries=0,
            head_sha256=GENESIS_HASH,
            spent_budget_usd=0.0,
            spent_open_plan_seconds=0.0,
            consumed_grants=frozenset(),
        )
    try:
        raw = p.read_bytes()
    except OSError as exc:
        return QpuLedgerVerification(
            ok=False,
            reason_code="LEDGER_UNREADABLE",
            entries=0,
            head_sha256=GENESIS_HASH,
            spent_budget_usd=0.0,
            spent_open_plan_seconds=0.0,
            consumed_grants=frozenset(),
            detail=str(exc),
        )
    return verify_qpu_gateway_ledger_bytes(raw)


@contextlib.contextmanager
def _exclusive_ledger_handle(ledger_path: Path) -> Iterator[BinaryIO]:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(ledger_path), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as fh:
        if _fcntl is not None:
            _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX)
            try:
                yield fh
            finally:
                _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
        else:  # pragma: no cover - non-POSIX fallback
            with chain_lock._sidecar_lock(str(ledger_path), chain_lock.LOCK_TIMEOUT_S):
                yield fh


@dataclass(frozen=True)
class QpuJobRequest:
    run_id: str
    provider: str
    target_backend: str
    qasm_source: str
    shots: int = 1024
    dry_run: bool = True
    optimization_level: int = 1
    noise_model_enabled: bool = False
    operator_grant_token: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def qasm_sha256(self) -> str:
        return hashlib.sha256(self.qasm_source.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class QpuCostEstimate:
    provider: str
    target_backend: str
    execution_class: ExecutionClass
    hardware: bool
    shots: int
    estimated_cost_usd: float
    estimated_runtime_seconds: float
    notes: str
    estimate_source: str = ESTIMATE_SOURCE_EMBEDDED_HEURISTIC


@dataclass(frozen=True)
class QpuSubmissionReceipt:
    run_id: str
    provider: str
    target_backend: str
    execution_class: ExecutionClass
    hardware: bool
    dry_run: bool
    disposition: str
    reason_code: str
    shots: int
    qasm_sha256: str
    estimated_cost_usd: float
    provider_job_id: Optional[str]
    timestamp_utc: str
    receipt_sha256: str
    estimated_runtime_seconds: float = 0.0
    staging_id: Optional[str] = None
    local_execution_id: Optional[str] = None
    estimate_source: str = ESTIMATE_SOURCE_EMBEDDED_HEURISTIC
    lifecycle_state: QpuLifecycleState = QpuLifecycleState.VALIDATED_DRY_RUN


class QpuBackend(ABC):
    """Abstract provider-neutral contract implemented by BlueQubit, IBM, IonQ, and Quantinuum."""

    provider_name: str

    @abstractmethod
    def classify_target(self, target_backend: str, *, noise_model_enabled: bool = False) -> ExecutionClass:
        """Map a target backend identifier to one of the 4 canonical ExecutionClass values."""

    @abstractmethod
    def validate(self, request: QpuJobRequest) -> List[str]:
        """Return validation error strings (empty list means valid)."""

    @abstractmethod
    def estimate(self, request: QpuJobRequest) -> QpuCostEstimate:
        """Estimate execution class, runtime, and cost without submitting a live job."""

    def _validate_common(self, request: QpuJobRequest, *, max_shots: int) -> List[str]:
        errors: List[str] = []
        if not request.run_id or not request.run_id.strip():
            errors.append("run_id must be non-empty")
        if not _QASM_RE.search(request.qasm_source or ""):
            errors.append("qasm_source must contain a valid OPENQASM 2.0 or 3.0 header")
        if isinstance(request.shots, bool) or not isinstance(request.shots, int):
            errors.append("shots must be an integer")
        elif request.shots <= 0 or request.shots > max_shots:
            errors.append(f"shots ({request.shots}) must be in 1..{max_shots}")
        if isinstance(request.optimization_level, bool) or not isinstance(request.optimization_level, int):
            errors.append("optimization_level must be an integer")
        return errors


class BlueQubitQpuBackend(QpuBackend):
    provider_name = "bluequbit"
    _SIM_TARGETS = frozenset({"cpu", "gpu", "mps.cpu", "mps.gpu", "pauli-path", "pauli-path.gpu"})

    def classify_target(self, target_backend: str, *, noise_model_enabled: bool = False) -> ExecutionClass:
        if target_backend == "quantum":
            return ExecutionClass.PHYSICAL_QPU
        return ExecutionClass.CLASSICAL_SIMULATOR

    def validate(self, request: QpuJobRequest) -> List[str]:
        max_shots = 1_000_000 if request.target_backend in {"mps.cpu", "mps.gpu"} else 100_000
        errs = self._validate_common(request, max_shots=max_shots)
        if request.target_backend not in (self._SIM_TARGETS | {"quantum"}):
            errs.append(f"Unsupported BlueQubit target {request.target_backend!r}")
        return errs

    def estimate(self, request: QpuJobRequest) -> QpuCostEstimate:
        ec = self.classify_target(request.target_backend)
        is_hw = ec == ExecutionClass.PHYSICAL_QPU
        unit_cost = 0.00045 if is_hw else (0.00002 if "gpu" in request.target_backend else 0.0)
        est_sec = max(1.0, request.shots / (2000.0 if is_hw else 20000.0))
        return QpuCostEstimate(
            provider=self.provider_name,
            target_backend=request.target_backend,
            execution_class=ec,
            hardware=is_hw,
            shots=request.shots,
            estimated_cost_usd=round(request.shots * unit_cost, 4),
            estimated_runtime_seconds=round(est_sec, 2),
            notes="BlueQubit 0.19.1b1 embedded contract heuristic (not a live vendor quote)",
        )


class IbmQuantumQpuBackend(QpuBackend):
    """IBM Quantum Runtime >= 0.50 contract (`IBMQuantumComputeService` / `server_side` primitives)."""

    provider_name = "ibm"

    def classify_target(self, target_backend: str, *, noise_model_enabled: bool = False) -> ExecutionClass:
        lower = target_backend.lower()
        if lower.startswith("fake_") or "emulator" in lower:
            return ExecutionClass.HARDWARE_EMULATOR
        if "aer" in lower or "simulator" in lower or lower == "local_statevector":
            return ExecutionClass.CLASSICAL_SIMULATOR
        return ExecutionClass.PHYSICAL_QPU

    def validate(self, request: QpuJobRequest) -> List[str]:
        errs = self._validate_common(request, max_shots=100_000)
        if not re.match(r"^[A-Za-z0-9_.-]{3,64}$", request.target_backend):
            errs.append(f"Invalid IBM backend identifier {request.target_backend!r}")
        return errs

    def estimate(self, request: QpuJobRequest) -> QpuCostEstimate:
        ec = self.classify_target(request.target_backend, noise_model_enabled=request.noise_model_enabled)
        is_hw = ec == ExecutionClass.PHYSICAL_QPU
        est_sec = round(max(1.5, request.shots / 4096.0 * 2.2), 2) if is_hw else 0.5
        return QpuCostEstimate(
            provider=self.provider_name,
            target_backend=request.target_backend,
            execution_class=ec,
            hardware=is_hw,
            shots=request.shots,
            estimated_cost_usd=round(est_sec * 1.60, 4) if is_hw else 0.0,
            estimated_runtime_seconds=est_sec,
            notes="IBMQuantumComputeService server_side embedded contract heuristic (not a live vendor quote)",
        )


class IonQQpuBackend(QpuBackend):
    """IonQ API v0.4 contract enforcing optimization_level <= 1 to prevent QIS gate inflation."""

    provider_name = "ionq"

    _SIM_NAMES = frozenset({"simulator", "ionq_simulator"})
    _NOISE_MODEL_NAMES = frozenset({"harmony-noise", "aria-noise", "forte-noise"})

    def classify_target(self, target_backend: str, *, noise_model_enabled: bool = False) -> ExecutionClass:
        """Fail closed: only IonQ's named simulator (optionally with a noise model) is not hardware.
        Any other target -- including a system this table has never seen -- is PHYSICAL_QPU, so it
        needs the allowlist, a grant and a budget rather than passing as a free simulator."""
        lower = target_backend.lower()
        base, _, variant = lower.partition(".")
        if base in self._SIM_NAMES:
            if noise_model_enabled or variant.endswith("noise") or variant in self._NOISE_MODEL_NAMES:
                return ExecutionClass.HARDWARE_EMULATOR
            return ExecutionClass.CLASSICAL_SIMULATOR
        if lower in self._NOISE_MODEL_NAMES:
            return ExecutionClass.HARDWARE_EMULATOR
        return ExecutionClass.PHYSICAL_QPU

    def validate(self, request: QpuJobRequest) -> List[str]:
        errs = self._validate_common(request, max_shots=100_000)
        if request.optimization_level not in (0, 1):
            errs.append(
                f"IonQ API v0.4 requires optimization_level in (0, 1) to avoid QIS gate regressions; got {request.optimization_level}"
            )
        return errs

    def estimate(self, request: QpuJobRequest) -> QpuCostEstimate:
        ec = self.classify_target(request.target_backend, noise_model_enabled=request.noise_model_enabled)
        is_hw = ec == ExecutionClass.PHYSICAL_QPU
        cost = round(max(1.0, request.shots * 0.0003), 4) if is_hw else 0.0
        return QpuCostEstimate(
            provider=self.provider_name,
            target_backend=request.target_backend,
            execution_class=ec,
            hardware=is_hw,
            shots=request.shots,
            estimated_cost_usd=cost,
            estimated_runtime_seconds=round(max(2.0, request.shots / 500.0), 2) if is_hw else 0.4,
            notes="IonQ API v0.4 embedded contract heuristic (transpile optimization_level<=1; not a live vendor quote)",
        )


class QuantinuumQpuBackend(QpuBackend):
    """Quantinuum Nexus (`qnexus==0.51.4`) contract separating *SC, *E/*LE, and H-series QPU targets."""

    provider_name = "quantinuum"

    def classify_target(self, target_backend: str, *, noise_model_enabled: bool = False) -> ExecutionClass:
        upper = target_backend.upper()
        if upper.endswith("SC") or "SYNTAX" in upper or "SIM" in upper:
            return ExecutionClass.CLASSICAL_SIMULATOR
        if upper.endswith(("E", "LE")) or "EMULATOR" in upper:
            return ExecutionClass.HARDWARE_EMULATOR
        return ExecutionClass.PHYSICAL_QPU

    def validate(self, request: QpuJobRequest) -> List[str]:
        return self._validate_common(request, max_shots=50_000)

    def estimate(self, request: QpuJobRequest) -> QpuCostEstimate:
        ec = self.classify_target(request.target_backend)
        is_hw = ec == ExecutionClass.PHYSICAL_QPU
        cost = round(request.shots * (0.0025 if is_hw else (0.0002 if ec == ExecutionClass.HARDWARE_EMULATOR else 0.0)), 4)
        return QpuCostEstimate(
            provider=self.provider_name,
            target_backend=request.target_backend,
            execution_class=ec,
            hardware=is_hw,
            shots=request.shots,
            estimated_cost_usd=cost,
            estimated_runtime_seconds=round(max(1.0, request.shots / 1000.0), 2),
            notes="Quantinuum H-series / Helios embedded contract heuristic (not a live vendor quote)",
        )


class GovernedQpuGateway:
    """Fail-closed QPU policy enforcement & RFC 8785 audit-ledger gateway across all backends."""

    def __init__(
        self,
        *,
        ledger_path: Path | str,
        grant_secret: bytes,
        allowed_physical_targets: Optional[FrozenSet[str]] = None,
        max_shots_ceiling: int = 100_000,
        remaining_budget_usd: float = 0.0,
        remaining_open_plan_seconds: float = 582.0,
    ) -> None:
        if isinstance(max_shots_ceiling, bool) or not isinstance(max_shots_ceiling, int) or max_shots_ceiling <= 0:
            raise ValueError("max_shots_ceiling must be a positive integer")
        if not _is_finite_nonneg_number(remaining_budget_usd):
            raise ValueError("remaining_budget_usd must be a finite non-negative number")
        if not _is_finite_nonneg_number(remaining_open_plan_seconds):
            raise ValueError("remaining_open_plan_seconds must be a finite non-negative number")
        self._ledger_path = Path(ledger_path)
        self._grant_secret = grant_secret
        self._allowed_targets: FrozenSet[str] = (
            DEFAULT_ALLOWED_PHYSICAL_TARGETS
            if allowed_physical_targets is None
            else frozenset(allowed_physical_targets)
        )
        self._max_shots = max_shots_ceiling
        self._budget_ceiling_usd = float(remaining_budget_usd)
        self._open_plan_ceiling_seconds = float(remaining_open_plan_seconds)
        self._remaining_budget_usd = float(remaining_budget_usd)
        self._remaining_open_plan_seconds = float(remaining_open_plan_seconds)
        self._backends: Dict[str, QpuBackend] = {
            "bluequbit": BlueQubitQpuBackend(),
            "ibm": IbmQuantumQpuBackend(),
            "ionq": IonQQpuBackend(),
            "quantinuum": QuantinuumQpuBackend(),
        }
        self._consumed_grants: set[str] = set()
        if self._ledger_path.exists():
            initial_state = verify_qpu_gateway_ledger(self._ledger_path)
            if initial_state.ok:
                self._consumed_grants.update(initial_state.consumed_grants)
                self._remaining_budget_usd = max(
                    0.0, round(self._budget_ceiling_usd - initial_state.spent_budget_usd, 4)
                )
                self._remaining_open_plan_seconds = max(
                    0.0, round(self._open_plan_ceiling_seconds - initial_state.spent_open_plan_seconds, 2)
                )

    @property
    def remaining_budget_usd(self) -> float:
        return self._remaining_budget_usd

    @property
    def remaining_open_plan_seconds(self) -> float:
        return self._remaining_open_plan_seconds

    @property
    def allowed_physical_targets(self) -> FrozenSet[str]:
        return self._allowed_targets

    def _write_locked_receipt(
        self,
        fh: BinaryIO,
        *,
        seq: int,
        prev_hash: str,
        request: QpuJobRequest,
        estimate: QpuCostEstimate,
        disposition: str,
        reason_code: str,
        provider_job_id: Optional[str] = None,
        staging_id: Optional[str] = None,
        local_execution_id: Optional[str] = None,
    ) -> QpuSubmissionReceipt:
        grant_sha256 = (
            _grant_digest(request.operator_grant_token)
            if request.operator_grant_token
            else None
        )
        lifecycle = _DISPOSITION_TO_LIFECYCLE.get(disposition, QpuLifecycleState.DENIED)
        ts = _utc_now()
        body = {
            "disposition": disposition,
            "dry_run": request.dry_run,
            "estimate_source": estimate.estimate_source,
            "estimated_cost_usd": estimate.estimated_cost_usd,
            "estimated_runtime_seconds": estimate.estimated_runtime_seconds,
            "execution_class": estimate.execution_class.value,
            "grant_sha256": grant_sha256,
            "hardware": estimate.hardware,
            "lifecycle_state": lifecycle.value,
            "local_execution_id": local_execution_id,
            "noise_model_enabled": request.noise_model_enabled,
            "optimization_level": request.optimization_level,
            "prev_hash": prev_hash,
            "provider": request.provider,
            "provider_job_id": provider_job_id,
            "qasm_sha256": request.qasm_sha256,
            "reason_code": reason_code,
            "run_id": request.run_id,
            "schema": "osiris.qpu.gateway.v1",
            "seq": seq,
            "shots": request.shots,
            "staging_id": staging_id,
            "target_backend": request.target_backend,
            "timestamp_utc": ts,
        }
        canonical_bytes = jcs_canonical_bytes(body)
        digest = hashlib.sha256(canonical_bytes).hexdigest()
        fh.seek(0, os.SEEK_END)
        fh.write(canonical_bytes + b"\n")
        fh.flush()
        os.fsync(fh.fileno())
        return QpuSubmissionReceipt(
            run_id=request.run_id,
            provider=request.provider,
            target_backend=request.target_backend,
            execution_class=estimate.execution_class,
            hardware=estimate.hardware,
            dry_run=request.dry_run,
            disposition=disposition,
            reason_code=reason_code,
            shots=request.shots,
            qasm_sha256=request.qasm_sha256,
            estimated_cost_usd=estimate.estimated_cost_usd,
            provider_job_id=provider_job_id,
            timestamp_utc=ts,
            receipt_sha256=digest,
            estimated_runtime_seconds=estimate.estimated_runtime_seconds,
            staging_id=staging_id,
            local_execution_id=local_execution_id,
            estimate_source=estimate.estimate_source,
            lifecycle_state=lifecycle,
        )

    def _grant_consumed(self, grant_sha256: str) -> Optional[str]:
        """None if the grant was never used; GRANT_REPLAY_DETECTED if this gateway or any earlier
        process authorized it (the ledger is the durable record); LEDGER_UNREADABLE if a ledger
        line does not parse, since single use cannot then be shown (fail closed)."""
        if grant_sha256 in self._consumed_grants:
            return "GRANT_REPLAY_DETECTED"
        if not self._ledger_path.exists():
            return None
        for line in self._ledger_path.read_text("utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                return "LEDGER_UNREADABLE"
            if row.get("disposition") == "AUTHORIZED_STAGED" and row.get("grant_sha256") == grant_sha256:
                return "GRANT_REPLAY_DETECTED"
        return None

    def submit(self, request: QpuJobRequest, *, now_epoch_s: Optional[int] = None) -> QpuSubmissionReceipt:
        with _exclusive_ledger_handle(self._ledger_path) as fh:
            fh.seek(0)
            state = verify_qpu_gateway_ledger_bytes(fh.read())
            if not state.ok:
                raise QpuGovernanceDeniedError(
                    f"QPU audit ledger failed integrity verification ({state.reason_code}: {state.detail})",
                    reason_code=state.reason_code,
                    receipt_sha256="",
                )

            next_seq = state.entries + 1
            prev_hash = state.head_sha256
            effective_remaining_usd = max(
                0.0, round(self._budget_ceiling_usd - state.spent_budget_usd, 4)
            )
            effective_remaining_open_plan_s = max(
                0.0, round(self._open_plan_ceiling_seconds - state.spent_open_plan_seconds, 2)
            )
            self._remaining_budget_usd = effective_remaining_usd
            self._remaining_open_plan_seconds = effective_remaining_open_plan_s
            self._consumed_grants.update(state.consumed_grants)

            if request.run_id in state.unresolved_uncertain_runs:
                raise QpuGovernanceDeniedError(
                    f"Run {request.run_id!r} has an unresolved in-flight/uncertain submission; reconcile before retrying",
                    reason_code="UNCERTAIN_SUBMISSION_PENDING_RECONCILIATION",
                    receipt_sha256="",
                )

            provider_key = request.provider.lower()
            backend = self._backends.get(provider_key)
            if backend is None:
                dummy_est = QpuCostEstimate(
                    provider=request.provider,
                    target_backend=request.target_backend,
                    execution_class=ExecutionClass.CLASSICAL_SIMULATOR,
                    hardware=False,
                    shots=request.shots,
                    estimated_cost_usd=0.0,
                    estimated_runtime_seconds=0.0,
                    notes="unknown provider",
                )
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=dummy_est,
                    disposition="DENIED",
                    reason_code="UNSUPPORTED_PROVIDER",
                )
                raise QpuGovernanceDeniedError(
                    f"Unsupported QPU provider {request.provider!r}",
                    reason_code="UNSUPPORTED_PROVIDER",
                    receipt_sha256=rec.receipt_sha256,
                )

            estimate = backend.estimate(request)
            val_errors = backend.validate(request)
            if val_errors:
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DENIED",
                    reason_code="VALIDATION_FAILED",
                )
                raise QpuGovernanceDeniedError(
                    "; ".join(val_errors),
                    reason_code="VALIDATION_FAILED",
                    receipt_sha256=rec.receipt_sha256,
                )

            # Dry-run mode always succeeds offline with $0 effective spend and no vendor job ID.
            if request.dry_run:
                return self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DRY_RUN_VALIDATED",
                    reason_code="DRY_RUN_DEFAULT",
                )

            # Live CLASSICAL_SIMULATOR with $0 cost is allowed offline; carries local_execution_id, never provider_job_id.
            if estimate.execution_class == ExecutionClass.CLASSICAL_SIMULATOR and estimate.estimated_cost_usd == 0.0:
                return self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="SIMULATOR_ACCEPTED",
                    reason_code="LOCAL_SIMULATOR_ZERO_COST",
                    local_execution_id=f"local-sim-{provider_key}-{request.run_id}",
                )

            # Live PHYSICAL_QPU or paid emulator requires target allowlist, shot ceiling, single-use grant, and durable quota.
            if request.shots > self._max_shots:
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DENIED",
                    reason_code="SHOT_CEILING_EXCEEDED",
                )
                raise QpuGovernanceDeniedError(
                    f"Requested shots {request.shots} exceeds ceiling {self._max_shots}",
                    reason_code="SHOT_CEILING_EXCEEDED",
                    receipt_sha256=rec.receipt_sha256,
                )

            if estimate.execution_class == ExecutionClass.PHYSICAL_QPU and request.target_backend not in self._allowed_targets:
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DENIED",
                    reason_code="TARGET_NOT_ALLOWLISTED",
                )
                raise QpuGovernanceDeniedError(
                    f"Physical QPU target {request.target_backend!r} is not in allowlist",
                    reason_code="TARGET_NOT_ALLOWLISTED",
                    receipt_sha256=rec.receipt_sha256,
                )

            if not request.operator_grant_token:
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DENIED",
                    reason_code="MISSING_OPERATOR_GRANT",
                )
                raise QpuGovernanceDeniedError(
                    "Live QPU / paid emulator dispatch requires a signed operator_grant_token",
                    reason_code="MISSING_OPERATOR_GRANT",
                    receipt_sha256=rec.receipt_sha256,
                )

            grant_sha = _grant_digest(request.operator_grant_token)
            if grant_sha in self._consumed_grants or grant_sha in state.consumed_grants:
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DENIED",
                    reason_code="GRANT_REPLAY_DETECTED",
                )
                raise QpuGovernanceDeniedError(
                    "Operator grant token has already been consumed",
                    reason_code="GRANT_REPLAY_DETECTED",
                    receipt_sha256=rec.receipt_sha256,
                )

            now_s = int(datetime.now(timezone.utc).timestamp()) if now_epoch_s is None else now_epoch_s
            ok_grant, grant_code, grant_max_usd = verify_qpu_operator_grant(
                request.operator_grant_token,
                secret=self._grant_secret,
                provider=provider_key,
                target_backend=request.target_backend,
                qasm_sha256=request.qasm_sha256,
                shots=request.shots,
                now_epoch_s=now_s,
                optimization_level=request.optimization_level,
                noise_model_enabled=request.noise_model_enabled,
                dry_run=request.dry_run,
                estimated_runtime_seconds=estimate.estimated_runtime_seconds,
            )
            if not ok_grant:
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DENIED",
                    reason_code=grant_code,
                )
                raise QpuGovernanceDeniedError(
                    f"Operator grant rejected: {grant_code}",
                    reason_code=grant_code,
                    receipt_sha256=rec.receipt_sha256,
                )

            if estimate.estimated_cost_usd > min(effective_remaining_usd, grant_max_usd):
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DENIED",
                    reason_code="BUDGET_CAP_EXCEEDED",
                )
                raise QpuGovernanceDeniedError(
                    f"Estimated cost ${estimate.estimated_cost_usd:.4f} exceeds authorized budget cap",
                    reason_code="BUDGET_CAP_EXCEEDED",
                    receipt_sha256=rec.receipt_sha256,
                )

            if provider_key == "ibm" and estimate.hardware and estimate.estimated_runtime_seconds > effective_remaining_open_plan_s:
                rec = self._write_locked_receipt(
                    fh,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    request=request,
                    estimate=estimate,
                    disposition="DENIED",
                    reason_code="OPEN_PLAN_QUOTA_EXCEEDED",
                )
                raise QpuGovernanceDeniedError(
                    "Estimated IBM QPU seconds exceed remaining Open Plan window",
                    reason_code="OPEN_PLAN_QUOTA_EXCEEDED",
                    receipt_sha256=rec.receipt_sha256,
                )

            rec = self._write_locked_receipt(
                fh,
                seq=next_seq,
                prev_hash=prev_hash,
                request=request,
                estimate=estimate,
                disposition="AUTHORIZED_STAGED",
                reason_code="GRANT_AND_BUDGET_VERIFIED",
                provider_job_id=None,
                staging_id=f"staged-{provider_key}-{request.run_id}",
            )
            self._consumed_grants.add(grant_sha)
            self._remaining_budget_usd = max(
                0.0, round(effective_remaining_usd - estimate.estimated_cost_usd, 4)
            )
            if provider_key == "ibm" and estimate.hardware:
                self._remaining_open_plan_seconds = max(
                    0.0, round(effective_remaining_open_plan_s - estimate.estimated_runtime_seconds, 2)
                )
            return rec

    def reconcile_uncertain_submissions(self) -> List[str]:
        """Return sorted run_ids currently stuck in DISPATCH_IN_FLIGHT or UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED."""
        state = verify_qpu_gateway_ledger(self._ledger_path)
        if not state.ok:
            raise QpuGovernanceDeniedError(
                f"Cannot inspect QPU ledger ({state.reason_code}: {state.detail})",
                reason_code=state.reason_code,
                receipt_sha256="",
            )
        return sorted(state.unresolved_uncertain_runs)

    def dispatch_with_adapter(
        self,
        request: QpuJobRequest,
        adapter_fn: Callable[[QpuJobRequest], str],
        *,
        now_epoch_s: Optional[int] = None,
    ) -> QpuSubmissionReceipt:
        """Crash-safe two-phase live dispatch: records DISPATCH_IN_FLIGHT before calling `adapter_fn`,
        then records PROVIDER_CONFIRMED (with vendor job ID) or UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED."""
        if request.dry_run:
            return self.submit(request, now_epoch_s=now_epoch_s)

        with _exclusive_ledger_handle(self._ledger_path) as fh:
            fh.seek(0)
            state = verify_qpu_gateway_ledger_bytes(fh.read())
            if not state.ok:
                raise QpuGovernanceDeniedError(
                    f"QPU audit ledger failed integrity verification ({state.reason_code}: {state.detail})",
                    reason_code=state.reason_code,
                    receipt_sha256="",
                )
            if request.run_id in state.unresolved_uncertain_runs:
                raise QpuGovernanceDeniedError(
                    f"Run {request.run_id!r} requires uncertain-submission reconciliation before re-dispatch",
                    reason_code="UNCERTAIN_SUBMISSION_PENDING_RECONCILIATION",
                    receipt_sha256="",
                )

        # Phase 1: run full authorization & budget reservation (commits AUTHORIZED_STAGED)
        staged = self.submit(request, now_epoch_s=now_epoch_s)
        if staged.disposition != "AUTHORIZED_STAGED":
            return staged

        backend = self._backends[request.provider.lower()]
        estimate = backend.estimate(request)
        with _exclusive_ledger_handle(self._ledger_path) as fh:
            fh.seek(0)
            st1 = verify_qpu_gateway_ledger_bytes(fh.read())
            # Phase 1b: mark in-flight with $0 incremental cost (cost already reserved by AUTHORIZED_STAGED)
            zero_est = QpuCostEstimate(
                provider=estimate.provider,
                target_backend=estimate.target_backend,
                execution_class=estimate.execution_class,
                hardware=estimate.hardware,
                shots=estimate.shots,
                estimated_cost_usd=0.0,
                estimated_runtime_seconds=0.0,
                notes="two-phase dispatch in-flight marker",
            )
            self._write_locked_receipt(
                fh,
                seq=st1.entries + 1,
                prev_hash=st1.head_sha256,
                request=request,
                estimate=zero_est,
                disposition="DISPATCH_IN_FLIGHT",
                reason_code="ADAPTER_DISPATCH_STARTED",
                staging_id=staged.staging_id,
            )

        # Phase 2: invoke provider adapter outside ledger lock; quarantine on transport uncertainty
        try:
            vendor_job_id = adapter_fn(request)
            if not isinstance(vendor_job_id, str) or not vendor_job_id.strip():
                raise RuntimeError("Adapter returned an empty provider_job_id")
            vendor_job_id = vendor_job_id.strip()
        except Exception as exc:
            with _exclusive_ledger_handle(self._ledger_path) as fh:
                fh.seek(0)
                st_err = verify_qpu_gateway_ledger_bytes(fh.read())
                uncertain_rec = self._write_locked_receipt(
                    fh,
                    seq=st_err.entries + 1,
                    prev_hash=st_err.head_sha256,
                    request=request,
                    estimate=zero_est,
                    disposition="UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED",
                    reason_code="ADAPTER_TRANSPORT_UNCERTAIN",
                    provider_job_id=None,
                    staging_id=staged.staging_id,
                )
            raise QpuGovernanceDeniedError(
                f"Adapter transport failed after in-flight marker; quarantined for reconciliation: {exc}",
                reason_code="UNCERTAIN_SUBMISSION_RECONCILE_REQUIRED",
                receipt_sha256=uncertain_rec.receipt_sha256,
            ) from exc

        with _exclusive_ledger_handle(self._ledger_path) as fh:
            fh.seek(0)
            st_ok = verify_qpu_gateway_ledger_bytes(fh.read())
            return self._write_locked_receipt(
                fh,
                seq=st_ok.entries + 1,
                prev_hash=st_ok.head_sha256,
                request=request,
                estimate=estimate,
                disposition="PROVIDER_CONFIRMED",
                reason_code="LIVE_PROVIDER_JOB_CONFIRMED",
                provider_job_id=vendor_job_id,
                staging_id=staged.staging_id,
            )

    def resolve_uncertain_submission(
        self,
        request: QpuJobRequest,
        *,
        confirmed_provider_job_id: Optional[str],
    ) -> QpuSubmissionReceipt:
        """Reconcile an uncertain in-flight run to PROVIDER_CONFIRMED or RECONCILED_NOT_SUBMITTED."""
        backend = self._backends[request.provider.lower()]
        estimate = backend.estimate(request)
        zero_est = QpuCostEstimate(
            provider=estimate.provider,
            target_backend=estimate.target_backend,
            execution_class=estimate.execution_class,
            hardware=estimate.hardware,
            shots=estimate.shots,
            estimated_cost_usd=0.0,
            estimated_runtime_seconds=0.0,
            notes="uncertain submission reconciliation",
        )
        with _exclusive_ledger_handle(self._ledger_path) as fh:
            fh.seek(0)
            state = verify_qpu_gateway_ledger_bytes(fh.read())
            if not state.ok:
                raise QpuGovernanceDeniedError(
                    f"QPU audit ledger failed verification ({state.reason_code})",
                    reason_code=state.reason_code,
                    receipt_sha256="",
                )
            if request.run_id not in state.unresolved_uncertain_runs:
                raise QpuGovernanceDeniedError(
                    f"Run {request.run_id!r} has no pending uncertain submission to reconcile",
                    reason_code="NO_UNCERTAIN_SUBMISSION_FOR_RUN",
                    receipt_sha256="",
                )
            if confirmed_provider_job_id and confirmed_provider_job_id.strip():
                return self._write_locked_receipt(
                    fh,
                    seq=state.entries + 1,
                    prev_hash=state.head_sha256,
                    request=request,
                    estimate=estimate,
                    disposition="PROVIDER_CONFIRMED",
                    reason_code="RECONCILED_PROVIDER_CONFIRMED",
                    provider_job_id=confirmed_provider_job_id.strip(),
                )
            return self._write_locked_receipt(
                fh,
                seq=state.entries + 1,
                prev_hash=state.head_sha256,
                request=request,
                estimate=zero_est,
                disposition="RECONCILED_NOT_SUBMITTED",
                reason_code="RECONCILED_CONFIRMED_ABSENT_AT_PROVIDER",
                provider_job_id=None,
            )
