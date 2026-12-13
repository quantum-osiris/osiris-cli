# Tactical retrofit: verified inventory, integration map and Phase 1 slice

- Date: 2026-12-12
- Scope: deterministic intake compiler in `osiris-cli`; proposals for model routing,
  bounded subagents and cross-surface integration.
- Status legend: `EXISTING` (implemented and exercised by a test here), `PARTIAL`
  (implemented with a named gap), `PROPOSED` (schema and rules in this document, no code
  merged), `BLOCKED` (needs operator authority, a device, a credential or a network).
- Evidence rule: a claim is `VERIFIED` only from output produced on the executor below.
  A path or symbol named without a test is `AUDIT-REPORTED`. Nothing here marks a value
  `verified` in a ledger, promotes a staged record or changes a threshold.

## 1. Executor and revision

| Item | Value |
| :--- | :--- |
| Node | Node Beta, WSL2 Ubuntu, x86_64 |
| Interpreter | `/home/osiris/.venvs/osiris/bin/python`, Python 3.14.4 |
| pytest | 9.2.0 |
| `rfc8785` | 0.1.4 |
| `dnalang` | 0.4.0 |
| `osiris-cli` branch / HEAD | `fix/acp-security-hardening` / `5b20b122f16a5b6c25b8860d1f1378b3cef9afe8` |
| Dirty paths before this work | 12 modified and 6 untracked files, all pre-existing (ACP hardening, console, runtime reconciliation). None of them was edited here. |

Repository HEADs read with `git -C <repo> rev-parse`:

| Repository | Branch | HEAD |
| :--- | :--- | :--- |
| `osiris-cli` | `fix/acp-security-hardening` | `5b20b122` |
| `osiris-governance` | `main` | `9141245` |
| `dnalang-core` | `main` | `8e8b3e6` |
| `organism_sim` | `main` | `3444495` |
| `bridge` | `main` | `9eb62be` |
| `osiris-qec` | `main` | `d180eed` |
| `quantum-ide` | `main` | `dd6f040` |
| `quantum-osiris-portfolio` | `fix/portfolio-ts-checks-and-framing-headers` | `4319c28` |
| `osiris-edge-bridge` | `main` | `6e42967` |
| `osiris-android` | `main` | `bd56520` |

## 2. Verified inventory (read-only)

### 2.1 Runtime and governance seams

| Capability | Where it lives | Status |
| :--- | :--- | :--- |
| Intent class and advisory risk from operator words, no model | `intent_router.classify`, `intent_router.assess` (repo-root `intent_router.py`) | EXISTING |
| Per-task budget, permissions and stop states | `osiris_cli/task_context.py`: `new_context`, `BudgetMeter`, `Stop` | EXISTING |
| Command normalization, tiers and decisions | `osiris_cli/exec_policy.py`: `classify`, `CommandRequest`, `scrubbed_env` | EXISTING |
| Governed effectful execution path (grants, containment, journal, artifacts) | `osiris_cli/exec_kernel.py`: `run`, `mint_grant`, `verify_grant`, `ExecJournal` | EXISTING (task-graph path; `work_packages` bypass noted in 2.3) |
| DAG state machine, action digests, approvals, cancellation | `osiris_cli/task_graph.py`: `TaskGraphEngine`, `TRANSITIONS` | EXISTING |
| Append-only transition receipts and chain verification | `osiris_cli/task_receipts.py`: `TaskReceiptLedger`, `build_transition_body` | EXISTING |
| Independent verifier in a separate process | `osiris_cli/task_verifier.py`: `run_separate_verifier` | EXISTING |
| Owner-signed grants | `osiris_cli/grants.py`: `parse_grant`, `verify_signature`, authorization ledger | EXISTING |
| Claims firewall | `osiris_cli/claims.py` | EXISTING |
| AST / placeholder firewall | `osiris_cli/payload_gate.py`, `osiris_cli/orchestration/ast_firewall.py` | EXISTING |
| Model route by role, local first, cloud only with a flag | `osiris_cli/orchestration/model_router.py`: `route`, `RouteUnavailable` | EXISTING |
| Skill route with sealed decision | `osiris_cli/skill_router.py`, `osiris_cli/providers/unified.py` | EXISTING |
| Evidence-weighted model ranking | `osiris_cli/evidence_router.py`: `rank_models`, `select_for_role` | EXISTING |
| Resource leases (flock, pid liveness, expiry) | `osiris_cli/research_ops.py`: `ResourceLeaseManager` | PARTIAL (not bound to task-graph nodes) |
| Durable work packages, claims, dependency ordering, bounded retries | `osiris_cli/work_packages.py` | PARTIAL (requires an existing worktree) |
| Runtime middleware and governance stack | `osiris_cli/runtime/_middleware.py`, `_governance.py` | EXISTING |
| ACP bridge and hardening | `osiris_cli/acp/*` | EXISTING (dirty in this checkout) |

### 2.2 Ledgers and receipts (append-only, existing)

- `~/.osiris/living/exchanges.jsonl` (`osiris_cli/living.py`, `verify_chain`).
- `~/.osiris/tasks/task_runs.jsonl` (`osiris_cli/task_context.py`).
- `~/.osiris/task_receipts.jsonl` (`osiris_cli/task_receipts.py`).
- `~/.osiris/exec_journal.jsonl` and artifacts (`osiris_cli/exec_kernel.py`).
- `~/.osiris/bench/results.ledger.jsonl` (`osiris_bench.py`, `protege.py`).
- `~/.osiris/authorization_ledger.jsonl` (`osiris_cli/grants.py`).
- `~/.osiris/genome_ledger.jsonl` (`genome_ledger.py`, `dnalang-core`).

No parallel store was added. The Phase 1 compiler writes no ledger at all.

### 2.3 What is absent (verified by search, not assumed)

- No lease, fencing token or heartbeat field in `osiris_cli/task_graph.py`; an `EXECUTING`
  node has no crash-recovery transition.
- No subagent spawn cap in the task graph; `orchestration_departments.py` describes
  departments and handoff receipts but is not the authoritative task graph.
- No task-specific model eligibility ladder that separates installation, service
  availability, inference readiness, benchmarked competence and promotion.
- `work_packages.run_and_record` executes `argv` with `subprocess.run` directly
  (`osiris_cli/work_packages.py:228`); it is not routed through `exec_kernel.run` today.
- `osiris_cli/ide_api.py` and `quantum-ide/lib/osiris/capabilities.ts` both default to
  port `8765`, while the retrofit seam policy reserves `8765` for the on-device Android
  IME and names `8788` for the desktop capsule handler. This is an unresolved conflict,
  not a fact I changed. See section 8.

## 3. Capability matrix against the objective

| Objective | Status | Evidence or gap |
| :--- | :--- | :--- |
| Preserve raw input and literal source | EXISTING (new Phase 1) | `SourceBlock.text` copied by offset; SHA-256 per block; test `test_preserves_raw_request_and_literal_source_byte_for_byte` |
| Normalize natural-language intent separately | EXISTING (new Phase 1) | `Epic.intent_text` / `Epic.normalized_intent`; `intent_router.assess` reads only prose |
| Typed epic, bounded stories, acceptance criteria | EXISTING (new Phase 1) | `Epic`, `Story`, `AcceptanceCriterion`; story bound 2..8 |
| Deterministic action cards | EXISTING (new Phase 1) | `ActionCard`; `exec_policy.classify`; RFC 8785 digests |
| Untrusted retrieval and model output | EXISTING (new Phase 1) | `SourceBlock.authority`, `trusted_instructions=False`, `used_for_intent=False`; directive scan |
| Model eligibility ladder | PROPOSED | Section 6; no live Ollama probe was run |
| Task-specific benchmark routing | PARTIAL | `evidence_router.rank_models` ranks existing evidence; it does not gate promotion |
| Bounded subagents with leases and fencing | PROPOSED | Section 7; `ResourceLeaseManager` exists but is not node-bound |
| Isolated worktrees per subagent | PARTIAL | `work_packages` records a worktree but does not create one |
| Independent verification | EXISTING | `run_separate_verifier` |
| Adaptive CLI / action cards | PARTIAL | `render_text` and `main` in `osiris_cli.engineering_intake`; no REPL command yet |
| NEXUS IME engineering deck | BLOCKED | No device run in this session; IME APK is no-INTERNET by design |
| Web mission dashboard and receipt inspection | PARTIAL | `quantum-ide/app/api/mission`, `app/mission-control`, `lib/osiris/workbench.ts` exist |
| Authenticated local-worker exchange | PARTIAL | `verifyLocalRequest`, `checkLocalOrigin`; reverse tunnels are not authentication |

## 4. Integration map

```text
operator words + pasted source
        |
        v
osiris_cli.engineering_intake.compile_request      (pure; no model, no I/O write)
  raw_request ................ byte-for-byte, SHA-256
  intent_text / normalized_intent ... separate
  SourceBlock(authority=operator_source|retrieved|model_output, trusted=False)
  IntentSignal(intent_router.assess + domain/verb/path rules + mutating floor)
  Epic(stories, acceptance criteria, action cards, plan_digest, epic_digest)
        |
        |  (proposal only)
        v
TaskGraphEngine.create_graph  ---- exec_policy.classify per argv / path
        |                          |
        |                          +--> AWAITING_APPROVAL (human session, REQ-AUTH-5)
        v
exec_kernel.run  --grant-->  journal + artifact SHA-256
        |
        v
TaskReceiptLedger (append-only, hash chain)  -->  run_separate_verifier
        |
        v
operator review: apply, commit, push, deploy, install, QPU submit
```

Rules the map preserves:

1. A model never authorizes. `TaskGraphEngine.approve_node` refuses any agent origin.
2. Tier comes from `exec_policy.classify(argv)`, never from the title or the prompt.
3. Target rule: every effectful operation crosses `exec_kernel.run`. The task-graph path
   does; `work_packages.run_and_record` does not yet (section 2.3), so Phase 3 must not
   reuse it for effectful work until it is kernel-routed.
4. The receipt chain is the record; the epic is a plan, not a receipt.

## 5. Phase 1 implemented slice

Files added (uncommitted):

- `osiris_cli/engineering_intake.py` (schema `osiris.engineering-intake/1`).
- `tests/test_engineering_intake.py`.

Public surface:

- `compile_request(raw_request, *, template, retrieved, model_output, max_stories, workdir, classifier) -> Epic`
- `Epic.to_dict()` / `Epic.from_dict()` with digest recomputation and unknown-field refusal
- `render_text(epic, width=78)` ASCII card
- `main(argv)` for `python3 -m osiris_cli.engineering_intake --request ... [--json]`

Bounds and fail-closed rules:

| Bound | Value | Refusal code |
| :--- | :--- | :--- |
| Request bytes | 65,536 | `REQUEST_TOO_LARGE` |
| Source blocks | 32 | `TOO_MANY_BLOCKS` |
| Stories | 2..8 requested, 8 absolute | `BAD_STORY_BOUND`, `TOO_MANY_STORIES` |
| Cards per epic | 32 | `TOO_MANY_CARDS` |
| Unterminated fence | rejected | `UNTERMINATED_FENCE` |
| Unknown external field | rejected | `UNKNOWN_FIELD` |

Determinism: `plan_digest` covers the stable plan (objective, normalized intent, stories,
blockers, bounds) and excludes source bodies, so untrusted text cannot change the plan.
`epic_digest` covers the full record, including source bodies. `epic_id` is
`epic-<12 hex of plan_digest>`.

Mutating floor: if the verb taxonomy says the request mutates (`build`, `fix`, `refactor`,
`retrofit`, `remove`, `migrate`), the signal is raised to at least risk `MEDIUM` and cost
`workspace_write`, even when `intent_router.classify` would call the sentence a question.
The floor is recorded as `intake:mutating_verb_floor` in `matched_rules`.

Integration: `test_epic_cards_are_accepted_by_the_authoritative_task_graph` feeds the
cards to `TaskGraphEngine.create_graph`. The graph reclassifies every `argv`, derives
`AUTHORIZED` / `AWAITING_APPROVAL` / `BLOCKED` from the policy decision and verifies its
receipt chain. The epic proposes; the graph classifies.

## 6. Phase 2 proposal: model eligibility ladder

The existing `model_router.route` already refuses a missing model rather than substituting
one, keeps `cloud_allowed` explicit and records every attempt. What is missing is a
per-task, evidence-backed eligibility record. Proposed, not implemented:

```text
INSTALLED       /api/tags lists the exact tag + digest
SERVICE_UP      /api/tags answers within the timeout
INFERENCE_READY a bounded probe generation succeeds and reports the requested model
BENCHMARKED     a sealed bench row on the task family, with runner SHA-256 and N
PROMOTED        operator-signed promotion for that task family
```

Schema `osiris.model-eligibility/v1`:

| Field | Type | Rule |
| :--- | :--- | :--- |
| `model` | string | exact tag from `/api/tags`; no alias |
| `digest` | string | runtime digest, not a guess |
| `state` | enum | one of the five states above |
| `task_family` | string | fixed taxonomy, not free text |
| `evidence` | object | probe receipt hash, bench row hash, sample count |
| `runner_sha256` | string | comparability key |
| `promoted_by` | string or null | operator principal; never `model` |
| `promoted_at` | string or null | UTC |
| `expires_at` | string or null | promotion is bounded |

Rules:

- A missing model is `MODEL_UNAVAILABLE`; never download, never substitute.
- `cloud_allowed=False` is absolute; eligibility never turns a local miss into a cloud call.
- Held-out exchanges (`exchange_idx % 5 == 0`) are never used as bench material.
- Promotion thresholds (including `SYS-026` `SPEAK_BPB = 2.0`) are frozen; this ladder
  records eligibility, it does not change them.
- `INSTALLED` is not `BENCHMARKED`; a listening port is not inference readiness.

Integration points: `orchestration/model_router.route` (candidate filter),
`evidence_router.rank_models` (ranking evidence), `models_cli` (operator inspection).
Blocked here: no live Ollama call was made, so no state above `PROPOSED` is claimed.

## 7. Phase 3 proposal: bounded subagents

What exists: `TaskGraphEngine` (DAG, approvals, cancellation, receipts, verifier),
`exec_kernel` (the authoritative effect path for the task graph), `ResourceLeaseManager`
(flock, pid, expiry), `work_packages` (claims, dependency ordering, bounded retries,
interruption reconciliation), `node_router.route_task` (Alpha/Beta intent),
`run_separate_verifier`.

Gaps that block safe distribution:

1. `EXECUTING` has no timeout or heartbeat; a killed worker leaves a node stuck.
2. A lease is not bound to a graph node, so a second worker can start the same node.
3. No fencing token; a resumed worker can write after a newer one took over.
4. No spawn cap; `max_nodes` bounds the DAG, not the number of live workers.
5. `work_packages` requires a worktree but does not create one.
6. Cross-node transport has no mutual authentication; an `adb reverse` is reachability.
7. `work_packages.run_and_record` calls `subprocess.run` directly (`work_packages.py:228`);
   it is not kernel-routed, so it cannot carry a fencing token or a kernel grant yet.

Proposed `osiris.subagent-lease/v1`:

| Field | Rule |
| :--- | :--- |
| `agent_id` | deterministic, derived from graph + node + attempt |
| `node_id` | Alpha or Beta, resolved by `node_router` |
| `graph_id` / `task_node_id` | must exist in the authoritative graph |
| `lease_id` / `expires_at` | from `ResourceLeaseManager`, renewable |
| `fencing_token` | monotonically increasing per node; every write carries it |
| `worktree` | absolute path, created by the supervisor, removed on cancel |
| `spawn_budget` | `max_children`, `max_depth`, `max_wall_s`; no unbounded spawn |
| `verifier` | independent process, not the producing agent |
| `outcome` | `VERIFIED`, `FAILED`, `CANCELLED`, `LEASE_DENIED`, `CRASHED` |

Sequence: `AUTHORIZED -> lease -> worktree -> EXECUTING(token) -> VERIFYING ->
VERIFIED | FAILED`; a lease loss or a stale token forces `FAILED`, never a silent retry.
Node Beta gets the one heavyweight inference task first; Node Alpha is eligible only after
a measured RAM/transport probe. Every effect still calls `exec_kernel.run`.

Blocked: this changes the task-graph record and receipt schema, so it needs operator
approval before code. No worker was dispatched in this session.

## 8. Phase 4 proposal: surfaces

Core:

- `engineering_intake.render_text` is the structured action card. Wiring it into the REPL
  command registry is pending because `osiris_cli/command_registry.py` already has
  uncommitted operator changes in this checkout; editing it now would mix two workstreams.
- `/architecture` already reads live layer state from disk; the epic can be shown beside it.

Mobile edge:

- The IME ships as its own APK with no `INTERNET` grant
  (`osiris-android/keyboard/ime/KeyboardSettingsBridgeActivity.kt`); offline typing and
  secure-field isolation must stay.
- `osiris-edge-bridge` binds `127.0.0.1:8080` (`BridgeCoreService.PORT`), verifies Ed25519
  requests (`Ed25519Verifier`), persists a replay guard and appends a hash-chained ledger.
- A privacy filter must run before any captured text leaves the keyboard process; no
  keystroke logging and no terminal buffer submission.

Web control plane:

- `quantum-ide/app/api/mission/route.ts` exposes mission state, `verifyLocalRequest`,
  receipt lookup against `receipts` and `agentTasks`.
- `quantum-ide/lib/osiris/workbench.ts` already maps `taskGraphCreate`, `taskNodeApprove`,
  `taskNodeExecute`, `taskNodeCancel` to a local console; the browser never receives a
  backend URL or credential.
- `app/mission-control` renders task columns, receipts and the task graph.

Blockers:

1. **Port 8765 conflict.** `osiris_cli/ide_api.py` and `quantum-ide/lib/osiris/capabilities.ts`
   default to `127.0.0.1:8765`; the retrofit seam policy reserves `8765` for the on-device
   IME and names `8788` for the desktop capsule handler. Resolve the policy before starting
   any desktop listener. Not changed here.
2. **Reverse tunnels are not authentication.** Every `adb reverse` leg is a finding until
   the authenticated bridge handshake lands.
3. **No device run.** No APK was installed, no ADB command was issued, no IME behavior was
   observed. The mobile column is `BLOCKED`, not `VERIFIED`.

## 9. Denial tests

| Test | Invariant |
| :--- | :--- |
| `test_untrusted_content_cannot_change_the_plan` | retrieved/model text cannot add, remove or re-tier a story |
| `test_absolute_paths_are_refused_and_reported` | no absolute path reaches a card |
| `test_mutating_cards_are_never_preapproved_with_real_policy` | MUTATE/NETWORK/FORBIDDEN is never `ALLOW` |
| `test_change_story_is_operator_review_only` | the compiler cannot invent a patch or a write argv |
| `test_operator_only_actions_never_become_cards` | commit/push/PR/deploy/install/QPU stay operator-only |
| `test_broken_classifier_fails_closed` | a broken policy engine denies, never widens |
| `test_low_coverage_request_is_bounded_not_guessed` | unclear input gets inspect+verify and blockers |
| `test_cross_repo_request_does_not_run_the_osiris_cli_suite` | a web/mobile epic emits no executable argv and names its owning repo |
| `test_roundtrip_and_tamper_rejection` | a tampered record or a trusted source block is refused |
| `test_module_has_no_effectful_calls` | the compiler imports no network/process module and calls no `open`/`system`/`eval` |
| `test_compilation_writes_nothing` | compiling leaves the working directory unchanged |

## 10. Regression and resource measurements

Commands and results on the executor above:

```text
pytest -q -p no:cacheprovider tests/test_engineering_intake.py
  -> 29 passed, 0 failed, 0 skipped, 0 errors

pytest -q -p no:cacheprovider <23 intake, kernel, claims, grants, router, lease tests>
  -> 538 passed, 0 failed, 0 skipped, 0 errors (10.54 s)

ruff check <all new and changed modules>
  -> All checks passed

python -m py_compile osiris_cli/*.py osiris_cli/providers/*.py
  -> exit 0
```

Cold-process resource measurement of one compile (includes interpreter and imports):

```text
/usr/bin/time -v python -c "compile_request(...)"
  Maximum resident set size: 23,136 KiB
  Elapsed wall clock: 0.04 s
  User time: 0.03 s, System time: 0.00 s
```

Artifact digests:

```text
0a3ced4b1f40c008f08d063fa6ac146923570272bc7d418b95300df64b418fee  osiris_cli/engineering_intake.py
5da3ae33e245f69a31df0297a8cf20ed4bddccb8c0ca96c28e4a2fe0e7d38a0b  tests/test_engineering_intake.py
```

Full-suite result: `pytest --collect-only -qq tests/` collected **5,030** tests in 327
files. Eight nonoverlapping file shards (`docs/architecture/TEST_SHARD_PLAN.json`) ran
sequentially, each under the 1,800 s horizon:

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

Zero failures. The shard union equals the collected total. A sharded run is the full
suite only when the union is complete; this one is.

## 11. Rollback

The Phase 1 files were created untracked; they are now tracked in the **external** commit
`31e8c1cf` made during the continuation session (author: the operator; this agent ran no
git write). The Phase 1 report also has uncommitted edits after that commit. `git restore`
does not remove a tracked file, and `rm -f` would leave the deletion uncommitted. The
reviewed rollback is:

```bash
git -C ~/src/quantum-osiris/osiris-cli status --short -- \
  osiris_cli/engineering_intake.py tests/test_engineering_intake.py \
  docs/architecture/TACTICAL_RETROFIT_2026-12-12.md
# revert later edits to the committed version:
git -C ~/src/quantum-osiris/osiris-cli restore --source=31e8c1cf -- \
  osiris_cli/engineering_intake.py tests/test_engineering_intake.py \
  docs/architecture/TACTICAL_RETROFIT_2026-12-12.md
```

To remove the feature entirely, the operator uses `git rm` on the three paths and commits
the removal. This report does not run it. No migration or state cleanup is required.

## 12. Unresolved blockers and operator decisions

1. The full `tests/` suite is green in eight shards (4,988 passed, 42 skipped, 0 failed).
   Re-run all eight shards after any further change; a single shard is not the suite.
2. Port `8765` policy conflict (section 8) needs an operator decision.
3. Phase 2 needs an approved live Ollama probe window; no model was installed or queried.
4. Phase 3 needs approval to extend the task-graph record and receipt schema.
5. Phase 4 mobile work needs the device, an authenticated transport and an APK install
   grant; none was requested or used.
6. Wiring the compiler into `/` commands touches `command_registry.py`, which already has
   uncommitted operator work in this checkout. It is left for a separate worktree.
