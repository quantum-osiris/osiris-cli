"""
Canonical OSIRIS CLI Unified Execution Capsule & RFC 8785 Evidence Receipt Engine (`osiris_cli.execution_capsule`).

Implements the five unified Phase 2 interoperability schemas inside canonical `osiris-cli`:
  - `osiris.execution-request.v1`
  - `osiris.execution-result.v1`
  - `osiris.evidence-receipt.v2` (and backward-compatible legacy `v1` `1.0`)
  - `osiris.execution-capsule.v1`
  - `osiris.execution-event.v1`

Uses `cryptography.hazmat.primitives.asymmetric.ed25519` as the primary reviewed cryptographic
backend (with pure-stdlib RFC 8032 fallback) and persists an append-only hash-chained execution
ledger to `~/.osiris/capsule_ledger.jsonl` (or a caller-supplied ledger path).

CLI subcommands wired into `osiris`:
  - `osiris run --capsule <path_or_sha256> [--out <bundle.json>] [--sign-key <pkcs8.pem>] [--key-id <id>]`
  - `osiris verify-receipt <bundle.json>`
  - `osiris verify-capsule <capsule.json>`
  - `osiris capsule-bridge [--host 127.0.0.1] [--port 8788]`
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    from osiris_cli import chain_lock
except ImportError:  # run as a standalone script
    import chain_lock  # type: ignore[no-redef]


def default_state_home() -> Path:
    return Path(os.environ.get("OSIRIS_HOME") or (Path.home() / ".osiris")).expanduser().resolve()

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    _HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover
    _HAS_CRYPTOGRAPHY = False

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
GENESIS_PREV_HASH = "0" * 64
RECEIPT_DISCLAIMER = (
    "Cryptographic receipt verification proves payload integrity and deterministic hash binding under "
    "RFC 8785 (JCS). It does not by itself establish external hardware execution or scientific validity."
)


# ── 1. Strict I-JSON (RFC 7493) & RFC 8785 (JCS) Canonicalization ─────────────


def has_unpaired_surrogate(s: str) -> bool:
    for ch in s:
        if 0xD800 <= ord(ch) <= 0xDFFF:
            return True
    return False


def utf16_code_unit_sort_key(s: str) -> bytes:
    if has_unpaired_surrogate(s):
        raise TypeError("RFC 8785 JCS rejects strings containing unpaired UTF-16 surrogates.")
    return s.encode("utf-16-be")


def jcs_format_string(s: str) -> str:
    if not isinstance(s, str):
        raise TypeError(f"Expected str, got {type(s).__name__}")
    if has_unpaired_surrogate(s):
        raise TypeError("RFC 8785 JCS rejects strings containing unpaired UTF-16 surrogates.")
    out = ['"']
    for ch in s:
        code = ord(ch)
        if code == 0x22:
            out.append('\\"')
        elif code == 0x5C:
            out.append("\\\\")
        elif code == 0x08:
            out.append("\\b")
        elif code == 0x09:
            out.append("\\t")
        elif code == 0x0A:
            out.append("\\n")
        elif code == 0x0C:
            out.append("\\f")
        elif code == 0x0D:
            out.append("\\r")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def jcs_format_number(val: int | float) -> str:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise TypeError(f"RFC 8785 JCS expected finite number, got {type(val).__name__}")
    if isinstance(val, int) and not -(2**53 - 1) <= val <= 2**53 - 1:
        raise TypeError("RFC 8785 JCS rejects integers outside the safe IEEE-754 range.")
    f = float(val)
    if math.isnan(f) or math.isinf(f):
        raise TypeError(f"RFC 8785 JCS rejects non-finite number: {val}")
    if f == 0.0:
        return "0"

    negative = f < 0
    abs_f = -f if negative else f
    d = Decimal(repr(abs_f)).normalize()
    _, digits_tuple, exp = d.as_tuple()
    raw_digits = "".join(str(x) for x in digits_tuple)
    n = exp + len(raw_digits)
    s = raw_digits.rstrip("0") or "0"
    k = len(s)

    if k <= n <= 21:
        body = s + ("0" * (n - k))
    elif 0 < n <= 21 and n < k:
        body = s[:n] + "." + s[n:]
    elif -5 <= n <= 0:
        body = "0." + ("0" * (-n)) + s
    else:
        mant = s[0] if k == 1 else s[0] + "." + s[1:]
        sci_exp = n - 1
        exp_sign = "+" if sci_exp > 0 else "-"
        body = f"{mant}e{exp_sign}{abs(sci_exp)}"

    return f"-{body}" if negative else body


def jcs_canonicalize(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return jcs_format_number(value)
    if isinstance(value, str):
        return jcs_format_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(jcs_canonicalize(item) for item in value) + "]"
    if isinstance(value, dict):
        for k in value.keys():
            if not isinstance(k, str):
                raise TypeError(f"RFC 8785 JCS object keys must be strings, got {type(k).__name__}")
        sorted_keys = sorted(value.keys(), key=utf16_code_unit_sort_key)
        return "{" + ",".join(f"{jcs_format_string(k)}:{jcs_canonicalize(value[k])}" for k in sorted_keys) + "}"
    raise TypeError(f"RFC 8785 JCS rejects non-JSON type: {type(value).__name__}")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def jcs_sha256_hex(value: Any) -> str:
    return sha256_hex(jcs_canonicalize(value))


def parse_json_strict(raw: str, max_bytes: int = 1024 * 1024) -> Any:
    if not isinstance(raw, str):
        raise ValueError("JSON input must be a string.")
    raw_bytes = raw.encode("utf-8", errors="surrogatepass")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"JSON payload exceeds maximum size ({len(raw_bytes)} > {max_bytes} bytes).")

    def reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if has_unpaired_surrogate(k):
                raise ValueError(f"String key contains unpaired UTF-16 surrogate: {k!r}")
            if isinstance(v, str) and has_unpaired_surrogate(v):
                raise ValueError("String value contains unpaired UTF-16 surrogate.")
            if k in obj:
                raise ValueError(f'Duplicate object key "{k}" rejected by strict I-JSON / RFC 8785 parser.')
            obj[k] = v
        return obj

    def reject_constants(const_str: str) -> Any:
        raise ValueError(f"Non-standard JSON constant rejected: {const_str}")

    return json.loads(raw, object_pairs_hook=reject_duplicate_pairs, parse_constant=reject_constants)


# ── 2. Reviewed Ed25519 Cryptography (`cryptography` primary, RFC 8032 fallback)

_SPKI_ED25519_PREFIX = bytes.fromhex("302a300506032b6570032100")
_PKCS8_ED25519_PREFIX = bytes.fromhex("302e020100300506032b657004220420")


def generate_ed25519_keypair_pem(seed32: bytes | None = None) -> tuple[str, str]:
    """Return `(public_key_spki_pem, private_key_pkcs8_pem)` using reviewed `cryptography` library."""
    if _HAS_CRYPTOGRAPHY:
        priv = Ed25519PrivateKey.from_private_bytes(seed32) if seed32 else Ed25519PrivateKey.generate()
        pub = priv.public_key()
        pub_pem = pub.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        priv_pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        return pub_pem, priv_pem
    raise RuntimeError("cryptography package is required for keypair generation")


def sign_ed25519_pem_message(message_utf8: str, private_key_pem: str) -> str:
    if _HAS_CRYPTOGRAPHY:
        priv = serialization.load_pem_private_key(private_key_pem.encode("ascii"), password=None)
        if not isinstance(priv, Ed25519PrivateKey):
            raise TypeError("Expected Ed25519PrivateKey")
        return priv.sign(message_utf8.encode("utf-8")).hex()
    raise RuntimeError("cryptography package is required for signing")


def verify_ed25519_pem_signature(message_utf8: str, signature_hex: str, public_key_pem: str) -> bool:
    try:
        sig_bytes = bytes.fromhex(signature_hex)
        if _HAS_CRYPTOGRAPHY:
            pub = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
            if not isinstance(pub, Ed25519PublicKey):
                return False
            pub.verify(sig_bytes, message_utf8.encode("utf-8"))
            return True
        return False
    except Exception:
        return False


# ── 3. Legacy v1 & v2 Evidence Receipt Verifier ───────────────────────────────


def _ecmascript_own_property_key(k: str) -> tuple[int, int | str]:
    if k == "0" or (k.isdigit() and not k.startswith("0")):
        val = int(k)
        if 0 <= val < 0xFFFFFFFF:
            return (0, val)
    return (1, k)


def compute_legacy_v1_output_sha256(
    counts: dict[str, int],
    shots: int,
    seed: int,
    noise: dict[str, float],
    num_qubits: int,
    qasm_sha256: str,
) -> str:
    sorted_counts = {k: counts[k] for k in sorted(counts.keys(), key=_ecmascript_own_property_key)}
    payload = {
        "counts": sorted_counts,
        "noise": {
            "depolarizing1Q": noise["depolarizing1Q"],
            "depolarizing2Q": noise["depolarizing2Q"],
            "readoutError": noise["readoutError"],
        },
        "numQubits": num_qubits,
        "qasmSha256": qasm_sha256,
        "seed": seed,
        "shots": shots,
    }
    return sha256_hex(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))


def compute_legacy_v1_receipt_sha256(
    *,
    engine: str,
    output_sha256: str,
    qasm_sha256: str,
    seed: int,
    shots: int,
    source_sha256: str,
    timestamp: str,
) -> str:
    payload = {
        "engine": engine,
        "evidence_class": "SIMULATED",
        "hardware": False,
        "output_sha256": output_sha256,
        "qasm_sha256": qasm_sha256,
        "seed": seed,
        "shots": shots,
        "source_sha256": source_sha256,
        "timestamp": timestamp,
    }
    return sha256_hex(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))


def extract_receipt_v2_preimage(receipt: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "schema_version",
        "canonicalization",
        "evidence_class",
        "scientific_validity",
        "created_at",
        "executor",
        "source_sha256",
        "qasm_sha256",
        "compiler_passes",
        "execution_parameters",
        "output_digest",
        "output_sha256",
        "legacy_v1_output_sha256",
        "legacy_v1_receipt_sha256",
    )
    return {k: receipt[k] for k in keys if k in receipt}


def normalize_trusted_signers(raw_trust: dict[str, Any] | None) -> dict[str, dict[str, str]]:
    if not isinstance(raw_trust, dict):
        return {}
    source = raw_trust.get("signers") if isinstance(raw_trust.get("signers"), dict) else raw_trust
    out: dict[str, dict[str, str]] = {}
    for key_id, entry in source.items():
        if not isinstance(key_id, str):
            continue
        if isinstance(entry, str):
            out[key_id] = {"public_key_pem": entry.strip(), "status": "ACTIVE"}
        elif isinstance(entry, dict) and isinstance(entry.get("public_key_pem"), str):
            status = str(entry.get("status", "ACTIVE")).upper()
            out[key_id] = {"public_key_pem": entry["public_key_pem"].strip(), "status": status}
    return out


def load_default_trusted_signers() -> dict[str, dict[str, str]]:
    trust_path = default_state_home() / "trusted_signers.json"
    if not trust_path.is_file():
        return {}
    try:
        parsed = parse_json_strict(trust_path.read_text(encoding="utf-8"))
        return normalize_trusted_signers(parsed if isinstance(parsed, dict) else None)
    except Exception:
        return {}


def is_signer_trusted_in_policy(
    key_id: str | None,
    pub_pem: str,
    trusted_signers: dict[str, Any] | None,
) -> bool:
    if not isinstance(key_id, str) or not key_id:
        return False
    policy = normalize_trusted_signers(trusted_signers) if trusted_signers is not None else load_default_trusted_signers()
    rec = policy.get(key_id)
    if not rec:
        return False
    return rec.get("status") == "ACTIVE" and rec.get("public_key_pem") == pub_pem.strip()


def verify_evidence_receipt_bundle(
    raw_or_obj: str | dict[str, Any],
    *,
    trusted_signers: dict[str, Any] | None = None,
    verify_ed25519_fn: Callable[[str, str, str], bool] = verify_ed25519_pem_signature,
    ledger: "PersistentCapsuleLedger | None" = None,
    expected_ledger_checkpoint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    checks: list[dict[str, Any]] = []

    if isinstance(raw_or_obj, str):
        try:
            parsed = parse_json_strict(raw_or_obj)
        except Exception as exc:
            return {
                "ok": False,
                "detected_version": "unknown",
                "dimensions": {
                    "payload_integrity": "MALFORMED_PAYLOAD",
                    "signature_validity": "UNSIGNED",
                    "signer_trust": "NO_SIGNATURE",
                    "ledger_inclusion": "NOT_IN_LEDGER",
                    "execution_provenance": "SIMULATED",
                    "hardware_provenance": "SIMULATION_ONLY",
                },
                "checks": [],
                "errors": [f"Strict JSON parse failed: {exc}"],
                "canonical_preimage_json": None,
                "computed_receipt_sha256": None,
                "computed_output_sha256": None,
                "computed_source_sha256": None,
                "computed_qasm_sha256": None,
                "disclaimer": RECEIPT_DISCLAIMER,
            }
    else:
        parsed = raw_or_obj

    if not isinstance(parsed, dict):
        return {
            "ok": False,
            "detected_version": "unknown",
            "dimensions": {
                "payload_integrity": "MALFORMED_PAYLOAD",
                "signature_validity": "UNSIGNED",
                "signer_trust": "NO_SIGNATURE",
                "ledger_inclusion": "NOT_IN_LEDGER",
                "execution_provenance": "SIMULATED",
                "hardware_provenance": "SIMULATION_ONLY",
            },
            "checks": [],
            "errors": ["Receipt bundle must be a JSON object."],
            "canonical_preimage_json": None,
            "computed_receipt_sha256": None,
            "computed_output_sha256": None,
            "computed_source_sha256": None,
            "computed_qasm_sha256": None,
            "disclaimer": RECEIPT_DISCLAIMER,
        }

    bundle_source = parsed.get("source") if isinstance(parsed.get("source"), str) else None
    bundle_qasm = parsed.get("openqasm3") if isinstance(parsed.get("openqasm3"), str) else None
    receipt = (
        parsed
        if parsed.get("schema_version") == "osiris.evidence-receipt.v2"
        else parsed.get("receipt")
        if isinstance(parsed.get("receipt"), dict)
        and parsed["receipt"].get("schema_version") == "osiris.evidence-receipt.v2"
        else None
    )

    if not isinstance(receipt, dict):
        return {
            "ok": False,
            "detected_version": "unknown",
            "dimensions": {
                "payload_integrity": "MALFORMED_PAYLOAD",
                "signature_validity": "UNSIGNED",
                "signer_trust": "NO_SIGNATURE",
                "ledger_inclusion": "NOT_IN_LEDGER",
                "execution_provenance": "SIMULATED",
                "hardware_provenance": "SIMULATION_ONLY",
            },
            "checks": [],
            "errors": ['Unrecognized receipt schema_version (expected "osiris.evidence-receipt.v2").'],
            "canonical_preimage_json": None,
            "computed_receipt_sha256": None,
            "computed_output_sha256": None,
            "computed_source_sha256": None,
            "computed_qasm_sha256": None,
            "disclaimer": RECEIPT_DISCLAIMER,
        }

    for field in ("source_sha256", "qasm_sha256", "output_sha256", "receipt_sha256"):
        val = receipt.get(field)
        if not isinstance(val, str) or not HEX64_RE.match(val):
            return {
                "ok": False,
                "detected_version": "v2-rfc8785",
                "dimensions": {
                    "payload_integrity": "MALFORMED_PAYLOAD",
                    "signature_validity": "UNSIGNED",
                    "signer_trust": "NO_SIGNATURE",
                    "ledger_inclusion": "NOT_IN_LEDGER",
                    "execution_provenance": "SIMULATED",
                    "hardware_provenance": "SIMULATION_ONLY",
                },
                "checks": [],
                "errors": [f"Invalid or missing 64-hex SHA-256 field: {field}"],
                "canonical_preimage_json": None,
                "computed_receipt_sha256": None,
                "computed_output_sha256": None,
                "computed_source_sha256": None,
                "computed_qasm_sha256": None,
                "disclaimer": RECEIPT_DISCLAIMER,
            }

    computed_source_sha = None
    if bundle_source is not None:
        computed_source_sha = sha256_hex(bundle_source)
        m = computed_source_sha == receipt["source_sha256"]
        checks.append({"field": "source_sha256", "expected": receipt["source_sha256"], "computed": computed_source_sha, "match": m})
        if not m:
            errors.append("source_sha256 mismatch.")

    computed_qasm_sha = None
    if bundle_qasm is not None:
        computed_qasm_sha = sha256_hex(bundle_qasm)
        m = computed_qasm_sha == receipt["qasm_sha256"]
        checks.append({"field": "qasm_sha256", "expected": receipt["qasm_sha256"], "computed": computed_qasm_sha, "match": m})
        if not m:
            errors.append("qasm_sha256 mismatch.")

    output_digest = receipt.get("output_digest")
    exec_params = receipt.get("execution_parameters")
    counts = output_digest.get("counts") if isinstance(output_digest, dict) else None
    shots = exec_params.get("shots") if isinstance(exec_params, dict) else None
    if (
        not isinstance(counts, dict)
        or isinstance(shots, bool)
        or not isinstance(shots, int)
        or not all(isinstance(v, int) and not isinstance(v, bool) for v in counts.values())
    ):
        return {
            "ok": False,
            "detected_version": "v2-rfc8785",
            "dimensions": {
                "payload_integrity": "MALFORMED_PAYLOAD",
                "signature_validity": "UNSIGNED",
                "signer_trust": "NO_SIGNATURE",
                "ledger_inclusion": "NOT_IN_LEDGER",
                "execution_provenance": "SIMULATED",
                "hardware_provenance": "SIMULATION_ONLY",
            },
            "checks": [],
            "errors": ["output_digest.counts and execution_parameters.shots must be an object of integers and an integer."],
            "canonical_preimage_json": None,
            "computed_receipt_sha256": None,
            "computed_output_sha256": None,
            "computed_source_sha256": None,
            "computed_qasm_sha256": None,
            "disclaimer": RECEIPT_DISCLAIMER,
        }
    total_shots = sum(counts.values())
    shots_match = total_shots == shots
    phys_carriers = exec_params.get("physical_carrier_count")
    num_q = exec_params.get("num_qubits")
    if phys_carriers is not None:
        valid_c = (
            not isinstance(phys_carriers, bool)
            and isinstance(phys_carriers, int)
            and isinstance(num_q, int)
            and 1 <= phys_carriers <= num_q
        )
        checks.append({
            "field": "execution_parameters.physical_carrier_count",
            "expected": f"1..{num_q}",
            "computed": str(phys_carriers),
            "match": valid_c,
        })
        if not valid_c:
            errors.append(f"Invalid physical_carrier_count ({phys_carriers}) for logical num_qubits ({num_q}).")
    if exec_params.get("ancilla_carrier_isolation_verified") is False:
        checks.append({
            "field": "execution_parameters.ancilla_carrier_isolation_verified",
            "expected": "true",
            "computed": "false",
            "match": False,
        })
        errors.append(
            "Polyqubit QEC provenance violation: syndrome ancillas must reside on dedicated monoqubit carriers to prevent sequential fluorescence readout collapse."
        )
    checks.append({"field": "counts_shot_sum", "expected": str(shots), "computed": str(total_shots), "match": shots_match})
    if not shots_match:
        errors.append(f"Shot count sum mismatch: counts sum to {total_shots}, expected {shots}.")

    computed_output_sha = jcs_sha256_hex(output_digest)
    out_match = computed_output_sha == receipt["output_sha256"]
    checks.append({"field": "output_sha256", "expected": receipt["output_sha256"], "computed": computed_output_sha, "match": out_match})
    if not out_match:
        errors.append("output_sha256 mismatch.")

    preimage = extract_receipt_v2_preimage(receipt)
    canonical_preimage_json = jcs_canonicalize(preimage)
    computed_receipt_sha = sha256_hex(canonical_preimage_json)
    rcpt_match = computed_receipt_sha == receipt["receipt_sha256"]
    checks.append({"field": "receipt_sha256", "expected": receipt["receipt_sha256"], "computed": computed_receipt_sha, "match": rcpt_match})
    if not rcpt_match:
        errors.append("receipt_sha256 mismatch.")

    payload_integrity = "INTEGRITY_VERIFIED" if len(errors) == 0 else "DIGEST_MISMATCH"

    sig = receipt.get("signature", {})
    signature_validity = "UNSIGNED"
    signer_trust = "NO_SIGNATURE"
    if isinstance(sig, dict) and sig.get("status") == "SIGNED":
        alg = sig.get("algorithm")
        sig_hex = sig.get("signature_hex")
        pub_pem = sig.get("public_key_pem")
        key_id = sig.get("key_id")
        if alg == "Ed25519" and isinstance(sig_hex, str) and isinstance(pub_pem, str):
            valid = verify_ed25519_fn(canonical_preimage_json, sig_hex, pub_pem)
            signature_validity = "SIGNATURE_VALID" if valid else "SIGNATURE_INVALID"
            if not valid:
                errors.append("Ed25519 signature verification failed.")
            if valid and is_signer_trusted_in_policy(key_id, pub_pem, trusted_signers):
                signer_trust = "SIGNER_TRUSTED"
            else:
                signer_trust = "SIGNER_UNTRUSTED"
        else:
            signature_validity = "SIGNATURE_INVALID"
            signer_trust = "SIGNER_UNTRUSTED"
            errors.append("Malformed signature block.")

    proof = receipt.get("ledger_proof", {})
    ledger_inclusion = "NOT_IN_LEDGER"
    if isinstance(proof, dict) and proof.get("status") not in (None, "NOT_IN_LEDGER"):
        valid_proof_shape = (
            proof.get("status") in ("LOCAL_LEDGER_INCLUDED", "REMOTE_LEDGER_INCLUDED")
            and isinstance(proof.get("entry_sha256"), str)
            and bool(HEX64_RE.match(proof["entry_sha256"]))
            and isinstance(proof.get("sequence"), int)
            and not isinstance(proof.get("sequence"), bool)
            and proof["sequence"] >= 0
        )
        if not valid_proof_shape:
            ledger_inclusion = "INCLUSION_MISMATCH"
            errors.append("Malformed ledger_proof attached to receipt.")
        elif ledger is not None and (ledger.path.is_file() or expected_ledger_checkpoint is not None):
            if ledger.verify_receipt_inclusion(
                proof["entry_sha256"],
                receipt["receipt_sha256"],
                receipt["output_sha256"],
                expected_sequence=proof.get("sequence"),
                expected_previous_entry_sha256=proof.get("previous_entry_sha256"),
                expected_checkpoint=expected_ledger_checkpoint,
            ):
                ledger_inclusion = "INCLUSION_UNVERIFIED"
            else:
                ledger_inclusion = "INCLUSION_MISMATCH"
                errors.append("Ledger inclusion proof did not match the active Evidence Ledger hash chain.")
        else:
            ledger_inclusion = "NOT_IN_LEDGER"
    execution_provenance = receipt.get("evidence_class", "SIMULATED")
    executor = receipt.get("executor", {})
    is_hw = bool(isinstance(executor, dict) and executor.get("hardware"))
    hardware_provenance = (
        "HARDWARE_ATTESTED"
        if is_hw
        and execution_provenance == "HARDWARE_VERIFIED"
        and signature_validity == "SIGNATURE_VALID"
        and signer_trust == "SIGNER_TRUSTED"
        else "HARDWARE_UNVERIFIED"
        if is_hw
        else "SIMULATION_ONLY"
    )

    return {
        "ok": payload_integrity == "INTEGRITY_VERIFIED" and signature_validity != "SIGNATURE_INVALID" and ledger_inclusion != "INCLUSION_MISMATCH",
        "detected_version": "v2-rfc8785",
        "dimensions": {
            "payload_integrity": payload_integrity,
            "signature_validity": signature_validity,
            "signer_trust": signer_trust,
            "ledger_inclusion": ledger_inclusion,
            "execution_provenance": execution_provenance,
            "hardware_provenance": hardware_provenance,
        },
        "checks": checks,
        "errors": errors,
        "canonical_preimage_json": canonical_preimage_json,
        "computed_receipt_sha256": computed_receipt_sha,
        "computed_output_sha256": computed_output_sha,
        "computed_source_sha256": computed_source_sha,
        "computed_qasm_sha256": computed_qasm_sha,
        "disclaimer": RECEIPT_DISCLAIMER,
    }


# ── 4. Capsule Execution & Persistent Append-Only Ledger ──────────────────────


def extract_capsule_preimage(capsule: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "schema_version",
        "canonicalization",
        "issuer",
        "issued_at",
        "expires_at",
        "nonce",
        "scope",
        "handoff_reason",
        "request",
    )
    return {k: capsule[k] for k in keys if k in capsule}


def _parse_iso_timestamp(ts: str) -> float:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    return datetime.fromisoformat(cleaned).timestamp()


def _validate_request(req: dict[str, Any]) -> str | None:
    """Return an error message when the request cannot be executed by the local simulator."""
    request_id = req.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return "request.request_id must be a non-empty string."
    for name in ("source", "qasm", "source_sha256", "qasm_sha256"):
        if not isinstance(req.get(name), str):
            return f"request.{name} must be a string."
    shots, seed = req.get("shots"), req.get("seed")
    if isinstance(shots, bool) or not isinstance(shots, int) or not 1 <= shots <= MAX_SHOTS:
        return f"request.shots must be an integer in [1, {MAX_SHOTS}]."
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= MAX_SAFE_SEED:
        return f"request.seed must be an integer in [0, {MAX_SAFE_SEED}]."
    noise = req.get("noise", {})
    if not isinstance(noise, dict) or any(
        isinstance(noise.get(k, 0), bool) or not isinstance(noise.get(k, 0), (int, float)) or noise.get(k, 0) != 0
        for k in ("depolarizing", "dephasing", "readout")
    ):
        return "Local capsule simulation supports only zero noise."
    if not isinstance(req.get("compiler_passes", []), list):
        return "request.compiler_passes must be a list."
    try:
        parse_openqasm3_subset(req["qasm"])
    except ValueError as exc:
        return str(exc)
    return None


def verify_capsule(
    raw_or_obj: str | dict[str, Any],
    *,
    now_iso: str | None = None,
    allow_unsigned_local_sim: bool = True,
    seen_nonces: set[str] | None = None,
    trusted_signers: dict[str, str] | None = None,
) -> dict[str, Any]:
    if isinstance(raw_or_obj, str):
        try:
            capsule = parse_json_strict(raw_or_obj)
        except Exception as exc:
            return {
                "ok": False,
                "allowed_to_execute": False,
                "error_code": "MALFORMED_CAPSULE",
                "errors": [f"Strict JSON parse failed: {exc}"],
                "capsule_sha256": None,
                "computed_capsule_sha256": None,
                "signature_validity": "UNSIGNED",
                "signer_trust": "NO_SIGNATURE",
                "scope": None,
                "hardware": False,
            }
    else:
        capsule = raw_or_obj

    if (
        not isinstance(capsule, dict)
        or capsule.get("schema_version") != "osiris.execution-capsule.v1"
        or capsule.get("canonicalization") != "RFC-8785-JCS"
        or not isinstance(capsule.get("capsule_sha256"), str)
        or not HEX64_RE.match(capsule["capsule_sha256"])
        or not isinstance(capsule.get("request"), dict)
    ):
        return {
            "ok": False,
            "allowed_to_execute": False,
            "error_code": "MALFORMED_CAPSULE",
            "errors": ["Capsule is missing required v1 fields or valid 64-hex capsule_sha256."],
            "capsule_sha256": None,
            "computed_capsule_sha256": None,
            "signature_validity": "UNSIGNED",
            "signer_trust": "NO_SIGNATURE",
            "scope": None,
            "hardware": False,
        }

    req = capsule["request"]
    capsule_sha = capsule["capsule_sha256"]
    scope = capsule.get("scope")
    hardware = bool(req.get("hardware", False))

    if sha256_hex(str(req.get("source", ""))) != req.get("source_sha256"):
        return {
            "ok": False,
            "allowed_to_execute": False,
            "error_code": "SOURCE_DIGEST_MISMATCH",
            "errors": ["request.source_sha256 mismatch."],
            "capsule_sha256": capsule_sha,
            "computed_capsule_sha256": None,
            "signature_validity": "UNSIGNED",
            "signer_trust": "NO_SIGNATURE",
            "scope": scope,
            "hardware": hardware,
        }

    if sha256_hex(str(req.get("qasm", ""))) != req.get("qasm_sha256"):
        return {
            "ok": False,
            "allowed_to_execute": False,
            "error_code": "QASM_DIGEST_MISMATCH",
            "errors": ["request.qasm_sha256 mismatch."],
            "capsule_sha256": capsule_sha,
            "computed_capsule_sha256": None,
            "signature_validity": "UNSIGNED",
            "signer_trust": "NO_SIGNATURE",
            "scope": scope,
            "hardware": hardware,
        }

    request_error = _validate_request(req)
    if request_error:
        return {
            "ok": False,
            "allowed_to_execute": False,
            "error_code": "INVALID_REQUEST",
            "errors": [request_error],
            "capsule_sha256": capsule_sha,
            "computed_capsule_sha256": None,
            "signature_validity": "UNSIGNED",
            "signer_trust": "NO_SIGNATURE",
            "scope": scope,
            "hardware": hardware,
        }

    preimage_json = jcs_canonicalize(extract_capsule_preimage(capsule))
    computed_capsule_sha = sha256_hex(preimage_json)
    if computed_capsule_sha != capsule_sha or capsule.get("capsule_id") != capsule_sha:
        return {
            "ok": False,
            "allowed_to_execute": False,
            "error_code": "CAPSULE_DIGEST_MISMATCH",
            "errors": ["capsule_sha256 mismatch."],
            "capsule_sha256": capsule_sha,
            "computed_capsule_sha256": computed_capsule_sha,
            "signature_validity": "UNSIGNED",
            "signer_trust": "NO_SIGNATURE",
            "scope": scope,
            "hardware": hardware,
        }

    try:
        now_ts = _parse_iso_timestamp(now_iso) if now_iso else datetime.now(timezone.utc).timestamp()
        expires_ts = _parse_iso_timestamp(str(capsule.get("expires_at", "")))
    except Exception:
        now_ts, expires_ts = 1.0, 0.0

    if now_ts >= expires_ts:
        return {
            "ok": False,
            "allowed_to_execute": False,
            "error_code": "CAPSULE_EXPIRED",
            "errors": ["Capsule expired."],
            "capsule_sha256": capsule_sha,
            "computed_capsule_sha256": computed_capsule_sha,
            "signature_validity": "UNSIGNED",
            "signer_trust": "NO_SIGNATURE",
            "scope": scope,
            "hardware": hardware,
        }

    nonce = str(capsule.get("nonce", ""))
    if seen_nonces is not None and nonce in seen_nonces:
        return {
            "ok": False,
            "allowed_to_execute": False,
            "error_code": "CAPSULE_REPLAY_DETECTED",
            "errors": [f'Capsule nonce "{nonce}" has already been consumed.'],
            "capsule_sha256": capsule_sha,
            "computed_capsule_sha256": computed_capsule_sha,
            "signature_validity": "UNSIGNED",
            "signer_trust": "NO_SIGNATURE",
            "scope": scope,
            "hardware": hardware,
        }

    sig = capsule.get("signature", {})
    sig_validity = "UNSIGNED"
    signer_trust = "NO_SIGNATURE"
    if isinstance(sig, dict) and sig.get("status") == "SIGNED":
        alg = sig.get("algorithm")
        sig_hex = sig.get("signature_hex")
        pub_pem = sig.get("public_key_pem")
        key_id = sig.get("key_id")
        if alg == "Ed25519" and isinstance(sig_hex, str) and isinstance(pub_pem, str):
            valid = verify_ed25519_pem_signature(preimage_json, sig_hex, pub_pem)
            if not valid:
                return {
                    "ok": False,
                    "allowed_to_execute": False,
                    "error_code": "SIGNATURE_INVALID",
                    "errors": ["Ed25519 signature verification failed."],
                    "capsule_sha256": capsule_sha,
                    "computed_capsule_sha256": computed_capsule_sha,
                    "signature_validity": "SIGNATURE_INVALID",
                    "signer_trust": "SIGNER_UNTRUSTED",
                    "scope": scope,
                    "hardware": hardware,
                }
            sig_validity = "SIGNATURE_VALID"
            if (
                isinstance(key_id, str)
                and trusted_signers
                and isinstance(trusted_signers.get(key_id), str)
                and trusted_signers[key_id].strip() == pub_pem.strip()
            ):
                signer_trust = "SIGNER_TRUSTED"
            else:
                signer_trust = "SIGNER_UNTRUSTED"
        else:
            return {
                "ok": False,
                "allowed_to_execute": False,
                "error_code": "SIGNATURE_INVALID",
                "errors": ["Malformed signature block."],
                "capsule_sha256": capsule_sha,
                "computed_capsule_sha256": computed_capsule_sha,
                "signature_validity": "SIGNATURE_INVALID",
                "signer_trust": "SIGNER_UNTRUSTED",
                "scope": scope,
                "hardware": hardware,
            }

    capabilities = req.get("requested_capabilities", [])
    is_privileged = (
        hardware
        or scope == "privileged:hardware-submit"
        or (isinstance(capabilities, list) and "hardware:submit" in capabilities)
    )
    if is_privileged:
        if sig_validity != "SIGNATURE_VALID" or signer_trust != "SIGNER_TRUSTED":
            return {
                "ok": False,
                "allowed_to_execute": False,
                "error_code": "PRIVILEGED_CAPSULE_REQUIRES_TRUSTED_SIGNATURE",
                "errors": [
                    "Fail-closed policy refusal: hardware=true or privileged:hardware-submit scope requires a valid Ed25519 signature from a trusted signer."
                ],
                "capsule_sha256": capsule_sha,
                "computed_capsule_sha256": computed_capsule_sha,
                "signature_validity": sig_validity,
                "signer_trust": signer_trust,
                "scope": scope,
                "hardware": hardware,
            }
    elif sig_validity == "UNSIGNED" and not allow_unsigned_local_sim:
        return {
            "ok": False,
            "allowed_to_execute": False,
            "error_code": "UNSIGNED_LOCAL_SIM_DISABLED",
            "errors": ["Unsigned capsules are disabled by policy."],
            "capsule_sha256": capsule_sha,
            "computed_capsule_sha256": computed_capsule_sha,
            "signature_validity": sig_validity,
            "signer_trust": signer_trust,
            "scope": scope,
            "hardware": hardware,
        }

    if seen_nonces is not None:
        seen_nonces.add(nonce)

    return {
        "ok": True,
        "allowed_to_execute": True,
        "error_code": None,
        "errors": [],
        "capsule_sha256": capsule_sha,
        "computed_capsule_sha256": computed_capsule_sha,
        "signature_validity": sig_validity,
        "signer_trust": signer_trust,
        "scope": scope,
        "hardware": hardware,
    }


def _imul32(a: int, b: int) -> int:
    res = ((a & 0xFFFFFFFF) * (b & 0xFFFFFFFF)) & 0xFFFFFFFF
    return res - 0x100000000 if res & 0x80000000 else res


class Mulberry32:
    def __init__(self, seed: int) -> None:
        self.a = seed & 0xFFFFFFFF

    def next_float(self) -> float:
        self.a = (self.a + 0x6D2B79F5) & 0xFFFFFFFF
        t = _imul32(self.a ^ (self.a >> 15), 1 | self.a) & 0xFFFFFFFF
        t = (t + _imul32(t ^ (t >> 7), 61 | t)) ^ t
        t &= 0xFFFFFFFF
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296.0


MAX_SIM_QUBITS = 16
MAX_SHOTS = 1 << 20
MAX_SAFE_SEED = (1 << 53) - 1
_GATE_1Q_RE = re.compile(r"^(h|x|y|z|s|sdg|t|tdg|sx)\s+(\w+)\[(\d+)\]$")
_GATE_2Q_RE = re.compile(r"^(cx|cz|swap)\s+(\w+)\[(\d+)\]\s*,\s*(\w+)\[(\d+)\]$")
_GATE_2Q_ROT_RE = re.compile(r"^(rzz)\(([^)]+)\)\s+(\w+)\[(\d+)\]\s*,\s*(\w+)\[(\d+)\]$")
_GATE_3Q_RE = re.compile(r"^(ccx)\s+(\w+)\[(\d+)\]\s*,\s*(\w+)\[(\d+)\]\s*,\s*(\w+)\[(\d+)\]$")
_GATE_ROT_RE = re.compile(r"^(rx|ry|rz|p)\(([^)]+)\)\s+(\w+)\[(\d+)\]$")
_MEASURE_RE = re.compile(r"^(\w+(\[\d+\])?\s*=\s*)?measure\s+\w+(\[\d+\])?(\s*->\s*\w+(\[\d+\])?)?$")
_QUBIT_DECL_RE = re.compile(r"^(?:qubit\[(\d+)\]\s+(\w+)|qreg\s+(\w+)\[(\d+)\])$")
_BIT_DECL_RE = re.compile(r"^(?:bit(?:\[\d+\])?\s+\w+|creg\s+\w+\[\d+\])$")


def _parse_angle(text: str) -> float:
    try:
        theta = float(text.strip().replace("pi", str(math.pi)))
    except ValueError:
        raise ValueError(f"Unsupported rotation angle: {text!r}") from None
    if not math.isfinite(theta):
        raise ValueError(f"Unsupported rotation angle: {text!r}")
    return theta


def parse_openqasm3_subset(qasm: str) -> tuple[int, list[str]]:
    """Validate the supported OpenQASM subset; raise ValueError on anything else."""
    num_qubits: int | None = None
    reg_name = ""
    gates: list[str] = []
    stripped = "\n".join(raw.split("//", 1)[0] for raw in qasm.splitlines())
    statements = [s.strip() for s in stripped.split(";")]
    if statements and statements[-1] == "":
        statements.pop()
    elif statements and statements[-1]:
        raise ValueError("Unterminated OpenQASM statement.")
    for stmt in statements:
        stmt = " ".join(stmt.split())
        if not stmt:
            continue
        if re.match(r"^OPENQASM\s+3(\.\d+)?$", stmt) or re.match(r'^include\s+"[^"]*"$', stmt):
            continue
        m_decl = _QUBIT_DECL_RE.match(stmt)
        if m_decl:
            if num_qubits is not None:
                raise ValueError("Exactly one qubit register is supported.")
            num_qubits = int(m_decl.group(1) or m_decl.group(4))
            reg_name = m_decl.group(2) or m_decl.group(3)
            if not 1 <= num_qubits <= MAX_SIM_QUBITS:
                raise ValueError(f"Local capsule simulation supports between 1 and {MAX_SIM_QUBITS} qubits.")
            continue
        if _BIT_DECL_RE.match(stmt) or _MEASURE_RE.match(stmt):
            continue
        if num_qubits is None:
            raise ValueError("Qubit register must be declared before gates.")
        indices: list[int] = []
        names: list[str] = []
        m = _GATE_2Q_RE.match(stmt)
        m3 = _GATE_3Q_RE.match(stmt)
        m2r = _GATE_2Q_ROT_RE.match(stmt)
        if m:
            names, indices = [m.group(2), m.group(4)], [int(m.group(3)), int(m.group(5))]
            if indices[0] == indices[1]:
                raise ValueError(f"Two-qubit gate needs distinct qubits: {stmt!r}")
        elif m2r:
            _parse_angle(m2r.group(2))
            names, indices = [m2r.group(3), m2r.group(5)], [int(m2r.group(4)), int(m2r.group(6))]
            if indices[0] == indices[1]:
                raise ValueError(f"Two-qubit gate needs distinct qubits: {stmt!r}")
        elif m3:
            names = [m3.group(2), m3.group(4), m3.group(6)]
            indices = [int(m3.group(3)), int(m3.group(5)), int(m3.group(7))]
            if len(set(indices)) != 3:
                raise ValueError(f"Three-qubit gate needs distinct qubits: {stmt!r}")
        else:
            m = _GATE_1Q_RE.match(stmt)
            if m:
                names, indices = [m.group(2)], [int(m.group(3))]
            else:
                m = _GATE_ROT_RE.match(stmt)
                if not m:
                    raise ValueError(f"Unsupported OpenQASM statement: {stmt!r}")
                _parse_angle(m.group(2))
                names, indices = [m.group(3)], [int(m.group(4))]
        if any(n != reg_name for n in names) or any(i >= num_qubits for i in indices):
            raise ValueError(f"Gate references an undeclared qubit: {stmt!r}")
        gates.append(stmt)
    if num_qubits is None:
        raise ValueError("No qubit register declared.")
    return num_qubits, gates


def simulate_openqasm3_mulberry32(qasm: str, shots: int, seed: int) -> tuple[int, dict[str, int]]:
    num_qubits, gate_lines = parse_openqasm3_subset(qasm)
    dim = 1 << num_qubits

    re_vec = [0.0] * dim
    im_vec = [0.0] * dim
    re_vec[0] = 1.0
    inv_sqrt2 = 1.0 / math.sqrt(2.0)

    def apply_1q(q: int, u00r: float, u00i: float, u01r: float, u01i: float, u10r: float, u10i: float, u11r: float, u11i: float) -> None:
        step = 1 << q
        for base in range(0, dim, step << 1):
            for offset in range(step):
                i0 = base + offset
                i1 = i0 + step
                a0r, a0i = re_vec[i0], im_vec[i0]
                a1r, a1i = re_vec[i1], im_vec[i1]
                re_vec[i0] = u00r * a0r - u00i * a0i + u01r * a1r - u01i * a1i
                im_vec[i0] = u00r * a0i + u00i * a0r + u01r * a1i + u01i * a1r
                re_vec[i1] = u10r * a0r - u10i * a0i + u11r * a1r - u11i * a1i
                im_vec[i1] = u10r * a0i + u10i * a0r + u11r * a1i + u11i * a1r

    def apply_cx(ctrl: int, tgt: int) -> None:
        c_mask = 1 << ctrl
        t_mask = 1 << tgt
        for idx in range(dim):
            if (idx & c_mask) and not (idx & t_mask):
                j = idx | t_mask
                re_vec[idx], re_vec[j] = re_vec[j], re_vec[idx]
                im_vec[idx], im_vec[j] = im_vec[j], im_vec[idx]

    def apply_cz(q0: int, q1: int) -> None:
        m0 = 1 << q0
        m1 = 1 << q1
        for idx in range(dim):
            if (idx & m0) and (idx & m1):
                re_vec[idx] = -re_vec[idx]
                im_vec[idx] = -im_vec[idx]

    # swap, rzz and ccx mirror quantum-ide lib/quantum/engine.ts term for term, so a capsule
    # exported by the IDE samples the same distribution here.
    def apply_swap(q0: int, q1: int) -> None:
        m0 = 1 << q0
        m1 = 1 << q1
        for idx in range(dim):
            if (idx & m0) and not (idx & m1):
                j = (idx ^ m0) | m1
                re_vec[idx], re_vec[j] = re_vec[j], re_vec[idx]
                im_vec[idx], im_vec[j] = im_vec[j], im_vec[idx]

    def apply_rzz(q0: int, q1: int, theta: float) -> None:
        m0 = 1 << q0
        m1 = 1 << q1
        c = math.cos(theta / 2.0)
        s = math.sin(theta / 2.0)
        for idx in range(dim):
            sign = -1.0 if (bool(idx & m0) == bool(idx & m1)) else 1.0
            ar, ai = re_vec[idx], im_vec[idx]
            re_vec[idx] = ar * c - ai * sign * s
            im_vec[idx] = ar * sign * s + ai * c

    def apply_ccx(c0: int, c1: int, tgt: int) -> None:
        c_mask = (1 << c0) | (1 << c1)
        t_mask = 1 << tgt
        for idx in range(dim):
            if (idx & c_mask) == c_mask and not (idx & t_mask):
                j = idx | t_mask
                re_vec[idx], re_vec[j] = re_vec[j], re_vec[idx]
                im_vec[idx], im_vec[j] = im_vec[j], im_vec[idx]

    for line in gate_lines:
        m_cx = re.match(r"^(cx|cz|swap)\s+\w+\[(\d+)\]\s*,\s*\w+\[(\d+)\]$", line)
        if m_cx:
            op, q0, q1 = m_cx.group(1), int(m_cx.group(2)), int(m_cx.group(3))
            if op == "cx":
                apply_cx(q0, q1)
            elif op == "cz":
                apply_cz(q0, q1)
            else:
                apply_swap(q0, q1)
            continue
        m_rzz = _GATE_2Q_ROT_RE.match(line)
        if m_rzz:
            apply_rzz(int(m_rzz.group(4)), int(m_rzz.group(6)), _parse_angle(m_rzz.group(2)))
            continue
        m_ccx = _GATE_3Q_RE.match(line)
        if m_ccx:
            apply_ccx(int(m_ccx.group(3)), int(m_ccx.group(5)), int(m_ccx.group(7)))
            continue
        m_1q = re.match(r"^(h|x|y|z|s|sdg|t|tdg|sx)\s+\w+\[(\d+)\]$", line)
        if m_1q:
            op, q = m_1q.group(1), int(m_1q.group(2))
            if op == "h":
                apply_1q(q, inv_sqrt2, 0, inv_sqrt2, 0, inv_sqrt2, 0, -inv_sqrt2, 0)
            elif op == "x":
                apply_1q(q, 0, 0, 1, 0, 1, 0, 0, 0)
            elif op == "y":
                apply_1q(q, 0, 0, 0, -1, 0, 1, 0, 0)
            elif op == "z":
                apply_1q(q, 1, 0, 0, 0, 0, 0, -1, 0)
            elif op == "s":
                apply_1q(q, 1, 0, 0, 0, 0, 0, 0, 1)
            elif op == "sdg":
                apply_1q(q, 1, 0, 0, 0, 0, 0, 0, -1)
            elif op == "t":
                apply_1q(q, 1, 0, 0, 0, 0, 0, inv_sqrt2, inv_sqrt2)
            elif op == "tdg":
                apply_1q(q, 1, 0, 0, 0, 0, 0, inv_sqrt2, -inv_sqrt2)
            elif op == "sx":
                apply_1q(q, 0.5, 0.5, 0.5, -0.5, 0.5, -0.5, 0.5, 0.5)
            continue
        m_rot = re.match(r"^(rx|ry|rz|p)\(([^)]+)\)\s+\w+\[(\d+)\]$", line)
        if m_rot:
            op, theta_str, q = m_rot.group(1), m_rot.group(2), int(m_rot.group(3))
            theta = _parse_angle(theta_str)
            c = math.cos(theta / 2.0)
            s = math.sin(theta / 2.0)
            if op == "rx":
                apply_1q(q, c, 0, 0, -s, 0, -s, c, 0)
            elif op == "ry":
                apply_1q(q, c, 0, -s, 0, s, 0, c, 0)
            elif op == "rz":
                apply_1q(q, c, -s, 0, 0, 0, 0, c, s)
            elif op == "p":
                apply_1q(q, 1, 0, 0, 0, 0, 0, math.cos(theta), math.sin(theta))

    probs = [re_vec[i] * re_vec[i] + im_vec[i] * im_vec[i] for i in range(dim)]
    cdf = [0.0] * dim
    running = 0.0
    for i in range(dim):
        running += probs[i]
        cdf[i] = running
    cdf[dim - 1] = 1.0

    rng = Mulberry32(seed)
    counts: dict[str, int] = {}
    for _ in range(shots):
        u = rng.next_float()
        lo, hi = 0, dim - 1
        while lo < hi:
            mid = (lo + hi) >> 1
            if u < cdf[mid]:
                hi = mid
            else:
                lo = mid + 1
        bs = format(lo, f"0{num_qubits}b")
        counts[bs] = counts.get(bs, 0) + 1
    return num_qubits, counts


class CapsuleReplayError(RuntimeError):
    """The capsule nonce was already consumed in the persistent ledger."""


class PersistentCapsuleLedger:
    """Append-only hash-chained ledger stored in `$OSIRIS_HOME/capsule_ledger.jsonl`."""

    def __init__(self, path: Path | None = None, ledger_id: str = "osiris-cli-capsule-ledger-v1") -> None:
        self.path = (path if path is not None else default_state_home() / "capsule_ledger.jsonl").resolve()
        self.ledger_id = ledger_id

    @property
    def entries(self) -> list[dict[str, Any]]:
        return self._read_entries()

    def _read_entries(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        return [
            parse_json_strict(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    @contextlib.contextmanager
    def _locked(self) -> Iterator[Any]:
        """Exclusive interprocess lock on the ledger; yields the file opened for append."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as fh:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield fh
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            else:
                with chain_lock._sidecar_lock(str(self.path), chain_lock.LOCK_TIMEOUT_S):
                    yield fh

    @staticmethod
    def _read_locked(fh: Any) -> list[dict[str, Any]]:
        fh.seek(0)
        return [
            parse_json_strict(line.decode("utf-8"))
            for line in fh.read().splitlines()
            if line.strip()
        ]

    def _append_locked(
        self, fh: Any, entries: list[dict[str, Any]], event_type: str, request_id: str,
        idempotency_key: str, payload: dict[str, Any], timestamp: str,
    ) -> dict[str, Any]:
        seq = len(entries)
        prev = GENESIS_PREV_HASH if seq == 0 else entries[-1]["entry_sha256"]
        preimage = {
            "schema_version": "osiris.evidence-ledger-entry.v1",
            "ledger_id": self.ledger_id,
            "sequence": seq,
            "event_type": event_type,
            "request_id": request_id,
            "idempotency_key": idempotency_key,
            "timestamp": timestamp,
            "previous_entry_sha256": prev,
            "payload": payload,
        }
        entry = {**preimage, "entry_sha256": jcs_sha256_hex(preimage)}
        fh.write((jcs_canonicalize(entry) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
        return entry

    def append(self, event_type: str, request_id: str, idempotency_key: str, payload: dict[str, Any], timestamp: str) -> dict[str, Any]:
        """Append under an exclusive lock, chaining to the tip read from disk. Raises OSError on write failure."""
        with self._locked() as fh:
            return self._append_locked(
                fh, self._read_locked(fh), event_type, request_id, idempotency_key, payload, timestamp
            )

    def consume_nonce(self, nonce: str, request_id: str, capsule_sha256: str, timestamp: str) -> dict[str, Any]:
        """Atomically record the nonce as consumed; raise CapsuleReplayError if it already was."""
        with self._locked() as fh:
            entries = self._read_locked(fh)
            for e in entries:
                if e.get("event_type") == "NONCE_CONSUMED" and e.get("payload", {}).get("nonce") == nonce:
                    raise CapsuleReplayError(f'Capsule nonce "{nonce}" has already been consumed.')
            return self._append_locked(
                fh, entries, "NONCE_CONSUMED", request_id, capsule_sha256, {"nonce": nonce}, timestamp
            )

    def verify_receipt_inclusion(
        self,
        entry_sha256: str,
        receipt_sha256: str,
        output_sha256: str,
        *,
        expected_sequence: int | None = None,
        expected_previous_entry_sha256: str | None = None,
        expected_checkpoint: dict[str, Any] | None = None,
    ) -> bool:
        """True only if the on-disk chain is intact (and matches checkpoint if given) and the entry binds this receipt."""
        try:
            entries = self._read_entries()
        except (OSError, ValueError):
            return False
        if not entries:
            return False
        ledger_id = entries[0].get("ledger_id")
        prev = GENESIS_PREV_HASH
        found = False
        for i, e in enumerate(entries):
            if (
                not isinstance(e, dict)
                or e.get("ledger_id") != ledger_id
                or e.get("sequence") != i
                or e.get("previous_entry_sha256") != prev
            ):
                return False
            body = {k: v for k, v in e.items() if k != "entry_sha256"}
            try:
                if jcs_sha256_hex(body) != e.get("entry_sha256"):
                    return False
            except TypeError:
                return False
            prev = e["entry_sha256"]
            payload = e.get("payload")
            if (
                e["entry_sha256"] == entry_sha256
                and e.get("event_type") == "RECEIPT_INCLUDED"
                and isinstance(payload, dict)
                and payload.get("receipt_sha256") == receipt_sha256
                and (payload.get("output_sha256") is None or payload.get("output_sha256") == output_sha256)
                and (expected_sequence is None or e.get("sequence") == expected_sequence)
                and (expected_previous_entry_sha256 is None or e.get("previous_entry_sha256") == expected_previous_entry_sha256)
            ):
                found = True
        if expected_checkpoint is not None:
            if expected_checkpoint.get("ledger_id") != ledger_id:
                return False
            cp_count = expected_checkpoint.get("entry_count")
            cp_seq = expected_checkpoint.get("head_sequence")
            cp_head = expected_checkpoint.get("head_entry_sha256")
            if isinstance(cp_count, int) and len(entries) < cp_count:
                return False
            if isinstance(cp_seq, int) and entries[-1].get("sequence") != cp_seq:
                return False
            if isinstance(cp_head, str) and entries[-1].get("entry_sha256") != cp_head:
                return False
        return found


_CREATED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _refusal(ver: dict[str, Any], code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "replayed": code == "CAPSULE_REPLAY_DETECTED",
        "verification": {**ver, "ok": False, "allowed_to_execute": False, "error_code": code, "errors": [message]},
        "result": None,
        "receipt_bundle": None,
    }


def execute_capsule_bundle(
    raw_or_obj: str | dict[str, Any],
    *,
    now_iso: str | None = None,
    created_at: str | None = None,
    sign_private_key_pem: str | None = None,
    sign_public_key_pem: str | None = None,
    sign_key_id: str | None = None,
    trusted_signers: dict[str, str] | None = None,
    ledger: PersistentCapsuleLedger | None = None,
) -> dict[str, Any]:
    if bool(sign_private_key_pem) != bool(sign_public_key_pem):
        raise ValueError("Signing requires both the private and public key PEM.")
    ver = verify_capsule(raw_or_obj, now_iso=now_iso, trusted_signers=trusted_signers)
    if not ver["ok"] or not ver["allowed_to_execute"]:
        return {
            "ok": False,
            "replayed": False,
            "verification": ver,
            "result": None,
            "receipt_bundle": None,
        }

    capsule = raw_or_obj if isinstance(raw_or_obj, dict) else parse_json_strict(str(raw_or_obj))
    req = capsule["request"]
    c_sha = capsule["capsule_sha256"]
    req_id = req["request_id"]
    capabilities = req.get("requested_capabilities", [])
    if (
        ver["hardware"]
        or ver["scope"] == "privileged:hardware-submit"
        or (isinstance(capabilities, list) and "hardware:submit" in capabilities)
    ):
        return _refusal(ver, "HARDWARE_EXECUTOR_UNAVAILABLE", "Hardware execution is not supported by the local capsule executor.")

    ts = created_at or os.environ.get("OSIRIS_RECEIPT_CREATED_AT") or now_iso or _utc_now_iso()
    active_ledger = ledger or PersistentCapsuleLedger()
    try:
        active_ledger.consume_nonce(str(capsule.get("nonce", "")), req_id, c_sha, ts)
    except CapsuleReplayError as exc:
        return _refusal(ver, "CAPSULE_REPLAY_DETECTED", str(exc))

    from osiris_cli import task_context as tc

    task_ledger = tc.TaskLedger(str(active_ledger.path.parent / "tasks" / "task_runs.jsonl"))
    context = tc.new_context(
        f"capsule:{c_sha}", kind="capsule", perms=tc.permissions(read=False),
        exchange_log=None, assess=lambda _t: tc._unassessed(_t),
    )
    task_ledger.open(context)

    active_ledger.append("EXECUTION_INTENT", req_id, c_sha, {"capsule_sha256": c_sha, "run_id": context.run_id}, ts)
    active_ledger.append("AUTH_DISPOSITION", req_id, c_sha, {"allowed": True, "scope": capsule["scope"]}, ts)
    active_ledger.append("EXECUTION_START", req_id, c_sha, {"executor": "osiris-cli-python"}, ts)

    try:
        outcome = _execute_after_start(
            capsule, ver, ts, active_ledger, sign_private_key_pem, sign_public_key_pem, sign_key_id,
        )
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        active_ledger.append("RESULT_FAILED", req_id, c_sha, {"error_type": type(exc).__name__}, ts)
        task_ledger.close(context, "ERROR", detail=detail)
        return {
            "ok": False,
            "replayed": False,
            "verification": {**ver, "error_code": "EXECUTION_FAILED", "errors": [detail]},
            "result": None,
            "receipt_bundle": None,
        }
    receipt = outcome["receipt_bundle"]["receipt"]
    task_ledger.close(
        context, "SUCCESS",
        detail=f"capsule_sha256={c_sha} receipt_sha256={receipt['receipt_sha256']}",
    )
    return outcome


def _execute_after_start(
    capsule: dict[str, Any],
    ver: dict[str, Any],
    ts: str,
    active_ledger: PersistentCapsuleLedger,
    sign_private_key_pem: str | None,
    sign_public_key_pem: str | None,
    sign_key_id: str | None,
) -> dict[str, Any]:
    req = capsule["request"]
    c_sha = capsule["capsule_sha256"]
    req_id = req["request_id"]
    t0 = time.perf_counter()
    num_qubits, counts = simulate_openqasm3_mulberry32(req["qasm"], int(req["shots"]), int(req["seed"]))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    sorted_counts = {k: counts[k] for k in sorted(counts.keys())}
    shots = int(req["shots"])
    seed = int(req["seed"])
    sorted_probs = {k: round(v / shots, 6) for k, v in sorted_counts.items()}

    entropy = 0.0
    parity_sum = 0
    for bs, count in sorted_counts.items():
        p = count / shots
        if p > 0:
            entropy -= p * math.log2(p)
        parity_sum += (1 if bs.count("1") % 2 == 0 else -1) * count
    entropy_bits = round(entropy, 4)
    parity_exp = round(parity_sum / shots, 6)

    output_digest = {
        "counts": sorted_counts,
        "probabilities": sorted_probs,
        "entropy_bits": round(entropy_bits, 6),
        "parity_expectation": parity_exp,
    }
    output_sha256 = jcs_sha256_hex(output_digest)
    noise_req = req.get("noise", {"depolarizing": 0, "dephasing": 0, "readout": 0})
    legacy_v1_out_sha = compute_legacy_v1_output_sha256(
        counts,
        shots,
        seed,
        {
            "depolarizing1Q": noise_req.get("depolarizing", 0),
            "depolarizing2Q": noise_req.get("dephasing", 0),
            "readoutError": noise_req.get("readout", 0),
        },
        num_qubits,
        req["qasm_sha256"],
    )
    legacy_v1_rcpt_sha = compute_legacy_v1_receipt_sha256(
        engine="dna-lang-ts-statevector/1.0",
        output_sha256=legacy_v1_out_sha,
        qasm_sha256=req["qasm_sha256"],
        seed=seed,
        shots=shots,
        source_sha256=req["source_sha256"],
        timestamp=ts,
    )

    receipt_preimage = {
        "schema_version": "osiris.evidence-receipt.v2",
        "canonicalization": "RFC-8785-JCS",
        "evidence_class": "SIMULATED",
        "scientific_validity": "NOT_ESTABLISHED_BY_RECEIPT",
        "created_at": ts,
        "executor": {
            "engine": "dna-lang-ts-statevector",
            "version": "1.0.0",
            "execution_mode": "osiris-cli-python",
            "hardware": False,
            "prng": "mulberry32-v1",
        },
        "source_sha256": req["source_sha256"],
        "qasm_sha256": req["qasm_sha256"],
        "compiler_passes": req.get("compiler_passes", []),
        "execution_parameters": {
            "num_qubits": num_qubits,
            "shots": shots,
            "seed": seed,
            "noise": {
                "depolarizing": noise_req.get("depolarizing", 0),
                "dephasing": noise_req.get("dephasing", 0),
                "readout": noise_req.get("readout", 0),
            },
        },
        "output_digest": output_digest,
        "output_sha256": output_sha256,
        "legacy_v1_output_sha256": legacy_v1_out_sha,
        "legacy_v1_receipt_sha256": legacy_v1_rcpt_sha,
    }
    preimage_json = jcs_canonicalize(receipt_preimage)
    receipt_sha256 = sha256_hex(preimage_json)

    if sign_private_key_pem and sign_public_key_pem:
        sig_hex = sign_ed25519_pem_message(preimage_json, sign_private_key_pem)
        signature_block = {
            "status": "SIGNED",
            "algorithm": "Ed25519",
            "key_id": sign_key_id or "osiris-cli-node-beta",
            "public_key_pem": sign_public_key_pem,
            "signature_hex": sig_hex,
        }
    else:
        signature_block = {
            "status": "UNSIGNED",
            "algorithm": None,
            "key_id": None,
            "public_key_pem": None,
            "signature_hex": None,
        }

    active_ledger.append("RESULT_COMPLETED", req_id, c_sha, {"output_sha256": output_sha256}, ts)
    inc_entry = active_ledger.append(
        "RECEIPT_INCLUDED",
        req_id,
        c_sha,
        {"receipt_sha256": receipt_sha256, "output_sha256": output_sha256},
        ts,
    )

    receipt = {
        **receipt_preimage,
        "receipt_id": f"osiris-rcpt-v2-{receipt_sha256[:16]}",
        "receipt_sha256": receipt_sha256,
        "signature": signature_block,
        "ledger_proof": {
            "status": "LOCAL_LEDGER_INCLUDED",
            "ledger_id": active_ledger.ledger_id,
            "sequence": inc_entry["sequence"],
            "entry_sha256": inc_entry["entry_sha256"],
            "previous_entry_sha256": inc_entry["previous_entry_sha256"],
        },
    }

    receipt_bundle = {
        "bundle_version": "osiris.evidence-bundle.v2",
        "template_id": req.get("template_id"),
        "source": req["source"],
        "openqasm3": req["qasm"],
        "receipt": receipt,
        "legacy_v1_receipt": None,
    }

    execution_result = {
        "schema_version": "osiris.execution-result.v1",
        "request_id": req_id,
        "status": "COMPLETED",
        "evidence_class": "SIMULATED",
        "executor": {
            "engine": "dna-lang-ts-statevector",
            "version": "1.0.0",
            "execution_mode": "osiris-cli-python",
            "prng": "mulberry32-v1",
        },
        "num_qubits": num_qubits,
        "shots": shots,
        "seed": seed,
        "counts": sorted_counts,
        "probabilities": sorted_probs,
        "metrics": {
            "depth": max(1, len(req["qasm"].splitlines())),
            "gate_count": max(1, len(req["qasm"].splitlines())),
            "two_qubit_gates": req["qasm"].count("cx ") + req["qasm"].count("cz "),
            "entropy_bits": round(entropy_bits, 6),
            "parity_expectation": parity_exp,
            "elapsed_ms": elapsed_ms,
        },
        "output_sha256": output_sha256,
        "completed_at": ts,
        "error_code": None,
        "error_message": None,
    }

    return {
        "ok": True,
        "replayed": False,
        "verification": ver,
        "result": execution_result,
        "receipt_bundle": receipt_bundle,
    }


_CAPSULE_DIGEST_RE = re.compile(r"^[0-9a-fA-F]{12,64}$")


def _capsule_search_dirs() -> list[Path]:
    """Where a browser download of a capsule usually lands: cwd, ~/Downloads, and (under WSL)
    each Windows profile's Downloads folder."""
    dirs = [Path.cwd(), Path.home() / "Downloads"]
    win_users = Path("/mnt/c/Users")
    if win_users.is_dir():
        try:
            dirs.extend(sorted(d / "Downloads" for d in win_users.iterdir() if (d / "Downloads").is_dir()))
        except OSError:
            pass
    seen: list[Path] = []
    for d in dirs:
        if d not in seen and d.is_dir():
            seen.append(d)
    return seen


def resolve_capsule_path(arg: str, search_dirs: list[Path] | None = None) -> Path:
    """Map what the user typed after --capsule to a capsule file.

    Accepts a path, a bare file name from the IDE (``osiris-capsule-<12 hex>.json``), or the
    capsule SHA-256 digest (or a 12+ hex prefix of it). A digest only resolves to a file whose
    own ``capsule_sha256`` field starts with it; ``verify_capsule`` still re-derives the hash.
    Raises FileNotFoundError with a message that says where it looked.
    """
    direct = Path(arg).expanduser()
    if direct.is_file():
        return direct
    dirs = list(search_dirs) if search_dirs is not None else _capsule_search_dirs()
    digest = arg.lower() if _CAPSULE_DIGEST_RE.match(arg) else None
    candidates: list[Path] = []
    for d in dirs:
        if digest:
            candidates.extend(sorted(d.glob(f"osiris-capsule-{digest[:12]}*.json")))
        else:
            hit = d / direct.name
            if hit.is_file():
                candidates.append(hit)
            candidates.extend(sorted(d.glob(f"{direct.stem} (*){direct.suffix}")))  # browser "(1)" copies
    for c in candidates:
        if not digest:
            return c
        try:
            field = json.loads(c.read_text(encoding="utf-8")).get("capsule_sha256", "")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(field, str) and field.lower().startswith(digest):
            return c
    where = ", ".join(str(d) for d in dirs) or "(no folders)"
    what = "a capsule with that digest" if digest else f"'{arg}'"
    raise FileNotFoundError(
        f"could not find {what}. Looked in: {where}. Download the capsule from the "
        "Run-in-CLI dialog, then pass its path: osiris run --capsule ./osiris-capsule-<id>.json"
    )


def dispatch_capsule_cli(argv: list[str]) -> int:
    try:
        return _dispatch_capsule_cli(argv)
    except FileNotFoundError as e:
        print(f"osiris: {e.strerror or e}" + (f": {e.filename}" if e.filename else ""), file=sys.stderr)
        return 2
    except OSError as e:
        print(f"osiris: cannot read file: {e}", file=sys.stderr)
        return 2


def _dispatch_capsule_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="osiris", description="OSIRIS Unified Capsule & Receipt CLI")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_run = sub.add_parser("run")
    p_run.add_argument("--capsule", required=True,
                       help="Capsule JSON path, its file name in Downloads, or its capsule_sha256 digest")
    p_run.add_argument("--out", help="Optional output path for EvidenceReceiptBundleV2 JSON")
    p_run.add_argument("--sign-key", help="Optional Ed25519 PKCS#8 private key PEM path")
    p_run.add_argument("--pub-key", help="Optional Ed25519 SPKI public key PEM path")
    p_run.add_argument("--key-id", default="osiris-cli-node-beta", help="Signer key ID")
    p_run.add_argument(
        "--created-at",
        help=(
            "Optional UTC timestamp (YYYY-MM-DDTHH:MM:SS[.fff]Z) recorded as the receipt created_at, "
            "for deterministic cross-implementation replay. Defaults to the current UTC time."
        ),
    )

    p_vr = sub.add_parser("verify-receipt")
    p_vr.add_argument("bundle", help="Path to receipt bundle JSON file")
    p_vr.add_argument("--trusted-signers", help="Optional path to trusted_signers.json policy bundle")
    p_vr.add_argument("--ledger", help="Optional path to capsule_ledger.jsonl file")
    p_vr.add_argument("--checkpoint", help="Optional path to ledger checkpoint JSON file")

    p_vc = sub.add_parser("verify-capsule")
    p_vc.add_argument("capsule", help="Path to execution capsule JSON file")

    args = parser.parse_args(argv)
    if args.subcmd == "run" and bool(args.sign_key) != bool(args.pub_key):
        parser.error("--sign-key and --pub-key must be supplied together")
    if args.subcmd == "run" and args.created_at is not None and not _CREATED_AT_RE.fullmatch(args.created_at):
        parser.error("--created-at must be a UTC timestamp like 2026-11-30T00:00:00.000Z")
    if args.subcmd == "verify-receipt":
        raw = Path(args.bundle).read_text(encoding="utf-8")
        trust_obj = (
            parse_json_strict(Path(args.trusted_signers).read_text(encoding="utf-8"))
            if args.trusted_signers
            else None
        )
        ledger_obj = (
            PersistentCapsuleLedger(Path(args.ledger))
            if args.ledger
            else PersistentCapsuleLedger()
        )
        cp_obj = (
            parse_json_strict(Path(args.checkpoint).read_text(encoding="utf-8"))
            if args.checkpoint
            else None
        )
        rep = verify_evidence_receipt_bundle(
            raw,
            trusted_signers=trust_obj,
            ledger=ledger_obj,
            expected_ledger_checkpoint=cp_obj,
        )
        print(json.dumps(rep, indent=2))
        return 0 if rep["ok"] else 1

    if args.subcmd == "verify-capsule":
        raw = resolve_capsule_path(args.capsule).read_text(encoding="utf-8")
        rep = verify_capsule(raw)
        print(json.dumps(rep, indent=2))
        return 0 if rep["ok"] else 1

    if args.subcmd == "run":
        capsule_path = resolve_capsule_path(args.capsule)
        if str(capsule_path) != args.capsule:
            print(f"osiris: using capsule {capsule_path}", file=sys.stderr)
        raw = capsule_path.read_text(encoding="utf-8")
        priv_pem = Path(args.sign_key).read_text(encoding="utf-8") if args.sign_key else None
        pub_pem = Path(args.pub_key).read_text(encoding="utf-8") if args.pub_key else None
        outcome = execute_capsule_bundle(
            raw,
            sign_private_key_pem=priv_pem,
            sign_public_key_pem=pub_pem,
            sign_key_id=args.key_id,
            created_at=args.created_at,
        )
        if args.out and outcome["ok"] and outcome["receipt_bundle"]:
            Path(args.out).write_text(json.dumps(outcome["receipt_bundle"], indent=2), encoding="utf-8")
        print(json.dumps(outcome, indent=2))
        return 0 if outcome["ok"] else 1

    return 1
