# Tactical retrofit Phase 6: runtime enforcement closure (2026-12-13)

- Handover base: `31e8c1cf6eedd3a8c658fedb4bd0711210e2a020` (external, unsigned `vs` commit).
- Working tree: Phase 6 changes are uncommitted on top of that commit; no agent git write.
- Source freeze: `docs/architecture/PHASE6_SOURCE_MANIFEST.sha256` pins **59** files;
  manifest digest `d7d8e904c7b868e1a2f41da5d4a717c07e65786d2e818568dabe290f9a549d7a`.
  All 59 hashes re-verified after the final run: 0 mismatches.
- Post-freeze correction: the first freeze was `3c24c60f...`. Ruff then found three
  undefined annotation names (`List`/`Tuple`) in `inference_gateway.py`; the fix added
  those two imports only. The affected 19 gateway/audit tests were rerun green. The full
  shard counts below were produced on the pre-fix bytes; the corrected file adds no code
  path, but this is recorded rather than hidden.
- Execution class: `LOCAL_CLASSICAL`. Zero model inference, downloads, cloud calls, QPU,
  devices, listeners, deployments or repository writes.

## ACT-17 - Universal inference containment

The new authoritative boundary is `osiris_cli/orchestration/inference_gateway.py`:

- `AdmissionBroker` evaluates trusted observations and the existing
  `model_eligibility` contract, then signs a short-lived token with a 32-byte secret held
  by the broker. A caller cannot fabricate an `ELIGIBLE` object: without the secret it
  cannot produce a valid token.
- The token binds capability, provider, endpoint, model, digest, task family, manifest
  hash, token/wall budgets and `cloud_allowed=False`. It is one-use and expires in <=120 s.
- `InferenceGateway.dispatch` consumes exactly one token and makes exactly one call; a
  failure is recorded, never retried.
- This gateway admits local Ollama only. Remote endpoints, cloud providers and
  `cloud_allowed=True` are `EGRESS_DENIED`.

Capability classes: `DISCOVERY`, `QUALIFICATION`, `BENCHMARK`, `OPERATIONAL`,
`PROMOTION`, with required evidence `INSTALLED`, `SERVICE_UP`, `INFERENCE_READY`,
`BENCHMARKED`, `BENCHMARKED` respectively. Promotion additionally needs an operator
principal and a grant id; a model/agent/skill cannot promote.

`tests/test_inference_gateway.py` (15) covers forged/tampered tokens, replay, expiry,
binding to every request field, cloud/remote denial, qualification-before-benchmark,
benchmark manifest binding, operator-only promotion, one-call dispatch and no retry.
`tests/test_inference_containment_audit.py` (4) classifies every local/cloud call site and
fails if a new unclassified site appears; only the gateway mints `AdmissionBroker` tokens.

**Residual containment (GC-08).** The audit classifies these as legacy/unqualified:
`living.OllamaMentor`, `code_agent`, `code_critic`, `train`, `osiris_repl`,
`runtime/demo`, `providers/unified`, `providers/registry`, `providers/__init__`;
`council.gateway_model_fn` is `GATEWAY_PENDING` for cloud egress. They are not claimed
governed. Closing them is the next authority boundary.

## ACT-18 - Qualification capability

`QualificationRunner` plans one `QUALIFICATION` token per prompt from the frozen
`MODEL_QUALIFICATION_V1.json`, sequentially, with bounded tokens/wall and the manifest
hash bound into each token. It rejects sensitive/non-synthetic prompts, cloud, downloads,
missing observations and missing manifest hashes. It returns per-task model identity,
telemetry, completion and `promotion=False`. It never downloads, calls cloud or promotes.

The deadlock is resolved by capability: `QUALIFICATION` requires installation + service,
`BENCHMARK` requires inference readiness, `OPERATIONAL` requires benchmarked evidence for
the task family. 15 gateway/runner tests, no live inference. `cloud_allowed=False` and
`SPEAK_BPB=2.0` unchanged.

## ACT-19 - Atomic fencing and lease activation

`lease_runtime.py` now adds `LeaseStore.fenced_mutation`: token validation and the
protected mutation run while holding the store lock, so a transfer/cancel/recovery cannot
interleave between them. `FencedFileWriter` uses it; `FencedArtifactPromotion` stages a
subprocess output and promotes it into the authoritative root only under the current token.
`_load` rejects corrupt JSON, duplicate lease ids and duplicate `(task_id, token)` values.
Tokens are recomputed from the persisted store, so a new store instance continues
monotonically after a restart.

`tests/test_lease_runtime.py` (24) covers duplicate/concurrent acquisition, stale token,
stale completion, heartbeat/expiry, cancellation race, silent/expired recovery, worker
restart takeover, child budget attenuation, atomic transfer-vs-write ordering, fenced
artifact promotion, corrupt state, monotonic restart, expired fenced mutation, lost lease
during a real kernel effect and stale pre-dispatch denial.

Task-graph activation remains a wrapper (`LeaseBoundTaskGraph`) and is not yet a versioned
task-receipt field. Historical receipt bytes are unchanged; activation/migration is GC-04.

## ACT-20 - Evidence closure

- **Manifest:** expanded from 23 to **59** files covering code, tests, fixtures, policy
  files, `pyproject.toml`, `intent_router.py`, `paste_digest.py`, `osiris/substrate.py` and
  the runtime dependencies. Reports, the manifest itself, its digest sidecar, generated
  evidence and pre-existing operator paths are excluded and documented.
- **Inventory:** `PHASE5_TEST_INVENTORY.txt` now holds **5,100** unique node IDs; the
  filename is historical. `tests/test_shard_union.py` verifies unique IDs, disjoint shard
  files and the count union.
- **Skips:** the final shards ran with `-rs`; every skip location and reason is in
  `artifacts/phase6-evidence/logs/`. The 42 skips are optional-dependency/platform gaps:
  cirq/qsim (3), qLDPC challenge checkout (16), editor Node/PGlite (13),
  `osiris_governance.alpha_beta_sync` (2), OLMo retrieval extras (2), console dir (1),
  genome ledger (1), governor tree (1), prompt_toolkit (1), opentelemetry-sdk (1),
  `osiris_interactive` absent (1). No acceptance-gate test is skipped.
- **Incomplete invocation:** the earlier shard-07 attempt was cancelled at 1,700 s after a
  server restart; it is recorded as incomplete, not a pass. Phase 6 pre-split shard-07.
- **Durable evidence:** `artifacts/phase6-evidence/` (25 files, ~1.5 MiB) holds the report
  versions and diff, the feature inverse patch, the endpoint migration patch, both source
  manifests, the inventory, the shard plan, all shard logs including the two post-fix
  reruns, the incomplete-invocation record and the Phase 6 change patch. `EVIDENCE.sha256`
  pins every file.
- **Rollback corrected:** tracked modifications use `git restore -- <paths>`; untracked
  additions use `rm -f` after a `git status --short` and digest check. `git rm` is only for
  tracked files; `git clean` is not used. The feature inverse applies only to a clean
  `31e8c1cf` worktree.

## ACT-21 - Endpoint reconciliation

`ENDPOINT_REGISTRY_V1.json` revision 2 records the candidate `127.0.0.1:8766` desktop IDE
API. `ENDPOINT_8766_MIGRATION.patch` changes `ide_api.py` and both `quantum-ide` defaults
together; `patch -p1 --dry-run` passes. The live defaults remain 8765; no listener was
opened. 8765 stays reserved for Alpha IME, 8788 capsule, 8790 mobile worker, 11434 Ollama.

## ACT-22 - Local model qualification

**BLOCKED.** No live-inference grant is recorded. The manifest is prepared; installed
tags/digests remain null. No Ollama endpoint was contacted, no model was downloaded, no
cloud call or promotion occurred.

## ACT-23 - Node Alpha commissioning

**BLOCKED for device work.** Offline evidence: `osiris-edge-bridge/tools/test_jvm.sh`
passed **80 checks** (identity, Ed25519 attestation/canonical form, model choice, JCS
vectors, tamper detection). The keyboard manifest still has no `INTERNET`; no APK, ADB or
device action was performed. Device verification is GC-05.

## ACT-24 - Web Control Plane

Local tests only:

- `quantum-ide` `corepack pnpm test`: **451 passed, 0 failed, 0 skipped** (4.4 s).
- `corepack pnpm test:worker`: **10 tests OK** (receipt provenance/conformance).
- `corepack pnpm test:planner`: **27 tests OK**.
- No browser run, deployment, public listener or hosted-loopback assumption. Browser
  integration and deployment remain GC-06.

## ACT-25 - Independent acceptance

Final inventory **5,100** tests / 335 files. Nine invocations, all under 1,800 s; zero
failures. The union equals the inventory.

| Invocation | Passed | Skipped | Duration |
| :--- | ---: | ---: | ---: |
| shard-01 | 635 | 3 | 97.83 s |
| shard-02 | 623 | 15 | 378.80 s |
| shard-03 | 636 | 2 | 124.61 s |
| shard-04 | 637 | 1 | 48.26 s |
| shard-05 | 636 | 1 | 56.53 s |
| shard-06 | 636 | 1 | 34.61 s |
| shard-07a | 524 | 1 | 24.24 s |
| shard-07b | 108 | 4 | 28.92 s |
| shard-08 | 623 | 14 | 61.82 s |
| **total** | **5,058** | **42** | **855.62 s** |

The only post-freeze code change was the `List`/`Tuple` import fix; shard-07a and 07b were
rerun after it with identical counts (524/1 and 108/4) and are in the evidence logs. The
other shards were not rerun because the fix adds no code path; that limitation is stated
rather than hidden.

Focused governance/authority run: **204 passed, 0 skipped** (gateway, audit, lease,
dispatch, eligibility, endpoint, mobile, web, receipts, worker, intake). TypeScript/JVM
evidence is separate and not counted in the 5,100 Python tests.

This is producer evidence, not an independent audit: the reviewer has not reproduced it.
The milestone is not promoted on aggregate counts; the gate cards below remain.

## Rollback

- Tracked modifications: `git restore -- <exact paths>`.
- Untracked additions: `git status --short`, confirm feature ownership and digest, then
  `rm -f <exact paths>`. `git rm` only for tracked files; no `git clean`.
- Full Phase 6 diff: `artifacts/phase6-evidence/patches/PHASE6_CHANGES.patch` (26 files,
  162,728 bytes; dry-run passed against a clean `31e8c1cf` archive).
- Feature removal: `INVERSE_FEATURE.patch` against a clean `31e8c1cf` worktree.

## Remaining Gate Cards

**GC-01 Skip-reason review.** The 42 skips and reasons are captured; operator reviews
whether any hides a gate. No acceptance-gate test is skipped.

**GC-02 Port 8766.** Approve the coordinated defaults and prove a loopback bind; no
listener before approval.

**GC-03 Live qualification.** Record a live-inference grant; run the frozen manifest with
one heavyweight job; fill tags/digests and telemetry; no downloads/cloud/promotion.

**GC-04 Task-graph lease activation.** Approve versioned lease fields/receipts, migrate,
and keep the historical preimage hash unchanged.

**GC-05 Device.** Pinned APK install with signer match, authenticated bridge, replay and
secure-field denial on Node Alpha.

**GC-06 Web.** Browser-to-API-to-receipt tests and artifact-bound deployment authorization.

**GC-07 Any commit/push/PR/deploy.** Operator only.

**GC-08 Universal provider containment.** Move the remaining legacy local callers and
`council.gateway_model_fn` behind the admission gateway, or formally classify them as
non-governed tools with separate authority.

**GC-09 Independent acceptance.** A reviewer other than the producer recollects the
inventory, reruns the shards and signs the milestone.
