"""The governed agent and its tool loop in osiris_cli.runtime.

Loop limits and error wording mirror microsoft/agent-framework@567e4d4
python/packages/core/tests/core/test_function_invocation_logic.py (max iterations forcing a final
answer without tools, unknown functions, consecutive-error limits, and error results without
exception detail unless include_detailed_errors is set)."""

from __future__ import annotations

import pytest

from osiris_cli.runtime import (
    Agent,
    AgentMiddleware,
    ContextAdditions,
    ContextProvider,
    InvocationConfig,
    Message,
    MiddlewareFailure,
    MiddlewareTermination,
    agent_middleware,
    chat_middleware,
    function_middleware,
    tool,
)
from osiris_cli.runtime.testing import FakeChatClient, call_response, text_response
from tests.runtime_support import entries, governed, run


@tool
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


@tool
def explode(reason: str) -> str:
    """Always fails."""
    raise RuntimeError(f"secret detail: {reason}")


def _results(response):
    return [c for m in response.messages for c in m.function_results]


def test_tool_call_then_answer(tmp_path):
    client = FakeChatClient([call_response("add", {"a": 2, "b": 3}),
                             lambda msgs, tools, opts: text_response(f"sum={msgs[-1].function_results[0].result}")])
    agent = Agent(client, tools=[add], governance=governed(tmp_path), instructions="Be exact.")
    response = run(agent.run("add 2 and 3"))
    assert response.text == "sum=5"
    assert response.status == "SUCCESS"
    assert [m.role for m in response.messages] == ["assistant", "tool", "assistant"]
    assert client.calls[0]["messages"][0].role == "system" and client.calls[0]["tools"] == ["add"]
    assert response.usage.total_token_count == 30


def test_unknown_function_returns_an_error_result(tmp_path):
    client = FakeChatClient([call_response("nope", {}), "done"])
    response = run(Agent(client, tools=[add], governance=governed(tmp_path)).run("x"))
    assert _results(response)[0].exception == 'Error: Requested function "nope" not found.'
    assert response.text == "done"


def test_unknown_function_can_terminate_the_run(tmp_path):
    client = FakeChatClient([call_response("nope", {})])
    agent = Agent(client, tools=[add], governance=governed(tmp_path),
                  invocation=InvocationConfig(terminate_on_unknown_calls=True))
    with pytest.raises(MiddlewareFailure):
        run(agent.run("x"))
    assert [e["kind"] for e in entries(agent.governance.config)] == ["task_open", "task_close"]
    assert entries(agent.governance.config)[-1]["status"] == "ERROR"


def test_errors_hide_exception_detail_by_default(tmp_path):
    client = FakeChatClient([call_response("explode", {"reason": "x"}), "ok"])
    response = run(Agent(client, tools=[explode], governance=governed(tmp_path)).run("x"))
    assert _results(response)[0].exception == "Error: Function failed."


def test_detailed_errors_when_enabled(tmp_path):
    client = FakeChatClient([call_response("explode", {"reason": "x"}), "ok"])
    agent = Agent(client, tools=[explode], governance=governed(tmp_path),
                  invocation=InvocationConfig(include_detailed_errors=True))
    assert "secret detail: x" in _results(run(agent.run("x")))[0].exception


def test_argument_errors_are_reported_without_running_the_tool(tmp_path):
    client = FakeChatClient([call_response("add", {"a": "two", "b": 3}), "ok"])
    response = run(Agent(client, tools=[add], governance=governed(tmp_path)).run("x"))
    assert _results(response)[0].exception == "Error: Argument parsing failed."
    assert response.governance.get("tool_calls") is None  # never reached the tool policy


def test_max_iterations_forces_a_final_answer_without_tools(tmp_path):
    client = FakeChatClient([call_response("add", {"a": 1, "b": 1}, call_id=f"c{i}") for i in range(2)] + ["final"])
    agent = Agent(client, tools=[add], governance=governed(tmp_path), invocation=InvocationConfig(max_iterations=2))
    response = run(agent.run("loop"))
    assert response.text == "final"
    assert [c["tools"] for c in client.calls] == [["add"], ["add"], []]


def test_consecutive_errors_stop_offering_tools(tmp_path):
    client = FakeChatClient([call_response("explode", {"reason": str(i)}, call_id=f"c{i}") for i in range(2)] + ["gave up"])
    agent = Agent(client, tools=[explode], governance=governed(tmp_path),
                  invocation=InvocationConfig(max_consecutive_errors=2))
    assert run(agent.run("x")).text == "gave up"
    assert client.calls[-1]["tools"] == []


def test_function_call_limit_answers_remaining_calls(tmp_path):
    from osiris_cli.runtime import ChatResponse, Content
    from osiris_cli.runtime._types import ROLE_ASSISTANT
    two_calls = ChatResponse([Message(ROLE_ASSISTANT, [Content.from_function_call("c1", "add", {"a": 1, "b": 2}),
                                                       Content.from_function_call("c2", "add", {"a": 3, "b": 4})])],
                             model_id="fake-model", finish_reason="tool_calls")
    client = FakeChatClient([two_calls, "done"])
    agent = Agent(client, tools=[add], governance=governed(tmp_path), invocation=InvocationConfig(max_function_calls=1))
    results = _results(run(agent.run("x")))
    assert results[0].result == 3
    assert results[1].exception == "Not executed: the tool-call limit was reached."


def test_function_middleware_termination_settles_the_batch(tmp_path):
    from osiris_cli.runtime import ChatResponse, Content
    from osiris_cli.runtime._types import ROLE_ASSISTANT

    @function_middleware
    async def stop_first(context, call_next):
        raise MiddlewareTermination(result="halted")

    batch = ChatResponse([Message(ROLE_ASSISTANT, [Content.from_function_call("c1", "add", {"a": 1, "b": 2}),
                                                   Content.from_function_call("c2", "add", {"a": 3, "b": 4})])],
                         model_id="fake-model", finish_reason="tool_calls")
    client = FakeChatClient([batch])
    response = run(Agent(client, tools=[add], middleware=[stop_first], governance=governed(tmp_path)).run("x"))
    results = _results(response)
    assert results[0].result == "halted"
    assert results[1].exception.startswith("Not executed")
    assert len(client.calls) == 1


def test_user_agent_middleware_runs_inside_governance(tmp_path):
    seen = []

    class Tag(AgentMiddleware):
        async def process(self, context, call_next):
            seen.append(context.run.metadata.get("task_context") is not None)
            await call_next()
            context.result.governance["tagged"] = True

    agent = Agent(FakeChatClient(["hi"]), middleware=[Tag()], governance=governed(tmp_path))
    assert agent.pipelines["agent"][0] == "RunRecordMiddleware" and agent.pipelines["agent"][-1] == "Tag"
    response = run(agent.run("hello"))
    assert seen == [True] and response.governance["tagged"] is True


def test_chat_middleware_termination_ends_the_run(tmp_path):
    @chat_middleware
    async def no_model(context, call_next):
        raise MiddlewareTermination("no model today")

    client = FakeChatClient(["never"])
    response = run(Agent(client, middleware=[no_model], governance=governed(tmp_path)).run("x"))
    assert response.messages == [] and client.calls == []


def test_session_history_carries_across_runs(tmp_path):
    client = FakeChatClient(["first answer", "second answer"])
    agent = Agent(client, governance=governed(tmp_path))
    session = agent.new_session()
    run(agent.run("one", session=session))
    run(agent.run("two", session=session))
    second = [m.text for m in client.calls[1]["messages"]]
    assert second == ["one", "first answer", "two"]


def test_context_providers_add_instructions_and_observe_runs(tmp_path):
    observed = []

    class Notes(ContextProvider):
        async def before_run(self, session, messages):
            return ContextAdditions(instructions=["Notes: the sky is blue."], messages=[Message.user("(context)")])

        async def after_run(self, session, request, response):
            observed.append(response.text)
            return 1

    client = FakeChatClient(["ok"])
    run(Agent(client, instructions="Base.", context_providers=[Notes()], governance=governed(tmp_path)).run("q"))
    sent = client.calls[0]["messages"]
    assert sent[0].text == "Base.\n\nNotes: the sky is blue." and sent[1].text == "(context)"
    assert observed == ["ok"]


def test_run_stream_is_buffered_until_governance_passes(tmp_path):
    order = []

    @agent_middleware
    async def gate(context, call_next):
        await call_next()
        order.append("gate-passed")

    agent = Agent(FakeChatClient(["streamed"]), middleware=[gate], governance=governed(tmp_path))

    async def consume():
        out = []
        async for update in agent.run_stream("x"):
            order.append("update")
            out.append(update.text)
        return out

    assert run(consume()) == ["streamed"]
    assert order == ["gate-passed", "update"]


def test_run_sync_refuses_inside_a_running_loop(tmp_path):
    agent = Agent(FakeChatClient(["x"]), governance=governed(tmp_path))

    async def inside():
        agent.run_sync("x")

    with pytest.raises(RuntimeError):
        run(inside())
    assert agent.run_sync("hello").text == "x"
