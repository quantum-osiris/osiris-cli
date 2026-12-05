"""osiris_bench --backend ollama must refuse to start (and write nothing to the
ledger) when the requested model is not installed: Ollama answers every call
for a missing model with HTTP 404, which used to be recorded as a "complete"
round of coding failures (run bench-20261116T150659Z-55b952)."""

import json
import os
import sys

import pytest

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BIN)

import osiris_bench  # noqa: E402

TAGS = json.dumps({"models": [{"name": "qwen2.5-coder:7b"}, {"name": "gemma3:4b"},
                              {"name": "llama3:latest"}]}).encode()


def _tags():
    return TAGS


def test_installed_model_passes():
    assert osiris_bench.ollama_preflight("qwen2.5-coder:7b", fetch=_tags) is None


def test_latest_alias_passes():
    assert osiris_bench.ollama_preflight("llama3", fetch=_tags) is None


def test_absent_model_is_diagnosed_with_installed_names():
    msg = osiris_bench.ollama_preflight("qwen2.5-coder:3b", fetch=_tags)
    assert "not installed" in msg and "HTTP 404" in msg
    assert "qwen2.5-coder:7b" in msg and "gemma3:4b" in msg


def test_prefix_is_not_a_match():
    # "qwen2.5-coder" must not silently resolve to "qwen2.5-coder:7b".
    assert osiris_bench.ollama_preflight("qwen2.5-coder", fetch=_tags) is not None


def test_unreachable_daemon_is_diagnosed():
    def down():
        raise OSError("[Errno 111] Connection refused")
    msg = osiris_bench.ollama_preflight("gemma3:4b", fetch=down)
    assert "unreachable" in msg


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"models": 3}'])
def test_unreadable_model_list_fails_closed(body):
    assert osiris_bench.ollama_preflight("gemma3:4b", fetch=lambda: body) is not None


def test_no_model_selected_fails_closed():
    assert osiris_bench.ollama_preflight(None, fetch=_tags) is not None


def test_main_refuses_and_writes_no_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(osiris_bench, "ollama_preflight",
                        lambda model, fetch=None: f"Ollama model '{model}' is not installed")
    monkeypatch.setattr(osiris_bench, "_load_osiris",
                        lambda: type("O", (), {"_sandbox_probe": staticmethod(lambda: None)})())
    out = tmp_path / "bench"
    rc = osiris_bench.main(["--backend", "ollama", "--model", "absent:1b",
                            "--tasks", "backlog", "--out", str(out)])
    assert rc == 1
    assert not (out / "results.ledger.jsonl").exists()


def test_previous_runner_hash_is_registered_compatible():
    import protege
    assert "e48927f381297e3d05f7f0e9c42226548c905998390939293bdf45fb720d8f96" in protege.COMPATIBLE_RUNNERS


# ── mistral backend preflight (the codestral cloud code mentor) ──

MISTRAL_MODELS = json.dumps({"data": [{"id": "codestral-latest"}, {"id": "mistral-large-latest"}]}).encode()


def _mistral_models():
    return MISTRAL_MODELS


def test_mistral_listed_model_passes(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "m-test")
    assert osiris_bench.mistral_preflight("codestral-latest", fetch=_mistral_models) is None


def test_mistral_without_key_fails_closed(monkeypatch):
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    assert "MISTRAL_API_KEY" in osiris_bench.mistral_preflight("codestral-latest", fetch=_mistral_models)


@pytest.mark.parametrize("flag", ["OSIRIS_NO_CLOUD", "OSIRIS_LOCAL_ONLY"])
def test_mistral_blocked_when_cloud_is_disabled(monkeypatch, flag):
    monkeypatch.setenv("MISTRAL_API_KEY", "m-test")
    monkeypatch.setenv(flag, "1")
    assert "off-device" in osiris_bench.mistral_preflight("codestral-latest", fetch=_mistral_models)


def test_mistral_absent_model_is_diagnosed_with_the_listed_names(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "m-test")
    msg = osiris_bench.mistral_preflight("codestral-small", fetch=_mistral_models)
    assert "codestral-latest" in msg and "mistral-large-latest" in msg


def test_mistral_unreachable_api_is_diagnosed(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "m-test")

    def down():
        raise OSError("[Errno 111] Connection refused")

    assert "unreachable" in osiris_bench.mistral_preflight("codestral-latest", fetch=down)


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"data": 3}'])
def test_mistral_unreadable_model_list_fails_closed(monkeypatch, body):
    monkeypatch.setenv("MISTRAL_API_KEY", "m-test")
    assert osiris_bench.mistral_preflight("codestral-latest", fetch=lambda: body) is not None


def test_mistral_no_model_selected_fails_closed(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "m-test")
    monkeypatch.delenv("OSIRIS_MISTRAL_MODEL", raising=False)
    assert osiris_bench.mistral_preflight(None, fetch=_mistral_models) is not None


def test_mistral_main_refuses_and_writes_no_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(osiris_bench, "mistral_preflight",
                        lambda model, fetch=None: "Backend mistral is not configured: MISTRAL_API_KEY is not set.")
    monkeypatch.setattr(osiris_bench, "_load_osiris",
                        lambda: type("O", (), {"_sandbox_probe": staticmethod(lambda: None)})())
    out = tmp_path / "bench"
    rc = osiris_bench.main(["--backend", "mistral", "--tasks", "backlog", "--out", str(out)])
    assert rc == 1
    assert not (out / "results.ledger.jsonl").exists()


def _otc():
    try:
        import osiris_termux_console
        return osiris_termux_console
    except Exception as e:  # pragma: no cover -- platform-dependent
        pytest.skip(f"osiris_termux_console not importable here ({e})")


def test_console_mistral_synth_uses_the_openai_compat_client(monkeypatch):
    otc = _otc()
    from osiris_cli.providers import openai_compat
    from osiris_cli.providers.base import ProviderResponse
    made = {}

    class _FakeProvider:
        def __init__(self, name, model=None, **kw):
            made["init"] = (name, model)

        def generate(self, req):
            made["structured"] = req.response_schema is not None
            return ProviderResponse(content='{"module": "m", "test": "t"}', model="codestral-latest",
                                    provider="mistral", request_id="r")

    monkeypatch.setenv("MISTRAL_API_KEY", "m-test")
    monkeypatch.setenv("OSIRIS_MISTRAL_MODEL", "codestral-latest")
    monkeypatch.setattr(openai_compat, "OpenAICompatProvider", _FakeProvider)
    text = otc._synthesize("write code", structured=True, only="mistral")
    assert text == '{"module": "m", "test": "t"}'
    assert made["init"] == ("mistral", "codestral-latest") and made["structured"] is True
    assert otc._last_backend["name"] == "mistral" and otc._last_backend["model"] == "codestral-latest"
    assert otc._last_backend["error"] is None


@pytest.mark.parametrize("guard", ["MISTRAL_API_KEY", "OSIRIS_NO_CLOUD"])
def test_console_mistral_synth_fails_closed(monkeypatch, guard):
    otc = _otc()
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("OSIRIS_MISTRAL_MODEL", "codestral-latest")
    if guard == "OSIRIS_NO_CLOUD":
        monkeypatch.setenv("MISTRAL_API_KEY", "m-test")
        monkeypatch.setenv(guard, "1")
        assert otc._synthesize("write code", structured=True, only="mistral") == ""
        assert "off-device" in otc._last_backend["error"]
    else:
        assert otc._synthesize("write code", structured=True, only="mistral") == ""
        assert "MISTRAL_API_KEY" in otc._last_backend["error"]
