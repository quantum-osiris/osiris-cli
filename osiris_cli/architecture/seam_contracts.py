"""Pillar 2 of the verification-aware architecture map: 7-field seam contracts.

A *seam* is a place where control or data passes between parts of the runtime that trust each
other differently: the three middleware hooks, the workflow builder, the chat clients, the tool
wrapper, the governance stack, the runtime's exec tool, and the execution kernel's entry points.
Each seam carries a contract of seven fields (``SEAM_FIELDS``). Every field describes what the code
at ``source_path``/``symbol`` does as of this module's writing; where a property is a convention
the code does not enforce, the field says so instead of promising it.

The ``layer`` of each seam is this map's classification against the L0-L8 table in AGENTS.md; it is
not computed from the code. Contracts are hand-written claims: the evidence resolver (track 1)
decides their status from the source, the named test file and a pytest receipt, not from the text.

``audit_seams`` checks statically (``ast``, no imports of the target modules) that every symbol is
defined where the contract says, that every contract field is present and non-empty, that each
runtime symbol is re-exported by ``osiris_cli/runtime/__init__.py`` from the module named here,
and that no subprocess/``os.system``/``os.popen`` call in ``exec_kernel.py`` (or any other source
of a seam with ``shell_false_required``) uses ``shell=True`` or a shell setting that cannot be read
statically. ``exec_call_sites`` lists every such call site in ``exec_kernel.py`` with its shell
setting. Known limit: dynamic escapes (``getattr(subprocess, "Popen")``, ``importlib``) are not
followed; ``tests/test_no_shell_true.py`` is the repo-wide gate for those.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from ._shared import node_spec, sha256_canonical

SEAM_FIELDS: Tuple[str, ...] = (
    "input_schema",
    "output_schema",
    "authorization_context",
    "evidence_emitted",
    "failure_behavior",
    "resource_budget",
    "trust_boundary_crossed",
)

SEAM_KINDS: Tuple[str, ...] = (
    "function_middleware",
    "agent_middleware",
    "chat_middleware",
    "workflow",
    "chat_client",
    "tool",
    "governance",
    "exec",
)

# The runtime symbols this pillar must cover (re-exported by osiris_cli/runtime/__init__.py).
RUNTIME_SYMBOLS: Tuple[str, ...] = (
    "FunctionMiddleware",
    "AgentMiddleware",
    "ChatMiddleware",
    "WorkflowBuilder",
    "ChatClient",
    "ProviderChatClient",
    "FunctionTool",
    "GovernanceStack",
    "make_exec_tool",
)

EXEC_KERNEL_PATH = "osiris_cli/exec_kernel.py"
RUNTIME_INIT_PATH = "osiris_cli/runtime/__init__.py"

SHELL_FALSE = "False"
SHELL_DEFAULT = "default(False)"
SHELL_TRUE = "True"
SHELL_DYNAMIC = "dynamic"

# Spawning functions per module. "implicit" ones always run through a shell.
_SUBPROCESS_SPAWN = ("Popen", "run", "call", "check_call", "check_output")
_SUBPROCESS_IMPLICIT_SHELL = ("getoutput", "getstatusoutput")
_OS_IMPLICIT_SHELL = ("system", "popen")
_ASYNCIO_SPAWN = ("create_subprocess_exec",)
_ASYNCIO_IMPLICIT_SHELL = ("create_subprocess_shell",)


@dataclass(frozen=True)
class SeamContract7Field:
    """The seven-field contract of one seam. Every field is a non-empty string."""

    input_schema: str
    output_schema: str
    authorization_context: str
    evidence_emitted: str
    failure_behavior: str
    resource_budget: str
    trust_boundary_crossed: str

    def __post_init__(self) -> None:
        for name in SEAM_FIELDS:
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"seam contract field {name!r} must be a non-empty string")

    def to_dict(self) -> Dict[str, str]:
        return {name: getattr(self, name) for name in SEAM_FIELDS}

    def contract_sha256(self) -> str:
        """SHA-256 of the RFC 8785 canonical JSON of ``to_dict()``."""
        return sha256_canonical(self.to_dict())


if tuple(f.name for f in fields(SeamContract7Field)) != SEAM_FIELDS:  # keep the class and the tuple in step
    raise RuntimeError("SeamContract7Field fields drifted from SEAM_FIELDS")


@dataclass(frozen=True)
class Seam:
    """One seam: where it is defined, which test exercises it, and its contract."""

    seam_id: str
    layer: str
    kind: str
    source_path: str
    symbol: str
    test_path: str
    contract: SeamContract7Field
    shell_false_required: bool
    title: str = ""

    def __post_init__(self) -> None:
        for name in ("seam_id", "layer", "source_path", "symbol", "test_path"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"seam {self.seam_id!r}: {name} must be a non-empty string")
        if self.kind not in SEAM_KINDS:
            raise ValueError(f"seam {self.seam_id!r}: kind {self.kind!r} not in {SEAM_KINDS}")
        if not isinstance(self.contract, SeamContract7Field):
            raise TypeError(f"seam {self.seam_id!r}: contract must be a SeamContract7Field")
        if not isinstance(self.shell_false_required, bool):
            raise TypeError(f"seam {self.seam_id!r}: shell_false_required must be a bool")
        for name in ("source_path", "test_path"):
            value = getattr(self, name)
            if value.startswith("/") or "\\" in value or ".." in Path(value).parts:
                raise ValueError(f"seam {self.seam_id!r}: {name} must be a repo-relative POSIX path")

    @property
    def node_id(self) -> str:
        return "seam." + self.seam_id

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seam_id": self.seam_id,
            "layer": self.layer,
            "kind": self.kind,
            "source_path": self.source_path,
            "symbol": self.symbol,
            "test_path": self.test_path,
            "title": self.title or f"{self.symbol} ({self.kind} seam)",
            "contract": self.contract.to_dict(),
            "shell_false_required": self.shell_false_required,
        }


_RT = "osiris_cli/runtime/"

SEAMS: Tuple[Seam, ...] = (
    Seam(
        seam_id="runtime.function_middleware",
        layer="L5",
        kind="function_middleware",
        source_path=_RT + "_middleware.py",
        symbol="FunctionMiddleware",
        test_path="tests/test_runtime_middleware.py",
        title="Function middleware hook around every tool call",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "async process(context: FunctionInvocationContext, call_next: () -> Awaitable[None]); "
                "context carries function (the FunctionTool), arguments (dict, already schema-validated "
                "by the agent loop, replaceable before call_next), run (RunState shared with the agent "
                "and chat pipelines), call_id, session, metadata"
            ),
            output_schema=(
                "None; the tool's value is context.result after call_next. Middleware may set "
                "context.result (e.g. a PolicyRefusal) instead of calling call_next"
            ),
            authorization_context=(
                "The abstract base decides nothing. The governance instance ToolPolicyMiddleware "
                "(_governance.py), always innermost, checks effects against the run's operator-set "
                "permissions, workspace confinement and credential-name patterns for path arguments, "
                "governance_scope for write targets, the SYS-025 AST firewall for code arguments, and "
                "requires an approval handler answering exactly True for always_require or write tools"
            ),
            evidence_emitted=(
                "Base: none. Governance: run.governance notes 'tool_calls' (tool, call_id, "
                "arguments_sha256), 'refusals' and 'grants'; counts go into the task_close usage of "
                "$OSIRIS_HOME/tasks/task_runs.jsonl; TelemetryFunctionMiddleware records spans"
            ),
            failure_behavior=(
                "The function pipeline lets MiddlewareTermination propagate: the tool loop marks the "
                "batch stopped and records the termination result (else a PolicyRefusal). "
                "MiddlewareFailure propagates to the caller of Agent.run. Any other exception becomes a "
                "function result 'Error: Function failed.' (exception text only with "
                "include_detailed_errors). MiddlewarePipeline raises TypeError for objects that are not "
                "function middleware"
            ),
            resource_budget=(
                "Base: none. Governance: ToolPolicyMiddleware calls BudgetMeter.begin_tool_call per call "
                "and ends the run (STOPPED_BUDGET via MiddlewareTermination) when the cap is hit; the "
                "agent loop's InvocationConfig (max_function_calls, max_consecutive_errors) applies on top"
            ),
            trust_boundary_crossed="L4 Unpromoted Proposal (model-chosen tool call) -> L5 Verify (tool policy) -> tool execution",
        ),
    ),
    Seam(
        seam_id="runtime.agent_middleware",
        layer="L2",
        kind="agent_middleware",
        source_path=_RT + "_middleware.py",
        symbol="AgentMiddleware",
        test_path="tests/test_runtime_middleware.py",
        title="Agent middleware hook around a whole run",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "async process(context: AgentContext, call_next); context carries agent, messages "
                "(List[Message]), run (RunState), session, options, stream, metadata"
            ),
            output_schema=(
                "None; context.result is the AgentResponse after call_next and may be replaced before "
                "returning"
            ),
            authorization_context=(
                "Base: none. Governance: IntentGateMiddleware refuses runs at the runtime policy's "
                "blocked_risk_tiers and needs an approval handler answering exactly True at "
                "grant_required_risk_tiers; RunRecordMiddleware applies task_context.require against "
                "the operator-set permissions of GovernanceConfig"
            ),
            evidence_emitted=(
                "Base: none. Governance: RunRecordMiddleware writes task_open before and task_close "
                "after every run to tasks/task_runs.jsonl (usage, telemetry summary, provenance, "
                "refusal counts); EvidenceFirewallMiddleware writes result.governance['evidence'] "
                "(decision, findings) from orchestration.evidence_firewall.check_report"
            ),
            failure_behavior=(
                "The agent pipeline absorbs MiddlewareTermination (keeps context.result, else the "
                "termination's result). MiddlewareFailure propagates. RunRecordMiddleware raises "
                "MiddlewareFailure when the context is invalid, task_open cannot be written, or "
                "task_close cannot be written; other governance middleware raise MiddlewareFailure "
                "when RunRecordMiddleware metadata is missing"
            ),
            resource_budget=(
                "Base: none. Governance: RunRecordMiddleware mints the BudgetMeter from the risk tier's "
                "caps via task_context.budget_for, which only lowers caps given in GovernanceConfig.budget"
            ),
            trust_boundary_crossed="L0 Intake (user/operator messages) -> L1 Intent gate -> L2 governed run",
        ),
    ),
    Seam(
        seam_id="runtime.chat_middleware",
        layer="L4",
        kind="chat_middleware",
        source_path=_RT + "_middleware.py",
        symbol="ChatMiddleware",
        test_path="tests/test_runtime_middleware.py",
        title="Chat middleware hook around every model call",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "async process(context: ChatContext, call_next); context carries client (ChatClient), "
                "messages (list), run (RunState), options, tools (offered FunctionTools), session, metadata"
            ),
            output_schema="None; context.result is the ChatResponse after call_next",
            authorization_context=(
                "None: neither the base nor the governance chat middleware (BudgetChatMiddleware, "
                "ProvenanceChatMiddleware) makes an authorization decision"
            ),
            evidence_emitted=(
                "Base: none. Governance: ProvenanceChatMiddleware notes requested_model, actual_model, "
                "prompt_sha256, response_sha256, tools_offered and model_mismatch in "
                "run.governance['provenance'], copied into task_close usage"
            ),
            failure_behavior=(
                "The chat pipeline absorbs MiddlewareTermination, so the model call is skipped and the "
                "termination result (possibly None) is used; MiddlewareFailure propagates"
            ),
            resource_budget=(
                "Base: none. Governance: BudgetChatMiddleware calls BudgetMeter.begin_step before each "
                "model call (stopping the run when the step cap is hit) and charge_tokens with the "
                "reported total token count after it"
            ),
            trust_boundary_crossed="L2 governed run -> L4 model call (output is an Unpromoted Proposal)",
        ),
    ),
    Seam(
        seam_id="runtime.workflow_builder",
        layer="L2",
        kind="workflow",
        source_path=_RT + "_workflows.py",
        symbol="WorkflowBuilder",
        test_path="tests/test_runtime_workflows.py",
        title="Workflow graph builder",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "WorkflowBuilder(name='workflow', start_executor=None, max_supersteps=100, "
                "checkpoint_storage=None, governance=None); executors are Executor instances or Agents "
                "(wrapped in AgentExecutor); edges via add_edge, add_fan_out_edges, add_fan_in_edges, "
                "add_switch_case_edge_group, add_chain"
            ),
            output_schema="build() -> Workflow (executors, start id, edges, max_supersteps, checkpoint storage, governance)",
            authorization_context=(
                "None at build time; the governance object is stored and handed to Workflow. A run "
                "given a GovernanceConfig applies the intent gate (blocked / grant-required risk tiers) "
                "in _Governor.open; hand-built workflows without governance run without a task record"
            ),
            evidence_emitted=(
                "None at build time. Governed runs write a 'workflow' task_open/task_close to "
                "tasks/task_runs.jsonl and pass text outputs through the evidence firewall"
            ),
            failure_behavior=(
                "build() raises WorkflowError for a missing start executor, an executor with no handler, "
                "executors unreachable from the start, or two fan-in groups on one target; TypeError for "
                "items that are neither Executor nor Agent; ValueError when max_supersteps is not a "
                "positive int. No "
                "build-time check that edge message types match handlers"
            ),
            resource_budget=(
                "max_supersteps (default DEFAULT_MAX_SUPERSTEPS = 100) caps supersteps per run; a "
                "governed run charges one BudgetMeter step per superstep"
            ),
            trust_boundary_crossed="none",
        ),
    ),
    Seam(
        seam_id="runtime.chat_client",
        layer="L4",
        kind="chat_client",
        source_path=_RT + "_clients.py",
        symbol="ChatClient",
        test_path="tests/test_runtime_agent.py",
        title="Abstract chat-client protocol (the runtime's view of a model)",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "abstract async get_response(messages: Sequence[Message], *, tools: Sequence[FunctionTool] "
                "= (), options: Optional[Mapping] = None); get_streaming_response with the same arguments"
            ),
            output_schema=(
                "ChatResponse; the default get_streaming_response yields one ChatResponseUpdate per "
                "message of the whole response. provider_name and model_id attributes feed telemetry "
                "and provenance"
            ),
            authorization_context="None: the protocol makes no authorization decision",
            evidence_emitted=(
                "None directly; the ChatResponse model_id, usage and finish_reason are what "
                "ProvenanceChatMiddleware and BudgetChatMiddleware record"
            ),
            failure_behavior=(
                "Subclasses must implement get_response (ABC). ChatClientError is the declared failure "
                "type by convention; the base class does not enforce it"
            ),
            resource_budget="None in the protocol; budgets are applied by the chat middleware around it",
            trust_boundary_crossed="L2 governed run -> L4 Unpromoted Proposal (model output is untrusted)",
        ),
    ),
    Seam(
        seam_id="runtime.provider_chat_client",
        layer="L4",
        kind="chat_client",
        source_path=_RT + "_clients.py",
        symbol="ProviderChatClient",
        test_path="tests/test_runtime_clients.py",
        title="Chat client wrapping an osiris_cli.providers provider",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "ProviderChatClient(provider, *, model=None, flavor=None ('ollama'|'openai', inferred "
                "from the provider class name), temperature=0.2, max_tokens=1024, timeout=60.0); "
                "get_response(messages, tools, options) translated by to_request into a ProviderRequest "
                "with tool_shim.wire_tools"
            ),
            output_schema=(
                "ChatResponse with one assistant Message (text plus function calls normalized by "
                "tool_shim.normalize), model_id (provider's reported model, else the requested one), "
                "finish_reason, UsageDetails, response_id; streaming yields text-only ChatResponseUpdates"
            ),
            authorization_context=(
                "None in the client; it reads no credentials. Any provider credentials are the "
                "provider object's concern"
            ),
            evidence_emitted=(
                "None directly; the returned model_id and token usage feed provenance and budget "
                "middleware"
            ),
            failure_behavior=(
                "Raises ChatClientError when the provider response has an error or is not successful, "
                "when tool calls are malformed (ToolCallError from tool_shim.normalize), or when a "
                "stream fails or ends with an unmapped finish reason; ValueError for an unknown flavor"
            ),
            resource_budget=(
                "timeout (default 60.0 s), max_tokens (default 1024) and temperature are passed in the "
                "ProviderRequest; enforcing them is up to the provider. Blocking provider calls run in a "
                "worker thread"
            ),
            trust_boundary_crossed="L2 governed run -> model provider process (local Ollama or OpenAI-compatible server) -> L4 Unpromoted Proposal",
        ),
    ),
    Seam(
        seam_id="runtime.function_tool",
        layer="L5",
        kind="tool",
        source_path=_RT + "_tools.py",
        symbol="FunctionTool",
        test_path="tests/test_runtime_tools.py",
        title="Typed function exposed to the model as a tool",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "FunctionTool(func, *, name, description, approval_mode ('never_require'|'always_require'), "
                "effects (subset of none/read/write/exec/network/hardware), path_params, write_params, "
                "code_params, parameters); the JSON schema comes from type hints (schema_from_signature) "
                "and is checked by schema_guard; invoke(arguments: Mapping)"
            ),
            output_schema=(
                "invoke returns the function's value (sync functions run in a worker thread); spec is a "
                "tool_shim.ToolSpec(name, description, parameters)"
            ),
            authorization_context=(
                "FunctionTool authorizes nothing itself: it declares effects, approval_mode and "
                "path/write/code parameters that ToolPolicyMiddleware enforces"
            ),
            evidence_emitted="None directly; the agent loop turns the value into a function_result Content",
            failure_behavior=(
                "ToolError at declaration for a bad name, missing description, unknown effects, "
                "path/write/code params that are not string parameters, or write_params without the "
                "'write' effect; TypeError for type hints with no exact JSON schema; ToolArgumentError "
                "for schema-invalid arguments, raised before the function runs"
            ),
            resource_budget=(
                "None in FunctionTool; the agent loop's InvocationConfig (max_iterations default 10, "
                "max_function_calls, max_duration_seconds, max_consecutive_errors default 3) bounds calls"
            ),
            trust_boundary_crossed="L4 Unpromoted Proposal (model arguments) -> L5 schema validation -> in-process Python callable",
        ),
    ),
    Seam(
        seam_id="runtime.governance_stack",
        layer="L2",
        kind="governance",
        source_path=_RT + "_governance.py",
        symbol="GovernanceStack",
        test_path="tests/test_runtime_governance.py",
        title="Governance stack installed first on every agent",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "GovernanceStack.build(config: Optional[GovernanceConfig]) (default GovernanceConfig()); "
                "reads the runtime policy from config.policy_path or osiris_cli/policy/runtime_policy.json"
            ),
            output_schema=(
                "GovernanceStack(agent=[RunRecord, TelemetryAgent, IntentGate, EvidenceFirewall], "
                "chat=[TelemetryChat, BudgetChat, ProvenanceChat], function_outer=[TelemetryFunction], "
                "function_inner=[ToolPolicy], config, policy)"
            ),
            authorization_context=(
                "runtime_policy.json (schema osiris.runtime-policy.v1: governance_required, "
                "blocked_risk_tiers, grant_required_risk_tiers, credential_name_patterns) plus the "
                "operator-set GovernanceConfig permissions; Agent(governance=False) raises "
                "GovernanceRequiredError while governance_required is true, and a prebuilt stack "
                "passed to Agent is rebuilt from its config"
            ),
            evidence_emitted=(
                "None at build time; the middleware it returns write the task ledger, provenance and "
                "evidence-firewall records at run time"
            ),
            failure_behavior=(
                "build() raises GovernancePolicyError when the policy cannot be read, has the wrong "
                "schema, a mistyped key, or unknown risk tiers (fail-closed: no stack, no agent)"
            ),
            resource_budget=(
                "None at build time; GovernanceConfig.budget is passed to the task context, where "
                "budget_for only lowers the risk tier's caps"
            ),
            trust_boundary_crossed="none",
        ),
    ),
    Seam(
        seam_id="runtime.make_exec_tool",
        layer="L5",
        kind="exec",
        source_path=_RT + "_governance.py",
        symbol="make_exec_tool",
        test_path="tests/test_runtime_governance.py",
        title="run_command tool routed through exec_policy and exec_kernel",
        shell_false_required=True,
        contract=SeamContract7Field(
            input_schema=(
                "make_exec_tool(config: GovernanceConfig, *, journal_path=None, timeout_s=None) -> "
                "FunctionTool 'run_command'(argv: List[str]); argv must be a non-empty list of non-empty "
                "strings; cwd and root are config.root()"
            ),
            output_schema=(
                "dict: decision, exit_code, stdout (view), stderr (view), timed_out, receipt_id, reasons"
            ),
            authorization_context=(
                "effects=('exec',): ToolPolicyMiddleware refuses it unless the run has run_commands; "
                "exec_policy classifies each argv (ALLOW / ASK / DENY) with origin 'model'; ASK goes to "
                "config.approval_handler via ask_approval (exactly True approves; no handler declines)"
            ),
            evidence_emitted=(
                "One exec-receipt per call in the hash-chained exec journal (journal_path, else "
                "exec_kernel.default_journal_path()), written by exec_kernel.run; receipt_id returned"
            ),
            failure_behavior=(
                "ValueError for a malformed argv (becomes a function error result in the agent loop); "
                "DENY and declined ASK never spawn; every other outcome is reported in 'decision'"
            ),
            resource_budget=(
                "timeout_s passed as CommandRequest.timeout_s; exec_kernel.time_limit clamps it to the "
                "substrate interactive horizon; the tool call also counts against BudgetMeter tool calls"
            ),
            trust_boundary_crossed="L4 Unpromoted Proposal (model-chosen argv) -> L5 exec_policy -> OS child process (shell=False)",
        ),
    ),
    Seam(
        seam_id="exec_kernel.run",
        layer="L5",
        kind="exec",
        source_path=EXEC_KERNEL_PATH,
        symbol="run",
        test_path="tests/test_exec_kernel.py",
        title="Execution kernel: the only subprocess spawn (shell=False)",
        shell_false_required=True,
        contract=SeamContract7Field(
            input_schema=(
                "run(req: CommandRequest(argv tuple, cwd, origin, skill, timeout_s, root), confirm: "
                "Optional[(prompt, Classification) -> bool], journal: ExecJournal, stream=None, "
                "artifacts_dir=None)"
            ),
            output_schema=(
                "CommandResult(exit_code, stdout_view, stderr_view, truncated, duration_s, timed_out, "
                "artifact_path, artifact_sha256, grant_id, receipt_id, decision in ALLOW | ASK_APPROVED | "
                "ASK_DECLINED | DENY | TIMEOUT | ERROR, reasons, stdout/stderr/combined sha256, "
                "combined_bytes, combined_tail, artifact_truncated)"
            ),
            authorization_context=(
                "exec_policy.classify decides tier and ALLOW / ASK / DENY; ASK needs confirm() to return "
                "a truthy value (bool(confirm(...)); None or an exception declines); a VERIFY-tier ASK "
                "from an agent origin is asked once per program per session; a grant bound to argv, "
                "cwd, env key set and policy sha256 is minted and verified before the spawn"
            ),
            evidence_emitted=(
                "Exactly one hash-chained exec-receipt per call on every return path (origin, decision, "
                "tier, reasons, argv, cwd, grant_id, policy_sha256, env_keys, exit_code, timed_out, "
                "duration_ms, artifact_sha256); an output.jsonl artifact with its sha256 unless the "
                "argv is credential-bearing, in which case output is withheld"
            ),
            failure_behavior=(
                "PolicyError, setup failure, artifact setup failure, grant mismatch and spawn OSError "
                "each return decision ERROR with a receipt; DENY and ASK_DECLINED return without "
                "spawning; timeout kills the process group (SIGTERM, then SIGKILL after kill_grace_s) and "
                "returns TIMEOUT, or ERROR if processes survive. Not guarded: exceptions from "
                "journal.append, from mint_grant, or from the load_policy call after the spawn "
                "propagate without a receipt"
            ),
            resource_budget=(
                "time_limit(req.timeout_s): min(requested, substrate interactive horizon); output views "
                "keep head_chars/tail_chars from the exec policy; the artifact is capped at "
                "artifact_max_bytes; scrubbed environment; stdin is DEVNULL; new session"
            ),
            trust_boundary_crossed="in-process caller (human / model / skill origin) -> OS child process (shell=False, scrubbed env)",
        ),
    ),
    Seam(
        seam_id="exec_kernel.mint_grant",
        layer="L5",
        kind="exec",
        source_path=EXEC_KERNEL_PATH,
        symbol="mint_grant",
        test_path="tests/test_exec_kernel.py",
        title="Execution grant minting",
        shell_false_required=True,
        contract=SeamContract7Field(
            input_schema="mint_grant(argv: Sequence[str], cwd: str, env_keys: Sequence[str], sha: str)",
            output_schema="ExecutionGrant(grant_id 'grant-' + 12 hex, digest, expires_ms)",
            authorization_context=(
                "Binds the grant to sha256 of canon-1 JSON of argv, cwd, sorted env keys and the exec "
                "policy sha256; mint_grant itself checks nothing. Inside run it is called only after "
                "classification and any ASK approval"
            ),
            evidence_emitted="None directly; run records the grant_id in its receipt",
            failure_behavior="Propagates exec_policy.load_policy errors; no fallback TTL",
            resource_budget="Expiry = now + grant_ttl_s from the exec policy",
            trust_boundary_crossed="none",
        ),
    ),
    Seam(
        seam_id="exec_kernel.verify_grant",
        layer="L5",
        kind="exec",
        source_path=EXEC_KERNEL_PATH,
        symbol="verify_grant",
        test_path="tests/test_exec_kernel.py",
        title="Execution grant verification before spawn",
        shell_false_required=True,
        contract=SeamContract7Field(
            input_schema=(
                "verify_grant(grant: ExecutionGrant, argv: Sequence[str], cwd: str, env_keys: "
                "Sequence[str], sha: str)"
            ),
            output_schema="bool",
            authorization_context=(
                "True only if the grant is unexpired and hmac.compare_digest matches its digest to the "
                "digest of exactly this argv, cwd, env key set and policy sha256. verify_grant does not "
                "track reuse; single use holds because run mints and verifies one grant per call"
            ),
            evidence_emitted="None directly; a False result makes run write an ERROR receipt",
            failure_behavior="Returns False on expiry or mismatch; run then refuses to spawn",
            resource_budget="None beyond the grant expiry",
            trust_boundary_crossed="none",
        ),
    ),
    Seam(
        seam_id="exec_kernel.exec_journal_append",
        layer="L8",
        kind="exec",
        source_path=EXEC_KERNEL_PATH,
        symbol="ExecJournal.append",
        test_path="tests/test_exec_kernel.py",
        title="Hash-chained exec receipt journal append",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema="ExecJournal(path=None -> default_journal_path()).append(body: dict without floats)",
            output_schema=(
                "the entry hash (hex str); appends one JSONL line {canon_version 'exec-canon-1', seq, "
                "prev, body, hash = sha256(prev + canon-1(body))}"
            ),
            authorization_context=(
                "None: any in-process caller may append; the file is created with mode 0o600"
            ),
            evidence_emitted=(
                "The journal line itself at $OSIRIS_EXEC_JOURNAL or $OSIRIS_HOME/exec_journal.jsonl "
                "(default ~/.osiris); ExecJournal.verify recomputes the chain"
            ),
            failure_behavior=(
                "ValueError for floats in the body (canon-1); I/O and JSON errors on the last line "
                "propagate; writes are serialized by a thread lock and an fcntl file lock and fsynced"
            ),
            resource_budget="None",
            trust_boundary_crossed="in-process -> filesystem ledger (exec journal)",
        ),
    ),
    Seam(
        seam_id="exec_kernel.classify_json_payload",
        layer="L1",
        kind="exec",
        source_path=EXEC_KERNEL_PATH,
        symbol="classify_json_payload",
        test_path="tests/test_checkpoint2_security_hardening.py",
        title="Hook payload classifier (never spawns)",
        shell_false_required=False,
        contract=SeamContract7Field(
            input_schema=(
                "classify_json_payload(raw_json: str, *, origin='claude_code', cwd=None, root=None); "
                "payload object with optional tool_name ('Bash'), cwd, tool_input.cwd, and argv list or "
                "tool_input.command / command string"
            ),
            output_schema="dict: tier, decision, reasons, normalized_argv, policy_sha256, origin",
            authorization_context=(
                "exec_policy.classify on the parsed argv; caller-supplied origin and root cannot be "
                "overridden by the JSON, but a cwd in the JSON does replace the caller's cwd"
            ),
            evidence_emitted="None: writes no receipt and spawns nothing",
            failure_behavior=(
                "Fail-closed FORBIDDEN/DENY verdict for malformed JSON, a non-object payload, a "
                "tool_name other than Bash, a bad argv, a missing command, multiline or NUL command "
                "strings, and malformed shell syntax; an exception raised by classify itself is not caught"
            ),
            resource_budget="None (no process is started)",
            trust_boundary_crossed="external hook stdin JSON (untrusted) -> L1 exec_policy classification (no spawn)",
        ),
    ),
)


# --------------------------------------------------------------------------- NodeSpecs

def seam_nodes() -> List[Dict[str, Any]]:
    """One NodeSpec per seam, in SEAMS order."""
    nodes: List[Dict[str, Any]] = []
    for seam in SEAMS:
        nodes.append(node_spec(
            seam.node_id,
            seam.layer,
            seam.title or f"{seam.symbol} ({seam.kind} seam)",
            source_path=seam.source_path,
            symbol=seam.symbol,
            test_path=seam.test_path,
            kind=seam.kind,
            contract=seam.contract.to_dict(),
            contract_sha256=seam.contract.contract_sha256(),
            shell_false_required=seam.shell_false_required,
        ))
    return nodes


# --------------------------------------------------------------------------- static inspection

def _parse(path: Path) -> Tuple[Optional[ast.Module], str]:
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"cannot be read ({type(exc).__name__})"
    try:
        return ast.parse(source, filename=str(path)), ""
    except SyntaxError as exc:
        return None, f"does not parse (line {exc.lineno})"


def _defines(tree: ast.Module, symbol: str) -> bool:
    """True if the dotted ``symbol`` is a top-level def/class/assignment (then nested defs) in ``tree``."""
    scope: Sequence[ast.stmt] = tree.body
    parts = symbol.split(".")
    for depth, part in enumerate(parts):
        found: Optional[ast.stmt] = None
        for node in scope:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == part:
                found = node
            elif depth == len(parts) - 1 and isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Name) and t.id == part for t in targets):
                    found = node
        if found is None:
            return False
        if depth < len(parts) - 1:
            if not isinstance(found, ast.ClassDef):
                return False
            scope = found.body
    return True


def _runtime_reexport_module(tree: ast.Module, symbol: str) -> Optional[str]:
    """The relative module ``osiris_cli/runtime/__init__.py`` imports ``symbol`` from, if any."""
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
            if any(alias.name == symbol and alias.asname in (None, symbol) for alias in node.names):
                return node.module
    return None


def _spawn_aliases(tree: ast.Module) -> Tuple[Dict[str, str], Dict[str, str]]:
    """(module alias -> module name, bare name -> 'module.func') for subprocess / os / asyncio."""
    modules: Dict[str, str] = {}
    names: Dict[str, str] = {}
    watched = ("subprocess", "os", "asyncio")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in watched:
                    modules[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in watched:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return modules, names


def _classify_func(dotted: str) -> Optional[str]:
    """'spawn' / 'implicit' for a watched spawning function, else None."""
    module, _, func = dotted.partition(".")
    if module == "subprocess":
        if func in _SUBPROCESS_SPAWN:
            return "spawn"
        if func in _SUBPROCESS_IMPLICIT_SHELL:
            return "implicit"
    elif module == "os" and func in _OS_IMPLICIT_SHELL:
        return "implicit"
    elif module == "asyncio":
        if func in _ASYNCIO_SPAWN:
            return "spawn"
        if func in _ASYNCIO_IMPLICIT_SHELL:
            return "implicit"
    return None


def _shell_setting(call: ast.Call, implicit: bool) -> str:
    if implicit:
        return SHELL_TRUE
    for kw in call.keywords:
        if kw.arg == "shell":
            value = kw.value
            if isinstance(value, ast.Constant):
                return SHELL_TRUE if value.value else SHELL_FALSE
            return SHELL_DYNAMIC
    if any(kw.arg is None for kw in call.keywords):  # **kwargs could carry shell=
        return SHELL_DYNAMIC
    return SHELL_DEFAULT


def subprocess_call_sites(path: Union[str, Path]) -> List[Dict[str, Any]]:
    """Every subprocess / os.system / os.popen / asyncio subprocess call in ``path``, by line.

    Raises ValueError when the file cannot be read or parsed (fail-closed for the audit)."""
    tree, problem = _parse(Path(path))
    if tree is None:
        raise ValueError(f"{path}: {problem}")
    modules, names = _spawn_aliases(tree)
    sites: List[Dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        dotted = ""
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in modules:
            dotted = f"{modules[func.value.id]}.{func.attr}"
        elif isinstance(func, ast.Name) and func.id in names:
            dotted = names[func.id]
        if not dotted:
            continue
        kind = _classify_func(dotted)
        if kind is None:
            continue
        sites.append({"line": node.lineno, "func": dotted,
                      "shell": _shell_setting(node, implicit=kind == "implicit")})
    sites.sort(key=lambda s: (s["line"], s["func"]))
    return sites


def exec_call_sites(repo_root: Union[str, Path]) -> List[Dict[str, Any]]:
    """Every subprocess call site in ``osiris_cli/exec_kernel.py``: {line, func, shell}."""
    return subprocess_call_sites(Path(repo_root) / EXEC_KERNEL_PATH)


def audit_seams(repo_root: Union[str, Path], seams: Optional[Sequence[Seam]] = None) -> List[str]:
    """Static problems with the seam table against the tree at ``repo_root``; [] when clean."""
    root = Path(repo_root)
    table: Sequence[Seam] = SEAMS if seams is None else seams
    problems: List[str] = []
    seen_ids: Dict[str, int] = {}
    trees: Dict[str, Tuple[Optional[ast.Module], str]] = {}

    def tree_for(rel: str) -> Tuple[Optional[ast.Module], str]:
        if rel not in trees:
            path = root / rel
            trees[rel] = _parse(path) if path.is_file() else (None, "does not exist")
        return trees[rel]

    for seam in table:
        seen_ids[seam.seam_id] = seen_ids.get(seam.seam_id, 0) + 1
        contract = seam.contract.to_dict()
        if tuple(contract) != SEAM_FIELDS:
            problems.append(f"{seam.seam_id}: contract fields {tuple(contract)} != SEAM_FIELDS")
        for name in SEAM_FIELDS:
            value = contract.get(name)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"{seam.seam_id}: contract field {name!r} is missing or empty")
        if seam.kind not in SEAM_KINDS:
            problems.append(f"{seam.seam_id}: unknown kind {seam.kind!r}")
        tree, why = tree_for(seam.source_path)
        if tree is None:
            problems.append(f"{seam.seam_id}: source {seam.source_path} {why}")
        elif not _defines(tree, seam.symbol):
            problems.append(f"{seam.seam_id}: symbol {seam.symbol!r} is not defined in {seam.source_path}")
        if not (root / seam.test_path).is_file():
            problems.append(f"{seam.seam_id}: test {seam.test_path} does not exist")

    for seam_id, count in sorted(seen_ids.items()):
        if count > 1:
            problems.append(f"{seam_id}: seam_id used {count} times")

    if seams is None:
        covered = {s.symbol for s in table if s.source_path.startswith(_RT)}
        for symbol in RUNTIME_SYMBOLS:
            if symbol not in covered:
                problems.append(f"runtime symbol {symbol!r} has no seam")
        init_tree, why = tree_for(RUNTIME_INIT_PATH)
        if init_tree is None:
            problems.append(f"{RUNTIME_INIT_PATH} {why}")
        else:
            for seam in table:
                if seam.symbol not in RUNTIME_SYMBOLS or not seam.source_path.startswith(_RT):
                    continue
                module = _runtime_reexport_module(init_tree, seam.symbol)
                expected = Path(seam.source_path).stem
                if module != expected:
                    problems.append(f"{seam.seam_id}: {RUNTIME_INIT_PATH} re-exports {seam.symbol!r} from "
                                    f"{module!r}, contract says {expected!r}")

    shell_paths = [EXEC_KERNEL_PATH] + sorted({s.source_path for s in table if s.shell_false_required}
                                              - {EXEC_KERNEL_PATH})
    for rel in shell_paths:
        path = root / rel
        if not path.is_file():
            problems.append(f"{rel}: does not exist; shell=False cannot be checked")
            continue
        try:
            sites = subprocess_call_sites(path)
        except ValueError as exc:
            problems.append(f"{rel}: shell=False cannot be checked ({exc})")
            continue
        for site in sites:
            if site["shell"] in (SHELL_TRUE, SHELL_DYNAMIC):
                problems.append(f"{rel}:{site['line']}: {site['func']} runs with shell={site['shell']}")
        if rel == EXEC_KERNEL_PATH and not sites:
            problems.append(f"{rel}: no subprocess call site found (expected the shell=False spawn in run)")
    return problems


__all__ = [
    "EXEC_KERNEL_PATH",
    "RUNTIME_SYMBOLS",
    "SEAMS",
    "SEAM_FIELDS",
    "SEAM_KINDS",
    "Seam",
    "SeamContract7Field",
    "audit_seams",
    "exec_call_sites",
    "seam_nodes",
    "subprocess_call_sites",
]
