"""Middleware pipelines of osiris_cli.runtime.

Several cases mirror tests in microsoft/agent-framework@567e4d4
python/packages/core/tests/core/test_middleware.py and test_middleware_context_result.py (execution
order, termination before and after call_next, a result set on the context taking precedence over
the termination's, and type mismatches being refused)."""

from __future__ import annotations

import pytest

from osiris_cli.runtime import (
    AgentMiddleware,
    ChatMiddleware,
    FunctionMiddleware,
    MiddlewareFailure,
    MiddlewareTermination,
    agent_middleware,
    chat_middleware,
    function_middleware,
)
from osiris_cli.runtime._middleware import (
    KIND_AGENT,
    KIND_CHAT,
    KIND_FUNCTION,
    AgentContext,
    FunctionInvocationContext,
    MiddlewarePipeline,
    RunState,
    middleware_kind,
)
from osiris_cli.runtime._telemetry import SpanRecorder
from tests.runtime_support import run


def _run_state() -> RunState:
    return RunState(run_id="r1", agent_name="t", recorder=SpanRecorder())


def _agent_context() -> AgentContext:
    return AgentContext(agent=None, messages=[], run=_run_state())


def test_execution_order_is_outer_to_inner_and_back():
    order = []

    class Recorder(AgentMiddleware):
        def __init__(self, tag):
            self.tag = tag

        async def process(self, context, call_next):
            order.append(f"{self.tag}:in")
            await call_next()
            order.append(f"{self.tag}:out")

    pipeline = MiddlewarePipeline(KIND_AGENT, [Recorder("a"), Recorder("b")])

    def final(ctx):
        order.append("final")
        return "done"

    assert run(pipeline.execute(_agent_context(), final)) == "done"
    assert order == ["a:in", "b:in", "final", "b:out", "a:out"]


def test_termination_before_call_next_skips_inner_and_final():
    reached = []

    @agent_middleware
    async def stop(context, call_next):
        raise MiddlewareTermination(result="stopped")

    @agent_middleware
    async def inner(context, call_next):
        reached.append("inner")
        await call_next()

    pipeline = MiddlewarePipeline(KIND_AGENT, [stop, inner])
    assert run(pipeline.execute(_agent_context(), lambda ctx: reached.append("final"))) == "stopped"
    assert reached == []


def test_termination_after_call_next_keeps_the_real_result():
    @agent_middleware
    async def late_stop(context, call_next):
        await call_next()
        raise MiddlewareTermination(result="ignored")

    pipeline = MiddlewarePipeline(KIND_AGENT, [late_stop])
    assert run(pipeline.execute(_agent_context(), lambda ctx: "real")) == "real"


def test_context_result_takes_precedence_over_termination_result():
    @agent_middleware
    async def stop(context, call_next):
        context.result = "from-context"
        raise MiddlewareTermination(result="from-termination")

    pipeline = MiddlewarePipeline(KIND_AGENT, [stop])
    assert run(pipeline.execute(_agent_context(), lambda ctx: "final")) == "from-context"


def test_middleware_can_override_the_result_after_call_next():
    class Override(AgentMiddleware):
        async def process(self, context, call_next):
            await call_next()
            context.result = context.result.upper()

    assert run(MiddlewarePipeline(KIND_AGENT, [Override()]).execute(_agent_context(), lambda c: "x")) == "X"


def test_function_pipeline_propagates_termination_to_the_tool_loop():
    @function_middleware
    async def stop(context, call_next):
        raise MiddlewareTermination(result="partial")

    ctx = FunctionInvocationContext(function=None, arguments={}, run=_run_state())
    with pytest.raises(MiddlewareTermination) as info:
        run(MiddlewarePipeline(KIND_FUNCTION, [stop]).execute(ctx, lambda c: "x"))
    assert info.value.result == "partial"


def test_failure_propagates_from_every_pipeline():
    @chat_middleware
    async def fail(context, call_next):
        raise MiddlewareFailure("abort")

    with pytest.raises(MiddlewareFailure):
        run(MiddlewarePipeline(KIND_CHAT, [fail]).execute(_agent_context(), lambda c: "x"))


def test_unmarked_callable_and_wrong_kind_are_refused():
    async def plain(context, call_next):
        await call_next()

    with pytest.raises(TypeError):
        MiddlewarePipeline(KIND_AGENT, [plain])

    class Chat(ChatMiddleware):
        async def process(self, context, call_next):
            await call_next()

    with pytest.raises(TypeError):
        MiddlewarePipeline(KIND_FUNCTION, [Chat()])
    with pytest.raises(TypeError):
        middleware_kind(object())


def test_decorators_require_async_functions():
    with pytest.raises(TypeError):
        agent_middleware(lambda context, call_next: None)


def test_kinds_resolve_for_classes_and_decorated_functions():
    class F(FunctionMiddleware):
        async def process(self, context, call_next):
            await call_next()

    @chat_middleware
    async def c(context, call_next):
        await call_next()

    assert middleware_kind(F()) == KIND_FUNCTION
    assert middleware_kind(c) == KIND_CHAT
