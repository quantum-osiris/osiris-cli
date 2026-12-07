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
   operator grant, target allowlist match, shot ceiling check, and budget check. Any
   violation appends a `DENIED` RFC 8785 hash-chained ledger record and raises
   `QpuGovernanceDeniedError` before any network/SDK dispatch.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover - stdlib JCS fallback
    _rfc8785 = None

GENESIS_HASH = "0" * 64
_QASM_RE = re.compile(r"OPENQASM\s+[23](?:\.\d+)?\s*;", re.IGNORECASE)


class ExecutionClass(str, Enum):
    EDGE_MOBILE = "EDGE_MOBILE"
    CLASSICAL_SIMULATOR = "CLASSICAL_SIMULATOR"
    HARDWARE_EMULATOR = "HARDWARE_EMULATOR"
    PHYSICAL_QPU = "PHYSICAL_QPU"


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
) -> str:
    msg = f"osiris.qpu.grant.v1|{provider}|{target_backend}|{qasm_sha256}|{shots}|{max_cost_usd:.4f}|{expires_at_epoch_s}"
    sig = hmac.new(secret, msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"qpugrant1:{expires_at_epoch_s}:{max_cost_usd:.4f}:{sig}"


def verify_qpu_operator_grant(
    token: str,
    *,
    secret: bytes,
    provider: str,
    target_backend: str,
    qasm_sha256: str,
    shots: int,
    now_epoch_s: int,
) -> Tuple[bool, str, float]:
    parts = token.split(":")
    if len(parts) != 4 or parts[0] != "qpugrant1":
        return False, "MALFORMED_GRANT", 0.0
    try:
        exp_s = int(parts[1])
        grant_max_usd = float(parts[2])
    except ValueError:
        return False, "MALFORMED_GRANT_FIELDS", 0.0
    if not math.isfinite(grant_max_usd) or grant_max_usd < 0:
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
    )
    if not hmac.compare_digest(token, expected):
        return False, "GRANT_SIGNATURE_MISMATCH", 0.0
    return True, "OK", grant_max_usd


def _grant_digest(token: str) -> str:
    """Ledgers record this digest, never the bearer grant token itself."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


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
        if request.shots <= 0 or request.shots > max_shots:
            errors.append(f"shots ({request.shots}) must be in 1..{max_shots}")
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
            notes="BlueQubit 0.19.1b1 contract pre-costing",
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
            notes="IBMQuantumComputeService server_side SamplerV2 contract",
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
            notes="IonQ API v0.4 billing-endpoint contract (transpile optimization_level<=1)",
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
            notes="Quantinuum H-series / Helios contract",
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
        self._ledger_path = Path(ledger_path)
        self._grant_secret = grant_secret
        self._allowed_targets = allowed_physical_targets or frozenset({"ibm_fez", "ibm_marrakesh", "quantum", "ionq_qpu.aria-1", "H2-1"})
        self._max_shots = max_shots_ceiling
        self._remaining_budget_usd = remaining_budget_usd
        self._remaining_open_plan_seconds = remaining_open_plan_seconds
        self._backends: Dict[str, QpuBackend] = {
            "bluequbit": BlueQubitQpuBackend(),
            "ibm": IbmQuantumQpuBackend(),
            "ionq": IonQQpuBackend(),
            "quantinuum": QuantinuumQpuBackend(),
        }
        self._consumed_grants: set[str] = set()

    def _append_ledger_receipt(
        self,
        *,
        request: QpuJobRequest,
        estimate: QpuCostEstimate,
        disposition: str,
        reason_code: str,
        provider_job_id: Optional[str],
    ) -> QpuSubmissionReceipt:
        grant_sha256 = (_grant_digest(request.operator_grant_token)
                        if request.operator_grant_token else None)
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = GENESIS_HASH
        seq = 1
        if self._ledger_path.exists():
            existing = [ln for ln in self._ledger_path.read_text("utf-8").splitlines() if ln]
            if existing:
                seq = len(existing) + 1
                prev_hash = hashlib.sha256(existing[-1].encode("utf-8")).hexdigest()

        ts = _utc_now()
        body = {
            "disposition": disposition,
            "dry_run": request.dry_run,
            "estimated_cost_usd": estimate.estimated_cost_usd,
            "execution_class": estimate.execution_class.value,
            "grant_sha256": grant_sha256,
            "hardware": estimate.hardware,
            "prev_hash": prev_hash,
            "provider": request.provider,
            "provider_job_id": provider_job_id,
            "qasm_sha256": request.qasm_sha256,
            "reason_code": reason_code,
            "run_id": request.run_id,
            "schema": "osiris.qpu.gateway.v1",
            "seq": seq,
            "shots": request.shots,
            "target_backend": request.target_backend,
            "timestamp_utc": ts,
        }
        canonical_line = jcs_canonical_bytes(body).decode("utf-8")
        digest = hashlib.sha256(canonical_line.encode("utf-8")).hexdigest()
        with self._ledger_path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(canonical_line + "\n")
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
        backend = self._backends.get(request.provider.lower())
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
            rec = self._append_ledger_receipt(
                request=request,
                estimate=dummy_est,
                disposition="DENIED",
                reason_code="UNSUPPORTED_PROVIDER",
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                f"Unsupported QPU provider {request.provider!r}",
                reason_code="UNSUPPORTED_PROVIDER",
                receipt_sha256=rec.receipt_sha256,
            )

        estimate = backend.estimate(request)
        val_errors = backend.validate(request)
        if val_errors:
            rec = self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DENIED",
                reason_code="VALIDATION_FAILED",
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                "; ".join(val_errors),
                reason_code="VALIDATION_FAILED",
                receipt_sha256=rec.receipt_sha256,
            )

        # Dry-run mode always succeeds offline with hardware=False effective spend ($0)
        if request.dry_run:
            return self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DRY_RUN_VALIDATED",
                reason_code="DRY_RUN_DEFAULT",
                provider_job_id=None,
            )

        # Live CLASSICAL_SIMULATOR with $0 cost is allowed offline without spending QPU budget
        if estimate.execution_class == ExecutionClass.CLASSICAL_SIMULATOR and estimate.estimated_cost_usd == 0.0:
            return self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="SIMULATOR_ACCEPTED",
                reason_code="LOCAL_SIMULATOR_ZERO_COST",
                provider_job_id=f"sim-{request.run_id}",
            )

        # Live PHYSICAL_QPU or paid emulator requires target allowlist, shot ceiling, single-use grant, and budget
        if request.shots > self._max_shots:
            rec = self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DENIED",
                reason_code="SHOT_CEILING_EXCEEDED",
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                f"Requested shots {request.shots} exceeds ceiling {self._max_shots}",
                reason_code="SHOT_CEILING_EXCEEDED",
                receipt_sha256=rec.receipt_sha256,
            )

        if estimate.execution_class == ExecutionClass.PHYSICAL_QPU and request.target_backend not in self._allowed_targets:
            rec = self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DENIED",
                reason_code="TARGET_NOT_ALLOWLISTED",
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                f"Physical QPU target {request.target_backend!r} is not in allowlist",
                reason_code="TARGET_NOT_ALLOWLISTED",
                receipt_sha256=rec.receipt_sha256,
            )

        if not request.operator_grant_token:
            rec = self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DENIED",
                reason_code="MISSING_OPERATOR_GRANT",
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                "Live QPU / paid emulator dispatch requires a signed operator_grant_token",
                reason_code="MISSING_OPERATOR_GRANT",
                receipt_sha256=rec.receipt_sha256,
            )

        replay_code = self._grant_consumed(_grant_digest(request.operator_grant_token))
        if replay_code is not None:
            rec = self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DENIED",
                reason_code=replay_code,
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                "Operator grant token has already been consumed"
                if replay_code == "GRANT_REPLAY_DETECTED"
                else "QPU ledger is unreadable; grant single use cannot be checked",
                reason_code=replay_code,
                receipt_sha256=rec.receipt_sha256,
            )

        now_s = int(datetime.now(timezone.utc).timestamp()) if now_epoch_s is None else now_epoch_s
        ok_grant, grant_code, grant_max_usd = verify_qpu_operator_grant(
            request.operator_grant_token,
            secret=self._grant_secret,
            provider=request.provider.lower(),
            target_backend=request.target_backend,
            qasm_sha256=request.qasm_sha256,
            shots=request.shots,
            now_epoch_s=now_s,
        )
        if not ok_grant:
            rec = self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DENIED",
                reason_code=grant_code,
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                f"Operator grant rejected: {grant_code}",
                reason_code=grant_code,
                receipt_sha256=rec.receipt_sha256,
            )

        if estimate.estimated_cost_usd > min(self._remaining_budget_usd, grant_max_usd):
            rec = self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DENIED",
                reason_code="BUDGET_CAP_EXCEEDED",
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                f"Estimated cost ${estimate.estimated_cost_usd:.4f} exceeds authorized budget cap",
                reason_code="BUDGET_CAP_EXCEEDED",
                receipt_sha256=rec.receipt_sha256,
            )

        if request.provider.lower() == "ibm" and estimate.hardware and estimate.estimated_runtime_seconds > self._remaining_open_plan_seconds:
            rec = self._append_ledger_receipt(
                request=request,
                estimate=estimate,
                disposition="DENIED",
                reason_code="OPEN_PLAN_QUOTA_EXCEEDED",
                provider_job_id=None,
            )
            raise QpuGovernanceDeniedError(
                "Estimated IBM QPU seconds exceed remaining Open Plan window",
                reason_code="OPEN_PLAN_QUOTA_EXCEEDED",
                receipt_sha256=rec.receipt_sha256,
            )

        self._consumed_grants.add(_grant_digest(request.operator_grant_token))
        self._remaining_budget_usd = round(self._remaining_budget_usd - estimate.estimated_cost_usd, 4)
        return self._append_ledger_receipt(
            request=request,
            estimate=estimate,
            disposition="AUTHORIZED_STAGED",
            reason_code="GRANT_AND_BUDGET_VERIFIED",
            provider_job_id=f"staged-{request.provider.lower()}-{request.run_id}",
        )
