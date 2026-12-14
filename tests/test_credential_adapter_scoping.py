"""Credential broker scopes reach the Supabase, Vercel and GitHub adapters without global env."""

import pytest

from osiris_cli import credential_broker as cb
from osiris_cli import editor_store, github_bridge, workspace_store

REF = workspace_store.PROJECT_REF
URL = f"https://{REF}.supabase.co"
FAKE = {
    "GITHUB_TOKEN": "ghp_fake",
    "MISTRAL_API_KEY": "fake-mistral",
    "VERCEL_TOKEN": "fake-vercel",
    "SUPABASE_URL": URL,
    "SUPABASE_ANON_KEY": "fake-anon",
    "OSIRIS_SUPABASE_URL": URL,
    "OSIRIS_SUPABASE_ANON_KEY": "fake-anon",
    "OSIRIS_SUPABASE_SERVICE_KEY": "sb_secret_fake",
}


@pytest.fixture
def broker(tmp_path):
    env = tmp_path / ".env.local"
    env.write_text("\n".join(f"{k}={v}" for k, v in FAKE.items()) + "\n", encoding="utf-8")
    return cb.CredentialBroker(env, receipt_path=tmp_path / "access.jsonl")


def test_supabase_scopes_are_separate(broker):
    anon = broker.child_env("supabase")
    service = broker.child_env("supabase_service")
    assert anon["OSIRIS_SUPABASE_ANON_KEY"] == "fake-anon"
    assert "OSIRIS_SUPABASE_SERVICE_KEY" not in anon
    assert service["OSIRIS_SUPABASE_SERVICE_KEY"] == "sb_secret_fake"
    assert "OSIRIS_SUPABASE_ANON_KEY" not in service
    assert "GITHUB_TOKEN" not in anon and "GITHUB_TOKEN" not in service


def test_workspace_store_uses_only_the_scoped_env(monkeypatch, broker):
    monkeypatch.setenv("OSIRIS_SUPABASE_URL", "https://wrongwrongwrongwr.supabase.co")
    monkeypatch.setenv("OSIRIS_SUPABASE_SERVICE_KEY", "sb_secret_global")
    scoped = broker.child_env("supabase_service")
    assert workspace_store.store_status(env=scoped)["configured"] is True
    store = workspace_store.WorkspaceStore(env=scoped, http=lambda *a: [])
    assert store._key == "sb_secret_fake"
    assert store._base.startswith(URL)


def test_editor_store_uses_only_the_scoped_env(monkeypatch, broker):
    monkeypatch.setenv("OSIRIS_SUPABASE_ANON_KEY", "global-anon")
    scoped = broker.child_env("supabase")
    status = editor_store.target_status(env=scoped)
    assert status["configured"] is True
    editor = editor_store.EditorStore(env=scoped, http=lambda *a: [], verify_session=False)
    assert editor._key == "fake-anon"


def test_an_empty_scoped_env_never_falls_back_to_global(monkeypatch):
    monkeypatch.setenv("OSIRIS_SUPABASE_URL", URL)
    monkeypatch.setenv("OSIRIS_SUPABASE_SERVICE_KEY", "sb_secret_global")
    assert workspace_store.store_status(env={})["configured"] is False
    with pytest.raises(workspace_store.StoreError) as exc:
        workspace_store.WorkspaceStore(env={})
    assert exc.value.code == "NOT_CONFIGURED"
    assert editor_store.target_status(env={})["configured"] is False


def test_github_bridge_child_env_excludes_other_providers(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "global-mistral")
    monkeypatch.setenv("GITHUB_TOKEN", "global-github")
    captured = {}

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        captured["env"] = kwargs["env"]
        return Done()

    monkeypatch.setattr(github_bridge.subprocess, "run", fake_run)
    bridge = github_bridge.GitHubBridge(gh_binary="/bin/true", env={"GITHUB_TOKEN": "scoped-github"})
    bridge.run_gh(["pr", "list"])
    assert captured["env"]["GITHUB_TOKEN"] == "scoped-github"
    assert "MISTRAL_API_KEY" not in captured["env"]
    assert captured["env"]["PATH"] and captured["env"]["HOME"]
    assert captured["env"]["GH_PROMPT_DISABLED"] == "1"


def test_github_bridge_without_a_scoped_env_keeps_legacy_behavior(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "global-github")
    captured = {}

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        captured["env"] = kwargs["env"]
        return Done()

    monkeypatch.setattr(github_bridge.subprocess, "run", fake_run)
    github_bridge.GitHubBridge(gh_binary="/bin/true").run_gh(["pr", "list"])
    assert captured["env"]["GITHUB_TOKEN"] == "global-github"
