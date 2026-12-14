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


def test_autostart_never_pulls_without_operator(monkeypatch, tmp_path):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    # Hermetic against an operator shell that exports restrictive acquisition config:
    # ambient OSIRIS_OLLAMA_AUTOSTART=0 must not change what this test exercises.
    monkeypatch.delenv("OSIRIS_OLLAMA_AUTOSTART", raising=False)
    monkeypatch.delenv("OSIRIS_OLLAMA_AUTOPULL", raising=False)
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", "gemma3:1b,qwen3:8b")
    state = {"up": False}
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: state["up"])

    def fake_start(base, **_k):
        state["up"] = True
        return "started"
    monkeypatch.setattr(ob, "start_server", fake_start)
    monkeypatch.setattr(ob, "installed_models", lambda base, timeout=3.0: ["gemma3:1b"])
    monkeypatch.setattr(ob, "spawn_puller",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("auto-pulled")))
    notes = ob.ensure_ollama("http://127.0.0.1:11434")
    assert notes[0] == "started"
    assert "1/2 models installed" in notes[1]
    assert "model acquisition disabled" in notes[2]
    assert "qwen3:8b" in notes[2] and "--authorize-download" in notes[2]


def test_reexec_with_live_puller_still_reports(monkeypatch, tmp_path):
    """After /update re-execs, the server is up and the puller alive: the banner must say so."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", "gemma3:1b,qwen3:8b")
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: True)
    monkeypatch.setattr(ob, "installed_models", lambda base, timeout=3.0: [])
    monkeypatch.setattr(ob, "_puller_pid", lambda: 4242)
    monkeypatch.setattr(ob, "spawn_puller", lambda m: (_ for _ in ()).throw(AssertionError("respawned")))
    notes = ob.ensure_ollama("http://127.0.0.1:11434")
    assert "0/2 models installed" in notes[0]
    assert "operator-authorized pull in progress" in notes[1] and "4242" in notes[1]


def test_all_installed_reports_count(monkeypatch, tmp_path):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", "gemma3:1b")
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: True)
    monkeypatch.setattr(ob, "installed_models", lambda base, timeout=3.0: ["gemma3:1b"])
    assert ob.ensure_ollama("http://127.0.0.1:11434") == ["Ollama up at http://127.0.0.1:11434 · 1/1 models installed"]


def test_status_only_never_spawns(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", "gemma3:1b")
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: True)
    monkeypatch.setattr(ob, "installed_models", lambda base, timeout=3.0: [])
    monkeypatch.setattr(ob, "_puller_pid", lambda: None)
    monkeypatch.setattr(ob, "spawn_puller", lambda m: (_ for _ in ()).throw(AssertionError("spawned")))
    notes = ob.ensure_ollama("http://127.0.0.1:11434", spawn=False)
    assert "model acquisition disabled: gemma3:1b" in notes[-1]


def test_plan_pull_fits_a_phone():
    missing = list(ob.DEFAULT_MODELS)
    pull, skipped = ob.plan_pull(missing, mem_gb=6.5, disk_gb=40.0)
    assert pull[0] == "gemma3:1b"
    assert "codestral:22b" not in pull and any("codestral:22b" in s for s in skipped)
    assert pull == sorted(pull, key=ob.MODEL_SIZE_GB.get)


def test_plan_pull_respects_disk():
    pull, skipped = ob.plan_pull(["gemma3:1b", "gemma3:4b", "qwen3:8b"], mem_gb=None, disk_gb=7.0)
    assert pull == ["gemma3:1b", "gemma3:4b"]
    assert "free disk" in skipped[0]


def test_plan_pull_workstation_keeps_everything():
    pull, skipped = ob.plan_pull(list(ob.DEFAULT_MODELS), mem_gb=0.85 * 13.6 + 11.9, disk_gb=900.0)
    assert set(pull) == set(ob.DEFAULT_MODELS) and skipped == []


def test_autostart_disabled(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("OSIRIS_OLLAMA_AUTOSTART", "0")
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: False)
    assert "not running" in ob.ensure_ollama("http://127.0.0.1:11434")[0]


def test_start_server_without_binary():
    assert "not installed" in ob.start_server("http://127.0.0.1:11434", which=lambda _n: None)


def test_stale_lock_is_not_a_running_puller(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    lock = ob._lock_path()
    lock.parent.mkdir(parents=True)
    lock.write_text("999999999")
    assert ob._puller_running() is False


def test_pull_in_progress_reports_a_live_puller_only(monkeypatch, tmp_path):
    import os
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    assert ob.pull_in_progress() is None
    lock = ob._lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()))
    assert ob.pull_in_progress() == os.getpid()
