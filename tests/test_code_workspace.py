"""P0-02: a /code agent is confined to one verified repository and never searches the home directory.

The observed failure: /code was started in the home directory, its confinement root was the
current directory, and it searched archived repositories under _osiris_attic.
"""
import os
import subprocess

import pytest

from osiris_cli import code_agent, code_task, code_workspace
from osiris_cli.code_agent import CodeAgent
from osiris_cli.code_workspace import WorkspaceError, confine, relative_parts, select_workspace


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   cwd=root, check=True, capture_output=True)


def make_repo(path, files):
    path.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_text(text)
    git(path, "init", "-q")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home directory holding a live repository and an archived copy of one, like Node Beta's."""
    h = tmp_path / "home"
    make_repo(h / "src" / "proj", {"pkg/core.py": "NEEDLE = 1\n", "attic/old.py": "NEEDLE = 2\n",
                                   "archive/v0/ui.py": "NEEDLE = 3\n", "tests/test_core.py": "NEEDLE = 4\n"})
    make_repo(h / "_osiris_attic" / "2026-11-30" / "proj", {"pkg/core.py": "NEEDLE = 5\n"})
    (h / "notes.txt").write_text("NEEDLE in home\n")
    monkeypatch.setenv("HOME", str(h))
    return h


# ── selecting a workspace ─────────────────────────────────────────────────────

def test_home_directory_is_never_a_workspace(home, monkeypatch):
    with pytest.raises(WorkspaceError, match="not inside a git repository|home directory"):
        select_workspace(cwd=str(home), home=str(home))
    git_home = home  # even when the home directory is itself a git repository (dotfiles)
    git(git_home, "init", "-q")
    with pytest.raises(WorkspaceError, match="is the home directory"):
        select_workspace(cwd=str(git_home), home=str(home))
    with pytest.raises(WorkspaceError, match="is the home directory"):
        select_workspace(str(home), home=str(home))


def test_a_directory_containing_home_or_the_filesystem_root_is_refused(home):
    with pytest.raises(WorkspaceError, match="contains the home directory"):
        select_workspace(str(home.parent), home=str(home))
    with pytest.raises(WorkspaceError, match="filesystem root"):
        select_workspace(os.sep, home=str(home))


def test_outside_a_repository_the_agent_abstains(tmp_path, home):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(WorkspaceError, match="not inside a git repository"):
        select_workspace(cwd=str(plain), home=str(home))
    with pytest.raises(WorkspaceError, match="not inside a git repository"):
        select_workspace(str(plain), home=str(home), require_git=True)


def test_an_archived_repository_is_refused_even_though_it_is_a_git_repo(home):
    with pytest.raises(WorkspaceError, match="archive directory"):
        select_workspace(cwd=str(home / "_osiris_attic" / "2026-11-30" / "proj"), home=str(home))


def test_a_repository_workspace_records_identity_and_base_commit(home):
    repo = home / "src" / "proj"
    ws = select_workspace(cwd=str(repo / "pkg"), home=str(home))
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True,
                          check=True).stdout.strip()
    assert ws.root == os.path.realpath(repo / "pkg")          # a subdirectory narrows, never widens
    assert ws.repo_root == os.path.realpath(repo) and ws.base_commit == head
    assert ws.selected == "derived" and ws.identity()["base_commit"] == head
    assert ws.head_moved() is None
    (repo / "pkg" / "new.py").write_text("X = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "moved")
    assert "HEAD moved" in ws.head_moved()


# ── tool paths ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, why", [
    ("/etc/passwd", "repository-relative"),
    ("~/.bashrc", "repository-relative"),
    ("C:/x", "repository-relative"),
    ("pkg\\core.py", "backslashes"),
    ("..", "contains '..'"),
    ("pkg/../pkg/core.py", "contains '..'"),
    ("attic/old.py", "archive directory"),
    ("archive/v0/ui.py", "archive directory"),
    ("_osiris_attic/x.py", "archive directory"),
    (".env", "credential"),
    ("config/api_token.json", "credential"),
])
def test_tool_paths_must_be_repository_relative_and_clean(raw, why):
    with pytest.raises(WorkspaceError, match=why):
        relative_parts(raw)


def test_symlinks_cannot_lead_out_or_into_an_archive(home, tmp_path):
    repo = home / "src" / "proj"
    outside = tmp_path / "outside.txt"
    outside.write_text("secret-ish\n")
    (repo / "out").symlink_to(outside)
    (repo / "back").symlink_to(repo / "attic")
    with pytest.raises(WorkspaceError, match="outside the working directory"):
        confine(str(repo), "out")
    with pytest.raises(WorkspaceError, match="archive directory"):
        confine(str(repo), "back/old.py")
    assert confine(str(repo), "pkg/core.py") == os.path.realpath(repo / "pkg" / "core.py")
    assert confine(str(repo), ".") == os.path.realpath(repo)


# ── the agent ─────────────────────────────────────────────────────────────────

def call(name, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


def scripted(*turns):
    it = iter(list(turns) + [{"content": "done"}])
    return lambda messages, tools, model: next(it)


def test_agent_started_in_home_refuses_before_any_tool_runs(home, monkeypatch):
    monkeypatch.chdir(home)
    with pytest.raises(WorkspaceError):
        CodeAgent(chat=scripted(call("grep_code", pattern="NEEDLE")), out=lambda s: None)


def test_agent_never_lists_reads_or_searches_archives(home, monkeypatch):
    repo = home / "src" / "proj"
    monkeypatch.chdir(repo)
    agent = CodeAgent(out=lambda s: None, chat=scripted(
        call("grep_code", pattern="NEEDLE"),
        call("list_dir", path=".", recursive=True),
        call("read_file", path="attic/old.py"),
        call("read_file", path=str(repo / "pkg" / "core.py")),
        call("read_file", path="../../notes.txt"),
    ))
    agent.run("find NEEDLE")
    grep, listing, attic, absolute, climb = agent.decisions
    hits = agent.call("grep_code", {"pattern": "NEEDLE"})
    assert "pkg/core.py:1:NEEDLE = 1" in hits and "tests/test_core.py" in hits
    assert "attic" not in hits and "archive" not in hits and "home" not in hits
    listed = agent.call("list_dir", {"path": ".", "recursive": True})
    assert "pkg/core.py" in listed and "attic" not in listed and "archive" not in listed
    assert attic["decision"] == "DENIED" and "archive directory" in attic["reason"]
    assert absolute["decision"] == "DENIED" and "repository-relative" in absolute["reason"]
    assert climb["decision"] == "DENIED" and "'..'" in climb["reason"]


def test_repl_code_command_abstains_outside_a_repository(home, monkeypatch, capsys):
    monkeypatch.chdir(home)
    monkeypatch.setattr(code_agent.CodeAgent, "_ollama_chat",
                        lambda *a, **k: pytest.fail("no model call may happen without a workspace"))
    monkeypatch.setattr("osiris_cli.pqc_enclave.load_or_onboard",
                        lambda *a, **k: pytest.fail("no key prompt may happen without a workspace"))
    result = code_agent.run_code_command(object(), "fix everything")
    assert result.status == "ERROR" and "no workspace" in result.error
    assert "not started" in capsys.readouterr().out


def test_code_task_cli_abstains_outside_a_repository(home, monkeypatch, capsys):
    monkeypatch.chdir(home)
    rc = code_task.main(["fix everything", "--runs-dir", str(home.parent / "runs")])
    assert rc == 2 and "not started" in capsys.readouterr().err


def test_code_task_cli_requires_git_for_an_explicit_root(tmp_path, home, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    rc = code_task.main(["fix", "--root", str(plain), "--runs-dir", str(tmp_path / "runs")])
    assert rc == 2 and "not inside a git repository" in capsys.readouterr().err


def test_archive_names_cover_the_observed_layout():
    for name in ("_osiris_attic", "attic", "archive"):
        assert code_workspace.is_archive_name(name)
    assert not code_workspace.is_archive_name("osiris_cli")
