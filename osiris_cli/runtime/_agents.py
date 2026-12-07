# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_agents.py (Agent.run / run_stream around three middleware
# pipelines, session history and context providers) and _tools.py (the function-invocation loop:
# round-trip, call-count, wall-time and consecutive-error limits, unknown-call handling, error
# results without exception detail by default, settling a batch when the loop stops).
# MIT License, Copyright (c) Microsoft Corporation. See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""The agent: a model, tools, and the governed loop between them.

``Agent.run`` builds one ``RunState`` and runs the agent pipeline (governance first, then the
caller's agent middleware) around the core loop. Each model call goes through the chat pipeline;
each tool call through the function pipeline, whose innermost link is the governance tool policy.

Deliberate differences from the source:

* Tool calls in one model response run sequentially, in the model's order, so the ledger and the
  budget see one deterministic sequence.
* Approval is decided in the run by the governance ``approval_handler`` (no handler, no approval)
  instead of by returning approval requests to the caller; there is no stored approval to replay.
* ``run_stream`` is buffered: updates are released only after every agent middleware, including
  the evidence firewall, has passed the run. The source's unbuffered mode lets a stream reach the
  consumer before result gates run.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Sequence, Union

from ._clients import ChatClient
from ._governance import (
    GovernanceConfig,
    GovernanceRequiredError,
    GovernanceStack,
    PolicyRefusal,
    governance_disabled_allowed,
)
from ._middleware import (
    KIND_AGENT,
    KIND_CHAT,
    KIND_FUNCTION,
    AgentContext,
    ChatContext,
    FunctionInvocationContext,
    MiddlewareFailure,
    MiddlewarePipeline,
    MiddlewareTermination,
    RunState,
    middleware_kind,
)
from ._sessions import AgentSession, ContextProvider, HistoryProvider
from ._telemetry import SpanRecorder, otel_tracer
from ._tools import FunctionTool, InvocationConfig, ToolArgumentError, normalize_tools
from ._types import (
    FINISH_STOP,
    ROLE_SYSTEM,
    ROLE_TOOL,
    AgentResponse,
    AgentResponseUpdate,
    ChatResponse,
    Content,
    Message,
    MessageInput,
    UsageDetails,
    normalize_messages,
)

_NOT_EXECUTED = "Not executed: the run stopped before this call."


class Agent:
    """A governed agent.

    ``governance`` is a ``GovernanceConfig`` (or a prebuilt ``GovernanceStack``); left out, a default
    read-only configuration is used. ``governance=False`` is accepted only when the runtime policy
    has ``"governance_required": false``. ``middleware`` mixes agent, chat and function middleware;
    each item goes to its own pipeline, inside the governance stack."""

    def __init__(self, client: ChatClient, *, name: str = "osiris-agent", instructions: str = "",
                 tools: Sequence[Any] = (), middleware: Sequence[Any] = (),
                 governance: Union[None, bool, GovernanceConfig, GovernanceStack] = None,
                 context_providers: Sequence[ContextProvider] = (), invocation: Optional[InvocationConfig] = None,
                 options: Optional[Mapping[str, Any]] = None, agent_id: Optional[str] = None) -> None:
        if not isinstance(client, ChatClient):
            raise TypeError("client must be a ChatClient")
        self.client = client
        self.name = name
        self.id = agent_id or uuid.uuid4().hex
        self.instructions = instructions
        self.tools: List[FunctionTool] = normalize_tools(tools)
        self._tool_map: Dict[str, FunctionTool] = {t.name: t for t in self.tools}
        self.context_providers = list(context_providers)
        self.invocation = invocation or InvocationConfig()
        self.options: Dict[str, Any] = dict(options or {})
        if governance is False:
            if not governance_disabled_allowed():
                raise GovernanceRequiredError("the runtime policy requires governance; "
                                              "edit osiris_cli/policy/runtime_policy.json to change that")
            self.governance: Optional[GovernanceStack] = None
        elif governance is None or governance is True:
            self.governance = GovernanceStack.build(GovernanceConfig())
        elif isinstance(governance, GovernanceConfig):
            self.governance = GovernanceStack.build(governance)
        elif isinstance(governance, GovernanceStack):
            self.governance = GovernanceStack.build(governance.config)
        else:
            raise TypeError("governance must be a GovernanceConfig, a GovernanceStack, None, or False")
        self._user_middleware: List[Any] = list(middleware)
        user: Dict[str, List[Any]] = {KIND_AGENT: [], KIND_CHAT: [], KIND_FUNCTION: []}
        for item in middleware:
            user[middleware_kind(item)].append(item)
        g = self.governance
        self._agent_pipeline = MiddlewarePipeline(KIND_AGENT, (g.agent if g else []) + user[KIND_AGENT])
        self._chat_pipeline = MiddlewarePipeline(KIND_CHAT, (g.chat if g else []) + user[KIND_CHAT])
        self._function_pipeline = MiddlewarePipeline(
            KIND_FUNCTION, (g.function_outer if g else []) + user[KIND_FUNCTION] + (g.function_inner if g else []))

    def __repr__(self) -> str:
        return f"Agent({self.name!r}, tools={[t.name for t in self.tools]}, governed={self.governance is not None})"

    def clone(self, *, name: Optional[str] = None, extra_tools: Sequence[Any] = (),
              extra_middleware: Sequence[Any] = ()) -> "Agent":
        """A new agent with this one's client, instructions, governance configuration, settings and
        middleware, plus ``extra_tools`` and ``extra_middleware`` (placed after this agent's own,
        still inside the governance stack). Orchestrations use it to add handoff tools."""
        return Agent(self.client, name=name or self.name, instructions=self.instructions,
                     tools=list(self.tools) + list(extra_tools),
                     middleware=list(self._user_middleware) + list(extra_middleware),
                     governance=self.governance.config if self.governance is not None else False,
                     context_providers=self.context_providers, invocation=self.invocation, options=self.options)

    @property
    def pipelines(self) -> Dict[str, List[str]]:
        """Middleware names per pipeline, outermost first."""
        return {"agent": self._agent_pipeline.names, "chat": self._chat_pipeline.names,
                "function": self._function_pipeline.names}

    def new_session(self, session_id: Optional[str] = None, *,
                    history: Optional[HistoryProvider] = None) -> AgentSession:
        return AgentSession(session_id, history=history)

    async def run(self, messages: MessageInput = None, *, session: Optional[AgentSession] = None,
                  options: Optional[Mapping[str, Any]] = None) -> AgentResponse:
        return await self._run(messages, session=session, options=options, stream=False)

    async def run_stream(self, messages: MessageInput = None, *, session: Optional[AgentSession] = None,
                         options: Optional[Mapping[str, Any]] = None) -> AsyncIterator[AgentResponseUpdate]:
        """Buffered streaming: one update per new message, released after governance passed the run."""
        response = await self._run(messages, session=session, options=options, stream=True)
        for message in response.messages:
            yield AgentResponseUpdate(contents=list(message.contents), role=message.role, agent_name=self.name,
                                      message_id=message.message_id, run_id=response.run_id)

    def run_sync(self, messages: MessageInput = None, *, session: Optional[AgentSession] = None,
                 options: Optional[Mapping[str, Any]] = None) -> AgentResponse:
        """``run`` for synchronous callers such as the REPL. Not usable inside a running event loop."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.run(messages, session=session, options=options))
        raise RuntimeError("run_sync() was called inside a running event loop; await run() instead")

    async def _run(self, messages: MessageInput, *, session: Optional[AgentSession],
                   options: Optional[Mapping[str, Any]], stream: bool) -> AgentResponse:
        run = RunState(run_id=uuid.uuid4().hex, agent_name=self.name, recorder=SpanRecorder(otel_tracer()))
        context = AgentContext(agent=self, messages=normalize_messages(messages), run=run, session=session,
                               options={**self.options, **dict(options or {})}, stream=stream)
        result = await self._agent_pipeline.execute(context, self._run_core)
        if not isinstance(result, AgentResponse):
            result = AgentResponse(agent_name=self.name, run_id=run.run_id, status=run.status or "BLOCKED")
        result.run_id = run.run_id
        result.governance = {**run.governance, **result.governance}
        result.telemetry = run.recorder.to_dicts()
        return result

    async def _run_core(self, context: AgentContext) -> AgentResponse:
        session: Optional[AgentSession] = context.session
        history = await session.history.get_messages(session.session_id) if session is not None else []
        instructions = [self.instructions] if self.instructions else []
        extra: List[Message] = []
        for provider in self.context_providers:
            additions = await provider.before_run(session, context.messages)
            instructions.extend(i for i in additions.instructions if i)
            extra.extend(additions.messages)
        conversation: List[Message] = ([Message.system("\n\n".join(instructions))] if instructions else []) \
            + [m for m in history if m.role != ROLE_SYSTEM] + extra + list(context.messages)
        new_messages: List[Message] = []
        usage = UsageDetails()
        finish = FINISH_STOP
        model_id = ""
        cfg = self.invocation
        started = time.monotonic()
        calls_made = 0
        consecutive_errors = 0
        offer_tools = bool(self.tools)
        tool_rounds = 0
        while True:
            tools = self.tools if offer_tools else []
            chat = ChatContext(client=self.client, messages=conversation, run=context.run, options=context.options,
                               tools=tools, session=session)
            response = await self._chat_pipeline.execute(chat, self._call_client)
            if not isinstance(response, ChatResponse):
                break  # chat middleware ended the run (for example, the step budget)
            usage = usage + response.usage
            finish, model_id = response.finish_reason, response.model_id or model_id
            conversation.extend(response.messages)
            new_messages.extend(response.messages)
            calls = response.function_calls
            if not calls or not offer_tools:
                break
            tool_rounds += 1
            results, stopped, errors, calls_made = await self._invoke_batch(context, calls, calls_made)
            consecutive_errors = consecutive_errors + errors if errors == len(results) else 0
            tool_message = Message(ROLE_TOOL, results)
            conversation.append(tool_message)
            new_messages.append(tool_message)
            if stopped:
                break
            if tool_rounds >= cfg.max_iterations or consecutive_errors >= cfg.max_consecutive_errors \
                    or (cfg.max_function_calls is not None and calls_made >= cfg.max_function_calls) \
                    or (cfg.max_duration_seconds is not None and time.monotonic() - started >= cfg.max_duration_seconds):
                offer_tools = False  # one more model call, without tools, for a plain answer
        if session is not None:
            await session.history.add_messages(session.session_id, list(context.messages) + new_messages)
        response_out = AgentResponse(messages=new_messages, agent_name=self.name, run_id=context.run.run_id,
                                     usage=usage, finish_reason=finish, model_id=model_id,
                                     status=context.run.status or "SUCCESS")
        for provider in self.context_providers:
            await provider.after_run(session, context.messages, response_out)
        return response_out

    async def _call_client(self, chat: ChatContext) -> ChatResponse:
        return await chat.client.get_response(chat.messages, tools=chat.tools, options=chat.options)

    async def _invoke_batch(self, context: AgentContext, calls: List[Content], calls_made: int):
        """Run one response's tool calls in order. Returns (results, stopped, error_count, calls_made).
        When the run stops mid-batch every remaining call still gets a result, so history never holds
        a call without an answer."""
        cfg = self.invocation
        results: List[Content] = []
        errors = 0
        stopped = False
        for index, call in enumerate(calls):
            if stopped or (cfg.max_function_calls is not None and calls_made >= cfg.max_function_calls):
                results.append(Content.from_function_result(call.call_id, name=call.name, exception=_NOT_EXECUTED
                                                            if stopped else "Not executed: the tool-call limit was reached."))
                errors += 1
                continue
            tool = self._tool_map.get(call.name)
            if tool is None:
                if cfg.terminate_on_unknown_calls:
                    raise MiddlewareFailure(f"the model called an unknown tool {call.name!r}")
                results.append(Content.from_function_result(
                    call.call_id, name=call.name, exception=f'Error: Requested function "{call.name}" not found.'))
                errors += 1
                continue
            calls_made += 1
            try:
                # Validate before middleware sees the call (no approval prompt for a malformed call);
                # FunctionTool.invoke validates again whatever middleware passes on.
                arguments = tool.validate_arguments(call.arguments)
                invocation = FunctionInvocationContext(function=tool, arguments=arguments, run=context.run,
                                                       call_id=call.call_id, session=context.session)
                value = await self._function_pipeline.execute(invocation, self._invoke_tool)
            except MiddlewareTermination as termination:
                stopped = True
                value = termination.result if termination.result is not None else PolicyRefusal(str(termination), tool.name)
            except MiddlewareFailure:
                raise
            except ToolArgumentError as exc:
                detail = f" Exception: {exc}" if cfg.include_detailed_errors else ""
                results.append(Content.from_function_result(call.call_id, name=tool.name,
                                                            exception=f"Error: Argument parsing failed.{detail}"))
                errors += 1
                continue
            except Exception as exc:
                detail = f" Exception: {type(exc).__name__}: {exc}" if cfg.include_detailed_errors else ""
                results.append(Content.from_function_result(call.call_id, name=tool.name,
                                                            exception=f"Error: Function failed.{detail}"))
                errors += 1
                continue
            if isinstance(value, PolicyRefusal):
                results.append(Content.from_function_result(call.call_id, name=tool.name,
                                                            exception=f"Refused by policy: {value.refusal_reason}"))
                errors += 1
            else:
                results.append(Content.from_function_result(call.call_id, value, name=tool.name))
        return results, stopped, errors, calls_made

    async def _invoke_tool(self, invocation: FunctionInvocationContext) -> Any:
        return await invocation.function.invoke(invocation.arguments)
