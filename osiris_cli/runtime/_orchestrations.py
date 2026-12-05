# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_workflows/_agent_executor.py (an agent as an executor that
# passes the full conversation on) and python/packages/orchestrations/agent_framework_orchestrations/
# (_sequential.py, _concurrent.py, _group_chat.py, _handoff.py, _magentic.py: the five patterns, the
# concurrent default aggregator, handoff tools that end the agent's turn, the Magentic task ledger
# and progress ledger with stall and reset counts).
# MIT License, Copyright (c) Microsoft Corporation. See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Multi-agent patterns built on the workflow engine.

Every pattern's workflow is governed by default: a run opens and closes a ``workflow`` task in the
canonical task ledger, and each agent turn inside it is a governed agent run of its own.

Deliberate differences from the source, all about who decides:

* Group chat: the next speaker is chosen by a function you write (``selector``). The source's
  default manager can be a model; here a selector that names someone outside the group fails the
  run.
* Handoff: an agent gets a ``handoff_to_<name>`` tool only for the targets ``routes`` allows it.
  Calling one is a request; code checks it against ``routes`` and ``max_handoffs`` before the next
  agent runs. The handoff call and its result are removed from the conversation passed on.
* Magentic: the manager model proposes the plan and, each round, a progress ledger as JSON. Code
  parses it strictly, checks that ``next_speaker`` is in the team, counts stalls (an invalid or
  unparseable ledger counts as one), and stops at ``max_rounds`` or when stalls exceed
  ``max_stalls`` after ``max_resets`` re-plans. When a limit ends the run, no final answer is
  requested: the result says why it stopped and has no answer.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union

from ._agents import Agent
from ._checkpoints import CheckpointStorage, register_checkpoint_type
from ._governance import (
    GovernanceConfig,
    GovernanceRequiredError,
    PolicyRefusal,
    governance_disabled_allowed,
)
from ._middleware import FunctionInvocationContext, FunctionMiddleware, MiddlewareTermination
from ._tools import FunctionTool
from ._types import (
    CONTENT_FUNCTION_CALL,
    CONTENT_FUNCTION_RESULT,
    ROLE_ASSISTANT,
    ROLE_USER,
    AgentResponse,
    Content,
    Message,
)
from ._workflows import (
    DEFAULT_MAX_SUPERSTEPS,
    Executor,
    FunctionExecutor,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowError,
    handler,
    response_handler,
)

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
ConversationInput = Union[str, Message, List[Message]]


def conversation_of(value: Any) -> List[Message]:
    """A conversation from a workflow input or an agent result."""
    if isinstance(value, AgentResult):
        return list(value.conversation)
    if isinstance(value, str):
        return [Message.user(value)]
    if isinstance(value, Message):
        return [value]
    if isinstance(value, list) and all(isinstance(m, Message) for m in value):
        return list(value)
    raise WorkflowError(f"cannot make a conversation from {type(value).__name__}")


def resolve_governance(governance: Any) -> Optional[GovernanceConfig]:
    """Builders' rule, the same as ``Agent``'s: None means a default ``GovernanceConfig``; False is
    accepted only when the runtime policy has ``"governance_required": false``."""
    if governance is None or governance is True:
        return GovernanceConfig()
    if governance is False:
        if not governance_disabled_allowed():
            raise GovernanceRequiredError("the runtime policy requires governance; "
                                          "edit osiris_cli/policy/runtime_policy.json to change that")
        return None
    if isinstance(governance, GovernanceConfig):
        return governance
    raise TypeError("governance must be a GovernanceConfig, None, or False")


# ── an agent as an executor ─────────────────────────────────────────────────────────────────

@register_checkpoint_type
@dataclass
class AgentResult:
    """What an ``AgentExecutor`` passes on: the agent's response and the whole conversation so far."""

    executor_id: str
    response: AgentResponse
    conversation: List[Message] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.response.text


class AgentExecutor(Executor):
    """Runs a governed ``Agent`` on the conversation it receives (a string, a message, a list of
    messages, or an ``AgentResult``) and sends an ``AgentResult`` on; with no outgoing edge it
    yields the result as a workflow output instead."""

    def __init__(self, agent: Agent, *, id: Optional[str] = None, output: bool = False) -> None:  # noqa: A002
        if not isinstance(agent, Agent):
            raise TypeError("AgentExecutor wraps an Agent")
        self.agent = agent
        self.output = output
        super().__init__(id or agent.name)

    async def run_turn(self, conversation: List[Message]) -> AgentResult:
        response = await self.agent.run(conversation)
        _label(response.messages, self.agent.name)
        return AgentResult(self.id, response, list(conversation) + list(response.messages))

    @handler(input=Union[str, Message, List[Message], AgentResult])
    async def on_input(self, message: Any, ctx: WorkflowContext) -> None:
        result = await self.run_turn(conversation_of(message))
        if self.output or not ctx.has_outgoing_edges():
            await ctx.yield_output(result)
        if ctx.has_outgoing_edges():
            await ctx.send_message(result)


def _label(messages: List[Message], name: str) -> None:
    """Name the agent on its assistant messages, so a shared conversation shows who said what."""
    for m in messages:
        if m.role == ROLE_ASSISTANT and not m.author_name:
            m.author_name = name


def _participant(item: Any) -> Executor:
    if isinstance(item, Executor):
        return item
    if isinstance(item, Agent):
        return AgentExecutor(item)
    raise TypeError(f"a participant is an Agent or an Executor, not {type(item).__name__}")


def _unique(executors: Sequence[Executor], reserved: Sequence[str]) -> None:
    ids = [e.id for e in executors]
    if len(ids) < 1:
        raise WorkflowError("an orchestration needs at least one participant")
    if len(set(ids)) != len(ids):
        raise WorkflowError(f"participant names must be unique: {ids}")
    clash = set(ids) & set(reserved)
    if clash:
        raise WorkflowError(f"participant names {sorted(clash)} are reserved by the orchestration")


class _Builder:
    def __init__(self, name: str, governance: Any, checkpoint_storage: Optional[CheckpointStorage],
                 max_supersteps: int) -> None:
        self.name = name
        self.governance = resolve_governance(governance)
        self.checkpoint_storage = checkpoint_storage
        self.max_supersteps = max_supersteps

    def _builder(self, start: Executor) -> WorkflowBuilder:
        return WorkflowBuilder(name=self.name, start_executor=start, max_supersteps=self.max_supersteps,
                               checkpoint_storage=self.checkpoint_storage, governance=self.governance)


# ── sequential ──────────────────────────────────────────────────────────────────────────────

class SequentialBuilder(_Builder):
    """Each participant gets the conversation so far and adds its reply; the output is the full
    conversation (``List[Message]``). An ``Executor`` participant receives an ``AgentResult`` (or
    the input conversation, if first) and must send an ``AgentResult`` or a message list on."""

    def __init__(self, participants: Sequence[Any], *, name: str = "sequential", governance: Any = None,
                 checkpoint_storage: Optional[CheckpointStorage] = None,
                 max_supersteps: int = DEFAULT_MAX_SUPERSTEPS) -> None:
        super().__init__(name, governance, checkpoint_storage, max_supersteps)
        self.participants = [_participant(p) for p in participants]
        _unique(self.participants, ("input", "output"))

    def build(self) -> Workflow:
        async def take_input(message: Any, ctx: WorkflowContext) -> None:
            await ctx.send_message(conversation_of(message))

        async def give_output(message: Any, ctx: WorkflowContext) -> None:
            await ctx.yield_output(conversation_of(message))

        start = FunctionExecutor(take_input, "input", input=ConversationInput)
        end = FunctionExecutor(give_output, "output", input=Union[AgentResult, List[Message]])
        return self._builder(start).add_chain([start, *self.participants, end]).build()


# ── concurrent ──────────────────────────────────────────────────────────────────────────────

Aggregator = Callable[[List[AgentResult]], Any]


def default_aggregate(results: List[AgentResult]) -> List[Message]:
    """The input's user messages, then each participant's last assistant message, in participant
    order."""
    if not results:
        return []
    first = results[0].conversation[: len(results[0].conversation) - len(results[0].response.messages)]
    out = [m for m in first if m.role == ROLE_USER]
    for r in results:
        replies = [m for m in r.response.messages if m.role == ROLE_ASSISTANT and m.text]
        if replies:
            out.append(replies[-1])
    return out


class ConcurrentBuilder(_Builder):
    """Every participant gets the same input at once; when all have answered, ``aggregator``
    (code, sync or async) combines their ``AgentResult``s, in participant order, into the output."""

    def __init__(self, participants: Sequence[Any], *, aggregator: Optional[Aggregator] = None,
                 name: str = "concurrent", governance: Any = None,
                 checkpoint_storage: Optional[CheckpointStorage] = None,
                 max_supersteps: int = DEFAULT_MAX_SUPERSTEPS) -> None:
        super().__init__(name, governance, checkpoint_storage, max_supersteps)
        self.participants = [_participant(p) for p in participants]
        _unique(self.participants, ("dispatch", "aggregate"))
        if len(self.participants) < 2:
            raise WorkflowError("a concurrent orchestration needs at least two participants")
        self.aggregator = aggregator or default_aggregate

    def build(self) -> Workflow:
        aggregator = self.aggregator

        async def dispatch(message: Any, ctx: WorkflowContext) -> None:
            await ctx.send_message(conversation_of(message))

        async def aggregate(results: List[AgentResult], ctx: WorkflowContext) -> None:
            value = aggregator(list(results))
            if hasattr(value, "__await__"):
                value = await value
            await ctx.yield_output(value)

        start = FunctionExecutor(dispatch, "dispatch", input=ConversationInput)
        end = FunctionExecutor(aggregate, "aggregate", input=List[AgentResult])
        return (self._builder(start).add_fan_out_edges(start, self.participants)
                .add_fan_in_edges(self.participants, end).build())


# ── group chat ──────────────────────────────────────────────────────────────────────────────

@dataclass
class GroupChatState:
    conversation: List[Message]
    round: int
    participants: List[str]
    last_speaker: Optional[str]


Selector = Callable[[GroupChatState], Optional[str]]


class _GroupChatManager(Executor):
    state_fields = ("conversation", "round", "last_speaker")

    def __init__(self, participants: List[str], selector: Selector, max_rounds: int,
                 termination: Optional[Callable[[GroupChatState], bool]]) -> None:
        super().__init__("group_chat_manager")
        self.participants = participants
        self.selector = selector
        self.max_rounds = max_rounds
        self.termination = termination
        self.conversation: List[Message] = []
        self.round = 0
        self.last_speaker: Optional[str] = None

    @handler(input=ConversationInput)
    async def start(self, message: Any, ctx: WorkflowContext) -> None:
        self.conversation = conversation_of(message)
        await self._next(ctx)

    @handler(input=AgentResult)
    async def heard(self, result: AgentResult, ctx: WorkflowContext) -> None:
        self.conversation.extend(result.response.messages)
        await self._next(ctx)

    async def _finish(self, ctx: WorkflowContext, reason: str) -> None:
        await ctx.add_event("group_chat_finished", {"reason": reason, "rounds": self.round})
        await ctx.yield_output(list(self.conversation))

    async def _next(self, ctx: WorkflowContext) -> None:
        state = GroupChatState(list(self.conversation), self.round, list(self.participants), self.last_speaker)
        if self.round >= self.max_rounds:
            return await self._finish(ctx, f"max_rounds ({self.max_rounds}) reached")
        if self.termination is not None and self.termination(state):
            return await self._finish(ctx, "termination condition met")
        speaker = self.selector(state)
        if speaker is None:
            return await self._finish(ctx, "selector ended the chat")
        if speaker not in self.participants:
            raise WorkflowError(f"the group-chat selector chose {speaker!r}, who is not in the group {self.participants}")
        self.round += 1
        self.last_speaker = speaker
        await ctx.add_event("speaker_selected", {"speaker": speaker, "round": self.round})
        await ctx.send_message(list(self.conversation), target_id=speaker)


def round_robin(state: GroupChatState) -> str:
    """A selector: participants in order, repeating."""
    return state.participants[state.round % len(state.participants)]


class GroupChatBuilder(_Builder):
    """Agents take turns on one shared conversation. ``selector(state)`` (code) names the next
    speaker or returns None to end; ``termination(state)`` may also end it; ``max_rounds`` caps it.
    The output is the conversation."""

    def __init__(self, participants: Sequence[Any], *, selector: Selector = round_robin, max_rounds: int = 10,
                 termination: Optional[Callable[[GroupChatState], bool]] = None, name: str = "group_chat",
                 governance: Any = None, checkpoint_storage: Optional[CheckpointStorage] = None,
                 max_supersteps: int = DEFAULT_MAX_SUPERSTEPS) -> None:
        super().__init__(name, governance, checkpoint_storage, max_supersteps)
        if not isinstance(max_rounds, int) or max_rounds < 1:
            raise ValueError("max_rounds must be a positive integer")
        self.participants = [_participant(p) for p in participants]
        _unique(self.participants, ("group_chat_manager",))
        self.selector, self.max_rounds, self.termination = selector, max_rounds, termination

    def build(self) -> Workflow:
        manager = _GroupChatManager([p.id for p in self.participants], self.selector, self.max_rounds,
                                    self.termination)
        b = self._builder(manager)
        for p in self.participants:
            b.add_edge(manager, p).add_edge(p, manager)
        return b.build()


# ── handoff ─────────────────────────────────────────────────────────────────────────────────

HANDOFF_PREFIX = "handoff_to_"


@register_checkpoint_type
@dataclass
class HandoffTurn:
    conversation: List[Message]
    handoffs: int = 0


@register_checkpoint_type
@dataclass
class HandoffUserInputRequest:
    """Asked when ``interactive`` and an agent answered without handing off."""

    agent: str
    conversation: List[Message]


def _strip_handoffs(messages: List[Message]) -> List[Message]:
    out = []
    for m in messages:
        kept = [c for c in m.contents
                if not (c.type in (CONTENT_FUNCTION_CALL, CONTENT_FUNCTION_RESULT) and c.name.startswith(HANDOFF_PREFIX))]
        if kept:
            out.append(Message(m.role, kept, author_name=m.author_name, message_id=m.message_id,
                               additional_properties=dict(m.additional_properties)))
    return out


class _HandoffStop(FunctionMiddleware):
    """After a handoff tool has passed the tool policy and run, end the agent's turn."""

    def __init__(self, owner: "_HandoffParticipant") -> None:
        self.owner = owner

    async def process(self, context: FunctionInvocationContext, call_next: Any) -> None:
        await call_next()
        name = context.function.name
        if name.startswith(HANDOFF_PREFIX) and not isinstance(context.result, PolicyRefusal):
            self.owner.requested.append(name[len(HANDOFF_PREFIX):])
            raise MiddlewareTermination(f"handoff requested: {name}", result=context.result)


def _handoff_tool(target: str) -> FunctionTool:
    def handoff(reason: str = "") -> str:
        return f"Handoff to {target} requested."
    return FunctionTool(handoff, name=f"{HANDOFF_PREFIX}{target}",
                        description=f"Hand the conversation to {target}. Use only when {target} should take over.")


class _HandoffParticipant(Executor):
    def __init__(self, agent: Agent, allowed: List[str], max_handoffs: int, interactive: bool) -> None:
        self.allowed = allowed
        self.max_handoffs = max_handoffs
        self.interactive = interactive
        self.requested: List[str] = []     # filled by _HandoffStop during one turn
        self.agent = agent.clone(extra_tools=[_handoff_tool(t) for t in allowed], extra_middleware=[_HandoffStop(self)])
        super().__init__(agent.name)

    async def _turn(self, turn: HandoffTurn, ctx: WorkflowContext) -> None:
        self.requested = []
        response = await self.agent.run(turn.conversation)
        _label(response.messages, self.id)
        conversation = list(turn.conversation) + _strip_handoffs(list(response.messages))
        if self.requested:
            target = self.requested[-1]
            if target not in self.allowed:   # tools are only given for allowed targets; checked again
                raise WorkflowError(f"{self.id!r} asked to hand off to {target!r}, which routes do not allow")
            if turn.handoffs >= self.max_handoffs:
                await ctx.add_event("handoff_refused", {"from": self.id, "to": target,
                                                        "reason": f"max_handoffs ({self.max_handoffs}) reached"})
                await ctx.yield_output(conversation)
                return
            await ctx.add_event("handoff", {"from": self.id, "to": target, "handoffs": turn.handoffs + 1})
            await ctx.send_message(HandoffTurn(conversation, turn.handoffs + 1), target_id=target)
            return
        if self.interactive:
            await ctx.request_info(HandoffUserInputRequest(self.id, conversation), str)
            return
        await ctx.yield_output(conversation)

    @handler(input=HandoffTurn)
    async def on_turn(self, turn: HandoffTurn, ctx: WorkflowContext) -> None:
        await self._turn(turn, ctx)

    @response_handler
    async def on_user_input(self, request: HandoffUserInputRequest, reply: str, ctx: WorkflowContext) -> None:
        conversation = list(request.conversation) + [Message.user(reply)]
        await self._turn(HandoffTurn(conversation, 0), ctx)


class HandoffBuilder(_Builder):
    """Agents pass the conversation to each other. ``routes`` maps an agent's name to the names it
    may hand off to; only those get a ``handoff_to_<name>`` tool. The run starts at ``start`` and
    ends when an agent answers without handing off (or, with ``interactive=True``, asks the caller
    for the next user message through ``request_info``). Output: the conversation."""

    def __init__(self, participants: Sequence[Agent], *, start: str, routes: Mapping[str, Sequence[str]],
                 max_handoffs: int = 8, interactive: bool = False, name: str = "handoff", governance: Any = None,
                 checkpoint_storage: Optional[CheckpointStorage] = None,
                 max_supersteps: int = DEFAULT_MAX_SUPERSTEPS) -> None:
        super().__init__(name, governance, checkpoint_storage, max_supersteps)
        agents = list(participants)
        if not all(isinstance(a, Agent) for a in agents):
            raise TypeError("handoff participants must be Agents")
        names = [a.name for a in agents]
        bad = [n for n in names if not _NAME_RE.match(n)]
        if bad:
            raise WorkflowError(f"handoff agent names must match {_NAME_RE.pattern}: {bad}")
        if len(set(names)) != len(names) or "input" in names:
            raise WorkflowError(f"handoff agent names must be unique and not 'input': {names}")
        if start not in names:
            raise WorkflowError(f"start agent {start!r} is not a participant")
        for src, targets in routes.items():
            if src not in names:
                raise WorkflowError(f"routes name an unknown agent {src!r}")
            for t in targets:
                if t not in names or t == src:
                    raise WorkflowError(f"route {src!r} -> {t!r} is not to another participant")
        if not isinstance(max_handoffs, int) or max_handoffs < 0:
            raise ValueError("max_handoffs must be a non-negative integer")
        self.agents, self.start, self.max_handoffs, self.interactive = agents, start, max_handoffs, interactive
        self.routes = {n: list(dict.fromkeys(routes.get(n, ()))) for n in names}

    def build(self) -> Workflow:
        parts = {a.name: _HandoffParticipant(a, self.routes[a.name], self.max_handoffs, self.interactive)
                 for a in self.agents}

        async def take_input(message: Any, ctx: WorkflowContext) -> None:
            await ctx.send_message(HandoffTurn(conversation_of(message), 0))

        start = FunctionExecutor(take_input, "input", input=ConversationInput)
        b = self._builder(start).add_edge(start, parts[self.start])
        for src, targets in self.routes.items():
            for t in targets:
                b.add_edge(parts[src], parts[t])
        for p in parts.values():
            b.add_executor(p)
        return b.build()


# ── Magentic ────────────────────────────────────────────────────────────────────────────────

_PLAN = ("You coordinate a team on a task. The team: {team}.\n\nTask:\n{task}\n\n"
         "Write (1) the facts given in the task, (2) facts to look up, (3) a short step-by-step plan that names "
         "which team member does each step. This is a plan, not a result.")
_REPLAN = ("The team stalled. Task:\n{task}\n\nPrevious plan:\n{plan}\n\nConversation so far:\n{transcript}\n\n"
           "Write a revised plan that avoids what went wrong.")
_PROGRESS = ("Task:\n{task}\n\nPlan:\n{plan}\n\nTeam: {team}\n\nConversation so far:\n{transcript}\n\n"
             "Answer with one JSON object and nothing else:\n"
             '{{"is_request_satisfied": {{"answer": true|false, "reason": "..."}}, '
             '"is_in_loop": {{"answer": true|false, "reason": "..."}}, '
             '"is_progress_being_made": {{"answer": true|false, "reason": "..."}}, '
             '"next_speaker": {{"answer": "<one of: {team}>", "reason": "..."}}, '
             '"instruction_or_question": {{"answer": "...", "reason": "..."}}}}')
_FINAL = ("Task:\n{task}\n\nConversation:\n{transcript}\n\nWrite the final answer to the task from what the team "
          "produced. Do not claim anything was executed, tested or measured unless the conversation shows it.")


@register_checkpoint_type
@dataclass
class MagenticResult:
    """``status``: completed, round_limit or stalled. ``answer`` is empty unless completed."""

    status: str
    answer: str
    rounds: int
    stalls: int
    resets: int
    conversation: List[Message] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.answer


_LEDGER_KEYS = {"is_request_satisfied": bool, "is_in_loop": bool, "is_progress_being_made": bool,
                "next_speaker": str, "instruction_or_question": str}


def parse_progress_ledger(text: str) -> Optional[Dict[str, Any]]:
    """The manager's progress ledger as ``{key: answer}``, or None if it is not exactly the
    expected JSON shape (the first ``{`` to the last ``}`` must parse; every key present with an
    ``answer`` of the right type)."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    out: Dict[str, Any] = {}
    for key, kind in _LEDGER_KEYS.items():
        item = data.get(key)
        if not isinstance(item, dict) or "answer" not in item:
            return None
        answer = item["answer"]
        if kind is bool and answer is not True and answer is not False:
            return None
        if kind is str and not isinstance(answer, str):
            return None
        out[key] = answer
    return out


class _MagenticManager(Executor):
    state_fields = ("task", "plan", "conversation", "rounds", "stalls", "resets")

    def __init__(self, manager: Agent, team: List[str], max_rounds: int, max_stalls: int, max_resets: int) -> None:
        super().__init__("magentic_manager")
        self.manager = manager
        self.team = team
        self.max_rounds, self.max_stalls, self.max_resets = max_rounds, max_stalls, max_resets
        self.task, self.plan = "", ""
        self.conversation: List[Message] = []
        self.rounds = self.stalls = self.resets = 0

    def _transcript(self) -> str:
        return "\n\n".join(f"[{m.author_name or m.role}] {m.text}" for m in self.conversation if m.text)[-12000:]

    async def _ask(self, prompt: str) -> str:
        response = await self.manager.run(prompt)
        if response.status != "SUCCESS":
            raise WorkflowError(f"the Magentic manager's run ended {response.status}")
        return response.text

    @handler(input=ConversationInput)
    async def start(self, message: Any, ctx: WorkflowContext) -> None:
        self.conversation = conversation_of(message)
        self.task = "\n".join(m.text for m in self.conversation if m.role == ROLE_USER and m.text)
        self.plan = await self._ask(_PLAN.format(team=", ".join(self.team), task=self.task))
        await ctx.add_event("magentic_plan", {"plan_chars": len(self.plan)})
        await self._next(ctx)

    @handler(input=AgentResult)
    async def heard(self, result: AgentResult, ctx: WorkflowContext) -> None:
        self.conversation.extend(result.response.messages)
        await self._next(ctx)

    async def _stop(self, ctx: WorkflowContext, status: str, answer: str = "") -> None:
        await ctx.add_event("magentic_finished", {"status": status, "rounds": self.rounds, "stalls": self.stalls,
                                                  "resets": self.resets})
        await ctx.yield_output(MagenticResult(status, answer, self.rounds, self.stalls, self.resets,
                                              list(self.conversation)))

    async def _next(self, ctx: WorkflowContext) -> None:
        while True:
            if self.rounds >= self.max_rounds:
                return await self._stop(ctx, "round_limit")
            text = await self._ask(_PROGRESS.format(task=self.task, plan=self.plan, team=", ".join(self.team),
                                                    transcript=self._transcript()))
            ledger = parse_progress_ledger(text)
            problem = ""
            if ledger is None:
                problem = "the progress ledger was not the expected JSON"
            elif ledger["is_request_satisfied"]:
                answer = await self._ask(_FINAL.format(task=self.task, transcript=self._transcript()))
                return await self._stop(ctx, "completed", answer)
            elif ledger["next_speaker"] not in self.team:
                problem = f"next_speaker {ledger['next_speaker']!r} is not in the team"
            elif not ledger["instruction_or_question"].strip():
                problem = "the instruction was empty"
            if problem or ledger is None or ledger["is_in_loop"] or not ledger["is_progress_being_made"]:
                self.stalls += 1
                await ctx.add_event("magentic_stall", {"stalls": self.stalls, "problem": problem})
            else:
                self.stalls = max(0, self.stalls - 1)
            if self.stalls > self.max_stalls:
                if self.resets >= self.max_resets:
                    return await self._stop(ctx, "stalled")
                self.resets += 1
                self.stalls = 0
                self.plan = await self._ask(_REPLAN.format(task=self.task, plan=self.plan,
                                                           transcript=self._transcript()))
                await ctx.add_event("magentic_replan", {"resets": self.resets})
                continue
            if problem:
                continue
            assert ledger is not None
            speaker, instruction = ledger["next_speaker"], ledger["instruction_or_question"]
            self.rounds += 1
            note = Message(ROLE_USER, [Content.from_text(instruction)], author_name="magentic_manager")
            self.conversation.append(note)
            await ctx.add_event("speaker_selected", {"speaker": speaker, "round": self.rounds})
            await ctx.send_message(list(self.conversation), target_id=speaker)
            return


class MagenticBuilder(_Builder):
    """A manager model plans and, each round, proposes who acts next and what they should do;
    code checks every proposal (see the module notes). Output: a ``MagenticResult``."""

    def __init__(self, participants: Sequence[Any], *, manager: Agent, max_rounds: int = 10, max_stalls: int = 3,
                 max_resets: int = 2, name: str = "magentic", governance: Any = None,
                 checkpoint_storage: Optional[CheckpointStorage] = None,
                 max_supersteps: int = DEFAULT_MAX_SUPERSTEPS) -> None:
        super().__init__(name, governance, checkpoint_storage, max_supersteps)
        if not isinstance(manager, Agent):
            raise TypeError("the Magentic manager is an Agent")
        for label, value, low in (("max_rounds", max_rounds, 1), ("max_stalls", max_stalls, 0),
                                  ("max_resets", max_resets, 0)):
            if not isinstance(value, int) or value < low:
                raise ValueError(f"{label} must be an integer >= {low}")
        self.participants = [_participant(p) for p in participants]
        _unique(self.participants, ("magentic_manager",))
        self.manager, self.limits = manager, (max_rounds, max_stalls, max_resets)

    def build(self) -> Workflow:
        mgr = _MagenticManager(self.manager, [p.id for p in self.participants], *self.limits)
        b = self._builder(mgr)
        for p in self.participants:
            b.add_edge(mgr, p).add_edge(p, mgr)
        return b.build()
