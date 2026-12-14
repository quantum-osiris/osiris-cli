"""Versioned typed task protocol for the Edge Bridge, layered on ``osiris.edge-ipc/v1``.

The protocol carries typed messages inside the existing signed envelope
(``timestamp + '.' + body``). It deliberately has no shell, argv, script or generic command
field: execution operations are an allowlist and every submission is bound to a canonical
intent digest. The module is offline and starts no process; a caller supplies handlers.

Local qualification only. This module does not activate remote execution authority.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import uuid
from typing import Any, Callable, Dict, Mapping, MutableSet, Optional, Sequence, Tuple

from cryptography.hazmat.primitives.asymmetric import ed25519

from .edge_ipc_contract import EdgeIPCError, Envelope, verify_request

SCHEMA = "osiris.task-protocol/v1"
MESSAGE_TYPES = ("capability_advertisement", "task_submit", "task_status", "task_cancel",
                 "lease_validate", "execution_receipt", "artifact_manifest", "verification_result")
OPERATIONS = ("inspect_repo", "read_file", "run_test", "write_file", "apply_patch", "verify_artifact")
FORBIDDEN_KEYS = ("shell", "command", "argv", "exec", "subprocess", "script", "powershell",
                  "bash", "cmd", "eval")
TASK_STATES = ("QUEUED", "LEASED", "EXECUTING", "VERIFYING", "VERIFIED", "FAILED", "CANCELLED",
               "BLOCKED", "UNKNOWN")
MAX_TTL_S = 3600
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")


class TaskProtocolError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class _DuplicateJSONKey(ValueError):
    def __init__(self, key: str):
        super().__init__(f"duplicate JSON key {key!r}")
        self.key = key


def _object_pairs_no_duplicates(pairs):
    obj: Dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateJSONKey(key)
        obj[key] = value
    return obj


def _canon(value: Any) -> str:
    from ..exec_kernel import canon

    return canon(value)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canon(value).encode("utf-8")).hexdigest()


def _require_sha(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise TaskProtocolError("BAD_DIGEST", f"{name} must be 64 lowercase hex")
    return value


def _require_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise TaskProtocolError("BAD_ID", f"{name} is not a valid identifier")
    return value


def _scan(value: Any, path: str = "payload") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in FORBIDDEN_KEYS:
                raise TaskProtocolError("FORBIDDEN_FIELD", f"{path}.{key} is not allowed")
            _scan(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _scan(item, f"{path}[{index}]")


def intent_digest(payload: Mapping[str, Any]) -> str:
    """Canonical digest of exactly what the operator asked the remote node to do."""
    return _sha({"operation": payload.get("operation"), "workspace": payload.get("workspace"),
                 "inputs": payload.get("inputs") or {}, "acceptance": payload.get("acceptance") or []})


def submit_payload(*, operation: str, workspace: str, inputs: Mapping[str, Any],
                   acceptance: Sequence[str], lease: Mapping[str, Any]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"operation": operation, "workspace": workspace,
                               "inputs": dict(inputs), "acceptance": list(acceptance),
                               "lease": dict(lease)}
    payload["intent_digest"] = intent_digest(payload)
    return payload


def build_message(message_type: str, *, node_id: str, payload: Mapping[str, Any],
                  sequence: int, ttl_s: int = 300, message_id: Optional[str] = None,
                  task_id: Optional[str] = None, now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
    if message_type not in MESSAGE_TYPES:
        raise TaskProtocolError("BAD_TYPE", f"unknown message type {message_type!r}")
    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise TaskProtocolError("BAD_SEQUENCE", "sequence must be a positive integer")
    if ttl_s <= 0 or ttl_s > MAX_TTL_S:
        raise TaskProtocolError("BAD_TTL", f"ttl_s must be 1..{MAX_TTL_S}")
    body = {
        "schema": SCHEMA, "type": message_type,
        "message_id": message_id or ("msg-" + uuid.uuid4().hex),
        "node_id": node_id, "sequence": sequence,
        "issued_epoch_s": now, "expires_epoch_s": now + ttl_s,
        "payload": dict(payload),
    }
    if task_id is not None:
        body["task_id"] = task_id
    validate_body(body, now_epoch_s=now)
    return body


def validate_body(body: Mapping[str, Any], *, now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
    if not isinstance(body, Mapping):
        raise TaskProtocolError("BAD_BODY", "a message body must be an object")
    unknown = sorted(set(body) - {"schema", "type", "message_id", "node_id", "sequence",
                                  "issued_epoch_s", "expires_epoch_s", "payload", "task_id"})
    if unknown:
        raise TaskProtocolError("UNKNOWN_FIELD", f"unexpected field(s): {unknown}")
    if body.get("schema") != SCHEMA:
        raise TaskProtocolError("BAD_SCHEMA", f"expected {SCHEMA}")
    message_type = body.get("type")
    if message_type not in MESSAGE_TYPES:
        raise TaskProtocolError("BAD_TYPE", f"unknown message type {message_type!r}")
    _require_id(body.get("message_id"), "message_id")
    _require_id(body.get("node_id"), "node_id")
    sequence = body.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise TaskProtocolError("BAD_SEQUENCE", "sequence must be a positive integer")
    issued, expires = body.get("issued_epoch_s"), body.get("expires_epoch_s")
    if not isinstance(issued, int) or not isinstance(expires, int) or isinstance(issued, bool) or isinstance(expires, bool):
        raise TaskProtocolError("BAD_TIME", "issued/expires must be integers")
    if expires <= issued or expires - issued > MAX_TTL_S:
        raise TaskProtocolError("BAD_TTL", "expires must follow issued by at most 3600s")
    if now_epoch_s is not None and now_epoch_s >= expires:
        raise TaskProtocolError("EXPIRED", "message has expired")
    payload = body.get("payload")
    if not isinstance(payload, Mapping):
        raise TaskProtocolError("BAD_PAYLOAD", "payload must be an object")
    _scan(payload)
    _validate_payload(message_type, payload, body.get("task_id"))
    return dict(body)


def _validate_payload(message_type: str, payload: Mapping[str, Any], task_id: Any) -> None:
    if message_type == "task_submit":
        operation = payload.get("operation")
        if operation not in OPERATIONS:
            raise TaskProtocolError("OPERATION_NOT_ALLOWED",
                                    f"{operation!r} is not in the typed allowlist")
        workspace = payload.get("workspace")
        if not isinstance(workspace, str) or not workspace.startswith("/"):
            raise TaskProtocolError("BAD_WORKSPACE", "workspace must be an absolute path")
        if ".." in workspace.split("/"):
            raise TaskProtocolError("BAD_WORKSPACE", "workspace may not contain '..'")
        expected = _require_sha(payload.get("intent_digest"), "intent_digest")
        if intent_digest(payload) != expected:
            raise TaskProtocolError("INTENT_MISMATCH", "intent_digest does not cover the submitted action")
        lease = payload.get("lease")
        if not isinstance(lease, Mapping):
            raise TaskProtocolError("LEASE_REQUIRED", "task_submit requires a lease")
        _require_id(lease.get("lease_id"), "lease.lease_id")
        token = lease.get("fencing_token")
        if not isinstance(token, int) or isinstance(token, bool) or token < 1:
            raise TaskProtocolError("BAD_TOKEN", "lease.fencing_token must be positive")
        if lease.get("intent_digest") != expected:
            raise TaskProtocolError("INTENT_MISMATCH", "lease intent differs from the task intent")
        _require_id(task_id, "task_id")
    elif message_type == "task_status":
        _require_id(task_id, "task_id")
        if payload.get("state") not in TASK_STATES:
            raise TaskProtocolError("BAD_STATE", "unknown task state")
    elif message_type == "task_cancel":
        _require_id(task_id, "task_id")
        if not isinstance(payload.get("reason"), str) or not payload["reason"].strip():
            raise TaskProtocolError("BAD_REASON", "cancellation requires a reason")
    elif message_type == "lease_validate":
        _require_id(payload.get("lease_id"), "lease_id")
        _require_sha(payload.get("intent_digest"), "intent_digest")
    elif message_type == "capability_advertisement":
        advertisement = payload.get("advertisement")
        if not isinstance(advertisement, Mapping) or advertisement.get("schema") != "osiris.capability-advertisement/v2":
            raise TaskProtocolError("BAD_ADVERTISEMENT", "expected a capability-advertisement/v2 payload")
    elif message_type == "execution_receipt":
        _require_id(task_id, "task_id")
        if payload.get("receipt_version") not in ("1.0", "1.1"):
            raise TaskProtocolError("BAD_RECEIPT", "receipt_version must be 1.0 or 1.1")
        if payload.get("state") not in TASK_STATES:
            raise TaskProtocolError("BAD_STATE", "unknown receipt state")
        if payload.get("artifact_sha256"):
            _require_sha(payload["artifact_sha256"], "artifact_sha256")
    elif message_type == "artifact_manifest":
        files = payload.get("files")
        if not isinstance(files, list) or not files:
            raise TaskProtocolError("BAD_MANIFEST", "artifact_manifest requires files")
        for item in files:
            if not isinstance(item, Mapping):
                raise TaskProtocolError("BAD_MANIFEST", "each file must be an object")
            path = item.get("path")
            if not isinstance(path, str) or path.startswith("/") or ".." in path.split("/"):
                raise TaskProtocolError("BAD_MANIFEST", "artifact paths must be relative and confined")
            _require_sha(item.get("sha256"), "files[].sha256")
    elif message_type == "verification_result":
        _require_id(task_id, "task_id")
        if payload.get("verdict") not in ("VERIFIED", "FAILED", "UNKNOWN"):
            raise TaskProtocolError("BAD_VERDICT", "unknown verification verdict")
        _require_sha(payload.get("evidence_sha256"), "evidence_sha256")


def sign_message(body: Mapping[str, Any], private_key: ed25519.Ed25519PrivateKey) -> Dict[str, Any]:
    validate_body(body, now_epoch_s=int(body["issued_epoch_s"]))
    raw = _canon(dict(body)).encode("utf-8")
    timestamp = str(int(body["issued_epoch_s"]))
    signature = private_key.sign(timestamp.encode("utf-8") + b"." + raw)
    return Envelope(schema="osiris.edge-ipc/v1", node_id=str(body["node_id"]), timestamp=timestamp,
                    body_b64=base64.b64encode(raw).decode("ascii"),
                    signature_b64=base64.b64encode(signature).decode("ascii")).__dict__


def open_message(envelope: Mapping[str, Any], *, trusted_keys: Mapping[str, bytes],
                 now_epoch_s: Optional[int] = None,
                 seen: Optional[MutableSet[Tuple[str, str]]] = None) -> Dict[str, Any]:
    try:
        parsed = Envelope.from_dict(envelope)
        verify_request(parsed, trusted_keys=trusted_keys, now_epoch_s=now_epoch_s, seen=seen)
    except EdgeIPCError as exc:
        raise TaskProtocolError(exc.code, exc.message) from None
    try:
        body = json.loads(parsed.body().decode("utf-8"),
                          object_pairs_hook=_object_pairs_no_duplicates)
    except _DuplicateJSONKey as exc:
        raise TaskProtocolError("DUPLICATE_FIELD",
                                f"envelope body repeats JSON key {exc.key!r}") from None
    except (ValueError, UnicodeDecodeError):
        raise TaskProtocolError("BAD_BODY", "envelope body is not JSON") from None
    if not isinstance(body, dict):
        raise TaskProtocolError("BAD_BODY", "envelope body must be a JSON object")
    if body.get("node_id") != parsed.node_id:
        raise TaskProtocolError("NODE_ID_MISMATCH", "envelope and body node identities differ")
    return validate_body(body, now_epoch_s=now_epoch_s)


def validate_lease(message: Mapping[str, Any], record: Any, *, now_epoch_s: Optional[int] = None) -> None:
    """Check a LeaseRecord against a task_submit or lease_validate message."""
    body = validate_body(message, now_epoch_s=now_epoch_s)
    payload = body["payload"]
    expected = payload.get("intent_digest")
    if body["type"] == "task_submit":
        expected = payload["intent_digest"]
        token = payload["lease"]["fencing_token"]
        task_id = body["task_id"]
    elif body["type"] == "lease_validate":
        token = payload["fencing_token"]
        task_id = payload.get("task_id") or ""
    else:
        raise TaskProtocolError("BAD_TYPE", "lease validation applies to task_submit/lease_validate")
    if getattr(record, "intent_digest", None) != expected:
        raise TaskProtocolError("LEASE_INTENT_MISMATCH", "lease intent does not match the message")
    if int(getattr(record, "fencing_token", 0)) != token:
        raise TaskProtocolError("STALE_FENCING_TOKEN", "fencing token does not match the lease")
    if getattr(record, "cancellation_requested", False):
        raise TaskProtocolError("LEASE_CANCELLED", "the lease was cancelled")
    if getattr(record, "state", "") != "ACTIVE":
        raise TaskProtocolError("LEASE_NOT_ACTIVE", f"lease state is {getattr(record, 'state', '')!r}")
    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    if now >= int(getattr(record, "expires_epoch_s", 0)):
        raise TaskProtocolError("LEASE_EXPIRED", "the lease has expired")
    if task_id and getattr(record, "task_id", "") not in (task_id,):
        # The lease may use graph:node form; the caller may also pass a bare graph id.
        graph = task_id.split(":", 1)[0]
        if getattr(record, "task_id", "") != graph:
            raise TaskProtocolError("LEASE_TASK_MISMATCH", "lease belongs to another task")


def dispatch(message: Mapping[str, Any], handlers: Mapping[str, Callable[[Mapping[str, Any]], Any]],
             *, now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
    """Run one allowlisted operation locally through an explicit handler mapping."""
    body = validate_body(message, now_epoch_s=now_epoch_s)
    if body["type"] != "task_submit":
        raise TaskProtocolError("BAD_TYPE", "only task_submit is dispatched")
    operation = body["payload"]["operation"]
    if operation not in OPERATIONS:
        raise TaskProtocolError("OPERATION_NOT_ALLOWED", operation)
    handler = handlers.get(operation)
    if handler is None:
        raise TaskProtocolError("NO_HANDLER", f"no local handler for {operation}")
    result = handler(body["payload"])
    return {"schema": "osiris.task-dispatch/v1", "message_id": body["message_id"],
            "task_id": body["task_id"], "operation": operation, "result": result}
