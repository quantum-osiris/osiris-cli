"""Session history storage and run telemetry in osiris_cli.runtime."""

from __future__ import annotations

import json

import pytest

from osiris_cli.runtime import (
    Agent,
    AgentSession,
    Content,
    FileHistoryProvider,
    HistoryIntegrityError,
    Message,
    SpanRecorder,
    tool,
)
from osiris_cli.runtime._telemetry import (
    INPUT_TOKENS,
    OP_CHAT,
    OP_EXECUTE_TOOL,
    OP_INVOKE_AGENT,
    TOOL_NAME,
)
from osiris_cli.runtime._types import ROLE_ASSISTANT, canonical_json, sha256_json
from osiris_cli.runtime.testing import FakeChatClient, call_response
from tests.runtime_support import governed, run


def test_file_history_round_trips_and_chains(tmp_path):
    store = FileHistoryProvider(tmp_path / "sessions")
    messages = [Message.user("hi"), Message(ROLE_ASSISTANT, [Content.from_function_call("c1", "f", {"a": 1})])]
    assert run(store.add_messages("s1", messages)) == 2
    run(store.add_messages("s1", [Message.assistant("done")]))
    back = run(store.get_messages("s1"))
    assert [m.to_dict() for m in back] == [m.to_dict() for m in messages + [back[-1]]]
    lines = (tmp_path / "sessions" / "s1.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["seq"] for line in lines] == [0, 1, 2]
    assert json.loads(lines[1])["prev"] == json.loads(lines[0])["hash"]


def test_edited_history_is_refused(tmp_path):
    store = FileHistoryProvider(tmp_path)
    run(store.add_messages("s1", [Message.user("original")]))
    path = tmp_path / "s1.jsonl"
    path.write_text(path.read_text(encoding="utf-8").replace("original", "edited"), encoding="utf-8")
    with pytest.raises(HistoryIntegrityError):
        run(store.get_messages("s1"))


@pytest.mark.parametrize("bad", ["../escape", "a/b", "", "x" * 65])
def test_session_ids_cannot_escape_the_directory(tmp_path, bad):
    with pytest.raises(ValueError):
        FileHistoryProvider(tmp_path).path_for(bad)
    with pytest.raises(ValueError):
        AgentSession(bad or "bad id")


def test_agent_with_file_history(tmp_path):
    client = FakeChatClient(["one", "two"])
    agent = Agent(client, governance=governed(tmp_path))
    session = agent.new_session("demo", history=FileHistoryProvider(tmp_path / "hist"))
    run(agent.run("first", session=session))
    run(agent.run("second", session=session))
    assert [m.text for m in client.calls[1]["messages"]] == ["first", "one", "second"]


def test_spans_cover_agent_chat_and_tool_with_genai_attributes(tmp_path):
    @tool
    def ping(n: int) -> int:
        """Return n."""
        return n

    agent = Agent(FakeChatClient([call_response("ping", {"n": 1}), "pong"]), tools=[ping], governance=governed(tmp_path),
                  name="spanner")
    response = run(agent.run("ping"))
    ops = [s["operation"] for s in response.telemetry]
    assert ops == [OP_CHAT, OP_EXECUTE_TOOL, OP_CHAT, OP_INVOKE_AGENT]
    chat = response.telemetry[0]["attributes"]
    assert chat[INPUT_TOKENS] == 10 and chat["gen_ai.response.model"] == "fake-model"
    assert response.telemetry[1]["attributes"][TOOL_NAME] == "ping"
    agent_span = response.telemetry[-1]["attributes"]
    assert agent_span["gen_ai.agent.name"] == "spanner" and agent_span["osiris.run_id"] == response.run_id


def test_span_digest_ignores_timings_but_not_content():
    def record(attr):
        recorder = SpanRecorder()
        with recorder.span("chat m", OP_CHAT, {"k": attr}):
            sum(range(1000))
        return recorder

    assert record("a").digest() == record("a").digest()
    assert record("a").digest() != record("b").digest()


def test_failed_spans_are_marked():
    recorder = SpanRecorder()
    with pytest.raises(ValueError):
        with recorder.span("x", OP_CHAT):
            raise ValueError("boom")
    assert recorder.spans[0].status == "ERROR" and recorder.spans[0].error == "ValueError"
    assert recorder.summary()["errors"] == 1


def test_canonical_json_is_stable():
    assert canonical_json({"b": 1, "a": "é"}) == '{"a":"é","b":1}'
    assert sha256_json({"a": 1}) == sha256_json({"a": 1})


def test_opentelemetry_export_when_installed(tmp_path):
    sdk_trace = pytest.importorskip("opentelemetry.sdk.trace", reason="opentelemetry-sdk is an optional extra")
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    provider = sdk_trace.TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    recorder = SpanRecorder(tracer=provider.get_tracer("osiris.runtime"))
    with recorder.span("chat m", OP_CHAT, {"gen_ai.request.model": "m", "list": ["a", "b"]}):
        pass
    with pytest.raises(RuntimeError):
        with recorder.span("execute_tool t", OP_EXECUTE_TOOL):
            raise RuntimeError("tool broke")
    finished = exporter.get_finished_spans()
    assert [s.name for s in finished] == ["chat m", "execute_tool t"]
    assert finished[0].attributes["gen_ai.operation.name"] == "chat"
    assert finished[0].attributes["gen_ai.request.model"] == "m"
    assert finished[1].status.status_code.name == "ERROR"
