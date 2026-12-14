"""ACT-02A: model acquisition is denied by default and cannot be enabled by configuration.

Every test here is offline. Provider calls are replaced with instruments that fail the
test if a download is attempted, so a regression cannot quietly reach the network.
"""
from __future__ import annotations

import io

import pytest

from osiris_cli import ollama_bootstrap as ob


def _boot(monkeypatch, tmp_path, *, installed, wanted, autopull=None):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", wanted)
    if autopull is None:
        monkeypatch.delenv("OSIRIS_OLLAMA_AUTOPULL", raising=False)
    else:
        monkeypatch.setenv("OSIRIS_OLLAMA_AUTOPULL", autopull)
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: True)
    monkeypatch.setattr(ob, "installed_models", lambda base, timeout=3.0: installed)
    monkeypatch.setattr(ob, "spawn_puller",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("auto-pulled")))
    monkeypatch.setattr(ob, "subprocess",
                        type("NoSubprocess", (), {
                            "run": staticmethod(lambda *a, **k:
                                                (_ for _ in ()).throw(AssertionError("ran a process"))),
                            "Popen": staticmethod(lambda *a, **k:
                                                  (_ for _ in ()).throw(AssertionError("spawned"))),
                        }))
    return ob.ensure_ollama("http://127.0.0.1:11434")


def test_missing_configuration_does_not_acquire(monkeypatch, tmp_path):
    notes = _boot(monkeypatch, tmp_path, installed=["llama3.2:3b"],
                  wanted="llama3.2:3b,qwen3:8b")
    assert "1/2 models installed" in notes[0]
    assert "model acquisition disabled" in notes[1]
    assert "qwen3:8b" in notes[1]


def test_autopull_one_does_not_enable_downloads(monkeypatch, tmp_path):
    notes = _boot(monkeypatch, tmp_path, installed=["llama3.2:3b"],
                  wanted="llama3.2:3b,qwen3:8b", autopull="1")
    assert "model acquisition disabled" in notes[1]


def test_malformed_autopull_value_is_not_a_grant(monkeypatch, tmp_path):
    notes = _boot(monkeypatch, tmp_path, installed=["llama3.2:3b"],
                  wanted="llama3.2:3b,gemma3:1b", autopull="maybe")
    assert "model acquisition disabled" in notes[1]


def test_malformed_model_list_denies_everything(monkeypatch):
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", " , ")
    assert ob.desired_models() == []
    assert ob.acquisition_denial(["llama3.2:3b"]) is not None


def test_ollama_unavailable_does_not_acquire(monkeypatch, tmp_path):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_OLLAMA_AUTOSTART", "0")
    monkeypatch.setattr(ob, "reachable", lambda base, timeout=1.5: False)
    monkeypatch.setattr(ob, "spawn_puller",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("auto-pulled")))
    notes = ob.ensure_ollama("http://127.0.0.1:11434")
    assert "not running" in notes[0]


def test_spawn_puller_requires_explicit_authorization(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setattr(ob, "_detached",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawned")))
    with pytest.raises(ob.ModelAcquisitionDenied):
        ob.spawn_puller(["gemma3:1b"])


def test_pull_all_requires_explicit_authorization(monkeypatch):
    monkeypatch.delenv("OSIRIS_OLLAMA_MODELS", raising=False)
    monkeypatch.setattr(ob.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran ollama pull")))
    with pytest.raises(ob.ModelAcquisitionDenied):
        ob._pull_all(["gemma3:1b"])


def test_pull_all_rejects_models_outside_allowlist(monkeypatch):
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", "llama3.2:3b")
    monkeypatch.setattr(ob.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran ollama pull")))
    with pytest.raises(ob.ModelAcquisitionDenied) as exc:
        ob._pull_all(["gemma3:1b"], authorization=ob.AUTHORIZATION_TOKEN)
    assert "outside OSIRIS_OLLAMA_MODELS" in str(exc.value)


def test_cli_denies_without_authorize_flag(monkeypatch, capsys):
    monkeypatch.setattr(ob, "_pull_all",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("pulled")))
    assert ob._pull_cli(["gemma3:1b"]) == 2
    err = capsys.readouterr().err
    assert "denied" in err and "--authorize-download" in err


def test_cli_denies_non_tty_without_yes(monkeypatch):
    monkeypatch.delenv("OSIRIS_OLLAMA_MODELS", raising=False)
    monkeypatch.setattr(ob, "plan_pull", lambda models, mem, disk: (list(models), []))
    monkeypatch.setattr(ob.sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(ob, "_pull_all",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("pulled")))
    assert ob._pull_cli(["--authorize-download", "gemma3:1b"]) == 2


def test_cli_authorized_path_passes_token(monkeypatch):
    monkeypatch.delenv("OSIRIS_OLLAMA_MODELS", raising=False)
    monkeypatch.setattr(ob, "plan_pull", lambda models, mem, disk: (list(models), []))
    seen = {}

    def fake_pull(models, *, authorization=None):
        seen["models"] = list(models)
        seen["authorization"] = authorization
        return 0
    monkeypatch.setattr(ob, "_pull_all", fake_pull)
    assert ob._pull_cli(["--authorize-download", "--yes", "gemma3:1b"]) == 0
    assert seen == {"models": ["gemma3:1b"], "authorization": ob.AUTHORIZATION_TOKEN}


def test_cli_refuses_allowlist_violation(monkeypatch, capsys):
    monkeypatch.setenv("OSIRIS_OLLAMA_MODELS", "llama3.2:3b")
    monkeypatch.setattr(ob, "plan_pull", lambda models, mem, disk: (list(models), []))
    monkeypatch.setattr(ob, "_pull_all",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("pulled")))
    assert ob._pull_cli(["--authorize-download", "--yes", "gemma3:1b"]) == 2
    assert "outside OSIRIS_OLLAMA_MODELS" in capsys.readouterr().err


def test_cli_denial_never_touches_process_or_network(monkeypatch):
    def deny(*a, **k):
        raise AssertionError("acquisition attempt")
    monkeypatch.setattr(ob.subprocess, "run", deny)
    monkeypatch.setattr(ob.subprocess, "Popen", deny)
    monkeypatch.setattr(ob.urllib.request, "urlopen", deny)
    assert ob._pull_cli(["gemma3:1b"]) == 2


def test_legacy_client_pull_model_fails_closed(monkeypatch):
    import osiris_ollama

    client = osiris_ollama.OllamaClient(host="http://127.0.0.1:9")
    monkeypatch.setattr(client, "_request",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("requested")))
    assert client.pull_model("gemma3:1b") is False
