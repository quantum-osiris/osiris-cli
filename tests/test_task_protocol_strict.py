"""ACT-13: open_message must raise controlled TaskProtocolError for every malformed
authenticated body — never an uncontrolled AttributeError/TypeError.

Covers non-object bodies (list, string, number, boolean, null), duplicate JSON keys,
missing identities, wrong identity types, unexpected fields, and envelope/body
identity disagreement. Every case signs the exact raw body so the signature check
passes and the failure is attributable to body validation, not authentication.
"""

import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519

from osiris_cli.orchestration import task_protocol as tp


def keypair():
    private = ed25519.Ed25519PrivateKey.generate()
    return private, private.public_key().public_bytes_raw()


def sign_raw(raw: bytes, private, *, node_id="node-beta", timestamp="1000"):
    signature = private.sign(timestamp.encode("utf-8") + b"." + raw)
    return {
        "schema": "osiris.edge-ipc/v1",
        "node_id": node_id,
        "timestamp": timestamp,
        "body_b64": base64.b64encode(raw).decode("ascii"),
        "signature_b64": base64.b64encode(signature).decode("ascii"),
    }


def valid_body():
    payload = tp.submit_payload(
        operation="inspect_repo", workspace="/tmp/workspace",
        inputs={"paths": ["osiris_cli"]}, acceptance=["exit_code_zero"],
        lease={"lease_id": "lease-12345678", "fencing_token": 1, "intent_digest": "0" * 64},
    )
    payload["lease"]["intent_digest"] = payload["intent_digest"]
    return tp.build_message("task_submit", node_id="node-beta", payload=payload,
                            sequence=1, task_id="task-12345678", now_epoch_s=1000)


def _open(raw: bytes, private, public, **envelope_overrides):
    envelope = sign_raw(raw, private, **envelope_overrides)
    return tp.open_message(envelope, trusted_keys={"k1": public}, now_epoch_s=1000)


@pytest.mark.parametrize("raw", [
    b"[1, 2, 3]",          # list
    b'"node-beta"',        # string
    b"42",                 # number
    b"true",               # boolean
    b"null",               # null
])
def test_non_object_body_is_controlled_error(raw):
    private, public = keypair()
    with pytest.raises(tp.TaskProtocolError) as exc:
        _open(raw, private, public)
    assert exc.value.code == "BAD_BODY"


def test_duplicate_json_keys_are_rejected():
    private, public = keypair()
    body = valid_body()
    raw = json.dumps(body).encode("utf-8")
    # splice a duplicate of an existing top-level key into the raw JSON
    dup = raw[:-1] + b', "node_id": "node-beta"}'
    with pytest.raises(tp.TaskProtocolError) as exc:
        _open(dup, private, public)
    assert exc.value.code == "DUPLICATE_FIELD"


def test_duplicate_nested_key_is_rejected():
    private, public = keypair()
    dup = b'{"schema": "osiris.task-protocol/v1", "payload": {"a": 1, "a": 2}}'
    with pytest.raises(tp.TaskProtocolError) as exc:
        _open(dup, private, public)
    assert exc.value.code == "DUPLICATE_FIELD"


def test_missing_body_identity_is_controlled():
    private, public = keypair()
    body = valid_body()
    del body["node_id"]
    with pytest.raises(tp.TaskProtocolError) as exc:
        _open(json.dumps(body).encode("utf-8"), private, public)
    # the envelope/body binding check fires before body validation: still controlled
    assert exc.value.code == "NODE_ID_MISMATCH"


def test_wrong_identity_type_is_controlled():
    private, public = keypair()
    body = valid_body()
    body["node_id"] = 12345  # not a string
    with pytest.raises(tp.TaskProtocolError) as exc:
        _open(json.dumps(body).encode("utf-8"), private, public)
    assert exc.value.code == "NODE_ID_MISMATCH"
    # and with a matching envelope identity, validate_body rejects the type
    body["node_id"] = "node-beta"
    body["message_id"] = 7  # wrong identity type elsewhere in the body
    with pytest.raises(tp.TaskProtocolError) as exc:
        _open(json.dumps(body).encode("utf-8"), private, public)
    assert exc.value.code == "BAD_ID"


def test_unexpected_field_is_controlled():
    private, public = keypair()
    body = valid_body()
    body["surprise"] = True
    with pytest.raises(tp.TaskProtocolError) as exc:
        _open(json.dumps(body).encode("utf-8"), private, public)
    assert exc.value.code == "UNKNOWN_FIELD"


def test_envelope_body_identity_disagreement_is_controlled():
    private, public = keypair()
    body = valid_body()
    # envelope says node-alpha, body says node-beta; signature covers only timestamp.body
    with pytest.raises(tp.TaskProtocolError) as exc:
        _open(json.dumps(body).encode("utf-8"), private, public, node_id="node-alpha")
    assert exc.value.code == "NODE_ID_MISMATCH"


def test_valid_message_still_opens_after_strict_parsing():
    private, public = keypair()
    body = valid_body()
    opened = _open(json.dumps(body).encode("utf-8"), private, public)
    assert opened["type"] == "task_submit"
    assert opened["node_id"] == "node-beta"


def test_uncontrolled_exceptions_never_escape():
    """No AttributeError/TypeError may leak out of open_message for any JSON value."""
    private, public = keypair()
    for raw in (b"[]", b"{}", b'{"node_id": "node-beta"}', b"0", b"false", b'"x"', b"null"):
        try:
            _open(raw, private, public)
        except tp.TaskProtocolError:
            continue
        except Exception as exc:  # noqa: BLE001 - the point of the test
            raise AssertionError(f"uncontrolled {type(exc).__name__} for body {raw!r}") from exc
