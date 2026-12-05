"""Ollama auto-start/auto-pull decisions; no real server or download is touched."""
from __future__ import annotations

from osiris_cli import ollama_bootstrap as ob


def test_missing_models_matches_latest_tag():
    assert ob.missing_models(["gemma3:1b", "mistral", "qwen3:8b"], ["gemma3:1b", "mistral:latest"]) == ["qwen3:8b"]


def test_desired_models_env_override(monkeypatch):
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", "a:1, b:2 ,")
    assert ob.desired_models() == ["a:1", "b:2"]
    monkeypatch.delenv("OSIRIS_OLLAMA_MODELS")
    assert "qwen2.5-coder:7b" in ob.desired_models()


def test_loopback_detection():
    assert ob.is_loopback("http://localhost:11434")
    assert ob.is_loopback("http://127.0.0.1:11434")
    assert not ob.is_loopback("http://10.0.0.5:11434")


def test_never_runs_under_pytest():
    assert ob.ensure_ollama("http://127.0.0.1:9") == []


def test_remote_endpoint_is_not_started(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: False)
    monkeypatch.setattr(ob, "start_server", lambda *a, **k: (_ for _ in ()).throw(AssertionError("started")))
    assert "remote endpoint" in ob.ensure_ollama("http://10.0.0.5:11434")[0]


def test_autostart_and_pull_flow(monkeypatch, tmp_path):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", "gemma3:1b,qwen3:8b")
    state = {"up": False}
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: state["up"])

    def fake_start(base, **_k):
        state["up"] = True
        return "started"
    monkeypatch.setattr(ob, "start_server", fake_start)
    monkeypatch.setattr(ob, "installed_models", lambda base, timeout=3.0: ["gemma3:1b"])
    pulled = []
    monkeypatch.setattr(ob, "spawn_puller", lambda models: pulled.extend(models) or "pulling")
    assert ob.ensure_ollama("http://127.0.0.1:11434") == ["started", "pulling"]
    assert pulled == ["qwen3:8b"]


def test_autostart_disabled(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("OSIRIS_OLLAMA_AUTOSTART", "0")
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: False)
    assert ob.ensure_ollama("http://127.0.0.1:11434") == []


def test_start_server_without_binary():
    assert "not installed" in ob.start_server("http://127.0.0.1:11434", which=lambda _n: None)


def test_stale_lock_is_not_a_running_puller(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    lock = ob._lock_path()
    lock.parent.mkdir(parents=True)
    lock.write_text("999999999")
    assert ob._puller_running() is False
