"""
osiris_cli/vaultmind_gate.py
Post-Quantum Cryptographic Edge Logging & VaultMind Consequence Assurance Pipeline.

Implements the deterministic 3-pillar pre-execution consequence authority (OSIRIS x VaultMind),
honest key-storage tier attestation, DIL write-ahead 5-stage Merkle/hash-chained evidence ledger,
idempotent replay vs fail-closed conflict detection, truncation-resistant checkpoint validation,
and deterministic verification of the RFC 8785 (JCS) Bell State Golden Test Vector.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover - stdlib JCS fallback
    _rfc8785 = None

from . import execution_capsule
from .pqc_enclave import PQCEnclaveGate

GENESIS_PREV_HASH = "0" * 64
ZENODO_PRIMARY_RECORD_URL = "https://zenodo.org/records/24525501"

SOFTWARE_KEY_STORAGE_TIERS = frozenset(
    {
        "APP_PRIVATE_SOFTWARE_ED25519",
        "LOCAL_POSIX_0600_HYBRID_ED25519_MLDSA65",
        "EPHEMERAL_TEST_SOFTWARE_KEY",
    }
)
HARDWARE_KEY_STORAGE_TIERS = frozenset(
    {
        "ANDROID_STRONGBOX_HARDWARE_BACKED",
        "ANDROID_TEE_KEYSTORE_VALIDATED",
        "FIPS_140_3_HSM_VALIDATED",
    }
)

# Canonical Bell State Golden Test Vector (2Q DNA-Lang -> OpenQASM 3.0, shots=1024, seed=42)
BELL_GOLDEN_SOURCE = (
    "organism BellPair {\n"
    "  gene entangle() on a, b {\n"
    "    helix a;\n"
    "    bond a, b;\n"
    "    cleave a -> ca;\n"
    "    cleave b -> cb;\n"
    "  }\n"
    "  genome {\n"
    "    entangle() @ [0, 1];\n"
    "  }\n"
    "}"
)
BELL_GOLDEN_QASM3 = (
    'OPENQASM 3.0;\n'
    'include "stdgates.inc";\n'
    'qubit[2] q;\n'
    'bit[2] c;\n'
    'h q[0];\n'
    'cx q[0], q[1];\n'
    'c[0] = measure q[0];\n'
    'c[1] = measure q[1];'
)
BELL_GOLDEN_VECTOR: Dict[str, Any] = {
    "template_id": "bell-2q",
    "created_at": "2026-11-30T00:00:00.000Z",
    "shots": 1024,
    "seed": 42,
    "counts": {"00": 494, "11": 530},
    "source_sha256": "9f9c2d93bdcdab0e8532a1021992d0d98d13ea950f2b909a4951e3670c646151",
    "qasm_sha256": "d968a17773b836bfcab2ce5eebf273c94697438547217c362f734c9c94bb0ffa",
    "output_sha256": "75aaceb741ced419dcf46139e6147fac764a2967c36a8b8e31a6b19562af4293",
    "receipt_sha256": "6b51f3e2762fab660f9ffa34af7b8d1117445ef216552dde595ca594e09628b9",
}


class ConsequenceGovernanceError(RuntimeError):
    """Fail-closed exception raised when consequence or ledger invariants fail."""


class IdempotencyConflictError(ConsequenceGovernanceError):
    """Raised when an existing idempotency_key is reused with a divergent request_sha256."""


class LedgerTruncationError(ConsequenceGovernanceError):
    """Raised when an evidence ledger fails chain continuity or checkpoint truncation checks."""


def canonical_jcs_bytes(payload: Any) -> bytes:
    """Serialize `payload` using RFC 8785 JSON Canonicalization Scheme (JCS)."""
    cross_check = execution_capsule.jcs_canonicalize(payload).encode("utf-8")
    if _rfc8785 is None:
        return cross_check
    encoded = bytes(_rfc8785.dumps(payload))
    if encoded != cross_check:
        raise ConsequenceGovernanceError("RFC 8785 JCS cross-implementation canonicalization mismatch.")
    return encoded


def canonical_jcs_sha256(payload: Any) -> str:
    """Return hex SHA-256 digest of the RFC 8785 JCS canonical representation of `payload`."""
    return hashlib.sha256(canonical_jcs_bytes(payload)).hexdigest()


def _parse_iso_utc(ts: str) -> float:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass(frozen=True)
class KeyStorageAttestation:
    """Explicit key-storage tier metadata preventing false hardware-backed key claims."""

    node_id: str
    key_storage_tier: str
    hardware_backed: bool
    signature_scheme: str = "Hybrid-Ed25519+ML-DSA-65"
    key_fingerprint: str = ""

    def __post_init__(self) -> None:
        if not self.node_id or not self.node_id.strip():
            raise ConsequenceGovernanceError("node_id must be non-empty in KeyStorageAttestation.")
        if self.key_storage_tier in SOFTWARE_KEY_STORAGE_TIERS:
            if self.hardware_backed is not False:
                raise ConsequenceGovernanceError(
                    f"Software key tier {self.key_storage_tier!r} must never assert hardware_backed=True."
                )
        elif self.key_storage_tier in HARDWARE_KEY_STORAGE_TIERS:
            if self.hardware_backed is not True:
                raise ConsequenceGovernanceError(
                    f"Hardware key tier {self.key_storage_tier!r} requires hardware_backed=True."
                )
        else:
            raise ConsequenceGovernanceError(f"Unrecognized key_storage_tier: {self.key_storage_tier!r}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "key_storage_tier": self.key_storage_tier,
            "hardware_backed": self.hardware_backed,
            "signature_scheme": self.signature_scheme,
            "key_fingerprint": self.key_fingerprint,
        }


@dataclass(frozen=True)
class VaultMindPolicy:
    """Deterministic policy constraints evaluated by the VaultMind consequence authority."""

    policy_id: str = "vaultmind-osiris-cnsa2-v1"
    policy_active: bool = True
    dil_mode: bool = False
    revoked_signers: Tuple[str, ...] = ()
    revoked_conditions: Tuple[str, ...] = ()
    allowed_backends: Tuple[str, ...] = (
        "osiris-cli-local",
        "dna-lang-ts-statevector",
        "qiskit_aer_statevector",
        "cpu",
        "gpu",
        "mps.cpu",
        "mps.gpu",
        "pauli-path",
        "pauli-path.gpu",
        "quantum",
    )
    max_qubits: int = 60
    max_shots: int = 1_000_000
    max_cost_usd: float = 50.0
    max_gpu_hours: float = 75.0
    max_qpu_seconds: float = 3600.0
    max_delegation_depth: int = 3
    max_clock_skew_seconds: float = 5.0


@dataclass(frozen=True)
class ConsequenceRequest:
    """Pre-execution request evaluated across the three VaultMind consequence pillars."""

    request_id: str
    idempotency_key: str
    action: str
    backend: str
    requested_scope: Tuple[str, ...]
    parent_scope: Tuple[str, ...]
    num_qubits: int
    shots: int
    hardware: bool = False
    estimated_cost_usd: float = 0.0
    estimated_gpu_hours: float = 0.0
    estimated_qpu_seconds: float = 0.0
    delegation_depth: int = 0
    signer_id: str = "anonymous-local"
    issued_at: str = "2026-11-30T00:00:00.000Z"
    expires_at: str = "2027-11-30T00:00:00.000Z"
    active_conditions: Tuple[str, ...] = ()
    payload_sha256: str = GENESIS_PREV_HASH
    pqc_grant: Optional[Dict[str, Any]] = None

    def canonical_request_sha256(self) -> str:
        doc = {
            "action": self.action,
            "active_conditions": list(self.active_conditions),
            "backend": self.backend,
            "delegation_depth": self.delegation_depth,
            "estimated_cost_usd": self.estimated_cost_usd,
            "estimated_gpu_hours": self.estimated_gpu_hours,
            "estimated_qpu_seconds": self.estimated_qpu_seconds,
            "expires_at": self.expires_at,
            "hardware": self.hardware,
            "idempotency_key": self.idempotency_key,
            "issued_at": self.issued_at,
            "num_qubits": self.num_qubits,
            "parent_scope": list(self.parent_scope),
            "payload_sha256": self.payload_sha256,
            "request_id": self.request_id,
            "requested_scope": list(self.requested_scope),
            "shots": self.shots,
            "signer_id": self.signer_id,
        }
        return canonical_jcs_sha256(doc)


@dataclass(frozen=True)
class ConsequenceDisposition:
    """Immutable 3-pillar pre-execution consequence evaluation receipt."""

    disposition: str  # "GRANTED" | "DENIED"
    policy_id: str
    request_id: str
    request_sha256: str
    evaluated_at: str
    pillars: Dict[str, Dict[str, Any]]
    reasons: Tuple[str, ...] = ()
    disposition_sha256: str = ""

    def __post_init__(self) -> None:
        if self.disposition not in ("GRANTED", "DENIED"):
            raise ConsequenceGovernanceError(f"Invalid ConsequenceDisposition: {self.disposition!r}")
        if not self.disposition_sha256:
            preimage = {
                "disposition": self.disposition,
                "evaluated_at": self.evaluated_at,
                "pillars": self.pillars,
                "policy_id": self.policy_id,
                "reasons": list(self.reasons),
                "request_id": self.request_id,
                "request_sha256": self.request_sha256,
            }
            object.__setattr__(self, "disposition_sha256", canonical_jcs_sha256(preimage))

    @property
    def allowed(self) -> bool:
        return self.disposition == "GRANTED"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "disposition": self.disposition,
            "policy_id": self.policy_id,
            "request_id": self.request_id,
            "request_sha256": self.request_sha256,
            "evaluated_at": self.evaluated_at,
            "pillars": self.pillars,
            "reasons": list(self.reasons),
            "disposition_sha256": self.disposition_sha256,
        }


class VaultMindConsequenceAuthority:
    """
    Isolated pre-execution consequence authority evaluating:
      1. Current-Admissibility (policy state, revocations, expiry, DIL offline PQC grant requirement)
      2. Target Context Verification (backend allowlist, qubit/shot/cost/GPU/QPU ceilings)
      3. Authority Non-Amplification (scope subset containment, hardware gate, delegation depth)
    """

    def __init__(
        self,
        policy: Optional[VaultMindPolicy] = None,
        *,
        pqc_verifier: Optional[PQCEnclaveGate] = None,
    ) -> None:
        self.policy = policy or VaultMindPolicy()
        self.pqc_verifier = pqc_verifier

    def evaluate(
        self,
        req: ConsequenceRequest,
        *,
        now_iso: str = "2026-11-30T00:05:00.000Z",
    ) -> ConsequenceDisposition:
        reasons: List[str] = []

        # Pillar 1: Current-Admissibility
        admissibility_errors: List[str] = []
        if not self.policy.policy_active:
            admissibility_errors.append("Policy is inactive or frozen by operator.")
        if req.signer_id in self.policy.revoked_signers:
            admissibility_errors.append(f"Signer {req.signer_id!r} is revoked.")
        revoked_hit = sorted(set(req.active_conditions) & set(self.policy.revoked_conditions))
        if revoked_hit:
            admissibility_errors.append(f"Condition revoked: {', '.join(revoked_hit)}")

        try:
            now_ts = _parse_iso_utc(now_iso)
            issued_ts = _parse_iso_utc(req.issued_at)
            expires_ts = _parse_iso_utc(req.expires_at)
            if now_ts + self.policy.max_clock_skew_seconds < issued_ts:
                admissibility_errors.append("Request issued_at is in the future beyond clock skew.")
            if now_ts - self.policy.max_clock_skew_seconds > expires_ts:
                admissibility_errors.append("Request authorization window has expired.")
        except ValueError as exc:
            admissibility_errors.append(f"Malformed ISO-8601 timestamp: {exc}")

        requires_remote_or_hw = req.hardware or req.estimated_cost_usd > 0.0 or (
            req.backend in ("gpu", "mps.cpu", "mps.gpu", "pauli-path", "pauli-path.gpu", "quantum")
        )
        if self.policy.dil_mode and requires_remote_or_hw:
            if req.pqc_grant is None or self.pqc_verifier is None:
                admissibility_errors.append(
                    "DIL mode blocks remote/hardware execution without a pre-issued hybrid PQC grant."
                )
            else:
                ok_grant, reason_grant = self.pqc_verifier.verify_grant_integrity(
                    req.pqc_grant,
                    expected_payload_sha256=req.payload_sha256,
                    expected_scope=list(req.requested_scope),
                    expected_event_type=req.action,
                    now=now_ts if not admissibility_errors else None,
                    consume=False,
                )
                if not ok_grant:
                    admissibility_errors.append(f"DIL hybrid PQC grant verification failed: {reason_grant}")

        # Pillar 2: Target Context Verification
        context_errors: List[str] = []
        if req.backend not in self.policy.allowed_backends:
            context_errors.append(f"Backend {req.backend!r} is not permitted by policy.")
        if req.num_qubits <= 0 or req.num_qubits > self.policy.max_qubits:
            context_errors.append(
                f"Qubit count {req.num_qubits} exceeds ceiling [1, {self.policy.max_qubits}]."
            )
        if req.shots < 0 or req.shots > self.policy.max_shots:
            context_errors.append(
                f"Shot count {req.shots} exceeds ceiling [0, {self.policy.max_shots}]."
            )
        if req.estimated_cost_usd < 0.0 or req.estimated_cost_usd > self.policy.max_cost_usd:
            context_errors.append(
                f"Estimated cost ${req.estimated_cost_usd:.2f} exceeds ceiling ${self.policy.max_cost_usd:.2f}."
            )
        if req.estimated_gpu_hours < 0.0 or req.estimated_gpu_hours > self.policy.max_gpu_hours:
            context_errors.append(
                f"Estimated GPU-hours {req.estimated_gpu_hours} exceeds ceiling {self.policy.max_gpu_hours}."
            )
        if req.estimated_qpu_seconds < 0.0 or req.estimated_qpu_seconds > self.policy.max_qpu_seconds:
            context_errors.append(
                f"Estimated QPU-seconds {req.estimated_qpu_seconds} exceeds ceiling {self.policy.max_qpu_seconds}."
            )

        # Pillar 3: Authority Non-Amplification
        amplification_errors: List[str] = []
        req_scopes: Set[str] = set(req.requested_scope)
        par_scopes: Set[str] = set(req.parent_scope)
        if not req_scopes:
            amplification_errors.append("requested_scope must be non-empty.")
        escalated = sorted(req_scopes - par_scopes)
        if escalated:
            amplification_errors.append(
                f"Authority amplification denied: requested scope {escalated} exceeds parent scope {sorted(par_scopes)}."
            )
        if req.hardware and "privileged:hardware-submit" not in req_scopes:
            amplification_errors.append(
                "Hardware execution requires explicit 'privileged:hardware-submit' scope."
            )
        if req.delegation_depth < 0 or req.delegation_depth > self.policy.max_delegation_depth:
            amplification_errors.append(
                f"Task delegation depth {req.delegation_depth} exceeds max_delegation_depth={self.policy.max_delegation_depth}."
            )

        reasons.extend(admissibility_errors)
        reasons.extend(context_errors)
        reasons.extend(amplification_errors)

        pillars = {
            "current_admissibility": {
                "passed": len(admissibility_errors) == 0,
                "dil_mode": self.policy.dil_mode,
                "errors": admissibility_errors,
            },
            "target_context": {
                "passed": len(context_errors) == 0,
                "backend": req.backend,
                "num_qubits": req.num_qubits,
                "shots": req.shots,
                "estimated_cost_usd": req.estimated_cost_usd,
                "errors": context_errors,
            },
            "authority_non_amplification": {
                "passed": len(amplification_errors) == 0,
                "delegation_depth": req.delegation_depth,
                "requested_scope": list(req.requested_scope),
                "parent_scope": list(req.parent_scope),
                "errors": amplification_errors,
            },
        }
        disposition = "GRANTED" if not reasons else "DENIED"
        return ConsequenceDisposition(
            disposition=disposition,
            policy_id=self.policy.policy_id,
            request_id=req.request_id,
            request_sha256=req.canonical_request_sha256(),
            evaluated_at=now_iso,
            pillars=pillars,
            reasons=tuple(reasons),
        )


def verify_ledger_chain(
    entries: Sequence[Dict[str, Any]],
    *,
    checkpoint: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Validate linear SHA-256 hash chain continuity over RFC 8785 JCS entries and
    detect tail truncation or fork divergence against an attested `LedgerCheckpoint`.
    """
    if checkpoint is not None:
        cp_count = checkpoint.get("entry_count")
        if isinstance(cp_count, int) and len(entries) < cp_count:
            raise LedgerTruncationError(
                f"Ledger truncation detected: expected at least {cp_count} entries from checkpoint, got {len(entries)}."
            )
        if cp_count == 0 and len(entries) == 0:
            return {"ok": True, "entry_count": 0, "head_sequence": None, "head_entry_sha256": None}

    if not entries:
        return {"ok": True, "entry_count": 0, "head_sequence": None, "head_entry_sha256": None}

    ledger_id = entries[0].get("ledger_id")
    prev_hash = GENESIS_PREV_HASH

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise LedgerTruncationError(f"Malformed non-object ledger entry at index {idx}.")
        if entry.get("ledger_id") != ledger_id:
            raise LedgerTruncationError(
                f"Ledger ID mismatch at sequence {idx}: {entry.get('ledger_id')!r} != {ledger_id!r}."
            )
        if entry.get("sequence") != idx:
            raise LedgerTruncationError(
                f"Ledger sequence discontinuity at index {idx}: got sequence={entry.get('sequence')!r}."
            )
        if entry.get("previous_entry_sha256") != prev_hash:
            raise LedgerTruncationError(
                f"Hash chain broken at sequence {idx}: previous_entry_sha256 mismatch."
            )
        recorded_sha = entry.get("entry_sha256")
        preimage = {k: v for k, v in entry.items() if k != "entry_sha256"}
        recomputed_sha = canonical_jcs_sha256(preimage)
        if not isinstance(recorded_sha, str) or not hmac.compare_digest(recomputed_sha, recorded_sha):
            raise LedgerTruncationError(
                f"Entry digest tampering detected at sequence {idx}: {recorded_sha!r} != {recomputed_sha!r}."
            )
        prev_hash = recomputed_sha

    if checkpoint is not None:
        if checkpoint.get("ledger_id") is not None and checkpoint.get("ledger_id") != ledger_id:
            raise LedgerTruncationError("Ledger checkpoint ledger_id mismatch.")
        cp_seq = checkpoint.get("head_sequence")
        cp_head = checkpoint.get("head_entry_sha256")
        if isinstance(cp_seq, int):
            if entries[-1]["sequence"] < cp_seq:
                raise LedgerTruncationError(
                    f"Ledger truncation detected: head_sequence {entries[-1]['sequence']} < checkpoint {cp_seq}."
                )
            if cp_seq < len(entries) and isinstance(cp_head, str):
                if entries[cp_seq]["entry_sha256"] != cp_head:
                    raise LedgerTruncationError(
                        "Ledger truncation detected: checkpoint head_entry_sha256 diverges from chain."
                    )

    return {
        "ok": True,
        "ledger_id": ledger_id,
        "entry_count": len(entries),
        "head_sequence": entries[-1]["sequence"],
        "head_entry_sha256": entries[-1]["entry_sha256"],
    }


class ConsequenceAssurancePipeline:
    """
    Executes governed workloads through the 5-stage write-ahead evidence ledger:
      0. EXECUTION_INTENT
      1. AUTH_DISPOSITION (GRANTED or DENIED)
      2. EXECUTION_START
      3. RESULT_COMPLETED (or RESULT_FAILED)
      4. RECEIPT_INCLUDED
    with deterministic idempotency (`REPLAY` vs fail-closed `CONFLICT`) and key-tier attestation.
    """

    def __init__(
        self,
        ledger_path: Path,
        *,
        authority: Optional[VaultMindConsequenceAuthority] = None,
        key_attestation: Optional[KeyStorageAttestation] = None,
        ledger_id: str = "osiris-vaultmind-edge-ledger-v1",
    ) -> None:
        self.ledger = execution_capsule.PersistentCapsuleLedger(ledger_path, ledger_id=ledger_id)
        self.authority = authority or VaultMindConsequenceAuthority()
        self.key_attestation = key_attestation or KeyStorageAttestation(
            node_id="node_alpha_fold8",
            key_storage_tier="APP_PRIVATE_SOFTWARE_ED25519",
            hardware_backed=False,
            signature_scheme="Ed25519",
        )
        self._completed_cache: Dict[str, Tuple[str, Dict[str, Any]]] = {}

    def checkpoint(self) -> Dict[str, Any]:
        entries = self.ledger.entries
        if not entries:
            return {
                "ledger_id": self.ledger.ledger_id,
                "entry_count": 0,
                "head_sequence": None,
                "head_entry_sha256": None,
            }
        return {
            "ledger_id": self.ledger.ledger_id,
            "entry_count": len(entries),
            "head_sequence": entries[-1]["sequence"],
            "head_entry_sha256": entries[-1]["entry_sha256"],
        }

    def verify_chain(self, checkpoint: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return verify_ledger_chain(self.ledger.entries, checkpoint=checkpoint)

    def execute_governed(
        self,
        req: ConsequenceRequest,
        executor_fn: Callable[[], Tuple[str, Dict[str, Any]]],
        *,
        timestamp: str = "2026-11-30T00:00:00.000Z",
    ) -> Dict[str, Any]:
        """
        Execute `executor_fn() -> (output_sha256, receipt_dict)` iff VaultMind grants admissibility.
        Enforces idempotent replay on identical `(idempotency_key, request_sha256)` and fail-closed
        `CONFLICT` on divergent payloads sharing an `idempotency_key`.
        """
        req_sha = req.canonical_request_sha256()

        # Check persistent ledger & memory for prior idempotency_key usage
        if req.idempotency_key in self._completed_cache:
            prior_req_sha, cached_response = self._completed_cache[req.idempotency_key]
            if not hmac.compare_digest(prior_req_sha, req_sha):
                raise IdempotencyConflictError(
                    f"CONFLICT: idempotency_key {req.idempotency_key!r} reused with divergent request_sha256."
                )
            replay_out = dict(cached_response)
            replay_out["idempotency_status"] = "REPLAY"
            replay_out["replayed"] = True
            return replay_out

        for entry in self.ledger.entries:
            if entry.get("event_type") == "EXECUTION_INTENT" and entry.get("idempotency_key") == req.idempotency_key:
                recorded_req_sha = str(entry.get("payload", {}).get("request_sha256", ""))
                if recorded_req_sha and not hmac.compare_digest(recorded_req_sha, req_sha):
                    raise IdempotencyConflictError(
                        f"CONFLICT: idempotency_key {req.idempotency_key!r} already committed in ledger with divergent request_sha256."
                    )

        # Stage 0: Write-ahead EXECUTION_INTENT
        e_intent = self.ledger.append(
            "EXECUTION_INTENT",
            req.request_id,
            req.idempotency_key,
            {
                "action": req.action,
                "backend": req.backend,
                "key_attestation": self.key_attestation.to_dict(),
                "payload_sha256": req.payload_sha256,
                "request_sha256": req_sha,
                "zenodo_anchor": ZENODO_PRIMARY_RECORD_URL,
            },
            timestamp,
        )

        # Stage 1: VaultMind 3-Pillar AUTH_DISPOSITION
        auth_disp = self.authority.evaluate(req, now_iso=timestamp)
        e_auth = self.ledger.append(
            "AUTH_DISPOSITION",
            req.request_id,
            req.idempotency_key,
            auth_disp.to_dict(),
            timestamp,
        )

        if not auth_disp.allowed:
            denied_resp = {
                "ok": False,
                "replayed": False,
                "idempotency_status": "DENIED",
                "consequence_disposition": auth_disp.to_dict(),
                "key_attestation": self.key_attestation.to_dict(),
                "ledger_stages": [e_intent["event_type"], e_auth["event_type"]],
                "receipt": None,
            }
            return denied_resp

        # Stage 2: EXECUTION_START
        e_start = self.ledger.append(
            "EXECUTION_START",
            req.request_id,
            req.idempotency_key,
            {"backend": req.backend, "disposition_sha256": auth_disp.disposition_sha256},
            timestamp,
        )

        # Execute deterministic payload
        try:
            output_sha256, receipt = executor_fn()
        except Exception as exc:
            self.ledger.append(
                "RESULT_FAILED",
                req.request_id,
                req.idempotency_key,
                {"error_type": type(exc).__name__, "message": str(exc)},
                timestamp,
            )
            raise

        # Stage 3: RESULT_COMPLETED
        e_done = self.ledger.append(
            "RESULT_COMPLETED",
            req.request_id,
            req.idempotency_key,
            {"output_sha256": output_sha256},
            timestamp,
        )

        # Stage 4: RECEIPT_INCLUDED
        receipt_sha256 = str(receipt["receipt_sha256"])
        e_rcpt = self.ledger.append(
            "RECEIPT_INCLUDED",
            req.request_id,
            req.idempotency_key,
            {"output_sha256": output_sha256, "receipt_sha256": receipt_sha256},
            timestamp,
        )

        out = {
            "ok": True,
            "replayed": False,
            "idempotency_status": "ALLOW",
            "consequence_disposition": auth_disp.to_dict(),
            "key_attestation": self.key_attestation.to_dict(),
            "ledger_stages": [
                e_intent["event_type"],
                e_auth["event_type"],
                e_start["event_type"],
                e_done["event_type"],
                e_rcpt["event_type"],
            ],
            "ledger_proof": {
                "ledger_id": self.ledger.ledger_id,
                "sequence": e_rcpt["sequence"],
                "entry_sha256": e_rcpt["entry_sha256"],
                "previous_entry_sha256": e_rcpt["previous_entry_sha256"],
            },
            "output_sha256": output_sha256,
            "receipt_sha256": receipt_sha256,
            "receipt": receipt,
        }
        self._completed_cache[req.idempotency_key] = (req_sha, out)
        return out


def reproduce_bell_golden_vector(ledger_path: Path) -> Dict[str, Any]:
    """
    Deterministically execute and verify the RFC 8785 JCS Bell State Golden Test Vector
    through the 5-stage OSIRIS x VaultMind Consequence Assurance Pipeline.
    """
    source_sha = execution_capsule.sha256_hex(BELL_GOLDEN_SOURCE)
    qasm_sha = execution_capsule.sha256_hex(BELL_GOLDEN_QASM3)
    if source_sha != BELL_GOLDEN_VECTOR["source_sha256"]:
        raise ConsequenceGovernanceError(f"Bell source_sha256 mismatch: {source_sha}")
    if qasm_sha != BELL_GOLDEN_VECTOR["qasm_sha256"]:
        raise ConsequenceGovernanceError(f"Bell qasm_sha256 mismatch: {qasm_sha}")

    created_at = BELL_GOLDEN_VECTOR["created_at"]
    shots = int(BELL_GOLDEN_VECTOR["shots"])
    seed = int(BELL_GOLDEN_VECTOR["seed"])

    def _run_bell() -> Tuple[str, Dict[str, Any]]:
        num_qubits, counts = execution_capsule.simulate_openqasm3_mulberry32(
            BELL_GOLDEN_QASM3, shots, seed
        )
        sorted_counts = {k: counts[k] for k in sorted(counts.keys())}
        sorted_probs = {k: round(v / shots, 6) for k, v in sorted_counts.items()}
        # Match Quantum IDE Shannon entropy rounding (4 decimal places on sim.shannonEntropyBits)
        import math

        entropy = 0.0
        parity_sum = 0
        for bs, count in sorted_counts.items():
            p = count / shots
            if p > 0:
                entropy -= p * math.log2(p)
            parity_sum += (1 if bs.count("1") % 2 == 0 else -1) * count
        output_digest = {
            "counts": sorted_counts,
            "probabilities": sorted_probs,
            "entropy_bits": round(entropy, 4),
            "parity_expectation": round(parity_sum / shots, 6),
        }
        output_sha256 = canonical_jcs_sha256(output_digest)
        legacy_v1_out = execution_capsule.compute_legacy_v1_output_sha256(
            counts,
            shots,
            seed,
            {"depolarizing1Q": 0, "depolarizing2Q": 0, "readoutError": 0},
            num_qubits,
            qasm_sha,
        )
        legacy_v1_rcpt = execution_capsule.compute_legacy_v1_receipt_sha256(
            engine="dna-lang-ts-statevector/1.0",
            output_sha256=legacy_v1_out,
            qasm_sha256=qasm_sha,
            seed=seed,
            shots=shots,
            source_sha256=source_sha,
            timestamp=created_at,
        )
        receipt_preimage = {
            "schema_version": "osiris.evidence-receipt.v2",
            "canonicalization": "RFC-8785-JCS",
            "evidence_class": "SIMULATED",
            "scientific_validity": "NOT_ESTABLISHED_BY_RECEIPT",
            "created_at": created_at,
            "executor": {
                "engine": "dna-lang-ts-statevector",
                "version": "1.0.0",
                "execution_mode": "web-worker-ts",
                "hardware": False,
                "prng": "mulberry32-v1",
            },
            "source_sha256": source_sha,
            "qasm_sha256": qasm_sha,
            "compiler_passes": [
                {
                    "name": "lower-to-openqasm3",
                    "order": 0,
                    "input_sha256": source_sha,
                    "output_sha256": qasm_sha,
                    "equivalence_status": "IDENTITY",
                }
            ],
            "execution_parameters": {
                "num_qubits": num_qubits,
                "shots": shots,
                "seed": seed,
                "noise": {"depolarizing": 0, "dephasing": 0, "readout": 0},
            },
            "output_digest": output_digest,
            "output_sha256": output_sha256,
            "legacy_v1_output_sha256": legacy_v1_out,
            "legacy_v1_receipt_sha256": legacy_v1_rcpt,
        }
        receipt_sha256 = canonical_jcs_sha256(receipt_preimage)
        receipt = {
            **receipt_preimage,
            "receipt_id": f"osiris-rcpt-v2-{receipt_sha256[:16]}",
            "receipt_sha256": receipt_sha256,
        }
        return output_sha256, receipt

    pipeline = ConsequenceAssurancePipeline(ledger_path)
    req = ConsequenceRequest(
        request_id="req-bell-golden-001",
        idempotency_key="idem-bell-golden-001",
        action="simulate_bell_golden_vector",
        backend="dna-lang-ts-statevector",
        requested_scope=("local:sim-only",),
        parent_scope=("local:sim-only", "sim:statevector"),
        num_qubits=2,
        shots=shots,
        hardware=False,
        payload_sha256=qasm_sha,
    )
    result = pipeline.execute_governed(req, _run_bell, timestamp=created_at)
    if result["output_sha256"] != BELL_GOLDEN_VECTOR["output_sha256"]:
        raise ConsequenceGovernanceError(
            f"Bell output_sha256 mismatch: {result['output_sha256']} != {BELL_GOLDEN_VECTOR['output_sha256']}"
        )
    if result["receipt_sha256"] != BELL_GOLDEN_VECTOR["receipt_sha256"]:
        raise ConsequenceGovernanceError(
            f"Bell receipt_sha256 mismatch: {result['receipt_sha256']} != {BELL_GOLDEN_VECTOR['receipt_sha256']}"
        )
    return result
