"""Typed task protocol: allowlist, intent binding, lease validation, replay, signing."""

import dataclasses

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from osiris_cli.orchestration import task_protocol as tp


def keypair():
    private = ed25519.Ed25519PrivateKey.generate()
    return private, private.public_key().public_bytes_raw()


def submit(operation="inspect_repo", **overrides):
    payload = tp.submit_payload(operation=operation, workspace="/tmp/workspace",
                                inputs={"paths": ["osiris_cli"]}, acceptance=["exit_code_zero"],
                                lease={"lease_id": "lease-12345678", "fencing_token": 1,
                                       "intent_digest": "0" * 64})
    payload["lease"]["intent_digest"] = payload["intent_digest"]
    payload.update(overrides)
    body = tp.build_message("task_submit", node_id="node-beta", payload=payload, sequence=1,
                            task_id="task-12345678", now_epoch_s=1000)
    return payload, body


def test_a_signed_task_submission_opens_and_replays_are_rejected():
    private, public = keypair()
    _, body = submit()
    envelope = tp.sign_message(body, private)
    seen = set()
    opened = tp.open_message(envelope, trusted_keys={"k1": public}, now_epoch_s=1000, seen=seen)
    assert opened["type"] == "task_submit" and opened["payload"]["operation"] == "inspect_repo"
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.open_message(envelope, trusted_keys={"k1": public}, now_epoch_s=1000, seen=seen)
    assert exc.value.code == "REPLAY_DETECTED"


def test_tampering_and_wrong_keys_are_rejected():
    private, public = keypair()
    _, body = submit()
    envelope = tp.sign_message(body, private)
    envelope["body_b64"] = envelope["body_b64"][:-4] + "AAAA"
    with pytest.raises(tp.TaskProtocolError):
        tp.open_message(envelope, trusted_keys={"k1": public}, now_epoch_s=1000)
    _, other_public = keypair()
    good = tp.sign_message(body, private)
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.open_message(good, trusted_keys={"k1": other_public}, now_epoch_s=1000)
    assert exc.value.code == "SIGNATURE_VERIFICATION_FAILED"


def test_shell_argv_and_unknown_operations_are_refused():
    _, body = submit()
    body["payload"]["inputs"]["argv"] = ["sh", "-c", "id"]
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_body(body, now_epoch_s=1000)
    assert exc.value.code == "FORBIDDEN_FIELD"
    with pytest.raises(tp.TaskProtocolError) as exc:
        submit(operation="shell")
    assert exc.value.code == "OPERATION_NOT_ALLOWED"
    _, body = submit()
    body["payload"]["inputs"] = {"nested": [{"command": "rm -rf /"}]}
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_body(body, now_epoch_s=1000)
    assert exc.value.code == "FORBIDDEN_FIELD"


def test_intent_digest_must_cover_the_action():
    payload, body = submit()
    body["payload"]["workspace"] = "/tmp/other"
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_body(body, now_epoch_s=1000)
    assert exc.value.code == "INTENT_MISMATCH"


def test_lease_must_match_intent_token_state_and_expiry():
    payload, body = submit()

    @dataclasses.dataclass
    class Record:
        task_id: str
        intent_digest: str
        fencing_token: int
        state: str
        expires_epoch_s: int
        cancellation_requested: bool = False

    record = Record("task-12345678", payload["intent_digest"], 1, "ACTIVE", 1100)
    tp.validate_lease(body, record, now_epoch_s=1000)
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_lease(body, dataclasses.replace(record, intent_digest="f" * 64), now_epoch_s=1000)
    assert exc.value.code == "LEASE_INTENT_MISMATCH"
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_lease(body, dataclasses.replace(record, fencing_token=2), now_epoch_s=1000)
    assert exc.value.code == "STALE_FENCING_TOKEN"
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_lease(body, dataclasses.replace(record, state="RELEASED"), now_epoch_s=1000)
    assert exc.value.code == "LEASE_NOT_ACTIVE"
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_lease(body, dataclasses.replace(record, expires_epoch_s=1000), now_epoch_s=1000)
    assert exc.value.code == "LEASE_EXPIRED"
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_lease(body, dataclasses.replace(record, cancellation_requested=True), now_epoch_s=1000)
    assert exc.value.code == "LEASE_CANCELLED"


def test_dispatch_uses_only_explicit_handlers():
    _, body = submit(operation="read_file")
    result = tp.dispatch(body, {"read_file": lambda payload: {"path": payload["inputs"]["paths"][0]}},
                         now_epoch_s=1000)
    assert result["operation"] == "read_file" and result["result"]["path"] == "osiris_cli"
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.dispatch(body, {}, now_epoch_s=1000)
    assert exc.value.code == "NO_HANDLER"


def test_status_cancel_receipt_manifest_and_verification_are_typed():
    status = tp.build_message("task_status", node_id="node-alpha",
                              payload={"state": "EXECUTING"}, sequence=2,
                              task_id="task-12345678", now_epoch_s=1000)
    assert tp.validate_body(status, now_epoch_s=1000)["type"] == "task_status"
    cancel = tp.build_message("task_cancel", node_id="node-alpha",
                              payload={"reason": "operator stopped it"}, sequence=3,
                              task_id="task-12345678", now_epoch_s=1000)
    assert tp.validate_body(cancel, now_epoch_s=1000)["payload"]["reason"]
    receipt = tp.build_message("execution_receipt", node_id="node-alpha",
                               payload={"receipt_version": "1.1", "state": "VERIFIED",
                                        "artifact_sha256": "a" * 64}, sequence=4,
                               task_id="task-12345678", now_epoch_s=1000)
    assert tp.validate_body(receipt, now_epoch_s=1000)["payload"]["receipt_version"] == "1.1"
    manifest = tp.build_message("artifact_manifest", node_id="node-alpha",
                                payload={"files": [{"path": "src/a.py", "sha256": "b" * 64}]},
                                sequence=5, now_epoch_s=1000)
    assert tp.validate_body(manifest, now_epoch_s=1000)["type"] == "artifact_manifest"
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.build_message("artifact_manifest", node_id="node-alpha",
                         payload={"files": [{"path": "../escape.py", "sha256": "b" * 64}]},
                         sequence=6, now_epoch_s=1000)
    assert exc.value.code == "BAD_MANIFEST"
    verify = tp.build_message("verification_result", node_id="node-alpha",
                              payload={"verdict": "VERIFIED", "evidence_sha256": "c" * 64},
                              sequence=7, task_id="task-12345678", now_epoch_s=1000)
    assert tp.validate_body(verify, now_epoch_s=1000)["payload"]["verdict"] == "VERIFIED"


def test_expired_messages_are_rejected():
    _, body = submit()
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.validate_body(body, now_epoch_s=1400)
    assert exc.value.code == "EXPIRED"
