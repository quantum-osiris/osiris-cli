# osiris_cli.runtime port map

Phase 1 of re-engineering Microsoft Agent Framework (MAF) into osiris-cli.

- **Source:** `microsoft/agent-framework` at `567e4d458b59b83ac9b19088a43a2853094c6df1` (2026-12-04), MIT. License text: `THIRD_PARTY_NOTICES.md` in the repo and `LICENSE-agent-framework.txt` in this package (shipped in the wheel).
- **Method:** each MAF module was read, then rebuilt here as a smaller module that keeps its design and semantics. This is a re-implementation guided by the source, not a line-for-line copy. Files that adapt MAF code carry a header naming the source file.
- **Size:** MAF's Python core is about 86,000 lines. This runtime is about 2,400 lines of code and 1,400 lines of tests.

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

Tests: `tests/test_runtime_{middleware,tools,agent,clients,governance,sessions_telemetry}.py`. The cases mirrored from MAF's `core/tests` name the source test file in their module docstring.

## Governance order (outermost first)

- **Agent:** RunRecord → Telemetry → IntentGate → EvidenceFirewall → *caller's agent middleware* → core loop
- **Chat:** Telemetry → Budget → Provenance → *caller's chat middleware* → client
- **Function:** Telemetry → *caller's function middleware* → ToolPolicy → tool

ToolPolicy is innermost, so it checks the arguments that will actually run. The stack can be left out only when `osiris_cli/policy/runtime_policy.json` says `"governance_required": false`. That file sits in a governance-protected directory.

## Not ported in Phase 1

| MAF area | Why not now |
|---|---|
| Workflows (`_workflows/`, about 12k lines) and `orchestrations` | Phase 2 |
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

This package does not import or change it. The two overlap on policy hooks, traces, context compaction and session storage. Before merge, decide whether to keep both, rename this package, or fold `osiris.runtime`'s primitives into these hooks in Phase 2.

## Change outside the package

`osiris_cli/task_context.py`: `KINDS` gains `"agent"` so runtime runs are recorded under their own kind instead of being mislabelled `code`. `new_context` still floors the cost class at `workspace_write` and the tier at `MEDIUM` for every kind. That is conservative for read-only agents, and the ledger reason text reads "a agent task proposes local changes" even when it doesn't.
