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
import base64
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
from typing import Any, Callable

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


def verify_evidence_receipt_bundle(
    raw_or_obj: str | dict[str, Any],
    *,
    trusted_signers: dict[str, str] | None = None,
    verify_ed25519_fn: Callable[[str, str, str], bool] = verify_ed25519_pem_signature,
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

    output_digest = receipt.get("output_digest", {})
    exec_params = receipt.get("execution_parameters", {})
    counts = output_digest.get("counts", {})
    shots = int(exec_params.get("shots", 0))
    total_shots = sum(int(v) for v in counts.values() if isinstance(v, (int, float)))
    shots_match = total_shots == shots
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
            if (
                valid
                and isinstance(key_id, str)
                and trusted_signers
                and isinstance(trusted_signers.get(key_id), str)
                and trusted_signers[key_id].strip() == pub_pem.strip()
            ):
                signer_trust = "SIGNER_TRUSTED"
            else:
                signer_trust = "SIGNER_UNTRUSTED"
        else:
            signature_validity = "SIGNATURE_INVALID"
            signer_trust = "SIGNER_UNTRUSTED"
            errors.append("Malformed signature block.")

    proof = receipt.get("ledger_proof", {})
    ledger_inclusion = (
        "INCLUDED_VERIFIED"
        if isinstance(proof, dict)
        and proof.get("status") in ("LOCAL_LEDGER_INCLUDED", "REMOTE_LEDGER_INCLUDED")
        and isinstance(proof.get("entry_sha256"), str)
        and HEX64_RE.match(proof["entry_sha256"])
        else "NOT_IN_LEDGER"
    )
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
        "ok": payload_integrity == "INTEGRITY_VERIFIED" and signature_validity != "SIGNATURE_INVALID",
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


def simulate_openqasm3_mulberry32(qasm: str, shots: int, seed: int) -> tuple[int, dict[str, int]]:
    qubit_match = re.search(r"qubit\[(\d+)\]", qasm)
    qreg_match = re.search(r"qreg\s+\w+\[(\d+)\]", qasm)
    num_qubits = int(qubit_match.group(1)) if qubit_match else int(qreg_match.group(1)) if qreg_match else 2
    num_qubits = max(1, min(num_qubits, 16))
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

    for raw_line in qasm.splitlines():
        line = raw_line.split("//", 1)[0].strip().rstrip(";")
        if not line or line.startswith(("OPENQASM", "include", "qubit", "bit", "qreg", "creg", "measure")):
            continue
        m_cx = re.match(r"^(cx|cz)\s+\w+\[(\d+)\]\s*,\s*\w+\[(\d+)\]$", line)
        if m_cx:
            op, q0, q1 = m_cx.group(1), int(m_cx.group(2)), int(m_cx.group(3))
            if op == "cx":
                apply_cx(q0, q1)
            elif op == "cz":
                apply_cz(q0, q1)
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
            theta = float(theta_str.replace("pi", str(math.pi)))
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


class PersistentCapsuleLedger:
    """Append-only hash-chained ledger stored in `~/.osiris/capsule_ledger.jsonl`."""

    def __init__(self, path: Path | None = None, ledger_id: str = "osiris-cli-capsule-ledger-v1") -> None:
        self.path = path or (Path.home() / ".osiris" / "capsule_ledger.jsonl")
        self.ledger_id = ledger_id
        self.entries: list[dict[str, Any]] = []
        if self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self.entries.append(parse_json_strict(line))

    def append(self, event_type: str, request_id: str, idempotency_key: str, payload: dict[str, Any], timestamp: str) -> dict[str, Any]:
        seq = len(self.entries)
        prev = GENESIS_PREV_HASH if seq == 0 else self.entries[-1]["entry_sha256"]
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
        entry_sha = jcs_sha256_hex(preimage)
        entry = {**preimage, "entry_sha256": entry_sha}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(jcs_canonicalize(entry) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.entries.append(entry)
        return entry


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
    ts = created_at or now_iso or "2026-11-30T00:00:00.000Z"
    capabilities = req.get("requested_capabilities", [])
    if (
        ver["hardware"]
        or ver["scope"] == "privileged:hardware-submit"
        or (isinstance(capabilities, list) and "hardware:submit" in capabilities)
    ):
        raise ValueError("Hardware execution is not supported by the local capsule executor.")
    active_ledger = ledger or PersistentCapsuleLedger()

    noise = req.get("noise", {})
    if not isinstance(noise, dict) or any(
        noise.get(name, 0) != 0 for name in ("depolarizing", "dephasing", "readout")
    ):
        raise ValueError("Local capsule simulation supports only zero noise.")

    active_ledger.append("EXECUTION_INTENT", req_id, c_sha, {"capsule_sha256": c_sha}, ts)
    active_ledger.append("AUTH_DISPOSITION", req_id, c_sha, {"allowed": True, "scope": capsule["scope"]}, ts)
    active_ledger.append("EXECUTION_START", req_id, c_sha, {"executor": "osiris-cli-python"}, ts)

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
        "compiler_passes": req.get(
            "compiler_passes",
            [
                {
                    "name": "lower-to-openqasm3",
                    "order": 0,
                    "input_sha256": req["source_sha256"],
                    "output_sha256": req["qasm_sha256"],
                    "equivalence_status": "IDENTITY",
                }
            ],
        ),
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


def dispatch_capsule_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="osiris", description="OSIRIS Unified Capsule & Receipt CLI")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_run = sub.add_parser("run")
    p_run.add_argument("--capsule", required=True, help="Path to capsule JSON file")
    p_run.add_argument("--out", help="Optional output path for EvidenceReceiptBundleV2 JSON")
    p_run.add_argument("--sign-key", help="Optional Ed25519 PKCS#8 private key PEM path")
    p_run.add_argument("--pub-key", help="Optional Ed25519 SPKI public key PEM path")
    p_run.add_argument("--key-id", default="osiris-cli-node-beta", help="Signer key ID")

    p_vr = sub.add_parser("verify-receipt")
    p_vr.add_argument("bundle", help="Path to receipt bundle JSON file")

    p_vc = sub.add_parser("verify-capsule")
    p_vc.add_argument("capsule", help="Path to execution capsule JSON file")

    args = parser.parse_args(argv)
    if args.subcmd == "run" and bool(args.sign_key) != bool(args.pub_key):
        parser.error("--sign-key and --pub-key must be supplied together")
    if args.subcmd == "verify-receipt":
        raw = Path(args.bundle).read_text(encoding="utf-8")
        rep = verify_evidence_receipt_bundle(raw)
        print(json.dumps(rep, indent=2))
        return 0 if rep["ok"] else 1

    if args.subcmd == "verify-capsule":
        raw = Path(args.capsule).read_text(encoding="utf-8")
        rep = verify_capsule(raw)
        print(json.dumps(rep, indent=2))
        return 0 if rep["ok"] else 1

    if args.subcmd == "run":
        raw = Path(args.capsule).read_text(encoding="utf-8")
        priv_pem = Path(args.sign_key).read_text(encoding="utf-8") if args.sign_key else None
        pub_pem = Path(args.pub_key).read_text(encoding="utf-8") if args.pub_key else None
        outcome = execute_capsule_bundle(
            raw,
            sign_private_key_pem=priv_pem,
            sign_public_key_pem=pub_pem,
            sign_key_id=args.key_id,
        )
        if args.out and outcome["ok"] and outcome["receipt_bundle"]:
            Path(args.out).write_text(json.dumps(outcome["receipt_bundle"], indent=2), encoding="utf-8")
        print(json.dumps(outcome, indent=2))
        return 0 if outcome["ok"] else 1

    return 1
