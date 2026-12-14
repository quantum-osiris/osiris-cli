"""ACT-07 mobile contract: Ed25519 request, replay guard, secure-field denial. No device."""

import ast
import base64
import json
import os

import pytest

from osiris_cli.orchestration import edge_ipc_contract as ipc

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VECTORS = os.path.join(BIN, "tests", "fixtures", "edge_ipc", "v1_vectors.json")


def load():
    with open(VECTORS, encoding="utf-8") as handle:
        return json.load(handle)


def envelope():
    data = load()["valid"]
    return ipc.Envelope.from_dict({
        "node_id": data["node_id"], "timestamp": data["timestamp"],
        "body_b64": data["body_b64"], "signature_b64": data["signature_b64"],
    })


def trusted():
    data = load()["valid"]
    return {data["node_id"]: base64.b64decode(data["public_key_b64"])}


def test_the_fixture_matches_the_contract():
    data = load()
    assert data["schema"] == "osiris.edge-ipc-vectors/v1" and data["contract"] == ipc.SCHEMA
    assert data["max_drift_s"] == ipc.MAX_DRIFT_S == 300
    body = base64.b64decode(data["valid"]["body_b64"], validate=True)
    assert body == b'{"prompt":"status","mode":"preview"}'


def test_a_valid_signed_request_is_accepted_once():
    seen = set()
    result = ipc.verify_request(envelope(), trusted_keys=trusted(), now_epoch_s=1700000100, seen=seen)
    assert result["ok"] is True and result["auth_tag"].startswith("VERIFIED:")
    assert result["body_sha256"] == load()["valid"]["body_sha256"]
    with pytest.raises(ipc.EdgeIPCError) as exc:
        ipc.verify_request(envelope(), trusted_keys=trusted(), now_epoch_s=1700000100, seen=seen)
    assert exc.value.code == "REPLAY_DETECTED"


def test_timestamp_drift_is_refused():
    with pytest.raises(ipc.EdgeIPCError) as exc:
        ipc.verify_request(envelope(), trusted_keys=trusted(), now_epoch_s=1700000400)
    assert exc.value.code == "TIMESTAMP_DRIFT_EXCEEDED"


def test_a_tampered_body_fails_the_signature():
    data = load()["valid"]
    tampered = ipc.Envelope.from_dict({
        "node_id": data["node_id"], "timestamp": data["timestamp"],
        "body_b64": base64.b64encode(b'{"prompt":"run","mode":"preview"}').decode(),
        "signature_b64": data["signature_b64"],
    })
    with pytest.raises(ipc.EdgeIPCError) as exc:
        ipc.verify_request(tampered, trusted_keys=trusted(), now_epoch_s=1700000100)
    assert exc.value.code == "SIGNATURE_VERIFICATION_FAILED"


def test_no_trust_anchor_is_refused_before_any_work():
    with pytest.raises(ipc.EdgeIPCError) as exc:
        ipc.verify_request(envelope(), trusted_keys={}, now_epoch_s=1700000100)
    assert exc.value.code == "NO_ENROLLED_KEYS"


def test_a_short_signature_is_refused():
    data = load()["valid"]
    bad = ipc.Envelope.from_dict({
        "node_id": data["node_id"], "timestamp": data["timestamp"],
        "body_b64": data["body_b64"],
        "signature_b64": base64.b64encode(b"x" * 32).decode(),
    })
    with pytest.raises(ipc.EdgeIPCError) as exc:
        bad.signature()
    assert exc.value.code == "INVALID_SIGNATURE_LENGTH"


def test_secure_fields_are_never_captured_and_never_hashed():
    for field in load()["secure_fields"]:
        result = ipc.filter_capture(field, "secret-value-123")
        if field["secure"]:
            assert result == {"captured": False, "reason": "SECURE_FIELD", "text_sha256": None}
        else:
            assert result["captured"] is True and len(result["text_sha256"]) == 64
        assert "secret-value-123" not in json.dumps(result)


def test_an_unknown_envelope_field_is_refused():
    data = load()["valid"]
    with pytest.raises(ipc.EdgeIPCError) as exc:
        ipc.Envelope.from_dict({
            "node_id": data["node_id"], "timestamp": data["timestamp"],
            "body_b64": data["body_b64"], "signature_b64": data["signature_b64"],
            "trusted": True,
        })
    assert exc.value.code == "UNKNOWN_FIELD"


def test_the_module_is_offline_only():
    path = os.path.join(BIN, "osiris_cli", "orchestration", "edge_ipc_contract.py")
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    banned = {"socket", "urllib", "http", "requests", "subprocess", "multiprocessing"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "eval", "exec"}
