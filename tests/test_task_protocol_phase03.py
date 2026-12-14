"""Phase 03 ACT-04: a signed envelope's node identity must match its typed body."""

from cryptography.hazmat.primitives.asymmetric import ed25519

import pytest

from osiris_cli.orchestration import task_protocol as tp


def test_envelope_node_id_must_match_body_node_id():
    private = ed25519.Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes_raw()
    payload = tp.submit_payload(
        operation="inspect_repo", workspace="/tmp/workspace",
        inputs={"paths": ["osiris_cli"]}, acceptance=["exit_code_zero"],
        lease={"lease_id": "lease-12345678", "fencing_token": 1, "intent_digest": "0" * 64},
    )
    payload["lease"]["intent_digest"] = payload["intent_digest"]
    body = tp.build_message("task_submit", node_id="node-beta", payload=payload,
                            sequence=1, task_id="task-12345678", now_epoch_s=1000)
    envelope = tp.sign_message(body, private)
    envelope["node_id"] = "node-alpha"  # signature covers timestamp.body, not this field
    with pytest.raises(tp.TaskProtocolError) as exc:
        tp.open_message(envelope, trusted_keys={"k1": public}, now_epoch_s=1000)
    assert exc.value.code == "NODE_ID_MISMATCH"
