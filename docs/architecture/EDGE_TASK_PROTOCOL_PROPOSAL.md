# Edge task protocol v1 — implementation and live-dispatch proposal

Status: **local protocol implemented and tested; remote execution NOT activated.**

## Current device protocol

The Android Edge Bridge (`osiris-edge-bridge`) exposes:

- `GET /healthz` and `GET /readyz` (ledger verification);
- `POST /v1/chat/completions` with `X-Signature-Ed25519` + `X-Timestamp` over
  `timestamp + "." + body`, a 300 s drift window and replay rejection;
- no task-submission, lease, cancellation, artifact or verification endpoint.

The Python mirror of that envelope is `osiris_cli/orchestration/edge_ipc_contract.py`.

## Added locally

`osiris_cli/orchestration/task_protocol.py` defines `osiris.task-protocol/v1` inside the
existing signed envelope. Message types:

| type | purpose |
| :--- | :--- |
| `capability_advertisement` | carry a signed `osiris.capability-advertisement/v2` |
| `task_submit` | typed operation + workspace + inputs + acceptance + lease |
| `task_status` | one of the task states |
| `task_cancel` | reason required |
| `lease_validate` | lease id, fencing token, intent digest |
| `execution_receipt` | receipt version 1.0/1.1, state, artifact digest |
| `artifact_manifest` | relative, confined paths with SHA-256 |
| `verification_result` | VERIFIED / FAILED / UNKNOWN + evidence digest |

Execution operations are an allowlist:

`inspect_repo`, `read_file`, `run_test`, `write_file`, `apply_patch`, `verify_artifact`.

There is no `shell`, `command`, `argv`, `exec`, `subprocess`, `script` or `eval` field;
the validator rejects these keys at any depth. Every `task_submit` carries an
`intent_digest` computed canonically over operation, workspace, inputs and acceptance, and
the lease must name the same digest. `validate_lease` checks intent, fencing token, state,
cancellation and expiry. `dispatch` runs only an explicit handler mapping.

Local tests: `tests/test_task_protocol.py` (8) plus the existing
`tests/test_edge_ipc_contract.py` (9) and `tests/test_edge_bridge_ipc.py` (4).

## What live dispatch still requires (operator authorization)

1. A Kotlin implementation of the four new endpoints on the bridge:
   `/v1/tasks/submit`, `/v1/tasks/status`, `/v1/tasks/cancel`, `/v1/tasks/receipt`.
2. On-device allowlist enforcement matching `OPERATIONS`, with a workspace root supplied at
   pairing time and no arbitrary path or process execution.
3. A monotonic per-node sequence store and nonce cache shared with the existing verifier.
4. Lease validation against the on-device lease store, including cancellation and expiry.
5. A new APK build, signature verification, and installation on Node Alpha.
6. A written operator grant naming the node, workspace roots, operations, TTL and budget.
7. Rollback: unpair the node key, revoke the grant, stop the bridge service, restore the
   previous APK.

Installing the APK, enrolling an execution key, or enabling remote execution without this
grant is outside the current authorization. No such action was taken.
