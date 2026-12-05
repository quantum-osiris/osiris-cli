# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_workflows/: _executor.py (executors with typed handlers),
# _function_executor.py, _workflow_context.py (send_message / yield_output / request_info /
# shared state), _edge.py and _edge_runner.py (direct, conditional, fan-out, fan-in and
# switch-case edge groups), _workflow_builder.py (builder API and validation), _runner.py (Pregel
# supersteps, state committed at superstep boundaries, a checkpoint after each superstep),
# _workflow.py (run / streaming / responses / checkpoint restore), _events.py (run states).
# MIT License, Copyright (c) Microsoft Corporation. See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Workflows: executors joined by edges, run in supersteps.

An executor receives a message, does its work, and may send messages along its outgoing edges,
yield outputs, or ask for outside input (``request_info``). Messages sent in one superstep are
delivered in the next. A run ends when no message is pending: ``COMPLETED``, or
``IDLE_WITH_PENDING_REQUESTS`` when an executor is waiting for a response. Running again with
``responses`` (or from a checkpoint) continues it.

Deliberate differences from the source:

* Determinism. Executors with messages in a superstep run concurrently, but what they send,
  yield, write to shared state, and the events they raise are applied in executor registration
  order at the end of the superstep, so a run's messages, outputs and events do not depend on
  which coroutine finished first. Streaming is therefore per superstep, not per event.
* A superstep limit reached with messages still pending ends the run as ``STOPPED`` with the
  messages kept (and checkpointed), instead of raising.
* An executor exception ends the run as ``FAILED`` and is re-raised unchanged, so callers can
  catch the error types they already handle.
* Responses to ``request_info`` must have exactly the requested type (``True``/``False`` for
  bool; a bool is not accepted where an int or float is asked for).
* Governance: a run given a ``GovernanceConfig`` (the orchestration builders give one by default)
  opens and closes a ``workflow`` task in the canonical task ledger, applies the intent gate to the
  input, charges one budget step per superstep, and runs text outputs through the evidence
  firewall. Agents inside a workflow are always governed by their own stack. Hand-built
  workflows of plain executors run without a task record unless given one.
* No build-time check that an edge's message types match the target's handlers; a message no
  handler accepts fails the run when delivered.
"""

from __future__ import annotations

import asyncio
import collections.abc
import concurrent.futures
import copy
import hashlib
import inspect
import json
import typing
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from ._checkpoints import (
    CheckpointError,
    CheckpointStorage,
    WorkflowCheckpoint,
    decode_response_type,
    decode_value,
    encode_response_type,
    encode_value,
    response_type_ok,
)
from ._telemetry import SpanRecorder, otel_tracer
from ._types import AgentResponse, Message, canonical_json

COMPLETED = "COMPLETED"
IDLE_WITH_PENDING_REQUESTS = "IDLE_WITH_PENDING_REQUESTS"
STOPPED = "STOPPED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"
BLOCKED = "BLOCKED"
RUN_STATES = (COMPLETED, IDLE_WITH_PENDING_REQUESTS, STOPPED, FAILED, CANCELLED, BLOCKED)

DEFAULT_MAX_SUPERSTEPS = 100
OP_INVOKE_WORKFLOW = "invoke_workflow"
OP_EXECUTOR = "executor_process"

_LEDGER_STATUS = {COMPLETED: "SUCCESS", IDLE_WITH_PENDING_REQUESTS: "PENDING_INPUT", STOPPED: "STOPPED_LIMIT",
                  FAILED: "ERROR", CANCELLED: "CANCELLED", BLOCKED: "BLOCKED"}


class WorkflowError(RuntimeError):
    """The workflow is malformed, or a run did something its graph does not allow."""


class WorkflowGovernanceError(WorkflowError):
    """A governed run could not be recorded; it does not start."""


# ── handlers and executors ──────────────────────────────────────────────────────────────────

_HANDLER = "_osiris_workflow_handler"
_RESPONSE_HANDLER = "_osiris_workflow_response_handler"


def handler(func: Optional[Callable[..., Any]] = None, *, input: Any = None) -> Any:  # noqa: A002 - mirrors the source's keyword
    """Mark ``async def method(self, message: T, ctx: WorkflowContext)`` as a message handler.
    The message type comes from the annotation, or from ``input=`` when the annotation cannot be
    resolved (for example a class defined inside a function)."""
    def mark(f: Callable[..., Any]) -> Callable[..., Any]:
        if not inspect.iscoroutinefunction(f):
            raise TypeError(f"handler {f.__qualname__} must be an async function")
        setattr(f, _HANDLER, {"input": input})
        return f
    return mark(func) if func is not None else mark


def response_handler(func: Callable[..., Any]) -> Callable[..., Any]:
    """Mark ``async def method(self, request, response, ctx)``: receives the responses to this
    executor's ``request_info`` calls."""
    if not inspect.iscoroutinefunction(func):
        raise TypeError(f"response handler {func.__qualname__} must be an async function")
    setattr(func, _RESPONSE_HANDLER, True)
    return func


def _accepts(tp: Any, value: Any) -> bool:
    if tp is Any or tp is object:
        return True
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is Union:
        return any(_accepts(a, value) for a in args)
    if origin in (list, collections.abc.Sequence):
        if not isinstance(value, list):
            return False
        return not args or all(_accepts(args[0], v) for v in value)
    if origin in (dict, collections.abc.Mapping):
        return isinstance(value, dict)
    if origin is tuple:
        return isinstance(value, tuple)
    if isinstance(origin, type):
        return isinstance(value, origin)
    if isinstance(tp, type):
        return isinstance(value, tp)
    return False


def _type_label(tp: Any) -> str:
    return getattr(tp, "__qualname__", None) or str(tp).replace("typing.", "")


class Executor:
    """A unit of work in a workflow. Subclass it and mark methods with ``@handler``.

    List per-run attributes in ``state_fields``: they are saved in checkpoints, restored on resume,
    and put back to their first values when a new run starts. Override ``snapshot_state`` /
    ``restore_state`` / ``reset`` only for state that does not fit that pattern."""

    state_fields: Tuple[str, ...] = ()

    def __init__(self, id: str) -> None:  # noqa: A002 - mirrors the source's parameter name
        if not isinstance(id, str) or not id.strip():
            raise ValueError("executor id must be a non-empty string")
        self.id = id
        self._handlers: List[Tuple[Any, Callable[..., Awaitable[Any]]]] = []
        self._response: Optional[Callable[..., Awaitable[Any]]] = None
        self._state_defaults: Optional[Dict[str, Any]] = None
        found: Dict[str, Any] = {}
        for klass in reversed(type(self).__mro__):
            for name, attr in vars(klass).items():
                if getattr(attr, _HANDLER, None) is not None or getattr(attr, _RESPONSE_HANDLER, False):
                    found[name] = attr
                elif name in found:
                    del found[name]          # overridden by a plain method
        for name, attr in found.items():
            meta = getattr(attr, _HANDLER, None)
            if meta is not None:
                tp = meta["input"] if meta["input"] is not None else self._hint(attr)
                self._handlers.append((tp, getattr(self, name)))
            else:
                if self._response is not None:
                    raise WorkflowError(f"executor {id!r} has more than one response handler")
                self._response = getattr(self, name)

    @staticmethod
    def _hint(func: Callable[..., Any]) -> Any:
        params = [p for p in inspect.signature(func).parameters.values() if p.name != "self"]
        if len(params) != 2:
            raise TypeError(f"handler {func.__qualname__} must take (self, message, ctx)")
        try:
            hints = typing.get_type_hints(func)
        except Exception as exc:
            raise TypeError(f"cannot resolve the message type of {func.__qualname__} ({exc}); "
                            "pass it explicitly: @handler(input=...)") from None
        return hints.get(params[0].name, Any)

    @property
    def input_types(self) -> List[str]:
        return [_type_label(tp) for tp, _ in self._handlers]

    def handler_for(self, message: Any) -> Optional[Callable[..., Awaitable[Any]]]:
        for tp, fn in self._handlers:
            if _accepts(tp, message):
                return fn
        return None

    def reset(self) -> None:
        """Called before a new run (not a resumed one): each ``state_fields`` attribute goes back
        to the value it had the first time a run started."""
        for name, value in self._defaults().items():
            setattr(self, name, copy.deepcopy(value))

    def _defaults(self) -> Dict[str, Any]:
        """The ``state_fields`` values before the first run or restore changed them."""
        if self._state_defaults is None:
            self._state_defaults = {n: copy.deepcopy(getattr(self, n)) for n in self.state_fields}
        return self._state_defaults

    def snapshot_state(self) -> Any:
        return {n: getattr(self, n) for n in self.state_fields}

    def restore_state(self, state: Any) -> None:
        """Rebuild per-run state from ``snapshot_state``'s value."""
        self._defaults()
        unknown = set(state or {}) - set(self.state_fields)
        if unknown:
            raise WorkflowError(f"checkpoint state for {self.id!r} names unknown fields {sorted(unknown)}")
        for name, value in (state or {}).items():
            setattr(self, name, value)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.id!r})"


class FunctionExecutor(Executor):
    """An executor made from one function ``(message, ctx)``, sync or async."""

    def __init__(self, func: Callable[..., Any], id: Optional[str] = None, *, input: Any = None) -> None:  # noqa: A002
        self._func = func
        tp = input if input is not None else self._hint_fn(func)
        super().__init__(id or func.__name__)
        self._handlers = [(tp, self._call)]

    @staticmethod
    def _hint_fn(func: Callable[..., Any]) -> Any:
        params = list(inspect.signature(func).parameters.values())
        if len(params) != 2:
            raise TypeError(f"{getattr(func, '__qualname__', func)} must take (message, ctx)")
        try:
            hints = typing.get_type_hints(func)
        except Exception as exc:
            raise TypeError(f"cannot resolve the message type of {func.__qualname__} ({exc}); "
                            "pass it explicitly: executor(input=...)") from None
        return hints.get(params[0].name, Any)

    async def _call(self, message: Any, ctx: "WorkflowContext") -> None:
        result = self._func(message, ctx)
        if inspect.isawaitable(result):
            await result


def executor(func: Optional[Callable[..., Any]] = None, *, id: Optional[str] = None, input: Any = None) -> Any:  # noqa: A002
    """Decorator form of ``FunctionExecutor``."""
    def wrap(f: Callable[..., Any]) -> FunctionExecutor:
        return FunctionExecutor(f, id, input=input)
    return wrap(func) if func is not None else wrap


# ── events, requests, results ───────────────────────────────────────────────────────────────

@dataclass
class WorkflowEvent:
    """``type`` is one of: started, superstep_started, executor_invoked, executor_completed,
    executor_failed, output, request_info, custom, checkpoint, superstep_completed, status, failed."""

    type: str
    data: Any = None
    executor_id: Optional[str] = None
    superstep: int = 0


@dataclass
class RequestInfo:
    request_id: str
    executor_id: str
    data: Any
    response_type: type


@dataclass
class WorkflowRunResult:
    run_id: str
    status: str
    outputs: List[Any] = field(default_factory=list)
    events: List[WorkflowEvent] = field(default_factory=list)
    pending_requests: List[RequestInfo] = field(default_factory=list)
    checkpoint_id: Optional[str] = None
    reason: str = ""
    governance: Dict[str, Any] = field(default_factory=dict)
    telemetry: List[Dict[str, Any]] = field(default_factory=list)

    def get_outputs(self) -> List[Any]:
        return list(self.outputs)

    def get_request_info_events(self) -> List[WorkflowEvent]:
        return [e for e in self.events if e.type == "request_info"]


@dataclass
class _Envelope:
    source: str
    target: str
    payload: Any


# ── edges ───────────────────────────────────────────────────────────────────────────────────

def _fn_name(fn: Optional[Callable[..., Any]]) -> Optional[str]:
    if fn is None:
        return None
    return f"{getattr(fn, '__module__', '?')}.{getattr(fn, '__qualname__', type(fn).__name__)}"


@dataclass
class Case:
    """A switch-case branch: the first case whose ``condition(message)`` is true receives it."""

    condition: Callable[[Any], bool]
    target: Any


@dataclass
class Default:
    """The switch-case branch taken when no case matched."""

    target: Any


class _Edge(ABC):
    sources: Tuple[str, ...] = ()
    targets: Tuple[str, ...] = ()

    @abstractmethod
    def describe(self) -> Dict[str, Any]:
        """The edge as data, for the graph signature."""


@dataclass
class _Direct(_Edge):
    source: str
    target: str
    condition: Optional[Callable[[Any], bool]] = None

    def __post_init__(self) -> None:
        self.sources, self.targets = (self.source,), (self.target,)

    def route(self, message: Any) -> List[str]:
        return [self.target] if self.condition is None or self.condition(message) else []

    def describe(self) -> Dict[str, Any]:
        return {"kind": "direct", "source": self.source, "target": self.target, "condition": _fn_name(self.condition)}


@dataclass
class _FanOut(_Edge):
    source: str
    fan_targets: Tuple[str, ...]
    selection: Optional[Callable[[Any, List[str]], Sequence[str]]] = None

    def __post_init__(self) -> None:
        self.sources, self.targets = (self.source,), tuple(self.fan_targets)

    def route(self, message: Any) -> List[str]:
        if self.selection is None:
            return list(self.fan_targets)
        chosen = list(self.selection(message, list(self.fan_targets)))
        unknown = [t for t in chosen if t not in self.fan_targets]
        if unknown:
            raise WorkflowError(f"fan-out selection from {self.source!r} chose targets outside the group: {unknown}")
        return [t for t in self.fan_targets if t in chosen]

    def describe(self) -> Dict[str, Any]:
        return {"kind": "fan_out", "source": self.source, "targets": list(self.fan_targets),
                "selection": _fn_name(self.selection)}


@dataclass
class _Switch(_Edge):
    source: str
    cases: List[Tuple[Optional[Callable[[Any], bool]], str]]

    def __post_init__(self) -> None:
        self.sources, self.targets = (self.source,), tuple(t for _, t in self.cases)

    def route(self, message: Any) -> List[str]:
        for condition, target in self.cases:
            if condition is None or condition(message):
                return [target]
        return []

    def describe(self) -> Dict[str, Any]:
        return {"kind": "switch", "source": self.source,
                "cases": [{"condition": _fn_name(c) if c else "default", "target": t} for c, t in self.cases]}


@dataclass
class _FanIn(_Edge):
    fan_sources: Tuple[str, ...]
    target: str

    def __post_init__(self) -> None:
        self.sources, self.targets = tuple(self.fan_sources), (self.target,)

    def describe(self) -> Dict[str, Any]:
        return {"kind": "fan_in", "sources": list(self.fan_sources), "target": self.target}


# ── builder ─────────────────────────────────────────────────────────────────────────────────

ExecutorLike = Any  # an Executor, or an Agent (wrapped in an AgentExecutor)


class WorkflowBuilder:
    """Assemble a workflow. Executors may be given as ``Executor`` instances or as ``Agent``s
    (wrapped in an ``AgentExecutor`` named after the agent)."""

    def __init__(self, *, name: str = "workflow", start_executor: Optional[ExecutorLike] = None,
                 max_supersteps: int = DEFAULT_MAX_SUPERSTEPS,
                 checkpoint_storage: Optional[CheckpointStorage] = None,
                 governance: Any = None) -> None:
        if not isinstance(max_supersteps, int) or max_supersteps < 1:
            raise ValueError("max_supersteps must be a positive integer")
        self.name = name
        self._executors: Dict[str, Executor] = {}
        self._edges: List[_Edge] = []
        self._start: Optional[str] = None
        self._max_supersteps = max_supersteps
        self._checkpoint_storage = checkpoint_storage
        self._governance = governance
        self._wrapped: Dict[int, Executor] = {}
        if start_executor is not None:
            self.set_start_executor(start_executor)

    def _add(self, item: ExecutorLike) -> str:
        ex = self._as_executor(item)
        known = self._executors.get(ex.id)
        if known is not None and known is not ex:
            raise WorkflowError(f"two different executors share the id {ex.id!r}")
        self._executors[ex.id] = ex
        return ex.id

    def _as_executor(self, item: ExecutorLike) -> Executor:
        if isinstance(item, Executor):
            return item
        from ._agents import Agent
        if isinstance(item, Agent):
            wrapped = self._wrapped.get(id(item))
            if wrapped is None:
                from ._orchestrations import AgentExecutor
                wrapped = AgentExecutor(item)
                self._wrapped[id(item)] = wrapped
            return wrapped
        raise TypeError(f"expected an Executor or an Agent, got {type(item).__name__}")

    def set_start_executor(self, item: ExecutorLike) -> "WorkflowBuilder":
        self._start = self._add(item)
        return self

    def add_executor(self, item: ExecutorLike) -> "WorkflowBuilder":
        self._add(item)
        return self

    def add_edge(self, source: ExecutorLike, target: ExecutorLike,
                 condition: Optional[Callable[[Any], bool]] = None) -> "WorkflowBuilder":
        self._edges.append(_Direct(self._add(source), self._add(target), condition))
        return self

    def add_fan_out_edges(self, source: ExecutorLike, targets: Sequence[ExecutorLike],
                          selection_func: Optional[Callable[[Any, List[str]], Sequence[str]]] = None) -> "WorkflowBuilder":
        ids = tuple(self._add(t) for t in targets)
        if len(ids) < 2 or len(set(ids)) != len(ids):
            raise WorkflowError("a fan-out needs at least two distinct targets")
        self._edges.append(_FanOut(self._add(source), ids, selection_func))
        return self

    def add_fan_in_edges(self, sources: Sequence[ExecutorLike], target: ExecutorLike) -> "WorkflowBuilder":
        ids = tuple(self._add(s) for s in sources)
        if len(ids) < 2 or len(set(ids)) != len(ids):
            raise WorkflowError("a fan-in needs at least two distinct sources")
        self._edges.append(_FanIn(ids, self._add(target)))
        return self

    def add_switch_case_edge_group(self, source: ExecutorLike, cases: Sequence[Union[Case, Default]]) -> "WorkflowBuilder":
        built: List[Tuple[Optional[Callable[[Any], bool]], str]] = []
        defaults = 0
        for case in cases:
            if isinstance(case, Default):
                defaults += 1
                built.append((None, self._add(case.target)))
            elif isinstance(case, Case):
                if defaults:
                    raise WorkflowError("the Default case must come last")
                built.append((case.condition, self._add(case.target)))
            else:
                raise TypeError("cases must be Case or Default")
        if defaults > 1 or not built:
            raise WorkflowError("a switch needs at least one case and at most one Default")
        self._edges.append(_Switch(self._add(source), built))
        return self

    def add_chain(self, items: Sequence[ExecutorLike]) -> "WorkflowBuilder":
        ids = [self._add(i) for i in items]
        for a, b in zip(ids, ids[1:]):
            self._edges.append(_Direct(a, b))
        return self

    def build(self) -> "Workflow":
        if self._start is None:
            raise WorkflowError("no start executor: call set_start_executor()")
        for ex in self._executors.values():
            if not ex._handlers and not (ex.id == self._start and ex._response):
                raise WorkflowError(f"executor {ex.id!r} has no message handler")
        reach = {self._start}
        changed = True
        while changed:
            changed = False
            for edge in self._edges:
                if set(edge.sources) & reach and not set(edge.targets) <= reach:
                    if isinstance(edge, _FanIn) and not set(edge.sources) <= reach:
                        continue
                    reach |= set(edge.targets)
                    changed = True
        unreachable = sorted(set(self._executors) - reach)
        if unreachable:
            raise WorkflowError(f"executors not reachable from the start executor: {unreachable}")
        fan_in_targets = [e.target for e in self._edges if isinstance(e, _FanIn)]
        if len(set(fan_in_targets)) != len(fan_in_targets):
            raise WorkflowError("an executor can be the target of only one fan-in group")
        return Workflow(self.name, dict(self._executors), self._start, list(self._edges),
                        max_supersteps=self._max_supersteps, checkpoint_storage=self._checkpoint_storage,
                        governance=self._governance)


# ── the context an executor sees ────────────────────────────────────────────────────────────

class WorkflowContext:
    """Given to a handler for one invocation. Sends, outputs, events and state writes are
    collected and applied at the end of the superstep."""

    def __init__(self, run: "_Run", executor_id: str, source_ids: List[str]) -> None:
        self._run = run
        self.executor_id = executor_id
        self.source_executor_ids = source_ids
        self.superstep = run.superstep
        self.sent: List[Tuple[Any, Optional[str]]] = []
        self.outputs: List[Any] = []
        self.events: List[WorkflowEvent] = []
        self.requests: List[RequestInfo] = []
        self.state_writes: Dict[str, Any] = {}

    @property
    def run_id(self) -> str:
        return self._run.run_id

    async def send_message(self, message: Any, target_id: Optional[str] = None) -> None:
        self.sent.append((message, target_id))

    async def yield_output(self, output: Any) -> None:
        self.outputs.append(output)

    async def add_event(self, name: str, data: Any = None) -> None:
        self.events.append(WorkflowEvent("custom", {"name": name, "data": data}, self.executor_id, self.superstep))

    async def request_info(self, request_data: Any, response_type: type, *, request_id: Optional[str] = None) -> str:
        if not isinstance(response_type, type):
            raise TypeError("response_type must be a type")
        if self._run.workflow._executors[self.executor_id]._response is None:
            raise WorkflowError(f"executor {self.executor_id!r} asked for input but has no @response_handler")
        rid = request_id or uuid.uuid4().hex
        self.requests.append(RequestInfo(rid, self.executor_id, request_data, response_type))
        return rid

    def has_outgoing_edges(self) -> bool:
        return bool(self._run.workflow._outgoing.get(self.executor_id))

    def get_state(self, key: str, default: Any = None) -> Any:
        if key in self.state_writes:
            return self.state_writes[key]
        return self._run.state.get(key, default)

    def set_state(self, key: str, value: Any) -> None:
        self.state_writes[key] = value


# ── governance of a run ─────────────────────────────────────────────────────────────────────

def _input_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Message):
        return value.text
    if isinstance(value, list) and value and all(isinstance(m, Message) for m in value):
        return "\n".join(m.text for m in value if m.role == "user" and m.text) or "\n".join(m.text for m in value)
    try:
        return canonical_json(value)[:4000]
    except (TypeError, ValueError):
        return f"({type(value).__name__} input)"


def output_text(value: Any) -> Optional[str]:
    """The text of an output the evidence firewall should read, if it has one."""
    if isinstance(value, str):
        return value
    if isinstance(value, (Message, AgentResponse)):
        return value.text
    if isinstance(value, list) and value and all(isinstance(m, Message) for m in value):
        last = [m for m in value if m.role == "assistant" and m.text]
        return last[-1].text if last else None
    text = getattr(value, "text", None)
    return text if isinstance(text, str) else None


class _Governor:
    def __init__(self, config: Any, workflow_name: str) -> None:
        from ._governance import GovernanceConfig, load_runtime_policy
        if not isinstance(config, GovernanceConfig):
            raise TypeError("governance must be a GovernanceConfig")
        self.config = config
        self.policy = load_runtime_policy(config.policy_path)
        self.name = workflow_name
        self.tctx: Any = None
        self.meter: Any = None
        self.ledger: Any = None
        self.stop: Any = None
        self.opened = False      # True once task_open is in the ledger; only then is task_close written
        self.record: Dict[str, Any] = {}

    async def open(self, text: str) -> Optional[str]:
        """Record the run; return a refusal reason or None. Raises if it cannot be recorded."""
        from osiris_cli import task_context

        from ._governance import ApprovalRequest, ask_approval
        perms = self.config.permissions()
        try:
            self.tctx = task_context.new_context(text or "(no input text)", kind="workflow", perms=perms,
                                                 exchange_log=self.config.resolved_exchange_log(),
                                                 assess=self.config.assess, **self.config.budget)
        except (task_context.TaskContextError, TypeError, ValueError) as exc:
            raise WorkflowGovernanceError(f"BLOCKED (context_invalid): {exc}") from exc
        self.ledger = task_context.TaskLedger(self.config.resolved_ledger_path())
        try:
            self.ledger.open(self.tctx)
        except task_context.TaskLedgerError as exc:
            raise WorkflowGovernanceError(f"BLOCKED (ledger_unavailable): {exc}") from exc
        self.opened = True
        self.meter = self.tctx.meter()
        self.record = {"run_id": self.tctx.run_id, "kind": "workflow", "risk_tier": self.tctx.risk_tier,
                       "risk_reasons": list(self.tctx.risk_reasons), "ledger": self.config.resolved_ledger_path()}
        blocked = task_context.require(self.tctx, propose_writes=perms.propose_writes, run_commands=perms.run_commands)
        if blocked is not None:
            self.stop = blocked
            return str(blocked)
        tier = self.tctx.risk_tier
        if tier in self.policy["blocked_risk_tiers"]:
            return f"risk tier {tier} is blocked by the runtime policy"
        if tier in self.policy["grant_required_risk_tiers"]:
            granted = await ask_approval(self.config.approval_handler, ApprovalRequest(
                "risk_tier", f"run workflow '{self.name}' at risk tier {tier}",
                {"risk_reasons": list(self.tctx.risk_reasons), "cost_class": self.tctx.cost_class}))
            self.record["grant"] = {"tier": tier, "granted": granted}
            if not granted:
                return f"risk tier {tier} needs a human grant and none was given"
        return None

    def step(self) -> Optional[str]:
        stop = self.meter.begin_step()
        if stop is not None:
            self.stop = stop
            return str(stop)
        return None

    def close(self, status: str, usage_extra: Dict[str, Any], detail: str) -> None:
        from osiris_cli import task_context
        usage = dict(self.meter.usage()) if self.meter is not None else {}
        usage.update(usage_extra)
        ledger_status = self.stop.status if (self.stop is not None and status in (STOPPED, BLOCKED)) \
            else _LEDGER_STATUS[status]
        try:
            self.ledger.close(self.tctx, ledger_status, stop=self.stop, usage=usage, detail=detail)
        except task_context.TaskLedgerError as exc:
            raise WorkflowGovernanceError(f"task_close could not be written: {exc}") from exc
        self.record["status"] = ledger_status


# ── the workflow and its runs ───────────────────────────────────────────────────────────────

class Workflow:
    """A built workflow. One run at a time per instance."""

    def __init__(self, name: str, executors: Dict[str, Executor], start: str, edges: List[_Edge], *,
                 max_supersteps: int, checkpoint_storage: Optional[CheckpointStorage], governance: Any) -> None:
        self.name = name
        self._executors = executors
        self._order = list(executors)
        self.start_executor_id = start
        self._edges = edges
        self.max_supersteps = max_supersteps
        self.checkpoint_storage = checkpoint_storage
        self.governance = governance
        self._outgoing: Dict[str, List[_Edge]] = {}
        self._edge_index: Dict[int, int] = {id(e): i for i, e in enumerate(edges)}
        for edge in edges:
            for s in edge.sources:
                self._outgoing.setdefault(s, []).append(edge)
        self._running = False
        self._suspended: Optional[Dict[str, Any]] = None

    @property
    def executor_ids(self) -> List[str]:
        return list(self._order)

    def get_executor(self, executor_id: str) -> Executor:
        return self._executors[executor_id]

    def describe(self) -> Dict[str, Any]:
        return {"name": self.name, "start": self.start_executor_id,
                "executors": [{"id": i, "type": type(self._executors[i]).__qualname__} for i in self._order],
                "edges": [e.describe() for e in self._edges]}

    @property
    def graph_signature(self) -> str:
        return hashlib.sha256(canonical_json(self.describe()).encode("utf-8")).hexdigest()

    async def run(self, message: Any = None, *, responses: Optional[Mapping[str, Any]] = None,
                  checkpoint_id: Optional[str] = None, checkpoint_storage: Optional[CheckpointStorage] = None,
                  governance: Any = None) -> WorkflowRunResult:
        """Start a run with ``message``; or continue one: ``responses`` answers pending requests
        (of the last run of this instance, or of the checkpoint), ``checkpoint_id`` restores a
        checkpoint first. ``governance`` overrides the workflow's governance for this run."""
        run = self._prepare(message, responses, checkpoint_id, checkpoint_storage, governance)
        return await run.execute(None)

    async def run_stream(self, message: Any = None, *, responses: Optional[Mapping[str, Any]] = None,
                         checkpoint_id: Optional[str] = None, checkpoint_storage: Optional[CheckpointStorage] = None,
                         governance: Any = None) -> AsyncIterator[WorkflowEvent]:
        """Events as each superstep completes; the last event is ``status``."""
        run = self._prepare(message, responses, checkpoint_id, checkpoint_storage, governance)
        queue: "asyncio.Queue[Optional[WorkflowEvent]]" = asyncio.Queue()
        task = asyncio.ensure_future(run.execute(queue))
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield event
            await task
        finally:
            if not task.done():
                task.cancel()

    def run_sync(self, message: Any = None, **kwargs: Any) -> WorkflowRunResult:
        """``run`` for synchronous callers. Inside a running event loop it runs on a helper thread."""
        return run_blocking(self.run(message, **kwargs))

    def _prepare(self, message: Any, responses: Optional[Mapping[str, Any]], checkpoint_id: Optional[str],
                 checkpoint_storage: Optional[CheckpointStorage], governance: Any) -> "_Run":
        if self._running:
            raise WorkflowError(f"workflow {self.name!r} is already running")
        if message is not None and (responses or checkpoint_id):
            raise WorkflowError("give a message to start a run, or responses/checkpoint_id to continue one, not both")
        if message is None and not responses and not checkpoint_id:
            raise WorkflowError("a new run needs a message")
        storage = checkpoint_storage or self.checkpoint_storage
        if checkpoint_id and storage is None:
            raise WorkflowError("checkpoint_id needs checkpoint_storage")
        return _Run(self, message, dict(responses or {}), checkpoint_id, storage,
                    self.governance if governance is None else governance)


def run_blocking(coro: Awaitable[Any]) -> Any:
    """Run a coroutine to completion from synchronous code, even when called inside a running
    event loop (then on a helper thread with its own loop)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)  # type: ignore[arg-type]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class _Run:
    def __init__(self, workflow: Workflow, message: Any, responses: Dict[str, Any], checkpoint_id: Optional[str],
                 storage: Optional[CheckpointStorage], governance: Any) -> None:
        self.workflow = workflow
        self.message = message
        self.responses = responses
        self.checkpoint_id = checkpoint_id
        self.storage = storage
        self.governance_config = governance
        self.run_id = uuid.uuid4().hex
        self.superstep = 0
        self.state: Dict[str, Any] = {}
        self.pending: List[_Envelope] = []
        self.fan_in: Dict[int, Dict[str, List[Any]]] = {}
        self.requests: Dict[str, RequestInfo] = {}
        self.result = WorkflowRunResult(self.run_id, FAILED)
        self.recorder = SpanRecorder(otel_tracer())
        self.queue: Optional["asyncio.Queue[Optional[WorkflowEvent]]"] = None
        self.last_checkpoint: Optional[str] = None
        self.invocations = 0
        self.started_work = False   # False: the run was refused before changing anything

    # events ---------------------------------------------------------------------------------
    def emit(self, event: WorkflowEvent) -> None:
        self.result.events.append(event)
        if self.queue is not None:
            self.queue.put_nowait(event)

    # state restore / save -------------------------------------------------------------------
    def _restore_suspended(self) -> None:
        snap = self.workflow._suspended
        if snap is None:
            raise WorkflowError(f"workflow {self.workflow.name!r} has no pending requests to respond to")
        self.state, self.fan_in = dict(snap["state"]), {k: {s: list(v) for s, v in b.items()} for k, b in snap["fan_in"].items()}
        self.requests, self.superstep = dict(snap["requests"]), snap["superstep"]
        self.last_checkpoint = snap.get("checkpoint_id")

    def _restore_checkpoint(self) -> None:
        assert self.storage is not None and self.checkpoint_id is not None
        cp = self.storage.load(self.checkpoint_id)
        if cp.workflow_name != self.workflow.name or cp.graph_signature != self.workflow.graph_signature:
            raise CheckpointError("the checkpoint belongs to a different workflow or graph; refusing to restore it")
        self.superstep = cp.superstep
        self.state = decode_value(cp.state)
        self.pending = [_Envelope(m["source"], m["target"], decode_value(m["payload"])) for m in cp.messages]
        self.fan_in = {int(k): {s: decode_value(v) for s, v in buf.items()} for k, buf in cp.edge_state.items()}
        self.requests = {}
        for r in cp.pending_requests:
            self.requests[r["request_id"]] = RequestInfo(r["request_id"], r["executor_id"], decode_value(r["data"]),
                                                         decode_response_type(r["response_type"]))
        for ex_id, st in cp.executor_states.items():
            if ex_id not in self.workflow._executors:
                raise CheckpointError(f"checkpoint has state for an unknown executor {ex_id!r}")
            self.workflow._executors[ex_id].restore_state(decode_value(st))
        self.last_checkpoint = cp.checkpoint_id

    def _checkpoint(self) -> None:
        if self.storage is None:
            return
        cp = WorkflowCheckpoint(
            workflow_name=self.workflow.name, graph_signature=self.workflow.graph_signature, run_id=self.run_id,
            superstep=self.superstep,
            messages=[{"source": e.source, "target": e.target, "payload": encode_value(e.payload)} for e in self.pending],
            state=encode_value(self.state),
            executor_states={i: encode_value(self.workflow._executors[i].snapshot_state()) for i in self.workflow._order},
            edge_state={str(k): {s: encode_value(v) for s, v in buf.items()} for k, buf in self.fan_in.items()},
            pending_requests=[{"request_id": r.request_id, "executor_id": r.executor_id, "data": encode_value(r.data),
                               "response_type": encode_response_type(r.response_type)} for r in self.requests.values()],
            previous_checkpoint_id=self.last_checkpoint)
        self.last_checkpoint = self.storage.save(cp)
        self.emit(WorkflowEvent("checkpoint", {"checkpoint_id": self.last_checkpoint}, None, self.superstep))

    # routing --------------------------------------------------------------------------------
    def _route(self, source: str, message: Any, target_id: Optional[str]) -> None:
        edges = self.workflow._outgoing.get(source, [])
        if not edges:
            raise WorkflowError(f"executor {source!r} sent a message but has no outgoing edges")
        if target_id is not None and not any(target_id in e.targets for e in edges):
            raise WorkflowError(f"executor {source!r} has no edge to {target_id!r}")
        for edge in edges:
            if isinstance(edge, _FanIn):
                if target_id is not None and target_id != edge.target:
                    continue
                key = self.workflow._edge_index[id(edge)]
                buf = self.fan_in.setdefault(key, {s: [] for s in edge.fan_sources})
                buf[source].append(message)
                if all(buf[s] for s in edge.fan_sources):
                    self.pending.append(_Envelope(source, edge.target, [buf[s].pop(0) for s in edge.fan_sources]))
                continue
            targets = edge.route(message)  # type: ignore[attr-defined]
            for t in targets:
                if target_id is None or t == target_id:
                    self.pending.append(_Envelope(source, t, message))

    # the superstep loop ---------------------------------------------------------------------
    async def _invoke(self, ex: Executor, work: List[Tuple[str, Any]]) -> Tuple[WorkflowContext, Optional[BaseException]]:
        ctx = WorkflowContext(self, ex.id, sorted({src for src, _ in work if src and src != "$response"}))
        try:
            with self.recorder.span(f"{OP_EXECUTOR} {ex.id}", OP_EXECUTOR,
                                    {"osiris.workflow.executor_id": ex.id, "osiris.workflow.superstep": self.superstep}):
                for source, item in work:
                    ctx.source_executor_ids = [source] if source and source != "$response" else []
                    if source == "$response":
                        request, response = item
                        await ex._response(request.data, response, ctx)  # type: ignore[misc]
                        continue
                    fn = ex.handler_for(item)
                    if fn is None:
                        raise WorkflowError(f"executor {ex.id!r} has no handler for {type(item).__name__} "
                                            f"(it accepts {ex.input_types})")
                    await fn(item, ctx)
            return ctx, None
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - re-raised by execute() after recording
            return ctx, exc

    async def _superstep(self, deliveries: Dict[str, List[Tuple[str, Any]]]) -> None:
        self.superstep += 1
        self.emit(WorkflowEvent("superstep_started", None, None, self.superstep))
        order = [i for i in self.workflow._order if i in deliveries]
        for i in order:
            self.emit(WorkflowEvent("executor_invoked", {"messages": len(deliveries[i])}, i, self.superstep))
        self.invocations += len(order)
        results = await asyncio.gather(*(self._invoke(self.workflow._executors[i], deliveries[i]) for i in order))
        failure: Optional[Tuple[str, BaseException]] = None
        for i, (ctx, exc) in zip(order, results):
            if exc is not None:
                self.emit(WorkflowEvent("executor_failed", {"error": type(exc).__name__}, i, self.superstep))
                failure = failure or (i, exc)
                continue
            for event in ctx.events:
                self.emit(event)
            for output in ctx.outputs:
                self.result.outputs.append(output)
                self.emit(WorkflowEvent("output", output, i, self.superstep))
            for request in ctx.requests:
                if request.request_id in self.requests:
                    failure = failure or (i, WorkflowError(f"duplicate request id {request.request_id!r}"))
                    continue
                self.requests[request.request_id] = request
                self.emit(WorkflowEvent("request_info", request, i, self.superstep))
            self.state.update(ctx.state_writes)
            for message, target in ctx.sent:
                try:
                    self._route(i, message, target)
                except WorkflowError as exc:
                    failure = failure or (i, exc)
            self.emit(WorkflowEvent("executor_completed", {"sent": len(ctx.sent), "outputs": len(ctx.outputs)},
                                    i, self.superstep))
        if failure is not None:
            raise _ExecutorFailure(*failure)
        self.emit(WorkflowEvent("superstep_completed", None, None, self.superstep))

    def _hold(self, deliveries: Dict[str, List[Tuple[str, Any]]]) -> None:
        """Stopping before ``deliveries`` ran: keep their messages pending and their responses'
        requests open (the response itself must be sent again)."""
        for target, items in deliveries.items():
            for source, payload in items:
                if source == "$response":
                    request = payload[0]
                    self.requests[request.request_id] = request
                else:
                    self.pending.append(_Envelope(source, target, payload))

    def _take_deliveries(self) -> Dict[str, List[Tuple[str, Any]]]:
        deliveries: Dict[str, List[Tuple[str, Any]]] = {}
        for env in self.pending:
            deliveries.setdefault(env.target, []).append((env.source, env.payload))
        self.pending = []
        return deliveries

    async def execute(self, queue: Optional["asyncio.Queue[Optional[WorkflowEvent]]"]) -> WorkflowRunResult:
        wf = self.workflow
        self.queue = queue
        wf._running = True
        governor: Optional[_Governor] = None
        status, reason, error = FAILED, "", None  # type: Tuple[str, str, Optional[BaseException]]
        try:
            with self.recorder.span(f"{OP_INVOKE_WORKFLOW} {wf.name}", OP_INVOKE_WORKFLOW,
                                    {"osiris.workflow.name": wf.name}):
                if self.governance_config is not None and self.governance_config is not False:
                    governor = _Governor(self.governance_config, wf.name)
                    text = _input_text(self.message) if self.message is not None else \
                        f"resume workflow {wf.name} (checkpoint {str(self.checkpoint_id)[:16]})"
                    refusal = await governor.open(text)
                    self.run_id = self.result.run_id = governor.tctx.run_id
                    if refusal:
                        status, reason = BLOCKED, refusal
                        return self.result
                self.emit(WorkflowEvent("started", {"run_id": self.run_id, "workflow": wf.name}, None, self.superstep))
                deliveries: Dict[str, List[Tuple[str, Any]]] = {}
                if self.message is not None:
                    wf._suspended = None
                    for ex in wf._executors.values():
                        ex.reset()
                    start = wf._executors[wf.start_executor_id]
                    if start.handler_for(self.message) is None:
                        raise WorkflowError(f"start executor {start.id!r} cannot take {type(self.message).__name__} "
                                            f"(it accepts {start.input_types})")
                    self.pending = [_Envelope("", wf.start_executor_id, self.message)]
                    self.started_work = True
                    self._checkpoint()
                else:
                    if self.checkpoint_id:
                        self._restore_checkpoint()
                    else:
                        self._restore_suspended()
                    for rid, response in self.responses.items():   # check every response before using any
                        request = self.requests.get(rid)
                        if request is None:
                            raise WorkflowError(f"no pending request {rid!r}")
                        if not response_type_ok(response, request.response_type):
                            raise WorkflowError(f"response to {rid!r} must be {request.response_type.__name__}, "
                                                f"got {type(response).__name__}")
                    for rid, response in self.responses.items():
                        request = self.requests.pop(rid)
                        deliveries.setdefault(request.executor_id, []).append(("$response", (request, response)))
                    self.started_work = True
                deliveries_pending = deliveries or self._take_deliveries()
                while deliveries_pending:
                    if self.superstep >= wf.max_supersteps:
                        self._hold(deliveries_pending)
                        status, reason = STOPPED, f"superstep limit ({wf.max_supersteps}) reached with messages pending"
                        self._checkpoint()
                        return self.result
                    if governor is not None:
                        stop = governor.step()
                        if stop:
                            self._hold(deliveries_pending)
                            status, reason = STOPPED, stop
                            self._checkpoint()
                            return self.result
                    await self._superstep(deliveries_pending)
                    self._checkpoint()
                    deliveries_pending = self._take_deliveries()
                status = IDLE_WITH_PENDING_REQUESTS if self.requests else COMPLETED
                return self.result
        except _ExecutorFailure as failure:
            status, reason, error = FAILED, f"executor {failure.executor_id!r} failed: {type(failure.error).__name__}", \
                failure.error
            raise failure.error from None
        except asyncio.CancelledError:
            status, reason = CANCELLED, "the run was cancelled"
            raise
        except BaseException as exc:
            status, reason, error = FAILED, f"{type(exc).__name__}: {str(exc)[:200]}", exc
            raise
        finally:
            wf._running = False
            self._finish(status, reason, error, governor)

    def _finish(self, status: str, reason: str, error: Optional[BaseException], governor: Optional[_Governor]) -> None:
        try:
            self._close(status, reason, error, governor)
        finally:
            if self.queue is not None:
                self.queue.put_nowait(None)

    def _close(self, status: str, reason: str, error: Optional[BaseException], governor: Optional[_Governor]) -> None:
        wf = self.workflow
        res = self.result
        res.status, res.reason, res.run_id = status, reason, self.run_id
        res.pending_requests = list(self.requests.values())
        res.checkpoint_id = self.last_checkpoint
        if status == IDLE_WITH_PENDING_REQUESTS:
            wf._suspended = {"state": self.state, "fan_in": self.fan_in, "requests": dict(self.requests),
                             "superstep": self.superstep, "checkpoint_id": self.last_checkpoint}
        elif self.started_work:
            wf._suspended = None    # a refused call (bad response, governance) leaves a paused run paused
        if governor is not None and governor.opened:
            from osiris_cli.orchestration.evidence_firewall import check_report
            evidence = []
            for event in res.events:
                if event.type == "output":
                    text = output_text(event.data)
                    if text:
                        report = check_report(text)
                        evidence.append({"executor_id": event.executor_id, "decision": report.decision,
                                         "findings": len(report.findings)})
            res.governance = {"run_record": governor.record, "evidence": evidence}
            if error is not None:
                res.governance["error"] = type(error).__name__
            if status == BLOCKED:
                res.governance["refusal"] = reason
            usage = {"workflow": {"name": wf.name, "graph_signature": wf.graph_signature, "supersteps": self.superstep,
                                  "executor_invocations": self.invocations, "outputs": len(res.outputs),
                                  "pending_requests": len(res.pending_requests),
                                  "checkpoint_head": self.last_checkpoint, "evidence": evidence,
                                  "outputs_sha256": hashlib.sha256(json.dumps(
                                      [output_text(o) or type(o).__name__ for o in res.outputs]).encode()).hexdigest()},
                     "telemetry": self.recorder.summary()}
            try:
                governor.close(status, usage, f"workflow {wf.name}: {reason}"[:500])
            finally:
                res.governance["run_record"] = governor.record
        res.telemetry = self.recorder.to_dicts()
        self.emit(WorkflowEvent("status", {"status": status, "reason": reason}, None, self.superstep))


class _ExecutorFailure(Exception):
    def __init__(self, executor_id: str, error: BaseException) -> None:
        super().__init__(executor_id)
        self.executor_id = executor_id
        self.error = error
