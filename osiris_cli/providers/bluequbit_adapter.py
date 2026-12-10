"""
osiris_cli/providers/bluequbit_adapter.py
Governed OSIRIS BlueQubit Provider Adapter targeting BlueQubit Python SDK 0.19.1b1.

Supports backend-aware, fail-closed execution across:
  - Tier 1 (`cpu`): Exact state-vector simulation with `estimate()` preview; `SIMULATED`.
  - Tier 2 (`gpu`, `mps.cpu`, `mps.gpu`, `pauli-path`, `pauli-path.gpu`):
    GPU state-vector, matrix product state, and Pauli-path simulation; `SIMULATED` (`hardware=False`).
  - Tier 3 (`quantum`): Physical quantum hardware execution gated behind `estimate()` preview,
    VaultMind 3-pillar consequence admissibility, and Tier 3 operator approval (HMAC token or
    FIPS 204 ML-DSA-65 + Ed25519 hybrid operator grant). Emits `HARDWARE_ATTESTED` ONLY after
    provider job status reconciles to `COMPLETED` with a real provider `job_id`.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover - stdlib JCS fallback
    _rfc8785 = None

from ..pqc_enclave import PQCEnclaveGate
from ..vaultmind_gate import (
    ConsequenceRequest,
    VaultMindConsequenceAuthority,
    VaultMindPolicy,
)

SUPPORTED_BLUEQUBIT_DEVICES: Dict[str, int] = {
    "cpu": 1,
    "gpu": 2,
    "mps.cpu": 2,
    "mps.gpu": 2,
    "pauli-path": 2,
    "pauli-path.gpu": 2,
    "quantum": 3,
}

ESTIMATE_SUPPORTED_DEVICES = frozenset({"cpu", "gpu", "quantum"})
MPS_DEVICES = frozenset({"mps.cpu", "mps.gpu"})
PAULI_PATH_DEVICES = frozenset({"pauli-path", "pauli-path.gpu"})
SIMULATOR_DEVICES = frozenset({"cpu", "gpu", "mps.cpu", "mps.gpu", "pauli-path", "pauli-path.gpu"})

NON_TERMINAL_STATES = frozenset({"PENDING", "QUEUED", "RUNNING"})
FAILED_TERMINAL_STATES = frozenset(
    {
        "FAILED_VALIDATION",
        "CANCELED",
        "TERMINATED",
        "NOT_ENOUGH_FUNDS",
        "JOBS_LIMIT_EXCEEDED",
        "HACKATHON_PARALLEL_JOBS_LIMIT",
        "HACKATHON_GPU_QUOTA_COOLDOWN",
    }
)

MAX_SHOTS_BY_DEVICE: Dict[str, int] = {
    "cpu": 100_000,
    "gpu": 100_000,
    "mps.cpu": 1_000_000,
    "mps.gpu": 1_000_000,
    "pauli-path": 100_000,
    "pauli-path.gpu": 100_000,
    "quantum": 100_000,
}
MAX_MPS_BOND_DIM: Dict[str, int] = {
    "mps.cpu": 2048,
    "mps.gpu": 4000,
}
MIN_PAULI_PATH_THRESHOLD = 1e-5
VALID_PAULI_TRANSPILATION_LEVELS = frozenset({0, 1, 2, 3})
MAX_QUBITS_WITH_STATEVECTOR = 16

_STORED_CIRCUIT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_QASM_HEADER_RE = re.compile(r"OPENQASM\s*([23])(?:\.\d+)?\s*;", re.IGNORECASE)
_PAULI_TERM_RE = re.compile(r"^[IXYZ]+$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_JWT_SHAPE_RE = re.compile(r"^eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}$")
_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "api_token",
        "bluequbit_api_token",
        "token",
        "access_token",
        "secret",
        "approval_secret",
        "authorization",
        "password",
        "private_key",
    }
)
_TIER3_HMAC_PREFIX = "osiris-bq-t3"


class BlueQubitGovernanceError(RuntimeError):
    """Fail-closed exception raised when a BlueQubit adapter or governance invariant fails."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_jcs_sha256(payload: Any) -> str:
    if _rfc8785 is not None:
        raw = bytes(_rfc8785.dumps(payload))
    else:
        from ..execution_capsule import jcs_canonicalize

        raw = jcs_canonicalize(payload).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _assert_no_credentials(obj: Any, secret_values: Sequence[str] = (), path: str = "root") -> None:
    """Fail closed if any secret key name or raw API token string appears inside an artifact."""
    active_secrets = [s for s in secret_values if isinstance(s, str) and len(s) >= 8]
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_lower = str(k).strip().lower()
            if key_lower in _FORBIDDEN_SECRET_KEYS:
                raise BlueQubitGovernanceError(
                    f"Forbidden credential field {k!r} detected at {path}.{k}; credentials must never enter artifacts."
                )
            _assert_no_credentials(v, active_secrets, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_credentials(item, active_secrets, f"{path}[{idx}]")
    elif isinstance(obj, str):
        for sec in active_secrets:
            if sec in obj:
                raise BlueQubitGovernanceError(
                    f"Raw credential value leaked into artifact string at {path}."
                )


@dataclass(frozen=True)
class BlueQubitConfig:
    """Governed configuration and budget ceilings for the BlueQubit provider adapter."""

    api_token: str = ""
    execution_mode: str = "cloud"
    max_shots: int = 100_000
    max_cost_usd: float = 25.0
    max_runtime_ms: int = 3_600_000
    approval_secret: Optional[str] = None

    def __post_init__(self) -> None:
        if self.execution_mode not in ("cloud", "local"):
            raise BlueQubitGovernanceError(f"Invalid execution_mode: {self.execution_mode!r}")
        tok = self.api_token.strip() if isinstance(self.api_token, str) else ""
        if tok:
            vercel_oidc = os.environ.get("VERCEL_OIDC_TOKEN", "").strip()
            if vercel_oidc and tok == vercel_oidc:
                raise BlueQubitGovernanceError(
                    "[CREDENTIAL_CONFUSION_BLOCKED] BLUEQUBIT_API_TOKEN matches VERCEL_OIDC_TOKEN; refusing OIDC substitution."
                )
            if _JWT_SHAPE_RE.match(tok):
                raise BlueQubitGovernanceError(
                    "[CREDENTIAL_CONFUSION_BLOCKED] BLUEQUBIT_API_TOKEN has JWT/OIDC format; expected a BlueQubit platform token."
                )
        if self.execution_mode == "cloud" and not tok:
            raise BlueQubitGovernanceError("BLUEQUBIT_API_TOKEN is required for cloud execution_mode.")
        if self.max_shots <= 0:
            raise BlueQubitGovernanceError("max_shots must be > 0")
        if self.max_cost_usd < 0.0 or not math.isfinite(self.max_cost_usd):
            raise BlueQubitGovernanceError("max_cost_usd must be finite and >= 0.0")
        if self.max_runtime_ms <= 0:
            raise BlueQubitGovernanceError("max_runtime_ms must be > 0")

    @classmethod
    def from_env(cls, *, execution_mode: Optional[str] = None) -> "BlueQubitConfig":
        mode = execution_mode or os.environ.get("BLUEQUBIT_EXECUTION_MODE", "cloud").strip()
        token = os.environ.get("BLUEQUBIT_API_TOKEN", "").strip()
        secret = (
            os.environ.get("OSIRIS_TIER3_APPROVAL_SECRET")
            or os.environ.get("OSIRIS_APPROVAL_SECRET")
            or None
        )
        return cls(
            api_token=token,
            execution_mode=mode,
            max_shots=int(os.environ.get("OSIRIS_BQ_MAX_SHOTS", "100000")),
            max_cost_usd=float(os.environ.get("OSIRIS_BQ_MAX_COST_USD", "25.0")),
            max_runtime_ms=int(os.environ.get("OSIRIS_BQ_MAX_RUNTIME_MS", "3600000")),
            approval_secret=secret,
        )


@dataclass(frozen=True)
class PreparedBlueQubitCircuit:
    """Validated SDK-compatible circuit representation and canonical SHA-256 digests."""

    sdk_circuit: Any
    input_kind: str  # "qiskit_circuit" | "openqasm2" | "openqasm3" | "stored_circuit_id"
    num_qubits: Optional[int]
    depth: Optional[int]
    two_qubit_gates: Optional[int]
    has_mid_circuit_measurement: bool
    source_sha256: str
    compiled_sha256: str


def prepare_bluequbit_circuit(
    circuit_or_qasm: Any,
    *,
    allow_stored_circuit_id: bool = False,
) -> PreparedBlueQubitCircuit:
    """
    Validate and convert an input payload into a BlueQubit SDK-compatible circuit object:
      - OpenQASM 2.0 text -> `qiskit.QuantumCircuit.from_qasm_str`
      - OpenQASM 3.0 text -> `qiskit.qasm3.loads`
      - `qiskit.QuantumCircuit` -> validated directly
      - Stored competition circuit ID (e.g. `"snr-1-3"`) -> accepted ONLY if `allow_stored_circuit_id=True`
    """
    if circuit_or_qasm is None:
        raise BlueQubitGovernanceError("Circuit payload must not be None.")

    if isinstance(circuit_or_qasm, str):
        raw = circuit_or_qasm.strip()
        if not raw:
            raise BlueQubitGovernanceError("Circuit string must not be empty.")

        qasm_match = _QASM_HEADER_RE.search(raw)
        if qasm_match is not None:
            source_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            major = qasm_match.group(1)
            try:
                from qiskit import QuantumCircuit

                if major == "3":
                    from qiskit import qasm3

                    qc = qasm3.loads(raw)
                    kind = "openqasm3"
                else:
                    qc = QuantumCircuit.from_qasm_str(raw)
                    kind = "openqasm2"
            except Exception as exc:
                raise BlueQubitGovernanceError(f"Malformed OpenQASM {major}.0 payload: {exc}") from exc
            return _inspect_qiskit_circuit(qc, input_kind=kind, source_sha256=source_sha)

        if allow_stored_circuit_id:
            if not _STORED_CIRCUIT_ID_RE.fullmatch(raw) or not raw.strip(".") or ".." in raw:
                raise BlueQubitGovernanceError(
                    f"Invalid stored competition circuit_id {raw!r}; expected [A-Za-z0-9_.-]{{1,64}}."
                )
            cid_sha = hashlib.sha256(f"stored_circuit_id:{raw}".encode("utf-8")).hexdigest()
            return PreparedBlueQubitCircuit(
                sdk_circuit=raw,
                input_kind="stored_circuit_id",
                num_qubits=None,
                depth=None,
                two_qubit_gates=None,
                has_mid_circuit_measurement=False,
                source_sha256=cid_sha,
                compiled_sha256=cid_sha,
            )

        raise BlueQubitGovernanceError(
            "Raw string circuit is neither valid OpenQASM 2.0/3.0 nor an explicitly permitted stored_circuit_id."
        )

    # Check if Qiskit QuantumCircuit (duck-typed + module check)
    cls_module = getattr(type(circuit_or_qasm), "__module__", "")
    if cls_module.startswith("qiskit") and hasattr(circuit_or_qasm, "num_qubits"):
        return _inspect_qiskit_circuit(circuit_or_qasm, input_kind="qiskit_circuit", source_sha256=None)

    raise BlueQubitGovernanceError(
        f"Unsupported circuit type {type(circuit_or_qasm).__name__!r}; pass Qiskit QuantumCircuit or OpenQASM 2/3."
    )


def _inspect_qiskit_circuit(
    qc: Any,
    *,
    input_kind: str,
    source_sha256: Optional[str],
) -> PreparedBlueQubitCircuit:
    num_qubits = int(getattr(qc, "num_qubits", 0))
    if num_qubits <= 0:
        raise BlueQubitGovernanceError("QuantumCircuit must allocate at least 1 qubit.")
    if len(getattr(qc, "data", ())) == 0:
        raise BlueQubitGovernanceError("QuantumCircuit must contain at least 1 instruction.")

    try:
        from qiskit import qasm3

        canonical_qasm = qasm3.dumps(qc)
    except Exception:
        canonical_qasm = repr(qc)

    compiled_sha = hashlib.sha256(canonical_qasm.encode("utf-8")).hexdigest()
    src_sha = source_sha256 or compiled_sha

    two_q = 0
    seen_measure_on_qubit: set[Any] = set()
    has_mid_measure = False
    for inst in qc.data:
        op = inst.operation
        qargs = inst.qubits
        op_name = getattr(op, "name", "")
        if op_name == "barrier":
            continue
        if len(qargs) >= 2 and op_name != "measure":
            two_q += 1
        if op_name == "measure":
            for q in qargs:
                seen_measure_on_qubit.add(q)
        elif op_name == "reset":
            has_mid_measure = True
        else:
            for q in qargs:
                if q in seen_measure_on_qubit:
                    has_mid_measure = True
            if getattr(op, "condition", None) is not None or hasattr(inst, "condition") and getattr(inst, "condition", None) is not None:
                has_mid_measure = True

    return PreparedBlueQubitCircuit(
        sdk_circuit=qc,
        input_kind=input_kind,
        num_qubits=num_qubits,
        depth=int(qc.depth()),
        two_qubit_gates=two_q,
        has_mid_circuit_measurement=has_mid_measure,
        source_sha256=src_sha,
        compiled_sha256=compiled_sha,
    )


def canonicalize_bluequbit_device(device: str) -> Tuple[str, int]:
    """Validate `device` against governed BlueQubit backends and return `(device_name, tier)`."""
    if not isinstance(device, str) or not device.strip():
        raise BlueQubitGovernanceError(f"Invalid BlueQubit device: {device!r}")
    norm = device.strip().lower()
    if norm not in SUPPORTED_BLUEQUBIT_DEVICES:
        raise BlueQubitGovernanceError(
            f"Unsupported BlueQubit device {device!r}; supported: {sorted(SUPPORTED_BLUEQUBIT_DEVICES)}"
        )
    return norm, SUPPORTED_BLUEQUBIT_DEVICES[norm]


def validate_pauli_sum(pauli_sum: Any, num_qubits: Optional[int] = None) -> Union[str, List[Tuple[str, float]]]:
    """Validate a BlueQubit `pauli_sum` observable (`"2*ZI - 0.5*XX"` or `[("ZI", 2.0), ...]`)."""
    if isinstance(pauli_sum, str):
        cleaned = pauli_sum.strip()
        if not cleaned:
            raise BlueQubitGovernanceError("pauli_sum string must not be empty.")
        letters = re.findall(r"[A-Za-z]+", cleaned)
        if not letters:
            raise BlueQubitGovernanceError(f"pauli_sum string {pauli_sum!r} contains no Pauli operators.")
        for term in letters:
            if not _PAULI_TERM_RE.fullmatch(term):
                raise BlueQubitGovernanceError(
                    f"Invalid Pauli operator {term!r} in pauli_sum; only uppercase I, X, Y, Z are allowed."
                )
            if num_qubits is not None and len(term) != num_qubits:
                raise BlueQubitGovernanceError(
                    f"Pauli string {term!r} length {len(term)} does not match circuit num_qubits={num_qubits}."
                )
        return cleaned

    if isinstance(pauli_sum, (list, tuple)) and len(pauli_sum) > 0:
        normalized: List[Tuple[str, float]] = []
        for idx, item in enumerate(pauli_sum):
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise BlueQubitGovernanceError(
                    f"pauli_sum[{idx}] must be a (pauli_string, coeff) pair; got {item!r}."
                )
            p_str, coeff = item
            if not isinstance(p_str, str) or not _PAULI_TERM_RE.fullmatch(p_str):
                raise BlueQubitGovernanceError(
                    f"Invalid Pauli term {p_str!r} at pauli_sum[{idx}]; expected uppercase I, X, Y, Z."
                )
            if num_qubits is not None and len(p_str) != num_qubits:
                raise BlueQubitGovernanceError(
                    f"Pauli term {p_str!r} length {len(p_str)} != circuit num_qubits={num_qubits}."
                )
            if isinstance(coeff, bool) or not isinstance(coeff, (int, float)) or not math.isfinite(float(coeff)):
                raise BlueQubitGovernanceError(f"Non-finite Pauli coefficient at pauli_sum[{idx}]: {coeff!r}")
            normalized.append((p_str, float(coeff)))
        return normalized

    raise BlueQubitGovernanceError(
        "pauli_sum must be a non-empty Pauli sum string or list of (pauli_string, coefficient) tuples."
    )


def validate_backend_parameters(
    device: str,
    prepared: PreparedBlueQubitCircuit,
    *,
    shots: Optional[int],
    pauli_sum: Any,
    options: Optional[Dict[str, Any]],
    force_run: bool,
    config_max_shots: int,
) -> Dict[str, Any]:
    """Validate backend-specific shots, observables, MPS bond dimension, and Pauli-path thresholds."""
    opts = dict(options or {})
    allowed_max_shots = min(MAX_SHOTS_BY_DEVICE[device], config_max_shots)

    if shots is not None:
        if isinstance(shots, bool) or not isinstance(shots, int):
            raise BlueQubitGovernanceError(f"shots must be an integer or None; got {shots!r}")
        if shots < 0:
            raise BlueQubitGovernanceError(f"shots cannot be negative ({shots}).")
        if device == "quantum" and shots == 0:
            raise BlueQubitGovernanceError("shots=0 is rejected on 'quantum' device (hardware always samples).")
        if shots > allowed_max_shots:
            raise BlueQubitGovernanceError(
                f"shots={shots} exceeds maximum allowed shots={allowed_max_shots} for device {device!r}."
            )

    if force_run and device not in MPS_DEVICES:
        raise BlueQubitGovernanceError(f"force_run=True is only supported on MPS devices, not {device!r}.")

    # Validate options keys per backend
    if device in MPS_DEVICES:
        unknown = set(opts.keys()) - {"mps_bond_dimension"}
        if unknown:
            raise BlueQubitGovernanceError(f"Unsupported options {sorted(unknown)} for device {device!r}.")
        chi = opts.get("mps_bond_dimension")
        if chi is not None:
            max_chi = MAX_MPS_BOND_DIM[device]
            if isinstance(chi, bool) or not isinstance(chi, int) or chi < 1 or chi > max_chi:
                raise BlueQubitGovernanceError(
                    f"mps_bond_dimension must be an integer in [1, {max_chi}] for {device!r}; got {chi!r}."
                )
    elif device in PAULI_PATH_DEVICES:
        unknown = set(opts.keys()) - {
            "pauli_path_truncation_threshold",
            "pauli_path_circuit_transpilation_level",
        }
        if unknown:
            raise BlueQubitGovernanceError(f"Unsupported options {sorted(unknown)} for device {device!r}.")
        if pauli_sum is None:
            raise BlueQubitGovernanceError("'pauli_sum' observable is required for 'pauli-path' execution.")
        thresh = opts.get("pauli_path_truncation_threshold")
        if thresh is not None:
            if isinstance(thresh, bool) or not isinstance(thresh, (int, float)) or not math.isfinite(float(thresh)):
                raise BlueQubitGovernanceError("pauli_path_truncation_threshold must be a finite float.")
            if float(thresh) < MIN_PAULI_PATH_THRESHOLD:
                raise BlueQubitGovernanceError(
                    f"pauli_path_truncation_threshold={thresh} is below SDK minimum {MIN_PAULI_PATH_THRESHOLD}."
                )
        elif prepared.num_qubits is not None and prepared.num_qubits > 13:
            raise BlueQubitGovernanceError(
                f"Circuits with num_qubits={prepared.num_qubits} > 13 on {device!r} require "
                f"'pauli_path_truncation_threshold' >= {MIN_PAULI_PATH_THRESHOLD}."
            )
        t_level = opts.get("pauli_path_circuit_transpilation_level")
        if t_level is not None and (isinstance(t_level, bool) or t_level not in VALID_PAULI_TRANSPILATION_LEVELS):
            raise BlueQubitGovernanceError(
                f"pauli_path_circuit_transpilation_level must be in {sorted(VALID_PAULI_TRANSPILATION_LEVELS)}."
            )
    else:
        if opts:
            raise BlueQubitGovernanceError(
                f"Device {device!r} does not accept MPS or Pauli-path options; got {sorted(opts.keys())}."
            )

    validated_pauli = validate_pauli_sum(pauli_sum, prepared.num_qubits) if pauli_sum is not None else None
    effective_shots = 1000 if (device == "quantum" and shots is None) else shots
    return {
        "effective_shots": effective_shots,
        "validated_pauli_sum": validated_pauli,
        "validated_options": opts,
    }


def generate_tier3_hmac_token(
    secret: str,
    *,
    device: str,
    compiled_sha256: str,
    shots: int,
) -> str:
    """Issue a deterministic Tier 3 HMAC-SHA256 approval token bound to `(device, compiled_sha256, shots)`."""
    if not secret or len(secret.strip()) < 16:
        raise BlueQubitGovernanceError("Tier 3 approval secret must be at least 16 characters.")
    msg = f"{_TIER3_HMAC_PREFIX}:{device}:{compiled_sha256}:{shots}".encode("utf-8")
    mac = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"{_TIER3_HMAC_PREFIX}:{mac}"


def verify_tier3_hmac_token(
    token: str,
    secret: str,
    *,
    device: str,
    compiled_sha256: str,
    shots: int,
) -> bool:
    if not isinstance(token, str) or not secret or len(secret.strip()) < 16:
        return False
    expected = generate_tier3_hmac_token(
        secret,
        device=device,
        compiled_sha256=compiled_sha256,
        shots=shots,
    )
    return hmac.compare_digest(expected, token.strip())


def compute_bluequbit_receipt_sha256(disposition_dict: Dict[str, Any]) -> str:
    """Compute canonical RFC 8785 JCS SHA-256 receipt digest excluding self-referential envelope keys."""
    preimage = {
        k: v
        for k, v in disposition_dict.items()
        if k not in ("receipt_sha256", "schema", "recorded_at_unix")
    }
    return canonical_jcs_sha256(preimage)


def verify_bluequbit_disposition_receipt(disposition_dict: Dict[str, Any]) -> bool:
    """Offline cryptographic & provenance verifier for `BlueQubitDisposition` dicts."""
    if not isinstance(disposition_dict, dict):
        return False
    provided_sha = disposition_dict.get("receipt_sha256")
    if not isinstance(provided_sha, str) or not _HEX64_RE.fullmatch(provided_sha):
        return False

    device = str(disposition_dict.get("device", ""))
    tier = disposition_dict.get("tier")
    hardware = disposition_dict.get("hardware")
    disposition = disposition_dict.get("disposition")
    run_status = str(disposition_dict.get("run_status", "")).upper()
    completed = disposition_dict.get("completed")
    job_id = disposition_dict.get("job_id")
    hw_prov = disposition_dict.get("hardware_provenance")

    if device not in SUPPORTED_BLUEQUBIT_DEVICES or tier != SUPPORTED_BLUEQUBIT_DEVICES[device]:
        return False
    if not isinstance(hardware, bool) or not isinstance(completed, bool):
        return False

    # Simulator runs can NEVER claim hardware=True or HARDWARE_ATTESTED
    if tier in (1, 2):
        if hardware is True or disposition == "HARDWARE_ATTESTED" or hw_prov != "SIMULATION_ONLY":
            return False

    # Non-COMPLETED runs can NEVER claim SIMULATED completion or HARDWARE_ATTESTED
    if run_status != "COMPLETED":
        if completed is True or disposition in ("SIMULATED", "HARDWARE_ATTESTED") or hardware is True:
            return False

    # HARDWARE_ATTESTED requires Tier 3 quantum, COMPLETED status, real job_id, and approval_verified
    if hardware is True or disposition == "HARDWARE_ATTESTED":
        if not (
            device == "quantum"
            and tier == 3
            and hardware is True
            and completed is True
            and run_status == "COMPLETED"
            and disposition_dict.get("approval_verified") is True
            and isinstance(job_id, str)
            and bool(job_id.strip())
            and job_id.strip().lower() != "dry-run-local"
        ):
            return False

    expected_sha = compute_bluequbit_receipt_sha256(disposition_dict)
    return hmac.compare_digest(expected_sha, provided_sha)


@dataclass(frozen=True)
class BlueQubitDisposition:
    """Immutable, RFC 8785 JCS-receipted disposition of a governed BlueQubit execution."""

    device: str
    tier: int
    disposition: str  # "SIMULATED" | "HARDWARE_ATTESTED" | "SUBMITTED_PENDING" | "EXECUTION_FAILED" | "ESTIMATE_ONLY"
    hardware: bool
    hardware_provenance: str  # "SIMULATION_ONLY" | "PROVIDER_JOB_RECONCILED" | "PROVIDER_DEVICE_ATTESTED" | "UNVERIFIED_PENDING"
    completed: bool
    run_status: str
    result_kind: str
    job_id: str
    source_sha256: str
    compiled_sha256: str
    input_kind: str
    num_qubits: Optional[int]
    shots: Optional[int]
    approval_verified: bool = False
    counts_or_probabilities: Dict[str, Union[int, float]] = field(default_factory=dict)
    expectation_value: Optional[Union[float, List[float]]] = None
    statevector_sha256: Optional[str] = None
    estimate_preview: Optional[Dict[str, Any]] = None
    runtime_ms: Optional[int] = None
    queue_time_ms: Optional[int] = None
    cost_usd: Optional[float] = None
    backend_options: Dict[str, Any] = field(default_factory=dict)
    provider_metadata: Dict[str, Any] = field(default_factory=dict)
    consequence_disposition_sha256: Optional[str] = None
    error_message: Optional[str] = None
    scientific_claim_classification: str = "UNCLASSIFIED_RAW_EXECUTION"
    recorded_at: str = field(default_factory=_utc_now_iso)
    schema_version: str = "osiris.bluequbit.disposition.v1"
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if self.device not in SUPPORTED_BLUEQUBIT_DEVICES:
            raise BlueQubitGovernanceError(f"Unsupported device {self.device!r}")
        if self.tier != SUPPORTED_BLUEQUBIT_DEVICES[self.device]:
            raise BlueQubitGovernanceError(f"Tier mismatch for {self.device!r}: {self.tier}")
        if self.tier in (1, 2) and (
            self.hardware is True
            or self.disposition == "HARDWARE_ATTESTED"
            or self.hardware_provenance != "SIMULATION_ONLY"
        ):
            raise BlueQubitGovernanceError(
                f"Simulator device {self.device!r} (tier={self.tier}) must never assert hardware=True or HARDWARE_ATTESTED."
            )
        status_upper = self.run_status.upper()
        if status_upper != "COMPLETED" and (
            self.completed is True or self.disposition in ("SIMULATED", "HARDWARE_ATTESTED") or self.hardware is True
        ):
            raise BlueQubitGovernanceError(
                f"Cannot declare completion or hardware attestation when provider run_status={self.run_status!r}."
            )
        if self.hardware or self.disposition == "HARDWARE_ATTESTED":
            if not (
                self.device == "quantum"
                and self.tier == 3
                and self.hardware is True
                and self.completed is True
                and status_upper == "COMPLETED"
                and self.approval_verified is True
                and isinstance(self.job_id, str)
                and bool(self.job_id.strip())
                and self.job_id.strip().lower() != "dry-run-local"
            ):
                raise BlueQubitGovernanceError(
                    "HARDWARE_ATTESTED requires completed Tier 3 'quantum' run with verified approval and real job_id."
                )

        pre_dict = self.to_dict(include_receipt=False)
        _assert_no_credentials(pre_dict)
        if not self.receipt_sha256:
            object.__setattr__(self, "receipt_sha256", compute_bluequbit_receipt_sha256(pre_dict))

    def to_dict(self, *, include_receipt: bool = True) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "schema_version": self.schema_version,
            "device": self.device,
            "tier": self.tier,
            "disposition": self.disposition,
            "hardware": self.hardware,
            "hardware_provenance": self.hardware_provenance,
            "completed": self.completed,
            "run_status": self.run_status,
            "result_kind": self.result_kind,
            "job_id": self.job_id,
            "source_sha256": self.source_sha256,
            "compiled_sha256": self.compiled_sha256,
            "input_kind": self.input_kind,
            "num_qubits": self.num_qubits,
            "shots": self.shots,
            "approval_verified": self.approval_verified,
            "counts_or_probabilities": dict(self.counts_or_probabilities),
            "expectation_value": self.expectation_value,
            "statevector_sha256": self.statevector_sha256,
            "estimate_preview": self.estimate_preview,
            "runtime_ms": self.runtime_ms,
            "queue_time_ms": self.queue_time_ms,
            "cost_usd": self.cost_usd,
            "backend_options": dict(self.backend_options),
            "provider_metadata": dict(self.provider_metadata),
            "consequence_disposition_sha256": self.consequence_disposition_sha256,
            "error_message": self.error_message,
            "scientific_claim_classification": self.scientific_claim_classification,
            "recorded_at": self.recorded_at,
        }
        if include_receipt:
            out["receipt_sha256"] = self.receipt_sha256
        return out


def select_heterogeneous_backend(
    *,
    num_qubits: int,
    two_qubit_gates: int,
    requires_observable_only: bool = False,
    quasi_1d_or_bounded_entanglement: bool = False,
    require_hardware: bool = False,
    gpu_available: bool = True,
) -> Dict[str, Any]:
    """
    Hypothesis H3 adaptive simulation & backend selection strategy across exact statevector,
    MPS tensor networks, Pauli-path propagation, and physical QPU execution.
    """
    if num_qubits <= 0 or num_qubits > 60:
        raise BlueQubitGovernanceError(f"num_qubits={num_qubits} outside governed range [1, 60].")

    if require_hardware:
        if num_qubits > 27:
            raise BlueQubitGovernanceError(
                f"WP4 physical hardware validation ceiling is 27 qubits initially (requested {num_qubits})."
            )
        return {
            "recommended_device": "quantum",
            "tier": 3,
            "options": {},
            "rationale": "Physical hardware validation requested within 12-27Q WP4 envelope; Tier 3 gate required.",
        }

    if num_qubits <= 16 and not requires_observable_only:
        return {
            "recommended_device": "cpu",
            "tier": 1,
            "options": {},
            "rationale": f"Exact CPU state-vector reference sufficient for {num_qubits}Q (<= 16Q statevector threshold).",
        }

    if requires_observable_only and num_qubits >= 14:
        threshold = 1e-5 if two_qubit_gates <= 500 else 1e-4
        return {
            "recommended_device": "pauli-path",
            "tier": 2,
            "options": {
                "pauli_path_truncation_threshold": threshold,
                "pauli_path_circuit_transpilation_level": 2,
            },
            "rationale": (
                f"Observable expectation on {num_qubits}Q routed to Pauli-path propagation "
                f"(truncation_threshold={threshold:g})."
            ),
        }

    if quasi_1d_or_bounded_entanglement and num_qubits > 20:
        bond_dim = 64 if two_qubit_gates <= 200 else (128 if two_qubit_gates <= 600 else 256)
        dev = "mps.gpu" if gpu_available else "mps.cpu"
        return {
            "recommended_device": dev,
            "tier": 2,
            "options": {"mps_bond_dimension": bond_dim},
            "rationale": f"Bounded-entanglement / QEC workload ({num_qubits}Q) routed to {dev} (chi={bond_dim}).",
        }

    if num_qubits <= 36:
        dev = "gpu" if gpu_available else "cpu"
        return {
            "recommended_device": dev,
            "tier": 2 if dev == "gpu" else 1,
            "options": {},
            "rationale": f"Exact {dev.upper()} state-vector reference selected for {num_qubits}Q (<= 36Q WP1 ceiling).",
        }

    if quasi_1d_or_bounded_entanglement and num_qubits <= 50:
        dev = "mps.gpu" if gpu_available else "mps.cpu"
        return {
            "recommended_device": dev,
            "tier": 2,
            "options": {"mps_bond_dimension": 256},
            "rationale": f"Large-scale {num_qubits}Q QEC workload routed to {dev} (chi=256).",
        }

    return {
        "recommended_device": "pauli-path",
        "tier": 2,
        "options": {
            "pauli_path_truncation_threshold": 1e-4,
            "pauli_path_circuit_transpilation_level": 2,
        },
        "rationale": (
            f"{num_qubits}Q exceeds 36Q exact state-vector memory limit (2^N); "
            "routed to Pauli-path observable propagation."
        ),
    }


class GovernedBlueQubitAdapter:
    """
    Governed adapter over `bluequbit.BQClient` (SDK `0.19.1b1`).
    Supports dependency-injected `sdk_client` for 100% deterministic, zero-network offline testing.
    """

    def __init__(
        self,
        config: BlueQubitConfig,
        *,
        sdk_client: Optional[Any] = None,
        consequence_authority: Optional[VaultMindConsequenceAuthority] = None,
        pqc_verifier: Optional[PQCEnclaveGate] = None,
    ) -> None:
        self.config = config
        self._sdk_client = sdk_client
        self.pqc_verifier = pqc_verifier
        self.consequence_authority = consequence_authority or VaultMindConsequenceAuthority(
            VaultMindPolicy(
                max_shots=max(config.max_shots, 1_000_000),
                max_cost_usd=config.max_cost_usd,
            ),
            pqc_verifier=pqc_verifier,
        )

    def _client(self) -> Any:
        if self._sdk_client is not None:
            return self._sdk_client
        try:
            import bluequbit
        except ImportError as exc:
            raise BlueQubitGovernanceError("bluequbit Python SDK is not installed.") from exc
        if self.config.execution_mode == "local":
            os.environ.setdefault("BLUEQUBIT_TESTING", "1")

            class _OfflineLocalBQClient(bluequbit.BQClient):
                def _get_backend_connection(self, api_token: Any, _execution_mode: Any) -> Any:
                    return None

            self._sdk_client = _OfflineLocalBQClient(api_token=None, execution_mode="local")
            return self._sdk_client
        return bluequbit.BQClient(
            api_token=self.config.api_token or None,
            execution_mode=self.config.execution_mode,
        )

    def estimate(
        self,
        circuit_or_qasm: Any,
        *,
        device: str = "cpu",
        allow_stored_circuit_id: bool = False,
    ) -> Dict[str, Any]:
        """Run `BQClient.estimate()` for supported devices (`cpu`, `gpu`, `quantum`) and validate ceilings."""
        norm_device, tier = canonicalize_bluequbit_device(device)
        if norm_device not in ESTIMATE_SUPPORTED_DEVICES:
            raise BlueQubitGovernanceError(
                f"BQClient.estimate() only supports {sorted(ESTIMATE_SUPPORTED_DEVICES)}, not {norm_device!r}."
            )
        if self.config.execution_mode == "local":
            raise BlueQubitGovernanceError("BQClient.estimate() is not supported in local execution_mode.")

        prepared = prepare_bluequbit_circuit(
            circuit_or_qasm, allow_stored_circuit_id=allow_stored_circuit_id
        )
        est = self._client().estimate(prepared.sdk_circuit, device=norm_device)
        err = getattr(est, "error_message", None)
        if err:
            raise BlueQubitGovernanceError(f"BlueQubit estimate() failed on {norm_device}: {err}")

        est_runtime_ms = getattr(est, "estimated_runtime", None)
        est_cost_usd = getattr(est, "estimated_cost", None)
        warning_msg = getattr(est, "warning_message", None)
        est_qubits = getattr(est, "num_qubits", prepared.num_qubits)

        if est_cost_usd is not None and float(est_cost_usd) > self.config.max_cost_usd:
            raise BlueQubitGovernanceError(
                f"Estimated cost ${float(est_cost_usd):.2f} exceeds budget ceiling ${self.config.max_cost_usd:.2f}."
            )
        if est_runtime_ms is not None and int(est_runtime_ms) > self.config.max_runtime_ms:
            raise BlueQubitGovernanceError(
                f"Estimated runtime {int(est_runtime_ms)} ms exceeds ceiling {self.config.max_runtime_ms} ms."
            )

        return {
            "device": norm_device,
            "tier": tier,
            "num_qubits": est_qubits,
            "estimated_runtime_ms": int(est_runtime_ms) if est_runtime_ms is not None else None,
            "estimated_cost_usd": float(est_cost_usd) if est_cost_usd is not None else 0.0,
            "warning_message": warning_msg,
            "source_sha256": prepared.source_sha256,
            "compiled_sha256": prepared.compiled_sha256,
        }

    def _verify_tier3_authorization(
        self,
        *,
        device: str,
        compiled_sha256: str,
        shots: int,
        approval_token: Optional[str],
        pqc_grant: Optional[Dict[str, Any]],
    ) -> bool:
        if pqc_grant is not None and self.pqc_verifier is not None:
            ok, reason = self.pqc_verifier.verify_grant_integrity(
                pqc_grant,
                expected_payload_sha256=compiled_sha256,
                expected_scope=["privileged:hardware-submit"],
                expected_event_type=f"bluequbit.{device}.run",
                consume=True,
            )
            if not ok:
                raise BlueQubitGovernanceError(f"Tier 3 hybrid PQC grant rejected: {reason}")
            return True

        if approval_token and self.config.approval_secret:
            if verify_tier3_hmac_token(
                approval_token,
                self.config.approval_secret,
                device=device,
                compiled_sha256=compiled_sha256,
                shots=shots,
            ):
                return True
            raise BlueQubitGovernanceError(
                "Tier 3 HMAC approval_token failed verification for (device, compiled_sha256, shots)."
            )

        raise BlueQubitGovernanceError(
            "Tier 3 'quantum' execution requires an explicit PQC operator grant or verified Tier 3 HMAC approval_token."
        )

    def run(
        self,
        circuit_or_qasm: Any,
        *,
        device: str = "cpu",
        shots: Optional[int] = None,
        pauli_sum: Any = None,
        options: Optional[Dict[str, Any]] = None,
        tags: Optional[Dict[str, Any]] = None,
        job_name: Optional[str] = None,
        asynchronous: bool = False,
        reconcile: bool = True,
        timeout: Optional[float] = None,
        force_run: bool = False,
        include_statevector: bool = False,
        allow_stored_circuit_id: bool = False,
        approval_token: Optional[str] = None,
        pqc_grant: Optional[Dict[str, Any]] = None,
        requested_scope: Sequence[str] = ("cloud:sim",),
        parent_scope: Sequence[str] = ("cloud:sim",),
        request_id: str = "bq-req-001",
    ) -> BlueQubitDisposition:
        """
        Execute a governed workload on BlueQubit with pre-flight validation, `estimate()` cost preview,
        VaultMind consequence check, Tier 3 hardware approval gate, and provider status reconciliation.
        """
        norm_device, tier = canonicalize_bluequbit_device(device)
        if self.config.execution_mode == "local" and norm_device == "quantum":
            raise BlueQubitGovernanceError(
                "[LOCAL_QPU_FORBIDDEN] device='quantum' cannot run in execution_mode='local'."
            )
        clean_tags = dict(tags or {})
        _assert_no_credentials(clean_tags, (self.config.api_token,), path="tags")
        _assert_no_credentials(options or {}, (self.config.api_token,), path="options")

        prepared = prepare_bluequbit_circuit(
            circuit_or_qasm, allow_stored_circuit_id=allow_stored_circuit_id
        )
        if norm_device == "quantum" and prepared.has_mid_circuit_measurement:
            if not clean_tags.get("dynamic_circuit_backend_verified"):
                raise BlueQubitGovernanceError(
                    "Dynamic circuit (mid-circuit measurement/reset/feed-forward) blocked on 'quantum' "
                    "unless backend support is explicitly verified."
                )

        validated = validate_backend_parameters(
            norm_device,
            prepared,
            shots=shots,
            pauli_sum=pauli_sum,
            options=options,
            force_run=force_run,
            config_max_shots=self.config.max_shots,
        )
        eff_shots = validated["effective_shots"]
        val_pauli = validated["validated_pauli_sum"]
        val_opts = validated["validated_options"]

        # Pre-flight `estimate()` preview on supported cloud devices (`cpu`, `gpu`, `quantum`)
        estimate_preview: Optional[Dict[str, Any]] = None
        est_cost = 0.0
        if self.config.execution_mode == "cloud" and norm_device in ESTIMATE_SUPPORTED_DEVICES:
            estimate_preview = self.estimate(
                prepared.sdk_circuit,
                device=norm_device,
                allow_stored_circuit_id=allow_stored_circuit_id,
            )
            est_cost = float(estimate_preview.get("estimated_cost_usd") or 0.0)

        # Tier 3 Operator Approval Check (before VaultMind & before SDK submission)
        approval_verified = False
        eff_req_scope = tuple(requested_scope)
        eff_par_scope = tuple(parent_scope)
        if tier == 3:
            assert eff_shots is not None
            approval_verified = self._verify_tier3_authorization(
                device=norm_device,
                compiled_sha256=prepared.compiled_sha256,
                shots=eff_shots,
                approval_token=approval_token,
                pqc_grant=pqc_grant,
            )

        # VaultMind 3-Pillar Consequence Check
        vm_req = ConsequenceRequest(
            request_id=request_id,
            idempotency_key=f"{request_id}:{prepared.compiled_sha256[:16]}",
            action=f"bluequbit.{norm_device}.run",
            backend=norm_device,
            requested_scope=eff_req_scope,
            parent_scope=eff_par_scope,
            num_qubits=prepared.num_qubits or 1,
            shots=eff_shots or 0,
            hardware=(tier == 3),
            estimated_cost_usd=est_cost,
            payload_sha256=prepared.compiled_sha256,
            pqc_grant=pqc_grant,
        )
        vm_disp = self.consequence_authority.evaluate(vm_req)
        if not vm_disp.allowed:
            raise BlueQubitGovernanceError(
                f"VaultMind consequence authority DENIED execution: {'; '.join(vm_disp.reasons)}"
            )

        # Submit to BlueQubit SDK
        client = self._client()
        run_kwargs: Dict[str, Any] = {
            "device": norm_device,
            "asynchronous": asynchronous,
        }
        if job_name is not None:
            run_kwargs["job_name"] = job_name
        if shots is not None or norm_device == "quantum":
            run_kwargs["shots"] = eff_shots
        if val_pauli is not None:
            run_kwargs["pauli_sum"] = val_pauli
        if val_opts:
            run_kwargs["options"] = val_opts
        if clean_tags:
            run_kwargs["tags"] = clean_tags
        if timeout is not None:
            run_kwargs["timeout"] = timeout
        if force_run:
            run_kwargs["force_run"] = True

        job_res = client.run(prepared.sdk_circuit, **run_kwargs)

        # Reconcile provider job status if requested and job is non-terminal
        raw_status = str(getattr(job_res, "run_status", "UNKNOWN") or "UNKNOWN").upper()
        job_id = str(getattr(job_res, "job_id", "") or "")
        if reconcile and not asynchronous and raw_status in NON_TERMINAL_STATES and job_id:
            if hasattr(client, "wait"):
                job_res = client.wait(job_id, timeout=timeout)
            elif hasattr(client, "get"):
                job_res = client.get(job_id)
            raw_status = str(getattr(job_res, "run_status", raw_status) or raw_status).upper()

        return self._build_disposition_from_job(
            job_res=job_res,
            device=norm_device,
            tier=tier,
            prepared=prepared,
            effective_shots=eff_shots,
            validated_options=val_opts,
            estimate_preview=estimate_preview,
            approval_verified=approval_verified,
            consequence_sha256=vm_disp.disposition_sha256,
            include_statevector=include_statevector,
        )

    def _build_disposition_from_job(
        self,
        *,
        job_res: Any,
        device: str,
        tier: int,
        prepared: PreparedBlueQubitCircuit,
        effective_shots: Optional[int],
        validated_options: Dict[str, Any],
        estimate_preview: Optional[Dict[str, Any]],
        approval_verified: bool,
        consequence_sha256: str,
        include_statevector: bool,
    ) -> BlueQubitDisposition:
        run_status = str(getattr(job_res, "run_status", "UNKNOWN") or "UNKNOWN").upper()
        job_id = str(getattr(job_res, "job_id", "") or "")
        err_msg = getattr(job_res, "error_message", None)
        runtime_ms = getattr(job_res, "run_time_ms", None)
        queue_ms = getattr(job_res, "queue_time_ms", None)
        cost_val = getattr(job_res, "cost", None)
        num_q = getattr(job_res, "num_qubits", None) or prepared.num_qubits
        run_results_meta = getattr(job_res, "run_results", None) or {}
        device_meta = getattr(job_res, "device_metadata", None) or {}

        def _sanitize_json_scalars(val: Any) -> Any:
            if isinstance(val, dict):
                return {str(k): _sanitize_json_scalars(v) for k, v in val.items()}
            if isinstance(val, (list, tuple)):
                return [_sanitize_json_scalars(x) for x in val]
            if isinstance(val, bool) or val is None or isinstance(val, (int, float, str)):
                return val
            if hasattr(val, "item") and callable(val.item):
                return _sanitize_json_scalars(val.item())
            return str(val)

        provider_metadata: Dict[str, Any] = {}
        if isinstance(run_results_meta, dict) and run_results_meta:
            provider_metadata["run_results"] = _sanitize_json_scalars(run_results_meta)
        if isinstance(device_meta, dict) and device_meta:
            provider_metadata["device_metadata"] = _sanitize_json_scalars(device_meta)
        batch_id = getattr(job_res, "batch_id", None)
        if batch_id:
            provider_metadata["batch_id"] = str(batch_id)
        _assert_no_credentials(provider_metadata, (self.config.api_token,), path="provider_metadata")

        # Non-terminal or failed execution states NEVER claim completion or hardware attestation
        if run_status in NON_TERMINAL_STATES:
            return BlueQubitDisposition(
                device=device,
                tier=tier,
                disposition="SUBMITTED_PENDING",
                hardware=False,
                hardware_provenance="SIMULATION_ONLY" if tier in (1, 2) else "UNVERIFIED_PENDING",
                completed=False,
                run_status=run_status,
                result_kind="incomplete_non_terminal",
                job_id=job_id,
                source_sha256=prepared.source_sha256,
                compiled_sha256=prepared.compiled_sha256,
                input_kind=prepared.input_kind,
                num_qubits=num_q,
                shots=effective_shots,
                approval_verified=approval_verified,
                estimate_preview=estimate_preview,
                runtime_ms=int(runtime_ms) if runtime_ms is not None else None,
                queue_time_ms=int(queue_ms) if queue_ms is not None else None,
                cost_usd=float(cost_val) if cost_val is not None else None,
                backend_options=validated_options,
                provider_metadata=provider_metadata,
                consequence_disposition_sha256=consequence_sha256,
                error_message=err_msg,
            )

        if run_status != "COMPLETED" or getattr(job_res, "ok", run_status == "COMPLETED") is False:
            return BlueQubitDisposition(
                device=device,
                tier=tier,
                disposition="EXECUTION_FAILED",
                hardware=False,
                hardware_provenance="SIMULATION_ONLY" if tier in (1, 2) else "UNVERIFIED_PENDING",
                completed=False,
                run_status=run_status if run_status in FAILED_TERMINAL_STATES else f"FAILED_{run_status}",
                result_kind="failed_terminal",
                job_id=job_id,
                source_sha256=prepared.source_sha256,
                compiled_sha256=prepared.compiled_sha256,
                input_kind=prepared.input_kind,
                num_qubits=num_q,
                shots=effective_shots,
                approval_verified=approval_verified,
                estimate_preview=estimate_preview,
                runtime_ms=int(runtime_ms) if runtime_ms is not None else None,
                queue_time_ms=int(queue_ms) if queue_ms is not None else None,
                cost_usd=float(cost_val) if cost_val is not None else None,
                backend_options=validated_options,
                provider_metadata=provider_metadata,
                consequence_disposition_sha256=consequence_sha256,
                error_message=str(err_msg or f"Provider terminal status: {run_status}"),
            )

        # Completed execution: extract typed results explicitly
        exp_val_raw = getattr(job_res, "expectation_value", None)
        exp_val: Optional[Union[float, List[float]]] = None
        if exp_val_raw is not None:
            if isinstance(exp_val_raw, (list, tuple)):
                exp_val = [float(x) for x in exp_val_raw]
            else:
                exp_val = float(exp_val_raw)

        counts_dict: Dict[str, Union[int, float]] = {}
        if hasattr(job_res, "get_counts") and exp_val is None:
            try:
                raw_counts = job_res.get_counts()
            except Exception:
                raw_counts = getattr(job_res, "top_128_results", None)
            if isinstance(raw_counts, dict):
                for k, v in sorted(raw_counts.items()):
                    if effective_shots is not None and effective_shots > 0 and float(v).is_integer():
                        counts_dict[str(k)] = int(round(float(v)))
                    else:
                        counts_dict[str(k)] = round(float(v), 12)

        sv_sha256: Optional[str] = None
        has_sv = getattr(job_res, "has_statevector", False) is True
        if include_statevector and has_sv and (num_q is None or num_q <= MAX_QUBITS_WITH_STATEVECTOR):
            sv = job_res.get_statevector()
            import numpy as np

            arr = np.asarray(sv, dtype=np.complex128)
            sv_sha256 = hashlib.sha256(arr.tobytes()).hexdigest()

        all_int_counts = bool(counts_dict) and all(
            isinstance(v, int) and not isinstance(v, bool) for v in counts_dict.values()
        )
        # Classify typed result_kind explicitly (Section 8)
        if sv_sha256 is not None and not counts_dict and exp_val is None:
            result_kind = "statevector"
        elif exp_val is not None:
            result_kind = "expectation_value"
        elif all_int_counts and effective_shots is not None and effective_shots > 0:
            result_kind = "sampled_counts"
        elif device in MPS_DEVICES:
            result_kind = "approximate_probabilities"
        elif sv_sha256 is not None and not counts_dict:
            result_kind = "statevector"
        else:
            result_kind = "exact_probabilities"

        if tier == 3:
            if not job_id or job_id.strip().lower() == "dry-run-local":
                raise BlueQubitGovernanceError(
                    "Completed Tier 3 'quantum' job is missing a real provider job_id; refusing HARDWARE_ATTESTED."
                )
            hw_prov = (
                "PROVIDER_DEVICE_ATTESTED"
                if bool(device_meta)
                else "PROVIDER_JOB_RECONCILED"
            )
            disposition_label = "HARDWARE_ATTESTED"
            is_hw = True
        else:
            hw_prov = "SIMULATION_ONLY"
            disposition_label = "SIMULATED"
            is_hw = False

        return BlueQubitDisposition(
            device=device,
            tier=tier,
            disposition=disposition_label,
            hardware=is_hw,
            hardware_provenance=hw_prov,
            completed=True,
            run_status="COMPLETED",
            result_kind=result_kind,
            job_id=job_id or "local-sim-job",
            source_sha256=prepared.source_sha256,
            compiled_sha256=prepared.compiled_sha256,
            input_kind=prepared.input_kind,
            num_qubits=num_q,
            shots=effective_shots,
            approval_verified=approval_verified,
            counts_or_probabilities=counts_dict,
            expectation_value=exp_val,
            statevector_sha256=sv_sha256,
            estimate_preview=estimate_preview,
            runtime_ms=int(runtime_ms) if runtime_ms is not None else None,
            queue_time_ms=int(queue_ms) if queue_ms is not None else None,
            cost_usd=float(cost_val) if cost_val is not None else None,
            backend_options=validated_options,
            provider_metadata=provider_metadata,
            consequence_disposition_sha256=consequence_sha256,
        )
