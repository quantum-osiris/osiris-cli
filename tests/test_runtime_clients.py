"""Chat clients of osiris_cli.runtime: the wrapper over existing OSIRIS providers and the Anthropic
Messages API client. No network: providers and the SDK are replaced with in-process fakes."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from osiris_cli.providers.base import (
    BaseModelProvider,
    FinishReason,
    HealthStatus,
    ProviderCapabilities,
    ProviderHealth,
    ProviderResponse,
    ProviderStreamChunk,
)
from osiris_cli.runtime import (
    AnthropicChatClient,
    ChatClientError,
    Content,
    Message,
    ProviderChatClient,
    tool,
)
from osiris_cli.runtime._types import ROLE_ASSISTANT, ROLE_TOOL
from tests.runtime_support import run


@tool
def lookup(key: str) -> str:
    """Look a key up."""
    return key


class FakeProvider(BaseModelProvider):
    """Records each request and answers from a script of ProviderResponses."""

    def __init__(self, responses, chunks=()):
        self.responses = list(responses)
        self.chunks = list(chunks)
        self.requests = []
        self.model = "fake-provider-model"

    def generate(self, request):
        self.requests.append(request)
        return self.responses.pop(0)

    def stream(self, request):
        self.requests.append(request)
        for chunk in self.chunks:
            yield chunk

    def health(self):
        return ProviderHealth(HealthStatus.HEALTHY, True, "fake")

    def capabilities(self):
        return ProviderCapabilities("fake", supports_tool_calling=True)


def _conversation():
    return [Message.system("Be brief."), Message.user("find k"),
            Message(ROLE_ASSISTANT, [Content.from_function_call("call_7", "lookup", {"key": "k"})]),
            Message(ROLE_TOOL, [Content.from_function_result("call_7", {"v": 1}, name="lookup")])]


def test_provider_request_carries_system_tools_and_tool_turns():
    provider = FakeProvider([ProviderResponse("done", "m1", "fake", "r1", eval_count=4, prompt_eval_count=9)])
    client = ProviderChatClient(provider, flavor="openai")
    response = run(client.get_response(_conversation(), tools=[lookup]))
    request = provider.requests[0]
    assert request.system == "Be brief."
    assert [m.role for m in request.messages] == ["user", "assistant", "tool"]
    wire_call = request.messages[1].metadata["tool_calls"][0]
    assert wire_call["function"]["name"] == "lookup" and json.loads(wire_call["function"]["arguments"]) == {"key": "k"}
    assert request.messages[2].metadata == {"tool_call_id": "call_7", "name": "lookup"}
    assert json.loads(request.messages[2].content) == {"v": 1}
    assert request.tools[0]["function"]["name"] == "lookup"
    assert response.text == "done" and response.usage.total_token_count == 13 and response.model_id == "m1"


def test_ollama_flavor_sends_dict_arguments():
    provider = FakeProvider([ProviderResponse("ok", "m", "fake", "r")])
    run(ProviderChatClient(provider, flavor="ollama").get_response(_conversation()))
    assert provider.requests[0].messages[1].metadata["tool_calls"][0]["function"]["arguments"] == {"key": "k"}


def test_provider_tool_calls_are_normalized():
    raw = [{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"key": "z"}'}}]
    provider = FakeProvider([ProviderResponse("", "m", "fake", "r", finish_reason=FinishReason.TOOL_CALL, tool_calls=raw)])
    response = run(ProviderChatClient(provider, flavor="openai").get_response([Message.user("x")], tools=[lookup]))
    call = response.function_calls[0]
    assert (call.call_id, call.name, call.arguments) == ("c1", "lookup", {"key": "z"})
    assert response.finish_reason == "tool_calls"


@pytest.mark.parametrize("bad", [
    ProviderResponse("", "m", "fake", "r", error="model not found"),
    ProviderResponse("", "m", "fake", "r", finish_reason=FinishReason.TIMEOUT),
    ProviderResponse("", "m", "fake", "r", tool_calls=[{"function": {"arguments": "{}"}}]),  # no name
])
def test_provider_failures_and_malformed_calls_fail_closed(bad):
    with pytest.raises(ChatClientError):
        run(ProviderChatClient(FakeProvider([bad]), flavor="openai").get_response([Message.user("x")]))


def test_provider_streaming_yields_text_chunks():
    chunks = [ProviderStreamChunk("Hel"), ProviderStreamChunk("lo"),
              ProviderStreamChunk("", is_final=True, finish_reason=FinishReason.STOP)]
    client = ProviderChatClient(FakeProvider([], chunks), flavor="openai")

    async def collect():
        return [u async for u in client.get_streaming_response([Message.user("hi")])]

    updates = run(collect())
    assert "".join(u.text for u in updates) == "Hello" and updates[-1].finish_reason == "stop"


def test_provider_stream_errors_surface():
    class Broken(FakeProvider):
        def stream(self, request):
            yield ProviderStreamChunk("x")
            raise OSError("socket closed")

    client = ProviderChatClient(Broken([]), flavor="openai")

    async def collect():
        return [u async for u in client.get_streaming_response([Message.user("hi")])]

    with pytest.raises(ChatClientError):
        run(collect())


class FakeAnthropic:
    def __init__(self, reply):
        self.reply = reply
        self.requests = []
        self.messages = self

    def create(self, **request):
        self.requests.append(request)
        return self.reply


def test_anthropic_request_shape():
    sdk = FakeAnthropic(SimpleNamespace(content=[], stop_reason="end_turn", model="m", id="msg_1", usage=None))
    client = AnthropicChatClient("model-under-test", client=sdk, max_tokens=256)
    run(client.get_response(_conversation(), tools=[lookup], options={"temperature": 0}))
    request = sdk.requests[0]
    assert request["model"] == "model-under-test" and request["max_tokens"] == 256 and request["temperature"] == 0.0
    assert request["system"] == "Be brief."
    assert [m["role"] for m in request["messages"]] == ["user", "assistant", "user"]
    assert request["messages"][1]["content"] == [{"type": "tool_use", "id": "call_7", "name": "lookup",
                                                  "input": {"key": "k"}}]
    result = request["messages"][2]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "call_7" and "is_error" not in result
    assert request["tools"][0]["input_schema"]["properties"]["key"] == {"type": "string"}


def test_anthropic_response_parsing():
    reply = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="Checking."),
                 SimpleNamespace(type="tool_use", id="toolu_1", name="lookup", input={"key": "q"})],
        stop_reason="tool_use", model="served-model", id="msg_2",
        usage=SimpleNamespace(input_tokens=11, output_tokens=7))
    response = run(AnthropicChatClient("asked-model", client=FakeAnthropic(reply)).get_response([Message.user("x")]))
    assert response.text == "Checking." and response.finish_reason == "tool_calls"
    assert response.function_calls[0].arguments == {"key": "q"}
    assert response.model_id == "served-model" and response.usage.total_token_count == 18


def test_anthropic_errors_and_missing_model():
    with pytest.raises(ValueError):
        AnthropicChatClient("")

    class Failing(FakeAnthropic):
        def create(self, **request):
            raise RuntimeError("401 with key FAKE-KEY-MATERIAL")

    with pytest.raises(ChatClientError) as info:
        run(AnthropicChatClient("m", client=Failing(None)).get_response([Message.user("x")]))
    assert "FAKE-KEY-MATERIAL" not in str(info.value)


def test_error_results_are_sent_as_errors_to_anthropic():
    sdk = FakeAnthropic(SimpleNamespace(content=[], stop_reason="end_turn", model="m", id="x", usage=None))
    conversation = [Message.user("x"),
                    Message(ROLE_ASSISTANT, [Content.from_function_call("c", "lookup", {"key": "k"})]),
                    Message(ROLE_TOOL, [Content.from_function_result("c", name="lookup", exception="Refused by policy: no")])]
    run(AnthropicChatClient("m", client=sdk).get_response(conversation))
    block = sdk.requests[0]["messages"][-1]["content"][0]
    assert block["is_error"] is True and block["content"] == "Refused by policy: no"


def test_ollama_provider_model_is_used_for_provenance():
    from osiris_cli.providers.ollama_compat import OllamaCompatibilityProvider

    client = ProviderChatClient(OllamaCompatibilityProvider(host="http://127.0.0.1:9", model="qwen2.5-coder:7b"))
    assert client.flavor == "ollama" and client.model_id == "qwen2.5-coder:7b"
