"""Model selection for ``osiris-acp --agent``: real models only, never a mock fallback.

Offline: the Ollama daemon's model list and the active provider are substituted, so no
model is called. The real daemon path is exercised by running ``--agent --model`` by hand.
"""

import json

import pytest

from osiris_cli.acp import __main__ as acp_main
from osiris_cli.acp import agent_bridge
from osiris_cli.acp.agent_bridge import AgentModelError, build_agent_prompt_handler, resolve_agent_client
from osiris_cli.acp.server import ACPServer
from osiris_cli.providers import registry
from osiris_cli.providers.ollama_compat import OllamaCompatibilityProvider


class _MockModeProvider:
    mode = "mock"
    name = "gemma"


@pytest.fixture(autouse=True)
def _no_model_env(monkeypatch):
    monkeypatch.delenv("OSIRIS_ACP_MODEL", raising=False)


def _installed(monkeypatch, names):
    monkeypatch.setattr(OllamaCompatibilityProvider, "installed_model_names", lambda self, timeout=3.0: list(names))


def test_named_model_uses_ollama_with_agent_limits(monkeypatch):
    _installed(monkeypatch, ["qwen3:8b", "llama3.2:3b"])
    client, info = resolve_agent_client("qwen3:8b")
    assert info["provider"] == "ollama" and info["model"] == "qwen3:8b"
    assert client.flavor == "ollama" and client.model_id == "qwen3:8b"
    assert client.timeout == agent_bridge.DEFAULT_ACP_TIMEOUT_S
    assert client.max_tokens == agent_bridge.DEFAULT_ACP_MAX_TOKENS
    assert client.provider.selected_model == "qwen3:8b"


def test_model_not_installed_is_refused_and_lists_what_is(monkeypatch):
    _installed(monkeypatch, ["llama3.2:3b", "gemma3:4b"])
    with pytest.raises(AgentModelError) as err:
        resolve_agent_client("qwen3:8b")
    assert "'qwen3:8b' is not installed" in str(err.value)
    assert "gemma3:4b, llama3.2:3b" in str(err.value)


def test_unreachable_daemon_is_refused(monkeypatch):
    _installed(monkeypatch, [])
    with pytest.raises(AgentModelError, match="no Ollama models reachable"):
        resolve_agent_client("qwen3:8b")


def test_bare_name_matches_latest_tag(monkeypatch):
    _installed(monkeypatch, ["mistral:latest"])
    assert resolve_agent_client("mistral")[1]["model"] == "mistral"


def test_env_var_names_the_model(monkeypatch):
    _installed(monkeypatch, ["qwen3:8b"])
    monkeypatch.setenv("OSIRIS_ACP_MODEL", "qwen3:8b")
    assert resolve_agent_client()[1]["model"] == "qwen3:8b"


def test_mock_active_provider_is_refused(monkeypatch):
    monkeypatch.setattr(registry, "get_active_provider", lambda *a, **k: _MockModeProvider())
    with pytest.raises(AgentModelError, match="mock mode"):
        resolve_agent_client()


def test_lazy_handler_fails_the_prompt_instead_of_mocking(monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "get_active_provider", lambda *a, **k: _MockModeProvider())
    updates = []
    server = ACPServer([], prompt_handler=build_agent_prompt_handler(), notify=updates.append,
                       log=lambda _line: None)
    sid = server.handle({"jsonrpc": "2.0", "id": 1, "method": "session/new",
                         "params": {"cwd": str(tmp_path), "mcpServers": []}})["result"]["sessionId"]
    resp = server.handle({"jsonrpc": "2.0", "id": 2, "method": "session/prompt",
                          "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}})
    assert "mock mode" in resp["error"]["message"]
    assert updates == []


def test_cli_agent_without_a_real_model_exits_before_serving(monkeypatch, capsys):
    monkeypatch.setattr(registry, "get_active_provider", lambda *a, **k: _MockModeProvider())
    assert acp_main.main(["--agent", "--check"]) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "mock mode" in out.err and "--model" in out.err


@pytest.mark.parametrize("argv", [["--model", "qwen3:8b", "--check"], ["--agent", "--model=qwen3:8b", "--check"]])
def test_cli_model_flag_reports_the_agent_model(monkeypatch, capsys, argv):
    _installed(monkeypatch, ["qwen3:8b"])
    assert acp_main.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["agent"]["provider"] == "ollama" and report["agent"]["model"] == "qwen3:8b"


def test_cli_missing_model_value_exits_2(capsys):
    assert acp_main.main(["--model"]) == 2
    assert "--model needs a value" in capsys.readouterr().err


def test_cli_without_agent_does_not_resolve_a_model(monkeypatch, capsys):
    def boom(*_a, **_k):
        raise AssertionError("no provider lookup without --agent")

    monkeypatch.setattr(registry, "get_active_provider", boom)
    assert acp_main.main(["--check"]) == 0
    assert "agent" not in json.loads(capsys.readouterr().out)
