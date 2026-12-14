"""Provider adapters receive only their scoped credentials; no global env inheritance."""

import io

import pytest

from osiris_cli import credential_broker as cb
from osiris_cli.providers import openai_compat
from osiris_cli.providers.unified import UnifiedClient

FAKE = {
    "GITHUB_TOKEN": "ghp_fake_github",
    "MISTRAL_API_KEY": "fake-mistral-key",
    "GEMINI_API_KEY": "fake-gemini-key",
}


@pytest.fixture
def broker(tmp_path):
    env = tmp_path / ".env.local"
    env.write_text("\n".join(f"{k}={v}" for k, v in FAKE.items()) + "\n", encoding="utf-8")
    return cb.CredentialBroker(env, receipt_path=tmp_path / "access.jsonl")


def test_from_broker_scopes_each_provider(broker):
    client = UnifiedClient.from_broker(broker)
    mistral = client._factory("mistral", "mistral-small")
    assert mistral._env == {"MISTRAL_API_KEY": FAKE["MISTRAL_API_KEY"]}
    assert "GITHUB_TOKEN" not in mistral._env
    gemini = client._factory("gemini", "gemini-2.0-flash")
    assert gemini.env == {"GEMINI_API_KEY": FAKE["GEMINI_API_KEY"]}
    assert "MISTRAL_API_KEY" not in gemini.env
    ollama = client._factory("ollama", "llama3.2:3b")
    assert not hasattr(ollama, "env") or ollama.env is None


def test_a_provider_without_its_key_is_not_configured(tmp_path):
    env = tmp_path / "github-only.env"
    env.write_text("GITHUB_TOKEN=only-this\n", encoding="utf-8")
    broker = cb.CredentialBroker(env, receipt_path=tmp_path / "r.jsonl")
    provider = UnifiedClient.from_broker(broker)._factory("mistral", "mistral-small")
    assert provider._env == {}
    assert provider.configured is False


def test_openai_provider_uses_only_the_scoped_key(monkeypatch):
    captured = {}

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=30.0):
        captured["authorization"] = req.get_header("Authorization")
        return Response(b'{"data": []}')

    monkeypatch.setattr(openai_compat.urllib.request, "urlopen", fake_urlopen)
    provider = openai_compat.OpenAICompatProvider(
        "mistral", base_url="http://127.0.0.1:9/v1",
        env={"MISTRAL_API_KEY": "scoped-value"},
    )
    provider.list_models()
    assert captured["authorization"] == "Bearer scoped-value"
    assert "GITHUB_TOKEN" not in provider._env


def test_openai_provider_does_not_fall_back_to_global_environment(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "global-value")
    provider = openai_compat.OpenAICompatProvider(
        "mistral", base_url="http://127.0.0.1:9/v1", env={},
    )
    assert provider.configured is False
    assert provider._env == {}
