"""UnifiedClient over real provider adapters: OpenAI-compatible and Ollama adapters against a loopback
server, Gemini through osiris_cli.gemini_gateway with an injected transport. Offline and deterministic."""

import json

import pytest

from osiris_cli import gemini_gateway
from osiris_cli.providers.base import FinishReason, Message, ProviderRequest, ProviderResponse, ProviderStreamChunk
from osiris_cli.providers.gemini_gateway_provider import GeminiGatewayProvider
from osiris_cli.providers.openai_compat import KNOWN_ENDPOINTS, OpenAICompatProvider, is_on_device_url
from osiris_cli.providers.tool_shim import ToolSpec
from osiris_cli.providers.unified import Target, UnifiedClient, default_provider, env_discovery

from tests.fake_llm_server import FakeLLMServer

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict"],
          "properties": {"verdict": {"enum": ["pass", "fail"]}}}
LOOKUP = ToolSpec("lookup", "Look something up.", {"type": "object", "additionalProperties": False, "required": ["q"],
                                                  "properties": {"q": {"type": "string", "minLength": 1}}})
KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "MISTRAL_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY",
        "OSIRIS_LOCAL_BASE_URL", "OSIRIS_LOCAL_API_KEY", "OSIRIS_GEMMA_ENDPOINT", "OSIRIS_QWEN_BASE_URL",
        "OSIRIS_NO_CLOUD", "OSIRIS_LOCAL_ONLY", "OSIRIS_GCP_PROJECT", "OSIRIS_GEMINI_BACKEND")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)


def ask(text="Is the build green?"):
    return ProviderRequest(messages=[Message("user", text)], max_tokens=64, timeout=10.0)


# ── provider endpoints ──
def test_local_openai_compatible_server_is_keyless_and_on_device(monkeypatch):
    with FakeLLMServer(openai_models=["llama-3.2-3b"]) as srv:
        monkeypatch.setenv("OSIRIS_LOCAL_BASE_URL", srv.base + "/v1")
        prov = OpenAICompatProvider("local")
        assert prov.configured and prov.placement == "local" and prov.health().available
        assert [m["id"] for m in prov.list_models()] == ["llama-3.2-3b"]
        assert all("authorization" not in r["headers"] for r in srv.requests)   # keyless: no header at all


@pytest.mark.parametrize("url,on_device", [
    ("http://127.0.0.1:8080/v1", True), ("http://localhost:1234/v1", True), ("http://[::1]:8000/v1", True),
    ("http://192.168.1.5:8080/v1", True), ("http://10.0.0.2/v1", True),
    ("https://example.com/v1", False), ("http://8.8.8.8/v1", False), ("http://localhost.evil.example/v1", False),
])
def test_only_loopback_and_private_hosts_count_as_on_device(url, on_device):
    assert is_on_device_url(url) is on_device


def test_qwen_uses_dashscope_with_bearer_key_and_json_object_mode(monkeypatch):
    assert KNOWN_ENDPOINTS["qwen"] == {"base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                                       "key_env": "DASHSCOPE_API_KEY", "json_mode": "json_object"}
    with FakeLLMServer(replies=[{"content": '{"verdict": "pass"}'}]) as srv:
        monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test-dashscope")
        monkeypatch.setenv("OSIRIS_QWEN_BASE_URL", srv.base + "/v1")   # region/test override, as documented
        result = UnifiedClient().complete(ask(), [Target("qwen", "qwen-max", "cloud")], response_schema=SCHEMA)
        assert result.ok and result.structured == {"verdict": "pass"}
        post = [r for r in srv.requests if r["method"] == "POST"][0]
        assert post["headers"]["authorization"] == "Bearer sk-test-dashscope"
        assert post["body"]["response_format"] == {"type": "json_object"}
        assert "JSON Schema" in post["body"]["messages"][0]["content"]          # schema stated in the system prompt


# ── structured output, tool calls, fallback ──
def test_invalid_structured_reply_falls_back_and_is_recorded(monkeypatch):
    with FakeLLMServer(replies=[{"content": '{"verdict": "maybe"}'}, {"content": '{"verdict": "fail"}'}]) as srv:
        monkeypatch.setenv("OSIRIS_LOCAL_BASE_URL", srv.base + "/v1")
        monkeypatch.setenv("OLLAMA_HOST", srv.base)
        result = UnifiedClient().complete(ask(), [Target("local", "fake-model"), Target("ollama", "qwen2.5:7b")],
                                          response_schema=SCHEMA)
    assert result.ok and result.structured == {"verdict": "fail"} and result.target == Target("ollama", "qwen2.5:7b")
    assert [a.ok for a in result.attempts] == [False, True] and "failed its schema" in result.attempts[0].error
    assert result.fallback_used
    ollama_body = srv.chat_bodies()[1]
    assert ollama_body["format"] == SCHEMA                                      # native structured output requested


def test_all_targets_failing_is_not_ok(monkeypatch):
    with FakeLLMServer(replies=[{"content": "no json here"}]) as srv:
        monkeypatch.setenv("OSIRIS_LOCAL_BASE_URL", srv.base + "/v1")
        result = UnifiedClient().complete(ask(), [Target("local", "fake-model")], response_schema=SCHEMA)
    assert not result.ok and result.error == "every target failed" and result.target is None


def test_tool_calls_are_normalized_and_unoffered_tools_rejected(monkeypatch):
    bad = {"content": "", "tool_calls": [{"id": "1", "type": "function",
                                         "function": {"name": "run_shell", "arguments": '{"cmd": "rm -rf /"}'}}]}
    good = {"content": "", "tool_calls": [{"function": {"name": "lookup", "arguments": {"q": "vercel cli"}}}]}
    with FakeLLMServer(replies=[bad, good]) as srv:
        monkeypatch.setenv("OSIRIS_LOCAL_BASE_URL", srv.base + "/v1")
        monkeypatch.setenv("OLLAMA_HOST", srv.base)
        result = UnifiedClient().complete(ask(), [Target("local", "fake-model"), Target("ollama", "llama3.2:3b")],
                                          tools=[LOOKUP])
    assert result.ok and [(c.name, c.arguments) for c in result.tool_calls] == [("lookup", {"q": "vercel cli"})]
    assert "'run_shell' was not offered" in result.attempts[0].error
    openai_body, ollama_body = srv.chat_bodies()
    assert openai_body["tools"][0]["function"]["name"] == "lookup" and ollama_body["tools"][0]["function"]["name"] == "lookup"


class _Canned:
    def __init__(self, response=None, chunks=()):
        self.response, self.chunks, self.calls = response, list(chunks), 0

    def generate(self, request):
        self.calls += 1
        return self.response

    def stream(self, request):
        self.calls += 1
        yield from self.chunks


def test_mock_output_is_never_accepted():
    mock = _Canned(ProviderResponse("canned", "gemma-3-1b", "gemma", "r", FinishReason.STOP, is_mock=True))
    result = UnifiedClient(lambda name, model: mock).complete(ask(), [Target("gemma", "gemma-3-1b")])
    assert not result.ok and "mock output" in result.attempts[0].error


# ── streaming ──
def test_stream_is_incremental_and_falls_back_before_the_first_token(monkeypatch):
    with FakeLLMServer(replies=[{"content": "hello from the local model"}]) as srv:
        monkeypatch.setenv("OSIRIS_LOCAL_BASE_URL", "http://127.0.0.1:9/v1")   # nothing listens: fails first
        monkeypatch.setenv("OLLAMA_HOST", srv.base)
        run = UnifiedClient().stream(ask(), [Target("local", "down"), Target("ollama", "qwen2.5:7b")])
        pieces = list(run)
    assert len(pieces) > 1 and "".join(pieces) == "hello from the local model"
    assert run.target == Target("ollama", "qwen2.5:7b") and [a.ok for a in run.attempts] == [False, True]
    assert srv.chat_bodies()[0]["stream"] is True


def test_stream_never_switches_provider_after_text_was_shown():
    first = _Canned(chunks=[ProviderStreamChunk("partial ", False, 0, "r"),
                            ProviderStreamChunk("", True, 1, "r", FinishReason.ERROR, {"error": "connection reset"})])
    second = _Canned(chunks=[ProviderStreamChunk("other answer", False, 0, "r"), ProviderStreamChunk("", True, 1, "r", FinishReason.STOP)])
    providers = {"a": first, "b": second}
    run = UnifiedClient(lambda name, model: providers[model]).stream(ask(), [Target("local", "a"), Target("ollama", "b")])
    assert "".join(run) == "partial " and run.target == Target("local", "a") and run.error == "connection reset"
    assert second.calls == 0


# ── Gemini through the gateway only ──
def test_gemini_adapter_builds_a_governed_payload_and_parses_function_calls(tmp_path, monkeypatch):
    sent = []

    def transport(url, headers, body, timeout):
        sent.append((url, body))
        return 200, {"modelVersion": "gemini-2.5-pro-001", "usageMetadata": {"totalTokenCount": 12},
                     "candidates": [{"finishReason": "STOP", "content": {"parts": [
                         {"functionCall": {"name": "lookup", "args": {"q": "vercel"}}}]}}]}

    env = {"GEMINI_API_KEY": "AIza-test-key"}
    ledger = gemini_gateway.Ledger(str(tmp_path / "gemini_ledger.jsonl"))
    budget = gemini_gateway.Budget(str(tmp_path / "budget.json"))
    prov = GeminiGatewayProvider(env=env, transport=transport, ledger=ledger, budget=budget)
    req = ProviderRequest(system="You plan deployments.", messages=[Message("user", "Find the CLI.")], max_tokens=64)
    result = UnifiedClient(lambda name, model: prov).complete(req, [Target("gemini", "gemini-2.5-pro", "cloud")],
                                                              tools=[LOOKUP])
    assert result.ok and [(c.name, c.arguments) for c in result.tool_calls] == [("lookup", {"q": "vercel"})]
    url, body = sent[0]
    assert "models/gemini-2.5-pro:generateContent" in url
    assert body["tools"][0]["functionDeclarations"][0]["parameters"]["type"] == "OBJECT"
    assert body["systemInstruction"]["parts"][0]["text"].startswith("You plan deployments.")
    kinds = [json.loads(line)["kind"] for line in open(tmp_path / "gemini_ledger.jsonl")]
    assert kinds == ["GEMINI_CALL_SENT", "GEMINI_CALL_RESULT"]                 # the gateway's own receipts


def test_gemini_adapter_requires_an_explicit_model_and_a_credential(tmp_path):
    prov = GeminiGatewayProvider(env={})
    assert prov.health().status.value == "not_configured"
    resp = prov.generate(ProviderRequest(prompt="hi"))
    assert resp.error.startswith("a Gemini model id is required")


def test_default_provider_factory_covers_every_provider():
    assert isinstance(default_provider("gemini", "gemini-2.5-pro"), GeminiGatewayProvider)
    for name in ("mistral", "qwen", "openai", "local", "gemma"):
        assert isinstance(default_provider(name, "m"), OpenAICompatProvider)
    with pytest.raises(ValueError):
        default_provider("anthropic-shadow", "m")


# ── names-only environment discovery ──
def test_env_discovery_never_returns_secret_values(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSECRET-gemini")
    monkeypatch.setenv("MISTRAL_API_KEY", "SECRET-mistral")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "SECRET-dashscope")
    monkeypatch.setenv("OLLAMA_HOST", "http://user:SECRETPW@127.0.0.1:11434")
    monkeypatch.setenv("OSIRIS_LOCAL_BASE_URL", "http://127.0.0.1:8080/v1")
    report = env_discovery()
    blob = json.dumps(report)
    assert "SECRET" not in blob and "user:" not in blob
    assert report["providers"]["qwen"]["configured"] and report["providers"]["qwen"]["key_env"] == "DASHSCOPE_API_KEY"
    assert report["providers"]["ollama"]["endpoint"] == "http://127.0.0.1:11434"
    assert report["providers"]["local"]["placement"] == "local"
    assert {v["name"] for v in report["variables"]} >= {"GEMINI_API_KEY", "MISTRAL_API_KEY", "DASHSCOPE_API_KEY", "OLLAMA_HOST"}
    monkeypatch.setenv("OSIRIS_LOCAL_ONLY", "1")
    blocked = env_discovery()
    assert blocked["cloud_disabled"] and not blocked["providers"]["mistral"]["permitted"]
    assert blocked["providers"]["local"]["permitted"] and blocked["network_checked"] is False
    monkeypatch.delenv("OSIRIS_LOCAL_BASE_URL")
    assert env_discovery()["providers"]["local"]["placement"] is None          # unset: no placement claimed
