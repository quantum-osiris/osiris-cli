# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_middleware.py (AgentContext, FunctionInvocationContext,
# ChatContext, the three middleware base classes, MiddlewareTermination, MiddlewareFailure, the
# decorator helpers and the index-based pipeline execution). MIT License, Copyright (c) Microsoft
# Corporation. See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Middleware for the three places a run can be intercepted.

* Agent middleware wraps a whole run (``AgentContext``).
* Chat middleware wraps every model call (``ChatContext``).
* Function middleware wraps every tool call (``FunctionInvocationContext``).

Each middleware implements ``async process(context, call_next)``: work before ``await call_next()``
runs on the way in, work after it on the way out, and not calling it at all short-circuits the
chain. Two control-flow exceptions differ on purpose:

* ``MiddlewareTermination`` stops gracefully. Agent and chat pipelines return its ``result`` (if
  any); in the tool loop it ends the run after recording the result.
* ``MiddlewareFailure`` aborts fail-closed. It is never turned into a tool result for the model; it
  propagates to whoever called ``Agent.run``.

Differences from the source, all deliberate: a pipeline refuses (``TypeError``) any object that is
neither middleware of its kind nor a callable marked for its kind, where the source logs a warning
and skips it, because skipped governance middleware would fail open; and every context carries the
run's ``RunState`` so the three pipelines of one run share a meter, a span recorder and a record of
what governance decided.
"""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence

if TYPE_CHECKING:  # pragma: no cover - imported for annotations only
    from ._telemetry import SpanRecorder

CallNext = Callable[[], Awaitable[None]]
_KIND_ATTR = "_osiris_middleware_kind"
KIND_AGENT = "agent"
KIND_FUNCTION = "function"
KIND_CHAT = "chat"


class MiddlewareException(Exception):
    """Base class for middleware control flow."""


class MiddlewareTermination(MiddlewareException):
    """Stop the chain gracefully, optionally substituting ``result``."""

    def __init__(self, message: str = "Middleware terminated execution.", *, result: Any = None) -> None:
        super().__init__(message)
        self.result = result


class MiddlewareFailure(MiddlewareException):
    """Abort the run fail-closed. Never converted into a tool result; reaches ``Agent.run``'s caller.

    Middleware must not catch this exception: swallowing it turns a fail-closed abort back into a
    running, possibly unguarded, loop."""


@dataclass
class RunState:
    """What the three pipelines of one run share."""

    run_id: str
    agent_name: str
    recorder: "SpanRecorder"
    metadata: Dict[str, Any] = field(default_factory=dict)
    governance: Dict[str, Any] = field(default_factory=dict)
    status: Optional[str] = None
    stop: Any = None

    def note(self, key: str, value: Any) -> None:
        """Append ``value`` to the list ``governance[key]``: what governance decided, in order."""
        self.governance.setdefault(key, []).append(value)


class AgentContext:
    """Context for agent middleware. ``result`` is the ``AgentResponse`` once ``call_next`` returns;
    setting it before returning replaces the run's result."""

    def __init__(self, *, agent: Any, messages: List[Any], run: RunState, session: Any = None,
                 options: Optional[Mapping[str, Any]] = None, stream: bool = False,
                 metadata: Optional[Mapping[str, Any]] = None, result: Any = None) -> None:
        self.agent = agent
        self.messages = messages
        self.run = run
        self.session = session
        self.options: Dict[str, Any] = dict(options or {})
        self.stream = stream
        self.metadata: Dict[str, Any] = dict(metadata or {})
        self.result = result


class FunctionInvocationContext:
    """Context for function middleware. ``function`` is the ``FunctionTool`` about to run and
    ``arguments`` the model's arguments, which middleware may replace before ``call_next``."""

    def __init__(self, *, function: Any, arguments: Mapping[str, Any], run: RunState, call_id: str = "",
                 session: Any = None, metadata: Optional[Mapping[str, Any]] = None, result: Any = None) -> None:
        self.function = function
        self.arguments: Dict[str, Any] = dict(arguments)
        self.run = run
        self.call_id = call_id
        self.session = session
        self.metadata: Dict[str, Any] = dict(metadata or {})
        self.result = result


class ChatContext:
    """Context for chat middleware. ``result`` is the ``ChatResponse`` once ``call_next`` returns."""

    def __init__(self, *, client: Any, messages: Sequence[Any], run: RunState,
                 options: Optional[Mapping[str, Any]] = None, tools: Sequence[Any] = (), session: Any = None,
                 metadata: Optional[Mapping[str, Any]] = None, result: Any = None) -> None:
        self.client = client
        self.messages = list(messages)
        self.run = run
        self.options: Dict[str, Any] = dict(options or {})
        self.tools = list(tools)
        self.session = session
        self.metadata: Dict[str, Any] = dict(metadata or {})
        self.result = result


class AgentMiddleware(ABC):
    @abstractmethod
    async def process(self, context: AgentContext, call_next: CallNext) -> None:
        """Do work around ``await call_next()``; raise MiddlewareTermination to stop gracefully."""


class FunctionMiddleware(ABC):
    @abstractmethod
    async def process(self, context: FunctionInvocationContext, call_next: CallNext) -> None:
        """Do work around ``await call_next()``; raise MiddlewareTermination to end the tool loop."""


class ChatMiddleware(ABC):
    @abstractmethod
    async def process(self, context: ChatContext, call_next: CallNext) -> None:
        """Do work around ``await call_next()``; raise MiddlewareTermination to skip the model call."""


def _mark(func: Callable[..., Any], kind: str) -> Callable[..., Any]:
    if not inspect.iscoroutinefunction(func):
        raise TypeError(f"{kind} middleware {getattr(func, '__name__', func)!r} must be an async function")
    setattr(func, _KIND_ATTR, kind)
    return func


def agent_middleware(func: Callable[..., Any]) -> Callable[..., Any]:
    """Mark ``async def f(context, call_next)`` as agent middleware."""
    return _mark(func, KIND_AGENT)


def function_middleware(func: Callable[..., Any]) -> Callable[..., Any]:
    """Mark ``async def f(context, call_next)`` as function middleware."""
    return _mark(func, KIND_FUNCTION)


def chat_middleware(func: Callable[..., Any]) -> Callable[..., Any]:
    """Mark ``async def f(context, call_next)`` as chat middleware."""
    return _mark(func, KIND_CHAT)


_BASES = {KIND_AGENT: AgentMiddleware, KIND_FUNCTION: FunctionMiddleware, KIND_CHAT: ChatMiddleware}


def middleware_kind(item: Any) -> str:
    """Which pipeline ``item`` belongs to. Raises TypeError for anything unrecognized."""
    for kind, base in _BASES.items():
        if isinstance(item, base):
            return kind
    kind = getattr(item, _KIND_ATTR, None)
    if kind in _BASES and callable(item):
        return kind
    raise TypeError(f"{item!r} is not middleware: subclass AgentMiddleware, FunctionMiddleware or "
                    "ChatMiddleware, or decorate an async function with agent_middleware, "
                    "function_middleware or chat_middleware")


class _CallableMiddleware:
    def __init__(self, func: Callable[..., Awaitable[None]]) -> None:
        self.func = func
        self.__name__ = getattr(func, "__name__", "middleware")

    async def process(self, context: Any, call_next: CallNext) -> None:
        await self.func(context, call_next)


class MiddlewarePipeline:
    """Runs middleware of one kind in order, then ``final_handler``."""

    def __init__(self, kind: str, middleware: Sequence[Any] = ()) -> None:
        if kind not in _BASES:
            raise ValueError(f"unknown middleware kind {kind!r}")
        self.kind = kind
        self._middleware: List[Any] = []
        for item in middleware:
            found = middleware_kind(item)
            if found != kind:
                raise TypeError(f"{item!r} is {found} middleware, not {kind} middleware")
            self._middleware.append(item if isinstance(item, _BASES[kind]) else _CallableMiddleware(item))

    def __len__(self) -> int:
        return len(self._middleware)

    @property
    def names(self) -> List[str]:
        return [getattr(m, "__name__", type(m).__name__) if isinstance(m, _CallableMiddleware)
                else type(m).__name__ for m in self._middleware]

    async def execute(self, context: Any, final_handler: Callable[[Any], Any]) -> Any:
        """Run the chain. Agent and chat pipelines absorb MiddlewareTermination (keeping a result
        set on the context, else using the termination's); the function pipeline lets it propagate
        so the tool loop can end the run."""

        def make(index: int) -> CallNext:
            if index >= len(self._middleware):
                async def final() -> None:
                    value = final_handler(context)
                    if inspect.isawaitable(value):
                        value = await value
                    context.result = value
                return final

            async def current() -> None:
                await self._middleware[index].process(context, make(index + 1))
            return current

        if self.kind == KIND_FUNCTION:
            await make(0)()
            return context.result
        try:
            await make(0)()
        except MiddlewareTermination as termination:
            if context.result is None:
                context.result = termination.result
        return context.result
