# Tactical retrofit continuation: ACT-01 to ACT-08 (2026-12-12)

- Handover base: `5b20b122f16a5b6c25b8860d1f1378b3cef9afe8` on branch `fix/acp-security-hardening`.
- Current HEAD: `31e8c1cf6eedd3a8c658fedb4bd0711210e2a020` (`vs`), an external commit made
  during this session (see "External commit observed"). No agent git write created it.
- Node / substrate: Node Beta, WSL2 Ubuntu x86_64; Python 3.14.4 in `~/.venvs/osiris`.
- Status: the Phase 1 slice is verified; ACT-02, ACT-04, ACT-05, ACT-06 and the ACT-07
  contracts are implemented and tested offline. Mobile device work, live model probes,
  listener changes, deployment and every git remote action remain blocked.
- Evidence rule: `VERIFIED` means produced by a command in this session. Everything else
  is `CLAIMED` or `BLOCKED`.

## Status summary

| Act | Status | Evidence |
| :--- | :--- | :--- |
| ACT-01 preserve and verify Phase 1 | VERIFIED | 29/29 tests reproduced in an isolated candidate; rollback corrected |
| ACT-02 kernel bypass remediation | VERIFIED | `run_and_record` routes through `exec_kernel.run`; 10 kernel tests |
| ACT-03 endpoint ownership | VERIFIED (read-only) | `ss` probe + `ENDPOINT_REGISTRY_V1.json`; conflict classified |
| ACT-04 offline model eligibility | VERIFIED | `osiris.model-eligibility/v1`; 18 tests; no Ollama call |
| ACT-05 distributed lease preparation | VERIFIED (prepared) | `osiris.subagent-lease/v1`; 16 tests + compatibility vectors; not activated |
| ACT-06 Core renderer | VERIFIED in candidate | stage-only `/epic` in the candidate only; 8 stage tests pass in main, 32 candidate tests pass |
| ACT-07 mobile and web contracts | VERIFIED (fixtures) | 17 contract tests; no APK, no device, no listener |
| ACT-08 regression and evidence | VERIFIED | 5,030 collected; 4,988 passed, 42 skipped, 0 failed in 8 shards |

## External commit observed

At `2026-12-12T09:51:24-05:00`, HEAD moved from `5b20b122` to
`31e8c1cf6eedd3a8c658fedb4bd0711210e2a020` with subject `vs`, author/committer
`Devin Phillip Davis <quantumosiris@yahoo.com>`. The commit is **unsigned** (`git show
--show-signature` reports `N`), has one parent (`5b20b122`), deletes no path, and was
made by a direct `commit` on `fix/acp-security-hardening` (reflog), not a merge or rebase.
It contains 45 files: the pre-existing operator changes (ACP hardening, `/browse`,
runtime reconciliation) plus this retrofit's modules, tests, fixtures and documents. It
does **not** contain the stage-only `/epic` REPL hook; that hook exists only in the
candidate workspace and in the candidate patches.

No agent command in this session ran `git add`, `commit`, `push`, `reset` or any other git
write. Author metadata is not treated as authorization; the commit is recorded as an
external operator change and is **not** reset, reverted or amended. Consequences:

- the Phase 1 and continuation files are now tracked, so `git restore` is the revert tool
  and `rm -f` alone no longer removes them from history;
- the two documents have uncommitted edits made after the commit;
- the full shard run finished before the commit and no code file was edited after it, so
  the commit captured the tested content; the commit itself changes no file byte.

## ACT-01 - Preserve and verify Phase 1

The handover was treated as `AUDIT-REPORTED`. Recomputed digests at continuation start:

| Artifact | Reported | Recomputed | Result |
| :--- | :--- | :--- | :--- |
| `osiris_cli/engineering_intake.py` | `0a3ced4b...` | `0a3ced4b1f40c008f08d063fa6ac146923570272bc7d418b95300df64b418fee` | MATCH |
| `tests/test_engineering_intake.py` | `5da3ae33...` | `5da3ae33e245f69a31df0297a8cf20ed4bddccb8c0ca96c28e4a2fe0e7d38a0b` | MATCH |
| `docs/architecture/TACTICAL_RETROFIT_2026-12-12.md` | `a291853e...` | `2bad56f6b994dc70889569d9cf2ffaf5570944eae67e72c3a7a00802047294fd` | **MISMATCH** |

The report digest did not match at continuation start; the code and test artifacts matched.
The cause of the document mismatch is not established here. Base revision `5b20b122` and
branch `fix/acp-security-hardening` were confirmed with `git rev-parse`. The 12 modified
and 6 untracked pre-existing operator paths were left untouched.

**Isolated candidate workspace** `/tmp/osiris-candidate-act01`:

- A regenerated `MANIFEST.sha256` (1,126 entries) and `PATCHES.sha256`, plus `BASE.txt` and
  `PREEXISTING_DIRTY.txt`.
- Unified patches `PATCHES/0001`-`0003` for the Phase 1 module, tests and report.
- `pytest -q -p no:cacheprovider tests/test_engineering_intake.py` in the candidate:
  **29 passed** (0.26 s), same count as the main tree.

**Rollback corrected.** The original report said `git restore --` would discard untracked
files. It cannot. At continuation start, before the external commit, the corrected
procedure was an explicit `rm -f` of the three untracked paths after a `git status --short
-- <paths>` confirmation. The files are now tracked in `31e8c1cf`; the current rollback is
in the Rollback section below.

**Serialization / preservation inspection:** the raw request is stored verbatim;
fenced source is copied by offset and hashed per block; `normalized_intent` strips source
placeholders; digests use `exec_kernel.canon` (RFC 8785, floats rejected); `from_dict`
recomputes `plan_digest`/`epic_digest` and refuses unknown fields or a granted-authority
source block.

## ACT-02 - Execution-kernel bypass remediated

`WorkPackageRegistry.run_and_record` no longer calls `subprocess.run`. It now calls
`osiris_cli.exec_kernel.run` with a `CommandRequest`, the registry's `ExecJournal` and an
artifact root. The kernel performs classification, scrubbed-environment construction,
containment probing, grant mint/verify, the substrate time limit, artifact capture and the
exec-journal receipt. Mapping:

| Kernel decision | Work-package status |
| :--- | :--- |
| `ALLOW` / `ASK_APPROVED`, exit 0 | `PASSED` |
| `ALLOW` / `ASK_APPROVED`, non-zero | `FAILED` |
| `DENY` / `ASK_DECLINED` | `DENIED` (no exit code; not retryable) |
| `TIMEOUT` | `TIMED_OUT` |
| `ERROR` | `ERROR` |
| lease refusal | `LEASE_DENIED` |

`origin="model"` is the default. An ASK command needs an explicit `confirm` callback; a
model-origin DENY cannot be confirmed. `env` overrides are refused (the kernel uses the
scrubbed inherited environment). `effective_timeout_s` records the substrate cap. The
receipt now carries `origin`, `effective_timeout_s`, `kernel.decision`, `kernel.receipt_id`,
`kernel.grant_id`, `kernel.reasons`, `kernel.containment_level`, artifact and combined
digests.

`_git` remains a read-only observation probe (`git rev-parse`, `merge-base`, `status`), not
an execution path for work; it is documented as such. The denial tests cover:

- unauthorized inline interpreter (`python -c`), shell (`sh -c`);
- invalid cwd and traversal outside the declared root;
- environment override, real timeout, expired kernel grant;
- a denied operation is not retryable;
- one journal receipt and one artifact for a successful effect;
- the substrate timeout cap (`interactive_timeout_s()`).

SYS-025 is not claimed from AST/payload-gate alone: the kernel tests exercise the runtime
denial paths, and the full suite includes `test_exec_kernel.py` and
`test_checkpoint2_security_hardening.py`.

## ACT-03 - Endpoint ownership reconciled

Live probe (`ss -ltnp`) on Node Beta:

```text
LISTEN 127.0.0.1:8790   (mobile_cli_worker; DEFAULT_PORT = 8790)
LISTEN 127.0.0.1:8788   (capsule handler; execution_capsule default 8788)
LISTEN 127.0.0.1:11434  (Ollama)
no 8765 listener in the Node Beta namespace
```

Ports 8080 and 8420 belong to the handset/Termux namespaces and were not probed; they are
recorded as `declared`, not `observed`. The 8765 conflict is therefore about a desktop
default and a policy reservation, not a listener visible from WSL.

Classification of the reported 8765 conflict: **documentation + policy + latent listener
collision**, not a current collision. `osiris_cli/ide_api.py` and
`quantum-ide/lib/osiris/{capabilities,worker-client}.ts` default to 8765, the port the seam
policy reserves for the handset IME. No 8765 listener exists on Node Beta now. It becomes a
real collision if `ide_api` starts on 8765 or an ADB reverse maps 8765 into the beta
loopback.

`docs/architecture/ENDPOINT_REGISTRY_V1.json` records service identity, repo, substrate,
namespace, host, port, protocol, authentication, bind policy, state (`declared` vs
`observed-listening`) and evidence. `tests/test_endpoint_registry.py` enforces loopback-only
hosts, unique `(namespace, port)` pairs, the reserved IME port, the open conflict and the
keyboard module's absent `INTERNET` permission. No listener was opened or migrated.

## ACT-04 - Offline model eligibility

`osiris_cli/orchestration/model_eligibility.py` adds `osiris.model-eligibility/v1` without
a second router. `model_router.route(..., eligibility=..., task_family=...)` skips an
ineligible local candidate before calling it and records `INELIGIBLE` with the evaluator's
outcome; `evidence_router.filter_ranked_by_eligibility` filters its ranked list without
reordering. Both hooks are opt-in; existing route behaviour is unchanged when they are not
supplied.

Independent observations: `installation`, `service`, `inference`, `benchmark`, `promotion`.
Every observation carries model, digest, observation time, evidence SHA-256 and source.
Benchmark eligibility is bound to model digest, task family, evaluator revision, task
manifest SHA-256, runner SHA-256 and sample count (minimum 3, matching protege's task
floor); the verdict is `PASS`, `FAIL` or `INCONCLUSIVE`, so no numeric threshold is
invented. Promotion requires a non-agent principal, a grant id and an unexpired window.

Outcomes: `ELIGIBLE`, `UNKNOWN`, `STALE`, `INELIGIBLE`, `INSUFFICIENT_EVIDENCE`, and
`NO_ELIGIBLE_MODEL` from `select_model`. `cloud_allowed=False` and the preregistered NCLM
speaking threshold are untouched. No Ollama call, model download or promotion occurred.

## ACT-05 - Distributed lease preparation

`osiris_cli/orchestration/lease_contract.py` adds `osiris.subagent-lease/v1` with task,
worker and agent identity; node/substrate; source revision and policy digest; grant and
intent digests; a monotonic fencing token and parent token; issue/heartbeat/expiry; spawn,
memory, output and wall budgets; an absolute isolated worktree; cancellation; and
reconciliation fields.

Rules enforced by the contract (not yet activated in the task graph):

- `write_with_token` refuses a stale token at the boundary, and refuses a non-ACTIVE,
  cancelled or expired lease.
- `transfer` requires exactly the next token; the old token is fenced out.
- `on_lease_loss(effects_uncertain=True)` enters `UNKNOWN` or `RECONCILING`, never `FAILED`.
- `reconcile` requires a 64-hex evidence digest; only then may it end
  `RECONCILED_VERIFIED` / `RECONCILED_FAILED` / `CANCELLED`.
- `migrate_v0_to_v1` produces an `UNKNOWN` lease that cannot write until reconciled.

`tests/fixtures/subagent_lease/v1_vectors.json` holds one valid v1 record, four invalid
vectors and one v0 record; `tests/test_lease_contract.py` runs all 16 cases. The task-graph
receipt schema was not changed. Historical receipt preimages are frozen by a golden SHA-256
in `tests/test_receipt_compatibility.py`:
`ce186f90e8844959223862dbe6ad6f00f03c438ec3b4c20a9465a6872f8e714c`.

## ACT-06 - Core renderer, stage-only

`osiris_cli/orchestration/intake_stage.py` renders `osiris.intake-stage/v1`: epic, stories,
acceptance criteria, action cards, authorization display state, routes, blockers and a fixed
next action. It records `executes=false`, `dispatch="none"`, `kernel_calls=0` and
`cloud_allowed=false`. `handle_repl_epic` compiles, stages and renders; it never executes.

The REPL hook was authored only in the isolated candidate workspace
`/tmp/osiris-candidate-act01`, because `osiris_cli/osiris_repl.py` and
`osiris_cli/command_registry.py` already carry uncommitted operator changes. The external
commit `31e8c1cf` does **not** contain `/epic`; the main tree has the stage module and its
8 tests, but no `/epic` command. This agent did not apply the hook to main and did not run
the commit. Candidate patches remain the review artifact:

- `PATCHES/0004-command-registry-epic.patch`
- `PATCHES/0005-osiris-repl-epic.patch`
- `PATCHES/0006-commands-md-epic.patch`
- `PATCHES/0007-intake-stage.patch`
- `PATCHES/0008-intake-stage-tests.patch`

Candidate result: `tests/test_command_registry.py` plus `tests/test_intake_stage.py`
= **32 passed** (3.08 s), including the registry/handler consistency checks and the
regenerated `COMMANDS.md`. The main tree's `/epic` is not wired; that is the operator's
merge decision.

## ACT-07 - Mobile and web contracts prepared

Mobile (`osiris_cli/orchestration/edge_ipc_contract.py`):

- Ed25519 over the exact message `timestamp + "." + body`, 64-byte signature, 300 s drift,
  one accepted use per `(timestamp, body_sha256)`; error codes mirror
  `Ed25519Verifier.kt` (`TIMESTAMP_DRIFT_EXCEEDED`, `NO_ENROLLED_KEYS`, `REPLAY_DETECTED`,
  etc.).
- `filter_capture` returns no captured text; a secure field yields
  `captured=False`, `text_sha256=None`. Ordinary fields return only a SHA-256.
- `tests/fixtures/edge_ipc/v1_vectors.json` has a static signed vector (test seed only) and
  secure-field metadata. 9 tests pass.
- The keyboard module manifest still has no `INTERNET` permission; the separate `app`
  module does request it. No APK was installed and no ADB command was run.

Web (`osiris_cli/orchestration/mission_contract.py`):

- `osiris.mission-action/v1` mirrors the existing mission actions. Every action is
  stage-only; `dispatch.execute` is `OPERATOR_ONLY`; receipt-bound actions return
  `STAGE_ONLY_UNVERIFIED` without a known receipt and `OFFLINE_UNAVAILABLE` when the
  service is unreachable; a missing tenant returns `TENANT_REQUIRED`.
- `tests/fixtures/web_mission/stage_only_vectors.json` and 8 tests pass.
- The TypeScript mission store remains authoritative; this is a Python-side conformance
  fixture for the worker/tests, not a replacement UI.

## ACT-08 - Regression and evidence

Inventory: `pytest --collect-only -qq tests/` collected **5,030 tests in 327 files**
(exit 0, 2.65 s). `docs/architecture/TEST_SHARD_PLAN.json` partitions the files into eight
nonoverlapping shards (628-629 tests each). All eight ran, each under the 1,800 s horizon:

| Shard | Passed | Skipped | Duration |
| :--- | ---: | ---: | ---: |
| shard-01 | 627 | 2 | 24.00 s |
| shard-02 | 625 | 4 | 299.14 s |
| shard-03 | 629 | 0 | 266.18 s |
| shard-04 | 625 | 4 | 35.58 s |
| shard-05 | 614 | 15 | 88.69 s |
| shard-06 | 628 | 1 | 63.36 s |
| shard-07 | 626 | 2 | 109.98 s |
| shard-08 | 614 | 14 | 51.57 s |
| **total** | **4,988** | **42** | **938.50 s** |

Zero failures. The union equals the collected total. Additional compatibility checks:
receipt preimage golden hash, RFC 8785 equality and float rejection, chain tamper
detection, malformed-grant refusal, lease recovery/migration, kernel denial and
governance-module purity (`tests/test_receipt_compatibility.py`,
`tests/test_lease_contract.py`, `tests/test_work_packages_kernel.py`).

## Files and digests

New modules / fixtures / docs:

```text
aef7be0ceb345a667ee23a3235cd56aacd5e4b68d1af0c67d7fe36aeb28eb41b  osiris_cli/orchestration/model_eligibility.py
6038e985a70049718e54e030d327e5d7f7d4043c66aa7af12ea730b21546e717  osiris_cli/orchestration/lease_contract.py
a9af8c7fbc65e2a10accae0238943e62ea9d9362d5b69edda27480c8183eab17  osiris_cli/orchestration/intake_stage.py
c420ad378ee58f1138c80d5057a841bcbef4e7537865e6dbc2734a5cf992c29f  osiris_cli/orchestration/edge_ipc_contract.py
d80a9a80f9588618c0a86e30ad15405ff78cb23437e6a12f705a24dafe14ae37  osiris_cli/orchestration/mission_contract.py
3f94c61b6b2a63da743e8ab6916df84e1065ad52869c5d35bb957cfa6449b92b  tests/test_model_eligibility.py
921a6b5e82433085658f976509f07e25fc776ce6aae99f87ca974db09b7061c6  tests/test_lease_contract.py
71316dc491d58b99d1d33c6eb64d43b1d1bff991eae0aa644043b0e6d38c7b91  tests/test_intake_stage.py
d45eee0bc54dd30ced8b9d2ff8e76e2e3f62a2455db291877d993722aa0069f6  tests/test_edge_ipc_contract.py
52e22f3d72458aabda51801c1d16d6ba3f41218eb5d994e40e63d417afa8ac5b  tests/test_mission_contract.py
5bed8ced3500f5f14605761e63b75715d7adac64c59507ccfb91c8ac3bd4fe85  tests/test_work_packages_kernel.py
1ddff1204ebc2c8d6a9dac6d3de8cfdafddb8d4e4f53a25253d3f2f4de982e5e  tests/test_receipt_compatibility.py
c306d7a9c7f7de2b86fc98069ffb5dd7eb08028b089d58913c00e9f46dcc2951  tests/test_endpoint_registry.py
db1e5077e25f9d79b392e8ea4cb64b97170a1efbf05b0b77a2ae5364b1bd150e  tests/fixtures/subagent_lease/v1_vectors.json
feed3eb6a4b281cb4d8853fb600c0994fe96ec848449eab93067b35b676db7cd  tests/fixtures/edge_ipc/v1_vectors.json
f34f4e840ee3eac2d6f6aa27040e8d31947821284a2f9fe2f004b369af2e4f57  tests/fixtures/web_mission/stage_only_vectors.json
83800287a37f4f6601b2c1727627c5c963449d0db3251cde27ecb37f6e23bc74  docs/architecture/ENDPOINT_REGISTRY_V1.json
ad8cd2848de8e0cfd4afe35fb57bc4d3a67fb2978797231dd957c56e6ea1208f  docs/architecture/TEST_SHARD_PLAN.json
```

Modified: `osiris_cli/work_packages.py`
(`8e7f36d08880c39275c197bb2486df2a0b9e1bc73cc86f48a4cfb1caf36bde48`),
`osiris_cli/evidence_router.py`
(`31c9332e0b87ade3d0625295ae5b5f797e838d5bbbb217d0c315b6725c08613e`),
`osiris_cli/orchestration/model_router.py`
(`9a19550143926cd5a484fcc0d79aa4761bed721d425c13feb4c271d838f3910e`),
`tests/test_work_packages.py`, `tests/test_work_packages_durable.py`,
`tests/test_repl_capabilities.py`, and the Phase 1 report's rollback/regression sections.

## Rollback

The retrofit files are tracked in the external commit `31e8c1cf`; the two documents have
uncommitted edits after it. No agent commit, push, deploy, install or canonical-ledger write
occurred. Rollback is therefore a reviewed git operation, not an `rm -f` of untracked files:

```bash
git -C ~/src/quantum-osiris/osiris-cli status --short
git -C ~/src/quantum-osiris/osiris-cli diff -- docs/architecture/TACTICAL_RETROFIT_2026-12-12.md
# revert later edits to the committed version (tracked files):
git -C ~/src/quantum-osiris/osiris-cli restore --source=31e8c1cf -- \
  osiris_cli/work_packages.py osiris_cli/evidence_router.py \
  osiris_cli/orchestration/model_router.py osiris_cli/orchestration/model_eligibility.py \
  osiris_cli/orchestration/lease_contract.py osiris_cli/orchestration/intake_stage.py \
  osiris_cli/orchestration/edge_ipc_contract.py osiris_cli/orchestration/mission_contract.py \
  tests/test_work_packages.py tests/test_work_packages_durable.py \
  tests/test_repl_capabilities.py tests/test_model_eligibility.py tests/test_lease_contract.py \
  tests/test_intake_stage.py tests/test_edge_ipc_contract.py tests/test_mission_contract.py \
  tests/test_work_packages_kernel.py tests/test_receipt_compatibility.py \
  tests/test_endpoint_registry.py
```

To remove the feature entirely, the operator uses `git rm` on the listed paths and commits
that removal; this report does not run it. The candidate workspace is disposable:
`rm -rf /tmp/osiris-candidate-act01`.

## Unresolved blockers and Gate Cards

**GC-01 - Attended full-suite rerun after any further change**
Action: run the eight shards from `TEST_SHARD_PLAN.json` again.
Scope: `osiris-cli/tests/`; no network, no model.
Evidence required: per-shard passed/skipped/failed and duration; union equals collected.
Approval: operator schedules the run.
Denied: committing on a single shard.

**GC-02 - Resolve the 8765 desktop default**
Action: choose an operator-approved desktop port for `ide_api` and both `quantum-ide`
defaults; update the endpoint registry.
Scope: `osiris_cli/ide_api.py`, `quantum-ide/lib/osiris/{capabilities,worker-client}.ts`,
`ENDPOINT_REGISTRY_V1.json`.
Evidence required: `ss` shows no listener on the reserved IME port; a loopback bind test.
Approval: operator port decision. Denied: starting `ide_api` on 8765 or ADB-forwarding it.

**GC-03 - Live Ollama eligibility probe**
Action: run one bounded `/api/tags` + `/api/generate` probe and produce installation,
service and inference observations for named models.
Scope: `127.0.0.1:11434` only; no downloads; one model resident.
Evidence required: model tag/digest, probe prompt, response model id, timing, resource
sample. Approval: operator grants the probe window. Denied: cloud fallback or promotion.

**GC-04 - Activate the lease record in the task graph**
Action: add the v1 lease fields to the task-graph record and receipt, with a migration.
Scope: `osiris_cli/task_graph.py`, `task_receipts.py`, new tests.
Evidence required: compatibility vectors, historical preimage golden hash unchanged,
lease-loss -> UNKNOWN/RECONCILING, fencing refusal at the boundary.
Approval: operator approves the schema change. Denied: rewriting historical receipts.

**GC-05 - Device / NEXUS IME verification**
Action: install the no-INTERNET keyboard APK with `install -r`, exercise the authenticated
bridge and the secure-field denial on the handset.
Scope: Node Alpha, pinned ADB serial, signed APK matching the recorded pin.
Evidence required: signer match, manifest permissions, bridge auth tag, replay rejection,
secure-field capture returning no text. Approval: operator install grant.
Denied: uninstall/`pm clear`, `adb tcpip`, port 5555, a public listener.

**GC-06 - Web mission-control integration and deployment**
Action: wire the stage-only mission actions into the existing page and deploy only after
review.
Scope: `quantum-ide`; stage_only, tenant isolation, honest offline states.
Evidence required: unit tests, receipt-known vs unknown, offline state, no worker URL in
the browser. Approval: operator merge and deploy grant.
Denied: a hosted origin reaching Node Beta loopback or a public worker listener.

**GC-07 - Any commit, push, PR, merge or release**
Action: review the diff and commit in the operator's own shell. No agent action.
Scope: the files above. Evidence required: `git diff --check`, the shard results.
Approval: operator. Denied: agent-run git remote operations.

**Execution class:** `CLASSICAL_SIMULATOR` / no hardware. Zero model inference, zero QPU,
zero external spend, zero downloads. All work was local and reversible.
