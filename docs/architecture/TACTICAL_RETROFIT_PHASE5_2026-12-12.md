# Tactical retrofit Phase 5: governed runtime activation (2026-12-12)

- Handover base: `5b20b122f16a5b6c25b8860d1f1378b3cef9afe8`.
- Current HEAD: `31e8c1cf6eedd3a8c658fedb4bd0711210e2a020` (`vs`), an **external, unsigned**
  commit made during the continuation. This agent ran no git write and did not reset it.
- Working tree: the Phase 5 changes below are uncommitted on top of `31e8c1cf`.
- Execution class: `LOCAL_CLASSICAL`. Zero model inference, zero external spend, zero
  downloads, zero QPU, zero device, zero listener activation.

## ACT-09 - Source provenance and artifact preservation

Commit facts (read-only):

| Fact | Observation |
| :--- | :--- |
| Parents | one parent: `5b20b122` |
| Signature | `N` (unsigned); author metadata is not authorization |
| Reflog | direct `commit: vs` on `fix/acp-security-hardening`; no merge, rebase or checkout |
| Deletions | none (`git diff --diff-filter=D` empty) |
| Hooks | `.githooks/commit-msg` exists but `core.hooksPath` is unset |
| Automation | `fix_and_merge_all_branches.bash` has no `vs` commit string; provenance of the message is not established |
| Commit author/committer | `Devin Phillip Davis <quantumosiris@yahoo.com>`, 2026-12-12T09:51:24-05:00 |

The commit mixes the pre-existing operator work (ACP hardening, `/browse`, runtime
reconciliation) with the retrofit files. It does **not** contain the candidate-only
`/epic` REPL hook; `command_registry.py` and `osiris_repl.py` in that commit carry the
operator's `/browse` changes instead.

**Report digest discrepancy.** The Phase 1 report was reported as `a291853e...`; at
continuation start it hashed `2bad56f6...`; the external commit captured
`ba7c79d78e1795b7328573993d047e68fe440f2dd93d714037dcffeacb8b9b5d` (394 lines);
the current working-tree version hashes
`8a9a7145fa5d4e81306fae5b7c3b385f78fcc0ff95a23f731825462fcda5185a` (408 lines).
The exact `a291853e` content is **not preserved** in the commit, the candidate, or the
patch. Both available versions and their diff are preserved:

```text
/tmp/osiris-candidate-act01/ARTIFACTS/REPORT_COMMITTED.md   ba7c79d7...
/tmp/osiris-candidate-act01/ARTIFACTS/REPORT_WORKTREE.md    8a9a7145...
/tmp/osiris-candidate-act01/ARTIFACTS/REPORT_DIFF.patch     91 lines
```

The cause of the discrepancy is not established; the timeline is consistent with edits
after the handover digest, but that is not proof.

**Feature-scoped inverse patch.** `PATCHES/INVERSE_FEATURE.patch` (5,181 lines, 27 files)
reverses only the retrofit paths from `31e8c1cf` to its parent. It was dry-run and applied
in a throwaway `git archive` of `31e8c1cf`; the feature modules were removed and the
operator modules (`browser_control.py`, `acp/*`, `command_registry.py`) remained. No
destructive rollback was performed on the working tree.

## ACT-10 - Mandatory model eligibility

`model_router.route` now has a **required keyword-only** `eligibility` parameter. A missing
context raises `EligibilityContextError` before any candidate is tried; a malformed context
raises with `ELIGIBILITY_MALFORMED`; a local candidate without fresh matching observations
is `INELIGIBLE` and is never called. `council.routed_model_fn` carries the context;
`council.run_task` accepts `eligibility` and fails closed without it. Cloud still needs
both the caller's `cloud_allowed=True` and `context.cloud_allowed=True`.

The context binds observations to model, digest, task family, evaluator/runner revision,
manifest SHA-256, sample count, verdict and freshness (the model-eligibility contract from
Phase 3). `cloud_allowed=False`, held-out separation and `SPEAK_BPB=2.0` are unchanged.

New tests (`tests/test_model_dispatch_gate.py`, 9):
missing context, malformed context, stale service, failed service, cloud-not-widened,
cloud needs both flags, council fails closed, council carries context, and the
required-parameter signature check.

**Dispatch audit.** Governed: `orchestration/model_router.route` via
`orchestration/council.routed_model_fn`; `evidence_router.filter_ranked_by_eligibility`.
Legacy/unqualified direct provider call sites remain and are **not** governed by this
change: `living.OllamaMentor`, `code_agent.py`, `code_critic.py`, `runtime/*`, `demo.py`,
`providers/unified.py`/`registry.py`, and `council.gateway_model_fn` (cloud). They are
recorded as GC-08, not claimed compliant. `workspace_worker.py` and `ide_api.py` now fail
closed with `ELIGIBILITY_INVALID` until they receive a context.

## ACT-11 - Deterministic lease enforcement

`osiris_cli/orchestration/lease_runtime.py` adds a durable `LeaseStore` under
`$OSIRIS_HOME/run/subagent_leases.json` (flock-guarded, atomic, operational state; not a
second evidence ledger), with acquire, heartbeat, transfer, cancel, complete, recover,
reconcile and `attenuate` (child budgets may not exceed the parent; the parent must have a
child slot). Callers cannot choose the token or state; acquisition assigns the next
monotonic token.

Boundary enforcement:

- `FencedFileWriter` checks `write_with_token` immediately before an atomic write and
  refuses paths outside its root.
- `LeaseBoundKernel` checks before and after `exec_kernel.run`; a lease lost during the
  effect returns `UNKNOWN`, `retry=False`. It can hold a `ResourceLeaseManager` workload
  lease around the run.
- `LeaseBoundTaskGraph` checks before `TaskGraphEngine.execute_node` and after it; a lost
  lease is `UNKNOWN`, never retried.
- `LeaseBoundWorkPackage` checks around `WorkPackageRegistry.run_and_record`; a lost lease
  returns `UNKNOWN`, `retry=False`.

Recovery: an expired or silent ACTIVE lease enters `RECONCILING` (or `UNKNOWN`), never
`FAILED`; only `reconcile` with a 64-hex evidence digest can end `RECONCILED_VERIFIED` or
`RECONCILED_FAILED`. A stale completion is refused. Historical task-receipt bytes are
unchanged; the lease record is versioned separately.

Tests (`tests/test_lease_runtime.py`, 19): idempotent/duplicate acquisition, concurrent
winner, stale token after transfer, stale completion, heartbeat/expiry, cancellation and
late completion, silent/expired recovery, worker restart takeover, child budget
attenuation, fenced file write and outside-root denial, lease lost during a real kernel
effect, task-graph wrapper before/after, real `exec_kernel` run, real work-package run,
work-package loss, and stale pre-dispatch denial.

Limitation: the work-package wrapper does not rewrite the already-recorded operation
status to UNKNOWN; it returns UNKNOWN and records the lease loss. Activating lease fields
inside the task-graph receipt remains GC-04.

## ACT-12 - Endpoint registry revision 2

`docs/architecture/ENDPOINT_REGISTRY_V1.json` revision 2 records the candidate desktop IDE
API at `127.0.0.1:8766` on Node Beta, `8765` reserved for the Alpha IME, `8788` capsule,
`8790` mobile worker and `11434` local Ollama. `ss` shows neither 8765 nor 8766 listening.
All three dependent defaults (`ide_api.py`, `capabilities.ts`, `worker-client.ts`) are
listed as `PENDING_OPERATOR_GRANT`; no code default or transport was changed. 5 tests.

## ACT-13 - Qualification manifest (not run)

`docs/architecture/MODEL_QUALIFICATION_V1.json` is `PREPARED_NOT_RUN`: synthetic
non-sensitive prompts with a recomputable task-manifest hash, four candidate model names
with `installed_tag`/`digest` **null**, one heavyweight job maximum, no download/cloud/
automatic promotion, and cold/warm latency, throughput, peak memory, completion, identity
and evaluator revision fields. No Ollama endpoint was contacted. 5 tests.

## ACT-14 - Mobile Edge contract

`docs/architecture/MOBILE_EDGE_VERIFICATION_V1.json` plus static conformance checks:
keyboard manifest still has no `INTERNET` and keeps `BIND_INPUT_METHOD`; Kotlin
`MAX_DRIFT_SECONDS = 300L` and `timestamp + "." + body` match the Python
`edge_ipc_contract`; the bridge binds `127.0.0.1`; secure fields deny capture; replay is
one-use. 4 tests. No APK, device, ADB or listener action.

## ACT-15 - Web Control Plane contract

`docs/architecture/WEB_INTEGRATION_V1.json` records the authoritative TS files and guards
(`verifyLocalRequest`, `server-only`, `checkLocalOrigin`, receipt lookup), stage-only
actions, tenant refusal, offline state, and the tests still to run in TypeScript/browser.
4 static tests. The Python mission fixture is explicitly not proof of TypeScript or
browser execution; no deployment or listener.

## ACT-16 - Final verification

Source freeze: `docs/architecture/PHASE5_SOURCE_MANIFEST.sha256` pins 23 Phase 5 files;
manifest digest `14260662c8c22e3ccd38b0f778590279a023f7ba1deff18e7490a8489c67297f`.
**Phase 6 supersedes this with a 59-file manifest** in
`docs/architecture/PHASE6_SOURCE_MANIFEST.sha256`; the Phase 5 manifest remains as the
historical Phase 5 freeze.
Inventory: `PHASE5_TEST_INVENTORY.txt` lists **5,071** node IDs. All shards ran under the
1,800 s horizon; shard-07 was split after its first invocation exceeded the horizon.

| Invocation | Passed | Skipped | Duration |
| :--- | ---: | ---: | ---: |
| shard-01 | 634 | 0 | 86.83 s |
| shard-02 | 618 | 16 | 209.39 s |
| shard-03 | 630 | 4 | 262.41 s |
| shard-04 | 632 | 2 | 38.40 s |
| shard-05 | 631 | 3 | 136.87 s |
| shard-06 | 632 | 2 | 40.53 s |
| shard-07a | 534 | 0 | 120.14 s |
| shard-07b | 100 | 0 | 22.45 s |
| shard-08 | 618 | 15 | 59.55 s |
| **total** | **5,029** | **42** | **976.57 s** |

Zero failures; the union equals the 5,071 collected. An earlier shard-07 invocation was
cancelled at the 1,700 s tool timeout after a server restart; it is not a pass, and its
duration is not included above. Shard-07 was then split into 07a/07b, both under the
horizon. Gate-relevant tests (model dispatch,
lease runtime, receipts, endpoint, mobile, web, eligibility) ran **129 passed, 0 skipped**
in the focused run; a final focused run after the last test-file import fix was **175
passed, 0 skipped**. Per-test skip reasons were not captured in the shard logs; the
inventory records every node ID, and skip conditions are optional-dependency/platform
guards, not acceptance-gate tests. A `-rs` rerun is part of GC-01.

Compatibility: receipt preimage golden hash, RFC 8785 float rejection, chain tamper
detection, grant shape refusal, lease recovery, kernel denial and governance purity are
green. Execution class is `LOCAL_CLASSICAL`.

## Rollback

Two distinct operations, never one broad command:

- **Tracked modifications** (files present in `31e8c1cf`): `git restore -- <exact paths>`.
  This restores the committed bytes and cannot remove an untracked addition.
- **Untracked additions** (files not in `31e8c1cf`): list them with
  `git status --short`, confirm each path is feature-owned and its digest matches the
  source manifest, then `rm -f <exact paths>`. `git rm` is only for tracked files and
  stages a deletion; `git clean` is not used.
- **Feature-scoped inverse** for the committed retrofit: apply
  `PATCHES/INVERSE_FEATURE.patch` only in a clean worktree of `31e8c1cf`; it deletes the
  feature files and restores the feature-modified files to their parent bytes while
  leaving operator modules in place.
- **Evidence is not overwritten:** copy the source manifest and report versions before any
  rollback.

## Manifest scope and exclusions

`PHASE5_SOURCE_MANIFEST.sha256` covers the Phase 5 implementation, tests, fixtures and the
policy/runtime files they depend on. It excludes the reports themselves, the manifest and
its digest sidecar, the test inventory, generated evidence copies, and pre-existing
operator paths. The exact list is the manifest; a dirty path that is not in it is either an
operator change or generated evidence, not a feature file.

## Remaining blockers and Gate Cards

**GC-01 Full-suite re-run with skip reasons.** Run the nine shard invocations with `-rs`,
record each skipped node and reason, and confirm 5,071 collected. Operator schedules.

**GC-02 8766 desktop IDE API.** Approve `127.0.0.1:8766`, update `ide_api.py` and both
`quantum-ide` defaults, and prove a loopback bind and no 8765 listener. No activation now.

**GC-03 Live Ollama qualification.** Record a grant, then run one bounded `/api/tags` +
`/api/generate` probe on `127.0.0.1:11434`; fill the manifest's null tags/digests and
measure cold/warm latency, throughput and peak memory. No downloads, cloud or promotion.

**GC-04 Lease activation in the task graph.** Approve versioned lease fields in the
task-graph record/receipt and migration; keep the historical preimage hash unchanged;
prove fencing at the write and dispatch boundaries.

**GC-05 Device / NEXUS IME.** Install the pinned no-INTERNET APK with `install -r`, prove
the signer match, authenticated bridge, replay rejection and secure-field denial on the
device. No uninstall, `adb tcpip`, port 5555 or public listener.

**GC-06 Web integration and deployment.** Wire the stage-only mission actions into the
existing TS store and run browser-to-API-to-receipt tests; deploy only after review.
No hosted loopback to Node Beta or public worker listener.

**GC-08 Govern the remaining direct provider call sites.** Move
`living.OllamaMentor`, `code_agent`, `code_critic`, `runtime/*`, `demo`, the provider
registry paths and `gateway_model_fn` behind the governed dispatcher, or label them
non-governed tools with a separate decision. This is the residual ACT-10 gap.

**GC-07 Any commit/push/PR/deploy.** Operator only. This report performed none.
