"""The governance stack every runtime agent runs inside.

This module is OSIRIS's own; it has no counterpart in the source framework. It binds the runtime's
middleware hooks to the governance code osiris-cli already has, without changing that code:

========================  ==========  ==============================================================
Middleware                Hook        Existing OSIRIS code it applies
========================  ==========  ==============================================================
RunRecordMiddleware       agent       ``task_context``: intake context, ``task_open``/``task_close``
                                      in ``$OSIRIS_HOME/tasks/task_runs.jsonl``, the BudgetMeter
IntentGateMiddleware      agent       ``intent_router.assess`` (via the context's risk tier) and the
                                      runtime policy's blocked / grant-required tiers
EvidenceFirewallMid...    agent       ``orchestration.evidence_firewall.check_report`` on the answer
BudgetChatMiddleware      chat        ``BudgetMeter.begin_step`` / ``charge_tokens``
ProvenanceChatMiddleware  chat        requested vs. actual model, prompt and response SHA-256
ToolPolicyMiddleware      function    run permissions, workspace confinement, credential-name rule,
                                      ``orchestration.governance_scope`` for writes,
                                      ``orchestration.ast_firewall`` (SYS-025) for code arguments,
                                      approval for ``always_require`` tools, ``BudgetMeter``
========================  ==========  ==============================================================

The stack is installed first on every agent. It can be left out only when
``osiris_cli/policy/runtime_policy.json`` says ``"governance_required": false``; no constructor
argument or flag overrides that. Every decision is fail-closed: a missing ledger, meter or policy
aborts the run with ``MiddlewareFailure`` rather than running ungoverned.
"""

from __future__ import annotations

import asyncio
import dataclasses
import fnmatch
import inspect
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Union

from osiris_cli import task_context
from osiris_cli.orchestration import ast_firewall, governance_scope
from osiris_cli.orchestration.evidence_firewall import check_report

from ._middleware import (
    AgentContext,
    AgentMiddleware,
    CallNext,
    ChatContext,
    ChatMiddleware,
    FunctionInvocationContext,
    FunctionMiddleware,
    MiddlewareFailure,
    MiddlewareTermination,
)
from ._telemetry import (
    TelemetryAgentMiddleware,
    TelemetryChatMiddleware,
    TelemetryFunctionMiddleware,
)
from ._tools import APPROVAL_ALWAYS, FunctionTool
from ._types import (
    ROLE_ASSISTANT,
    ROLE_USER,
    AgentResponse,
    ChatResponse,
    Content,
    Message,
    sha256_json,
)

POLICY_SCHEMA = "osiris.runtime-policy.v1"
DEFAULT_POLICY_PATH = Path(__file__).resolve().parent.parent / "policy" / "runtime_policy.json"
GOVERNANCE_AUTHOR = "osiris.governance"


class GovernancePolicyError(RuntimeError):
    """The runtime policy is missing or malformed. Treated as a refusal to run."""


class GovernanceRequiredError(RuntimeError):
    """An agent was built without governance while the runtime policy requires it."""


def load_runtime_policy(path: Optional[Union[str, "os.PathLike[str]"]] = None) -> Dict[str, Any]:
    p = Path(path) if path is not None else DEFAULT_POLICY_PATH
    try:
        with open(p, encoding="utf-8") as f:
            policy = json.load(f)
    except (OSError, ValueError) as exc:
        raise GovernancePolicyError(f"runtime policy {p} cannot be read ({exc})") from None
    if not isinstance(policy, dict) or policy.get("schema") != POLICY_SCHEMA:
        raise GovernancePolicyError(f"runtime policy {p} is not a {POLICY_SCHEMA} document")
    for key, kind in (("governance_required", bool), ("blocked_risk_tiers", list),
                      ("grant_required_risk_tiers", list), ("credential_name_patterns", list)):
        if not isinstance(policy.get(key), kind):
            raise GovernancePolicyError(f"runtime policy {p}: '{key}' must be a {kind.__name__}")
    unknown = [t for t in policy["blocked_risk_tiers"] + policy["grant_required_risk_tiers"]
               if t not in task_context.RISK_TIERS]
    if unknown:
        raise GovernancePolicyError(f"runtime policy {p}: unknown risk tiers {unknown}")
    return policy


def osiris_home() -> Path:
    """``$OSIRIS_HOME``, else ``~/.osiris``, resolved."""
    return Path(os.environ.get("OSIRIS_HOME") or (Path.home() / ".osiris")).resolve()


@dataclass
class ApprovalRequest:
    """Something a human must approve: a run at a grant-required risk tier, a tool marked
    ``always_require``, or a command ``exec_policy`` classifies ASK."""

    kind: str
    summary: str
    details: Dict[str, Any] = field(default_factory=dict)


ApprovalHandler = Callable[[ApprovalRequest], Union[bool, Awaitable[bool]]]


async def ask_approval(handler: Optional[ApprovalHandler], request: ApprovalRequest) -> bool:
    """True only if a handler exists and returns exactly ``True``. No handler means no approval."""
    if handler is None:
        return False
    answer = handler(request)
    if inspect.isawaitable(answer):
        answer = await answer
    return answer is True


@dataclass
class PolicyRefusal:
    """The result of a tool call the governance stack refused. The tool loop turns it into a
    function result whose error text the model sees."""

    refusal_reason: str
    tool: str


@dataclass
class GovernanceConfig:
    """What one agent's runs may do, and where they are recorded.

    Permissions are a ceiling the operator sets in code or on the command line, never derived from
    the prompt. ``workspace_root`` defaults to the current directory; ``ledger_path`` and
    ``exchange_log`` default to the canonical files under ``$OSIRIS_HOME``. ``budget`` lowers the
    risk tier's caps (``max_steps``, ``max_tool_calls``, ...) and can never raise them."""

    workspace_root: Optional[str] = None
    propose_writes: bool = False
    run_commands: bool = False
    external_actions: bool = False
    hardware_actions: bool = False
    approval_handler: Optional[ApprovalHandler] = None
    ledger_path: Optional[str] = None
    exchange_log: Optional[str] = None
    kind: str = "agent"
    budget: Dict[str, Any] = field(default_factory=dict)
    policy_path: Optional[str] = None
    assess: Optional[Callable[[str], Any]] = None

    def root(self) -> Path:
        return Path(self.workspace_root or os.getcwd()).resolve()

    def resolved_ledger_path(self) -> str:
        return self.ledger_path or str(osiris_home() / "tasks" / "task_runs.jsonl")

    def resolved_exchange_log(self) -> str:
        return self.exchange_log or str(osiris_home() / "living" / "exchanges.jsonl")

    def permissions(self) -> task_context.Permissions:
        base = task_context.permissions(read=True, propose_writes=self.propose_writes, run_commands=self.run_commands)
        return dataclasses.replace(base, external_actions=self.external_actions, hardware_actions=self.hardware_actions)


def _refusal_response(context: AgentContext, reason: str) -> AgentResponse:
    message = Message(ROLE_ASSISTANT, [Content.from_text(f"Refused by OSIRIS governance: {reason}")],
                      author_name=GOVERNANCE_AUTHOR)
    return AgentResponse(messages=[message], agent_name=context.run.agent_name, run_id=context.run.run_id,
                         status="BLOCKED", governance={"refusal": reason})


def _require(context: Any, key: str, who: str) -> Any:
    value = context.run.metadata.get(key)
    if value is None:
        raise MiddlewareFailure(f"{who} needs '{key}' from RunRecordMiddleware; refusing to run ungoverned")
    return value


class RunRecordMiddleware(AgentMiddleware):
    """L0 intake and L8 ledger: mint the task context, write ``task_open`` before anything runs and
    ``task_close`` after, whatever happens. No ledger record, no run."""

    def __init__(self, config: GovernanceConfig) -> None:
        self.config = config

    async def process(self, context: AgentContext, call_next: CallNext) -> None:
        text = "\n".join(m.text for m in context.messages if m.role == ROLE_USER and m.text) or "(no user text)"
        perms = self.config.permissions()
        try:
            tctx = task_context.new_context(text, kind=self.config.kind, perms=perms,
                                            exchange_log=self.config.resolved_exchange_log(),
                                            assess=self.config.assess, **self.config.budget)
        except (task_context.TaskContextError, TypeError, ValueError) as exc:
            raise MiddlewareFailure(f"BLOCKED (context_invalid): {exc}") from exc
        ledger = task_context.TaskLedger(self.config.resolved_ledger_path())
        try:
            ledger.open(tctx)
        except task_context.TaskLedgerError as exc:
            raise MiddlewareFailure(f"BLOCKED (ledger_unavailable): {exc}") from exc
        meter = tctx.meter()
        run = context.run
        run.run_id = tctx.run_id
        run.metadata["task_context"] = tctx
        run.metadata["meter"] = meter
        run.governance["run_record"] = {"run_id": tctx.run_id, "kind": tctx.kind, "risk_tier": tctx.risk_tier,
                                        "cost_class": tctx.cost_class, "risk_reasons": list(tctx.risk_reasons),
                                        "context_sha256": tctx.context_sha256,
                                        "ledger": self.config.resolved_ledger_path()}
        blocked = task_context.require(tctx, propose_writes=perms.propose_writes, run_commands=perms.run_commands)
        status = "ERROR"
        try:
            if blocked is not None:
                run.stop, run.status = blocked, blocked.status
                context.result = _refusal_response(context, str(blocked))
                status = blocked.status
            else:
                try:
                    await call_next()
                except MiddlewareTermination as termination:
                    # Graceful stop further in (a refused intent, a budget stop): record it, keep its result.
                    if context.result is None:
                        context.result = termination.result
                # Only a stop that actually ended the run (set by the budget or tool-policy
                # middleware) marks it STOPPED_BUDGET; a run that finished its answer is not relabelled.
                result = context.result
                if run.status:
                    status = run.status
                elif run.stop is not None:
                    status = run.stop.status
                elif isinstance(result, AgentResponse):
                    status = result.status
                else:
                    status = "BLOCKED"
        finally:
            usage = dict(meter.usage())
            usage["telemetry"] = run.recorder.summary()
            usage["governance"] = {
                "evidence_decision": run.governance.get("evidence_decision"),
                "refusals": len(run.governance.get("refusals", [])),
                "tool_calls_allowed": len(run.governance.get("tool_calls", [])),
                "model_calls": len(run.governance.get("provenance", [])),
                "provenance": list(run.governance.get("provenance", [])),
            }
            try:
                ledger.close(tctx, status, stop=run.stop, usage=usage, detail=f"agent {run.agent_name}")
            except task_context.TaskLedgerError as exc:
                run.governance["ledger_close_error"] = str(exc)
                raise MiddlewareFailure(f"task_close could not be written: {exc}") from exc
        if isinstance(context.result, AgentResponse):
            context.result.status = status
            context.result.run_id = tctx.run_id


class IntentGateMiddleware(AgentMiddleware):
    """L1: refuse runs at a blocked risk tier; ask for a grant at a grant-required tier."""

    def __init__(self, config: GovernanceConfig, policy: Mapping[str, Any]) -> None:
        self.config = config
        self.policy = policy

    async def process(self, context: AgentContext, call_next: CallNext) -> None:
        tctx = _require(context, "task_context", "IntentGateMiddleware")
        tier = tctx.risk_tier
        reason = ""
        if tier in self.policy["blocked_risk_tiers"]:
            reason = f"risk tier {tier} is blocked by the runtime policy"
        elif tier in self.policy["grant_required_risk_tiers"]:
            granted = await ask_approval(self.config.approval_handler, ApprovalRequest(
                "risk_tier", f"run '{context.run.agent_name}' at risk tier {tier}",
                {"risk_reasons": list(tctx.risk_reasons), "cost_class": tctx.cost_class}))
            context.run.note("grants", {"kind": "risk_tier", "tier": tier, "granted": granted})
            if not granted:
                reason = f"risk tier {tier} needs a human grant and none was given"
        if reason:
            context.run.status = "BLOCKED"
            context.run.note("refusals", {"gate": "intent", "reason": reason,
                                          "risk_reasons": list(tctx.risk_reasons)})
            raise MiddlewareTermination(reason, result=_refusal_response(context, reason))
        await call_next()


class EvidenceFirewallMiddleware(AgentMiddleware):
    """L3: run the answer through the evidence firewall. Non-ACCEPT decisions are flagged on the
    response (``governance['evidence']``), never silently dropped."""

    async def process(self, context: AgentContext, call_next: CallNext) -> None:
        try:
            await call_next()
        except MiddlewareTermination as termination:
            if context.result is None:
                context.result = termination.result
            raise
        finally:
            result = context.result
            if isinstance(result, AgentResponse) and result.text:
                firewall = check_report(result.text, evidence=context.run.metadata.get("execution_evidence"),
                                        artifacts=context.run.metadata.get("evidence_artifacts"))
                decision = firewall.decision
                result.governance["evidence"] = {"decision": decision,
                                                 "findings": [dataclasses.asdict(f) for f in firewall.findings]}
                context.run.governance["evidence_decision"] = decision


class BudgetChatMiddleware(ChatMiddleware):
    """Each model call is a step against the task budget; reported tokens are charged after it."""

    async def process(self, context: ChatContext, call_next: CallNext) -> None:
        meter = _require(context, "meter", "BudgetChatMiddleware")
        stop = meter.begin_step()
        if stop is not None:
            context.run.stop, context.run.status = stop, stop.status
            context.run.note("stops", str(stop))
            raise MiddlewareTermination(str(stop))
        await call_next()
        if isinstance(context.result, ChatResponse):
            meter.charge_tokens(context.result.usage.total_token_count, text=context.result.text)


class ProvenanceChatMiddleware(ChatMiddleware):
    """Record which model was asked, which answered, and digests of what went in and came out."""

    async def process(self, context: ChatContext, call_next: CallNext) -> None:
        requested = context.options.get("model") or getattr(context.client, "model_id", "") or ""
        entry: Dict[str, Any] = {"requested_model": requested,
                                 "prompt_sha256": sha256_json([m.content_dict() for m in context.messages]),
                                 "tools_offered": [t.name for t in context.tools]}
        try:
            await call_next()
        finally:
            result = context.result
            if isinstance(result, ChatResponse):
                entry["actual_model"] = result.model_id
                entry["response_sha256"] = sha256_json(result.to_dict())
                entry["model_mismatch"] = bool(requested and result.model_id and requested != result.model_id)
            context.run.note("provenance", entry)


class ToolPolicyMiddleware(FunctionMiddleware):
    """The innermost function middleware: it checks exactly the arguments that will run.

    Order: task budget, effects against the run's permissions, path arguments (workspace
    confinement, credential names, governance-protected write targets), code arguments (SYS-025 AST
    firewall), then approval for ``always_require`` tools and for every tool with the ``write``
    effect (``propose_writes`` permits writes; each write still needs the operator's approval). A
    refusal does not run the tool; the model is told why and may continue."""

    def __init__(self, config: GovernanceConfig, policy: Mapping[str, Any]) -> None:
        self.config = config
        self.patterns = [p.lower() for p in policy["credential_name_patterns"]]

    def path_problem(self, value: Any, write: bool) -> str:
        if not isinstance(value, str) or not value or "\x00" in value:
            return "path argument is not a usable string"
        root = self.config.root()
        candidate = Path(value)
        resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
        try:
            relative = resolved.relative_to(root)
        except ValueError:
            return f"'{value}' resolves outside the workspace {root}"
        for part in relative.parts:
            if any(fnmatch.fnmatch(part.lower(), pat) for pat in self.patterns):
                return f"'{value}' names a credential-shaped file ({part}); it is never read or written"
        if write:
            protected = governance_scope.protected_reason(str(resolved), roots=[str(root)])
            if protected:
                return f"write refused: {protected}"
        return ""

    def _refuse(self, context: FunctionInvocationContext, reason: str) -> None:
        context.result = PolicyRefusal(reason, context.function.name)
        context.run.note("refusals", {"gate": "tool", "tool": context.function.name,
                                      "call_id": context.call_id, "reason": reason})

    async def process(self, context: FunctionInvocationContext, call_next: CallNext) -> None:
        tool: FunctionTool = context.function
        parameters = inspect.signature(tool.func).parameters
        for name in tool.path_params + tool.write_params + tool.code_params:
            parameter = parameters.get(name)
            if name not in context.arguments and parameter is not None \
                    and parameter.default is not inspect.Parameter.empty:
                context.arguments[name] = parameter.default
        tctx = _require(context, "task_context", "ToolPolicyMiddleware")
        meter = _require(context, "meter", "ToolPolicyMiddleware")
        stop = meter.begin_tool_call()
        if stop is not None:
            context.run.stop, context.run.status = stop, stop.status
            context.run.note("stops", str(stop))
            raise MiddlewareTermination(str(stop), result=PolicyRefusal(str(stop), tool.name))
        perms = tctx.permissions
        allowed = {"write": perms.propose_writes, "exec": perms.run_commands, "network": perms.external_actions,
                   "hardware": perms.hardware_actions}
        for effect in tool.effects:
            if effect in allowed and not allowed[effect]:
                meter.note(False)
                return self._refuse(context, f"effect '{effect}' is not permitted for this run")
        for name in tool.path_params + tool.write_params:
            if name in context.arguments and context.arguments[name] is not None:
                problem = self.path_problem(context.arguments[name], write=name in tool.write_params)
                if problem:
                    meter.note(False)
                    return self._refuse(context, problem)
        for name in tool.code_params:
            source = context.arguments.get(name)
            if source is None:
                continue
            clean, violations = ast_firewall.check(source) if isinstance(source, str) else (False, [])
            if not clean:
                found = ", ".join(f"{v.kind} {v.name} (line {v.line})" for v in violations[:5]) or "does not parse"
                meter.note(False)
                return self._refuse(context, f"SYS-025 AST firewall refused '{name}': {found}")
        if tool.approval_mode == APPROVAL_ALWAYS or "write" in tool.effects:
            granted = await ask_approval(self.config.approval_handler, ApprovalRequest(
                "tool", f"call tool '{tool.name}'",
                {"arguments": dict(context.arguments), "effects": list(tool.effects)}))
            context.run.note("grants", {"kind": "tool", "tool": tool.name, "granted": granted})
            if not granted:
                meter.note(False)
                return self._refuse(context, f"tool '{tool.name}' requires approval and none was given")
        context.run.note("tool_calls", {"tool": tool.name, "call_id": context.call_id,
                                        "arguments_sha256": sha256_json(context.arguments)})
        try:
            await call_next()
        except Exception:
            meter.note(False)
            raise
        meter.note(True)


@dataclass
class GovernanceStack:
    """The middleware the governance stack contributes to each pipeline. ``function_inner`` runs
    after any user function middleware, so it checks the arguments that will actually execute."""

    agent: List[Any]
    chat: List[Any]
    function_outer: List[Any]
    function_inner: List[Any]
    config: GovernanceConfig
    policy: Dict[str, Any]

    @classmethod
    def build(cls, config: Optional[GovernanceConfig] = None) -> "GovernanceStack":
        config = config or GovernanceConfig()
        policy = load_runtime_policy(config.policy_path)
        return cls(
            agent=[RunRecordMiddleware(config), TelemetryAgentMiddleware(), IntentGateMiddleware(config, policy),
                   EvidenceFirewallMiddleware()],
            chat=[TelemetryChatMiddleware(), BudgetChatMiddleware(), ProvenanceChatMiddleware()],
            function_outer=[TelemetryFunctionMiddleware()],
            function_inner=[ToolPolicyMiddleware(config, policy)],
            config=config, policy=policy,
        )


def governance_disabled_allowed(policy_path: Optional[str] = None) -> bool:
    return not load_runtime_policy(policy_path)["governance_required"]


def make_exec_tool(config: GovernanceConfig, *, journal_path: Optional[str] = None,
                   timeout_s: Optional[float] = None) -> FunctionTool:
    """A ``run_command`` tool whose every call goes through ``exec_policy`` and ``exec_kernel``:
    classification (ALLOW / ASK / DENY), ``shell=False``, a scrubbed environment and one receipt in
    the exec journal. ASK is put to the governance approval handler; DENY never spawns."""
    from osiris_cli import exec_kernel
    from osiris_cli.exec_policy import CommandRequest

    def confirm_in_thread(loop: asyncio.AbstractEventLoop) -> Callable[[str, Any], bool]:
        def confirm(summary: str, classification: Any) -> bool:
            request = ApprovalRequest("command", summary, {"tier": classification.tier,
                                                           "reasons": list(classification.reasons)})
            future = asyncio.run_coroutine_threadsafe(ask_approval(config.approval_handler, request), loop)
            return future.result()
        return confirm

    async def run_command(argv: List[str]) -> Dict[str, Any]:
        """Run one program (argv list, no shell) inside the workspace and return its exit code and output."""
        if not argv or not all(isinstance(a, str) and a for a in argv):
            raise ValueError("argv must be a non-empty list of non-empty strings")
        root = str(config.root())
        request = CommandRequest(argv=tuple(argv), cwd=root, origin="model", timeout_s=timeout_s, root=root)
        journal = exec_kernel.ExecJournal(Path(journal_path) if journal_path else exec_kernel.default_journal_path())
        loop = asyncio.get_running_loop()
        result = await asyncio.to_thread(exec_kernel.run, request, confirm_in_thread(loop), journal)
        return {"decision": result.decision, "exit_code": result.exit_code, "stdout": result.stdout_view,
                "stderr": result.stderr_view, "timed_out": result.timed_out, "receipt_id": result.receipt_id,
                "reasons": list(result.reasons)}

    return FunctionTool(run_command, name="run_command", effects=("exec",))


__all__ = [
    "ApprovalHandler", "ApprovalRequest", "BudgetChatMiddleware", "EvidenceFirewallMiddleware", "GovernanceConfig",
    "GovernancePolicyError", "GovernanceRequiredError", "GovernanceStack", "IntentGateMiddleware", "PolicyRefusal",
    "ProvenanceChatMiddleware", "RunRecordMiddleware", "ToolPolicyMiddleware", "ask_approval",
    "governance_disabled_allowed", "load_runtime_policy", "make_exec_tool", "osiris_home",
]
