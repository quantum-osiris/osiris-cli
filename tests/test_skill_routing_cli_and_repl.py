"""CLI wiring (osiris providers env / skills list|route / deploy vercel) and the routed /skill path in
the REPL, end to end and offline: model calls go to a loopback server, discovery is real or injected."""

import json
from pathlib import Path
from typing import Dict, Iterator, List, Optional

import pytest

from osiris_cli import models_cli, osiris_repl, tui_inline
from osiris_cli import skill_router as sr
from osiris_cli.living import Osiris
from osiris_cli.probes import verify_chain
from osiris_cli.providers import policy_router as pr
from osiris_cli.providers.base import FinishReason, ProviderStreamChunk
from osiris_cli.providers.unified import UnifiedClient

from tests.fake_llm_server import FakeLLMServer
from tests.test_tui_fallback import _FakeCore, _write_valid_skill
from tests.test_vercel_deploy import PREVIEW, _tool_call, make_project

CLEAN = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "MISTRAL_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY",
         "OSIRIS_LOCAL_BASE_URL", "OSIRIS_GEMMA_ENDPOINT", "OSIRIS_NO_CLOUD", "OSIRIS_LOCAL_ONLY",
         "OSIRIS_GEMINI_MODEL", "OSIRIS_MISTRAL_MODEL", "OSIRIS_QWEN_MODEL", "OSIRIS_LOCAL_MODEL")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in CLEAN:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")          # nothing listens: no local Ollama
    sr.clear_cache()
    yield
    sr.clear_cache()


def run_cli(capsys, *argv):
    code = models_cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


# ── CLI ──
def test_providers_env_lists_names_never_values(capsys, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "SECRET-dashscope")
    code, rep = run_cli(capsys, "providers", "env", "--json")
    assert code == 0 and rep["providers"]["qwen"]["configured"] and "SECRET" not in json.dumps(rep)


def test_skills_list_covers_every_installed_skill(capsys, monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parent.parent)
    code, rows = run_cli(capsys, "skills", "list", "--json")
    by = {r["skill"]: r for r in rows}
    assert code == 0 and by["deploy-to-vercel"]["tier"] == "frontier" and by["deploy-to-vercel"]["installed"]
    assert by["osiris-preflight-check"]["cloud_by_default"] is False


def test_skills_route_flags(capsys, monkeypatch):
    monkeypatch.setattr(pr, "discover", lambda env: pr.Discovery(models=[
        pr.ModelRecord("ollama", "qwen2.5:7b", "qwen", "local", size_bytes=1)]))
    code, d = run_cli(capsys, "skills", "route", "deploy-to-vercel", "--local-only", "--json")
    assert code == 0 and d["selected"] == {"provider": "ollama", "model": "qwen2.5:7b", "placement": "local"}
    assert d["constraints"]["local_only_source"] == "--local-only" and sr.verify(d)
    code, d = run_cli(capsys, "skills", "route", "deep-research", "--provider", "gemini", "--local-only", "--json")
    assert code == 3 and d["status"] == "REFUSED"


def test_deploy_vercel_end_to_end_dry_run(capsys, tmp_path, monkeypatch):
    make_project(tmp_path / "site")
    monkeypatch.chdir(tmp_path)
    with FakeLLMServer(replies=[_tool_call("inspect_project", {}), _tool_call("submit_deploy_plan", PREVIEW, "c2")]) as srv:
        monkeypatch.setenv("OSIRIS_LOCAL_BASE_URL", srv.base + "/v1")
        code, out = run_cli(capsys, "deploy", "vercel", "--project-dir", "site", "--provider", "local",
                            "--task", "Deploy a preview", "--json")
    assert code == 0 and out["status"] == "DRY_RUN"
    assert out["planned_by"] == {"provider": "local", "model": "fake-model", "placement": "local"}
    assert out["commands"] == [["vercel", "pull", "--yes", "--environment=preview"], ["vercel", "build"],
                               ["vercel", "deploy", "--prebuilt"]]
    assert all(r["decision"] == "DRY_RUN" for r in out["results"]) and sr.verify(out["route_decision"])
    assert out["route_decision"]["left_device"] is False and len(out["plan_sha256"]) == 64


def test_deploy_vercel_refuses_production_without_prod(capsys, tmp_path, monkeypatch):
    make_project(tmp_path / "site")
    monkeypatch.chdir(tmp_path)
    plan = dict(PREVIEW, target="production")
    with FakeLLMServer(replies=[_tool_call("submit_deploy_plan", plan)]) as srv:
        monkeypatch.setenv("OSIRIS_LOCAL_BASE_URL", srv.base + "/v1")
        code, out = run_cli(capsys, "deploy", "vercel", "--project-dir", "site", "--provider", "local", "--json")
    assert code == 3 and out["status"] == "REFUSED" and "a production deployment needs --prod" in out["errors"]
    assert "results" not in out                                         # nothing was run, not even a dry run


def test_deploy_vercel_refuses_a_directory_outside_the_workspace(capsys, tmp_path, monkeypatch):
    (tmp_path / "ws").mkdir()
    monkeypatch.chdir(tmp_path / "ws")
    code, out = run_cli(capsys, "deploy", "vercel", "--project-dir", str(tmp_path), "--json")
    assert code == 3 and out["status"] == "REFUSED"


def test_osiris_entrypoint_routes_skills_and_deploy_to_models_cli(monkeypatch):
    seen = []
    monkeypatch.setattr(models_cli, "main", lambda argv: seen.append(argv) or 0)
    for argv in (["skills", "list"], ["deploy", "vercel"]):
        with pytest.raises(SystemExit):
            osiris_repl.main(argv)
    assert seen == [["skills", "list"], ["deploy", "vercel"]]


# ── REPL /skill ──
class _RecordingMentor:
    def __init__(self) -> None:
        self.models: List[Optional[str]] = []

    def model(self) -> Optional[str]:
        return "mentor-default:1b"

    def set_model(self, name: Optional[str]) -> None:
        pass

    def stream(self, messages: List[Dict[str, str]], model: Optional[str] = None) -> Iterator[str]:
        self.models.append(model)
        yield "Checked from notes.txt."


class _StreamingProvider:
    def __init__(self) -> None:
        self.requests = []

    def stream(self, request):
        self.requests.append(request)
        yield ProviderStreamChunk("Cloud answer grounded in notes.txt.", False, 0, request.request_id)
        yield ProviderStreamChunk("", True, 1, request.request_id, FinishReason.STOP)


def _setup(tmp_path, skill="deep-research"):
    ws, home = tmp_path / "repo", tmp_path / "home"
    ws.mkdir()
    home.mkdir()
    (ws / "notes.txt").write_text("Deterministic evidence file.\n", encoding="utf-8")
    _write_valid_skill(ws, skill, "Use when testing routed skill execution end to end.", "# Routed\nCite verified files only.")
    state = osiris_repl.OsirisReplState()
    state.exec_gate = "STRICT"
    mentor = _RecordingMentor()
    living = Osiris(core=_FakeCore(), mentor=mentor, home=str(tmp_path / "osiris_home" / "living"),
                    out=lambda s: None, background=False, tty=False)
    return ws, home, state, mentor, living


def _rows(living):
    return [json.loads(ln) for ln in Path(living.log_path).read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_frontier_skill_streams_from_the_routed_cloud_model_and_records_the_route(tmp_path):
    ws, home, state, mentor, living = _setup(tmp_path)
    provider = _StreamingProvider()
    discovery = pr.Discovery(models=[pr.ModelRecord("mistral", "mistral-large-latest", "mistral", "cloud"),
                                     pr.ModelRecord("ollama", "qwen2.5:7b", "qwen", "local", size_bytes=1)])
    res = tui_inline.execute_skill_command("deep-research summarize notes.txt", state=state, living=living,
                                           workspace_root=ws, home_dir=home, confirm_fn=lambda _: True,
                                           out=lambda s: None, discovery=discovery,
                                           client=UnifiedClient(lambda name, model: provider))
    assert res.status == "SUCCESS" and mentor.models == [] and len(provider.requests) == 1
    assert res.route["answered_by"] == {"provider": "mistral", "model": "mistral-large-latest", "placement": "cloud"}
    assert res.route["left_device"] is True and res.route["fallbacks"][0]["provider"] == "ollama"
    row = _rows(living)[0]
    assert row["voice"] == "mentor:mistral:mistral-large-latest" and row["route"]["decision_sha256"] == res.route["decision_sha256"]
    assert row["distill_eligible"] is False and verify_chain(living.log_path)["intact"] is True


def test_local_route_runs_on_the_mentor_with_the_routed_model(tmp_path):
    ws, home, state, mentor, living = _setup(tmp_path, "osiris-preflight-check")
    discovery = pr.Discovery(models=[pr.ModelRecord("ollama", "gemma3:1b", "gemma", "local", size_bytes=1),
                                     pr.ModelRecord("mistral", "mistral-large-latest", "mistral", "cloud")])
    res = tui_inline.execute_skill_command("osiris-preflight-check check notes.txt", state=state, living=living,
                                           workspace_root=ws, home_dir=home, confirm_fn=lambda _: True,
                                           out=lambda s: None, discovery=discovery)
    assert res.status == "SUCCESS" and mentor.models == ["gemma3:1b"] and res.route["left_device"] is False
    assert _rows(living)[0]["voice"] == "mentor:gemma3:1b"


def test_flags_are_parsed_and_a_cloud_provider_under_local_only_is_blocked(tmp_path):
    ws, home, state, mentor, living = _setup(tmp_path)
    res = tui_inline.execute_skill_command("deep-research --provider gemini --local-only summarize notes.txt",
                                           state=state, living=living, workspace_root=ws, home_dir=home,
                                           confirm_fn=lambda _: True, out=lambda s: None, discovery=pr.Discovery())
    assert res.status == "BLOCKED" and "gemini runs off-device" in res.detail and mentor.models == []
    assert not Path(living.log_path).exists()


def test_split_skill_route_flags_keeps_the_task_text():
    opts, task = tui_inline.split_skill_route_flags("--provider=qwen --model qwen-max --local-only  explain  x --model y")
    assert opts == {"provider": "qwen", "model": "qwen-max", "local_only": True} and task == "explain  x --model y"
