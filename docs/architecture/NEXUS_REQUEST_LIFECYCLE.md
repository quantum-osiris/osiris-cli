# NEXUS dual-substrate request lifecycle (S117 WP-10)

`osiris_cli/nexus_lifecycle.py` turns one NEXUS request into a single deterministic contract, checked by
`verify_trace`. It reuses the transport, signing and listener rules that already exist and adds none of its own.

```
USER_INTENT → AUTHORIZATION → VERIFIED_TRANSPORT → COMPILER_OR_MODEL_EXECUTION
  → RESPONSE_VERIFICATION → USER_PREVIEW → EXPLICIT_INSERTION → EVIDENCE_RECEIPT
```

## Node roles

| node | capabilities |
|---|---|
| Node Alpha (Fold, Termux / Android) | NEXUS IME, light compiler, local inference, research intake, authorization review, evidence inspection, transport |
| Node Beta (WSL2 workstation) | canonical compilation, GPU inference, simulation, statistics, governed execution, orchestration, transport, evidence inspection |

Which node may perform each stage:

| stage | who may perform it |
|---|---|
| intent | Alpha (IME or research intake) |
| authorization | Alpha (authorization review) |
| preview | Alpha (IME) |
| insertion | Alpha (IME) |
| execution | either node, according to its capabilities. GPU inference, for example, is Beta only. |

## Rules

| stage | rule | implemented by |
|---|---|---|
| AUTHORIZATION | The user approves, bound to the intent hash. A model or agent cannot authorize. | `verify_trace` |
| VERIFIED_TRANSPORT | Loopback only, listed tunnel ports only, never 8765. | `substrate_topology.validate_tunnel` |
| VERIFIED_TRANSPORT | The listener is bound to 127.0.0.1. | `verify_trace`; the worker and `node_beta` also refuse other binds |
| VERIFIED_TRANSPORT | The request signature was verified. | `verify_trace` |
| RESPONSE_VERIFICATION | The Beta receipt verifies against the **pinned** Beta key. The key inside the response is never trusted. | `mobile_cli_worker.verify_worker_domain_jcs_signature` (`OSIRIS-BETA-RECEIPT-V1`) |
| RESPONSE_VERIFICATION | The receipt's output and intent hashes match the trace, and it makes no hardware claim. | `verify_trace` |
| USER_PREVIEW | The preview is exactly the verified output. | `verify_trace` |
| EXPLICIT_INSERTION | The user takes an explicit action after the preview, and the inserted bytes equal the previewed bytes. | `verify_trace` |
| EVIDENCE_RECEIPT | Lists the RFC 8785 JCS sha256 of every earlier event, in order. Any later edit is detected. | `verify_trace` |

Each Alpha event must declare its substrate: `PHYSICAL_DEVICE` or `WORKSTATION_EMULATION`. Any workstation
event makes the trace's scope `WORKSTATION_ONLY`. An all-physical trace is reported as
`PHYSICAL_DEVICE_CLAIMED_UNVERIFIED`, because this module cannot verify a device. `physical_device_verified`
is always `false`.

## Verified here, and how

`tests/test_nexus_lifecycle.py` runs the real `mobile_cli_worker` on 127.0.0.1 at an ephemeral port, with a
pinned Ed25519 identity and a stub model caller. It builds the trace from that worker's actual signed response.
The tests show that:

- the valid trace passes;
- every rule above refuses its violation;
- a different pinned key and a modified receipt are both caught.

**Scope: workstation only.** No Node Alpha device, APK, IME or Termux session took part, so nothing here is
evidence of physical-device behaviour.

## Antigravity state (reconciled 2026-12-10, read-only)

- **No S117 work accepted.** No `research_ops` task envelope is owned by `web_engineer_agy`. Antigravity has
  not accepted any S117 work package through the coordinator, so any agent assignment remains a *proposal*.
- **Last activity:** its newest local task artifacts are dated 2026-12-07.
- **Merged NEXUS v3.1 work:**
  - `osiris-android` PR #1 merged 2026-12-08 (main `4c97590`): zero-network `:keyboard`, `OsirisBrokerService`,
    `ACTION_PROCESS_TEXT` surfaces.
  - `osiris-edge-bridge` PR #2 merged 2026-12-08 (main `6e42967`): honest "no model" status,
    `/v1/selftest/bell`.
- **No open work:** neither repo has an open PR, and `feat/osiris-nexus-ime` has no commits that are not on main.
- **What was not read:** Antigravity's credential and token files.

## Blockers kept as they are

- **Edge Bridge signing continuity.** `osiris-edge-bridge/build_apk.ps1` pins the installed app's certificate,
  `94b33f7cb98c709205b4ae5a86a7bf8d10e09f57377f528e40efadf1a8152f5a`. An update signed by any other key forces
  an uninstall, which deletes `trusted_keys.json` and the bridge ledger. No APK was built, signed or installed.
  The blocker remains until an approved migration or recovery procedure resolves it.
- **Physical Node Alpha verification.** Not done. The Termux sshd is unset and the sandbox is blocked, as
  recorded in the operator's Node Alpha notes.
- **Public listeners.** None was opened or proposed.
