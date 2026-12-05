# osiris_cli.runtime port map

Phases 1 and 2 of re-engineering Microsoft Agent Framework (MAF) into osiris-cli. Phase 1: the governed agent core. Phase 2: workflows, checkpoints and multi-agent orchestrations, with the trio and the council moved onto them.

- **Source:** `microsoft/agent-framework` at `567e4d458b59b83ac9b19088a43a2853094c6df1` (2026-12-04), MIT. License text: `THIRD_PARTY_NOTICES.md` in the repo and `LICENSE-agent-framework.txt` in this package (shipped in the wheel).
- **Method:** each MAF module was read, then rebuilt here as a smaller module that keeps its design and semantics. This is a re-implementation guided by the source, not a line-for-line copy. Files that adapt MAF code carry a header naming the source file.
- **Size:** MAF's Python core is about 86,000 lines, of which workflows are about 17,000, and its orchestrations package about 6,400. This runtime is about 2,600 lines of code after Phase 1 and about 4,700 after Phase 2.

## Files

| OSIRIS file | MAF source (python/packages/…) | What was taken | What changed |
|---|---|---|---|
| `_types.py` | `core/agent_framework/_types.py` | Message, Content, UsageDetails, ChatResponse, AgentResponse and their streaming updates | Five content kinds only (text, function call, function result, error, usage). Plain dataclasses with canonical JSON and SHA-256 helpers for ledger digests. No multimodal, annotation, hosted-tool or continuation types. |
| `_middleware.py` | `core/agent_framework/_middleware.py` | Agent, function and chat contexts; three base classes; `MiddlewareTermination`; `MiddlewareFailure`; decorator helpers; index-based pipeline execution | Unrecognized middleware raises `TypeError` (MAF logs and skips it, which would fail open). Every context carries a `RunState` shared by the run's three pipelines. No stream hooks or result gates. |
| `_tools.py` | `core/agent_framework/_tools.py` | `FunctionTool`, `@tool`, `approval_mode`, schema-checked arguments, `FunctionInvocationConfiguration` (here `InvocationConfig`) | Schema from type hints without pydantic, checked by `providers.schema_guard` and offered through `providers.tool_shim`. Adds the `effects`, `path_params`, `write_params` and `code_params` declarations that governance enforces. |
| `_clients.py` | `core/agent_framework/_clients.py`, `anthropic/` | Chat-client protocol (complete and streamed response); Anthropic message and tool-use mapping | `ProviderChatClient` wraps the existing `osiris_cli.providers` instead of replacing them. Malformed tool calls fail closed. The Anthropic client needs an explicit model id and never reads a key itself. |
| `_agents.py` | `core/agent_framework/_agents.py`, `_tools.py` | `Agent.run` / `run_stream` around three pipelines; the function-invocation loop and its limits; error wording; settling a batch when the loop stops | Tool calls run sequentially. Approvals are decided in the run by a handler (no stored approvals to replay). `run_stream` is buffered until governance passes the run. Arguments are validated before middleware sees a call. |
| `_sessions.py` | `core/agent_framework/_sessions.py` | `AgentSession`, `HistoryProvider`, `ContextProvider` | `FileHistoryProvider` writes hash-chained JSONL and refuses an edited history. It is opt-in, in a directory the caller names; it holds conversation state, never run provenance. |
| `_telemetry.py` | `core/agent_framework/observability.py` | OpenTelemetry GenAI attribute names; one span per agent run, model call and tool call | Spans are always recorded in-process; OpenTelemetry is used only when installed. The span summary (with a timing-free SHA-256) goes into the task ledger's `task_close`. |
| `_governance.py` | — (OSIRIS only) | — | Binds the hooks to existing OSIRIS governance: `task_context` (ledger, budget), `intent_router` (risk tier), `evidence_firewall`, `governance_scope`, `ast_firewall` (SYS-025), `exec_policy` + `exec_kernel`. |
| `testing.py`, `demo.py` | — (OSIRIS only) | — | Scripted chat client; end-to-end demo with an Ollama preflight before any ledger write. |
| `_workflows.py` (Phase 2) | `core/agent_framework/_workflows/` (`_executor.py`, `_function_executor.py`, `_workflow_context.py`, `_edge.py`, `_edge_runner.py`, `_workflow_builder.py`, `_runner.py`, `_workflow.py`, `_events.py`) | Executors with typed `@handler`s and `@response_handler`; `WorkflowBuilder` (`add_edge` with conditions, fan-out with selection, fan-in, switch-case, `add_chain`); Pregel supersteps with state committed at superstep boundaries; `request_info` and `run(responses=...)`; streaming; run states | Per-superstep results are applied in executor registration order, so runs are deterministic (streaming is per superstep). A superstep limit ends the run as `STOPPED` with messages kept, not an exception. Executor exceptions are re-raised unchanged. Responses must have exactly the requested type (no `1` for `True`). No build-time edge type check. Optional run governance: task ledger record (`kind` `workflow`), intent gate on the input, one budget step per superstep, evidence firewall on text outputs. |
| `_checkpoints.py` (Phase 2) | `core/agent_framework/_workflows/_checkpoint.py`, `_checkpoint_encoding.py` | The checkpoint record (workflow name, graph signature, messages, state, executor and edge state, pending requests, previous checkpoint); storage interface; in-memory and file storage; refusing a checkpoint from another graph | No pickle. MAF encodes non-JSON values with pickle behind an allowlist it calls "not a security boundary". Here only JSON values and types registered with `register_checkpoint_type` are written or rebuilt; anything else refuses to checkpoint. File storage is a hash-chained JSONL per workflow name; the checkpoint id is the record hash and a tampered file is refused. |
| `_orchestrations.py` (Phase 2) | `core/agent_framework/_workflows/_agent_executor.py`; `orchestrations/agent_framework_orchestrations/` (`_sequential.py`, `_concurrent.py`, `_group_chat.py`, `_handoff.py`, `_magentic.py`) | `AgentExecutor`; Sequential; Concurrent with the default aggregator; group chat; handoff tools that end the agent's turn; Magentic task ledger, progress ledger, stall and reset counts | Builders are governed by default (same rule as `Agent`). Group chat: the speaker is chosen by a code `selector`. Handoff: tools only for the routes declared, checked again with `max_handoffs` before the next agent runs; handoff calls are removed from the conversation passed on. Magentic: the progress ledger is parsed strictly; an invalid ledger or unknown speaker counts as a stall; a limit ends the run with no final answer. |

Tests: `tests/test_runtime_{middleware,tools,agent,clients,governance,sessions_telemetry}.py` (Phase 1); `tests/test_runtime_{workflows,orchestrations}.py` and `tests/test_council_trio_workflows.py` (Phase 2). The cases mirrored from MAF's `core/tests` name the source test file in their module docstring.

## Governance order (outermost first)

- **Agent:** RunRecord → Telemetry → IntentGate → EvidenceFirewall → *caller's agent middleware* → core loop
- **Chat:** Telemetry → Budget → Provenance → *caller's chat middleware* → client
- **Function:** Telemetry → *caller's function middleware* → ToolPolicy → tool

ToolPolicy is innermost, so it checks the arguments that will actually run. The stack can be left out only when `osiris_cli/policy/runtime_policy.json` says `"governance_required": false`. That file sits in a governance-protected directory.

## Workflow-level governance (Phase 2)

A workflow run given a `GovernanceConfig` opens a `workflow` task before any executor runs, refuses input at a blocked risk tier (and asks for a grant at a grant-required one), charges one budget step per superstep, and closes the task with the run's status, superstep count, graph signature, checkpoint head and the evidence firewall's decision on each text output. The five orchestration builders do this by default. Agents inside a workflow are governed by their own stack regardless, so an orchestration run leaves one `workflow` task and one `agent` task per agent turn. Hand-built workflows of plain executors run without a task record unless given a config.

## Trio and council (Phase 2)

`orchestration/trio.py` and `orchestration/council.py` now run on the engine (`trio_workflow()`: baseline → research → developer → critic; `council_workflow()`: AURA → AIDEN → IRIS → OSIRIS, where a failing role goes straight to OSIRIS through a switch-case edge). `run_trio` and `run_task` keep their signatures, receipts and results. Their existing test files pass unchanged. 27 recorded scenarios (12 council outcomes, 3 invalid inputs, a receipt failure, the receipt rows, 8 trio outcomes, a green repo and an out-dir refusal) give identical results on `main` and after the move, apart from receipt hashes, which contain a timestamp. They do not open task-ledger records (they did not before); bringing them under L0's task ledger is a separate decision, because their tests do not isolate `$OSIRIS_HOME`.

## Not ported yet

| MAF area | Why not now |
|---|---|
| Workflow-as-agent, sub-workflows (`WorkflowExecutor`), declarative and functional workflow APIs, visualization, checkpoint storage backends other than memory and file | Later; not needed by trio, council or the five patterns |
| MCP client and server (`_mcp.py`, `hosting-mcp`) | Phase 3 |
| Compaction strategies (`_compaction.py`) | Phase 3 (`osiris.runtime.context` has a bounded broker already) |
| Information-flow security labels (`security.py`) | Phase 4 |
| Harness: tool-approval rules, judge loop, todo, background agents, file access, memory | Phase 3 |
| Evaluation (`_evaluation.py`) | Phase 3, writing into the claims register |
| Skills (`_skills.py`) | osiris-cli has `skills_runtime.py`; compare before porting anything |
| A2A, AG-UI, Responses hosting, DevUI, declarative YAML | Phase 4 (`.dna` to declarative specs) |
| Vector stores and memory backends | Later |
| Azure, Foundry, Purview, Copilot Studio, Bedrock, the other vendor packages; .NET; Go | Out of scope |
| Concurrent tool calls, unbuffered streaming, stored-approval replay, hosted tools, multimodal content | Deliberately left out (see deviations above) |

## Relation to `osiris.runtime`

osiris-cli also has `osiris/runtime/`, about 1,500 lines of opt-in primitives: contracts, a policy decision, a SQLite session store, a scheduler, workspace tools, an isolation backend, and an MCP registration registry. It has no model-client layer, middleware or agent loop, and its only user outside tests is `osiris_launcher.py` (capability status).

This package does not import or change it. The two overlap on policy hooks, traces, context compaction, session storage and now scheduling and checkpoints (`osiris.runtime.persistence` keeps checkpoints in SQLite). Phase 2 did not touch it; the ownership decision is still open.

## Change outside the package

`osiris_cli/task_context.py`: `KINDS` gains `"agent"` (Phase 1) and `"workflow"` (Phase 2) so runtime runs are recorded under their own kind instead of being mislabelled `code`. `new_context` still floors the cost class at `workspace_write` and the tier at `MEDIUM` for every kind. That is conservative for read-only agents, and the ledger reason text reads "a agent task proposes local changes" even when it doesn't.
