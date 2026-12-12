"""Typed Edge IPC contract: Ed25519 over ``timestamp + '.' + body``, replay guard, secure fields.

This mirrors the on-device verifier in ``osiris-edge-bridge`` (``Ed25519Verifier.kt``): a
300 s drift window, a 64-byte signature, the exact message ``timestamp + "." + body``, and
one accepted use per nonce. It is offline: no socket, no device, no key file.

The mobile privacy filter never returns captured text. A secure field yields
``captured=False`` and no digest; an ordinary field yields only ``text_sha256``.
"""

from __future__ import annotations

import base64
import hashlib
import time
from dataclasses import dataclass
from typing import Any, Dict, Mapping, MutableSet, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519

SCHEMA = "osiris.edge-ipc/v1"
MAX_DRIFT_S = 300
SIGNATURE_BYTES = 64
_REQUIRED = ("node_id", "timestamp", "body_b64", "signature_b64")
_SECURE_INPUT_TYPES = (
    "TYPE_NULL",
    "textPassword",
    "textVisiblePassword",
    "numberPassword",
    "TYPE_TEXT_VARIATION_PASSWORD",
    "TYPE_TEXT_VARIATION_VISIBLE_PASSWORD",
    "TYPE_TEXT_VARIATION_WEB_PASSWORD",
    "TYPE_NUMBER_VARIATION_PASSWORD",
)


class EdgeIPCError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Envelope:
    schema: str
    node_id: str
    timestamp: str
    body_b64: str
    signature_b64: str

    def body(self) -> bytes:
        try:
            return base64.b64decode(self.body_b64, validate=True)
        except Exception as exc:
            raise EdgeIPCError("MALFORMED_BODY_BASE64", str(exc)) from None

    def signature(self) -> bytes:
        try:
            raw = base64.b64decode(self.signature_b64, validate=True)
        except Exception as exc:
            raise EdgeIPCError("MALFORMED_SIGNATURE_BASE64", str(exc)) from None
        if len(raw) != SIGNATURE_BYTES:
            raise EdgeIPCError("INVALID_SIGNATURE_LENGTH", f"expected {SIGNATURE_BYTES} bytes")
        return raw

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Envelope":
        if not isinstance(data, Mapping):
            raise EdgeIPCError("MALFORMED_ENVELOPE", "an envelope must be an object")
        unknown = sorted(set(data) - set(_REQUIRED) - {"schema"})
        missing = sorted(set(_REQUIRED) - set(data))
        if unknown:
            raise EdgeIPCError("UNKNOWN_FIELD", f"unexpected envelope field(s): {unknown}")
        if missing:
            raise EdgeIPCError("MISSING_FIELD", f"missing envelope field(s): {missing}")
        if data.get("schema", SCHEMA) != SCHEMA:
            raise EdgeIPCError("BAD_SCHEMA", f"expected {SCHEMA}")
        for name in _REQUIRED:
            if not isinstance(data[name], str) or not data[name].strip():
                raise EdgeIPCError("BAD_FIELD", f"{name} must be a non-empty string")
        return cls(schema=SCHEMA, node_id=str(data["node_id"]), timestamp=str(data["timestamp"]),
                   body_b64=str(data["body_b64"]), signature_b64=str(data["signature_b64"]))


def verify_request(envelope: Envelope, *, trusted_keys: Mapping[str, bytes], now_epoch_s: Optional[int] = None,
                   seen: Optional[MutableSet[Tuple[str, str]]] = None) -> Dict[str, Any]:
    """Verify one request. Raises EdgeIPCError with the Kotlin verifier's codes."""
    if not isinstance(envelope, Envelope):
        raise EdgeIPCError("MALFORMED_ENVELOPE", "verify_request expects an Envelope")
    try:
        request_time = int(envelope.timestamp)
    except (TypeError, ValueError):
        raise EdgeIPCError("INVALID_TIMESTAMP", "timestamp must be whole seconds") from None
    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    if abs(now - request_time) > MAX_DRIFT_S:
        raise EdgeIPCError("TIMESTAMP_DRIFT_EXCEEDED", f"{abs(now - request_time)}s of {MAX_DRIFT_S}s")
    if not trusted_keys:
        raise EdgeIPCError("NO_ENROLLED_KEYS", "no trust anchor")
    body = envelope.body()
    signature = envelope.signature()
    message = envelope.timestamp.encode("utf-8") + b"." + body
    for key_id, raw in trusted_keys.items():
        if not isinstance(raw, bytes) or len(raw) != 32:
            continue
        try:
            ed25519.Ed25519PublicKey.from_public_bytes(raw).verify(signature, message)
        except (InvalidSignature, ValueError):
            continue
        if seen is not None:
            nonce = (envelope.timestamp, hashlib.sha256(body).hexdigest())
            if nonce in seen:
                raise EdgeIPCError("REPLAY_DETECTED", "this body was already accepted at this timestamp")
            seen.add(nonce)
        return {"ok": True, "key_id": str(key_id), "node_id": envelope.node_id,
                "body_sha256": hashlib.sha256(body).hexdigest(), "auth_tag": f"VERIFIED:{key_id}"}
    raise EdgeIPCError("SIGNATURE_VERIFICATION_FAILED", "no trusted key accepted the signature")


def filter_capture(field: Mapping[str, Any], text: str) -> Dict[str, Any]:
    """Return a privacy-filtered capture record; never return the captured text."""
    if not isinstance(field, Mapping):
        raise EdgeIPCError("BAD_FIELD", "field metadata must be an object")
    if not isinstance(text, str):
        raise EdgeIPCError("BAD_TEXT", "text must be a string")
    input_type = str(field.get("input_type") or "")
    secure = bool(field.get("secure")) or any(marker in input_type for marker in _SECURE_INPUT_TYPES)
    if secure:
        return {"captured": False, "reason": "SECURE_FIELD", "text_sha256": None}
    return {"captured": True, "reason": "CAPTURED",
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
