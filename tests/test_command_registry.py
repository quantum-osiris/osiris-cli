"""S118 P0-01: one command registry, and every advertised form reaches a handler.

The defect this guards: `/help` advertised `/check [trainer|git|ledger|system|evidence]`, but every `/check …`
line was routed to the console router, which knew only the bare `/check`. So `/check system`,
`/check evidence` and `/check git` printed "Unknown command".
"""
from __future__ import annotations

import contextlib
import inspect
import io
import re
import socket
from pathlib import Path

import pytest

from osiris_cli import command_registry as cr
from osiris_cli import osiris_repl

try:
    import osiris_termux_console as otc
except Exception:  # pragma: no cover - the console is importable on both nodes
    otc = None

REPO = Path(__file__).resolve().parents[1]
ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    """An isolated home and workspace, no network, a fresh OSIRIS, and a recorder on the conversation path."""
    home, ws = tmp_path / "home", tmp_path / "ws"
    home.mkdir()
    ws.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OSIRIS_HOME", str(home / ".osiris"))
    monkeypatch.chdir(ws)

    def refuse(*_a, **_k):
        raise OSError("network disabled in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(osiris_repl, "_LIVING", None)
    if otc is not None:
        # Running read-only commands for real can load the organism model into this module
        # global; a private copy keeps it from outliving the test (test_nclm_memory_bound
        # counts every live Tensor in the process).
        monkeypatch.setattr(otc, "_organism_state", {"model": None, "optimizer": None, "step": 0, "history": []})
    calls: list = []
    monkeypatch.setattr(osiris_repl, "handle_livlm_prompt", lambda _state, text: calls.append(str(text)))
    return calls


def run(line: str) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        osiris_repl.safe_dispatch(osiris_repl.OsirisReplState(), line)
    return ANSI.sub("", buf.getvalue())


@pytest.mark.parametrize("probe", ["trainer", "git", "ledger", "system", "evidence"])
def test_each_advertised_check_form_reaches_its_probe(conversation, probe):
    out = run(f"/check {probe}")
    assert "Unknown command" not in out, out
    assert "$ " in out and "failed:" not in out, out
    assert conversation == []


def test_tap_reaches_its_handler_and_the_pick_is_a_checked_menu_key(conversation, monkeypatch):
    """/tap was declared a console command but handled only in the console's own loop: the REPL said
    "Unknown command: '/tap' ... Did you mean /tap". The tapped entry is dispatched as a typed key."""
    if otc is None:
        pytest.skip("console not importable")
    monkeypatch.setattr(otc, "_tap", lambda redraw=True: "9")
    monkeypatch.setattr(otc, "_pending_suggestions", {})
    out = run("/tap")
    assert "Unknown command" not in out and "9  (tapped)" in out and "No menu item 9" in out
    assert conversation == []


def test_bare_check_still_runs_the_integrity_check(conversation, monkeypatch):
    if otc is None:
        pytest.skip("console not importable")
    seen = []
    monkeypatch.setattr(otc, "_check", lambda: seen.append("integrity"))
    run("/check")
    assert seen == ["integrity"]


def test_the_console_router_accepts_the_same_forms(conversation, capsys):
    if otc is None:
        pytest.skip("console not importable")
    for line in ("/check git", "/check system ledger"):
        assert otc.run_command(line) is True
    out = capsys.readouterr().out
    assert "Unknown command" not in out and "$ git" in out and "$ system" in out and "$ ledger" in out


def test_every_read_only_form_reaches_a_handler(conversation):
    """Read-only commands are safe to run for real: every bare form and declared subcommand."""
    unknown, leaked = [], []
    for spec in cr.SPECS:
        if spec.risk != "READ_ONLY" or spec.args == "required":
            continue
        for line in [spec.name, *(f"{spec.name} {sub}" for sub in spec.subcommands if spec.name != "/trio")]:
            before = len(conversation)
            out = run(line)
            if "Unknown command" in out:
                unknown.append(line)
            if len(conversation) != before:
                leaked.append(line)
    assert unknown == [] and leaked == [], (unknown, leaked)


def _quoted(src: str) -> set:
    """Command spellings a handler compares against: "/x", "/x sub" prefixes, and bare words."""
    return set(re.findall(r'"(/[a-z][a-z0-9-]*|[a-z][a-z0-9-]*|\?)[ "]', src))


def test_every_spec_names_a_real_handler():
    repl_src = inspect.getsource(osiris_repl.dispatch_command)
    console_src = inspect.getsource(otc.run_command) + " ".join(f'"{k}"' for k in otc.LAB_COMMANDS) if otc else ""
    missing = []
    for spec in cr.SPECS:
        spellings = {spec.name, *spec.aliases}
        if spec.repl_branch or spec.route in ("repl", "session"):
            if not spellings & _quoted(repl_src):
                missing.append(("repl", spec.name))
        if spec.route in ("console", "console_late") and otc is not None:
            # The REPL's console step handles some of these itself (/apply, /discard, /nclm, /tap).
            if not spellings & (_quoted(console_src) | _quoted(repl_src)):
                missing.append(("console", spec.name))
    assert missing == []


def test_every_command_the_dispatcher_handles_is_declared():
    src = inspect.getsource(osiris_repl.dispatch_command)
    handled = set(re.findall(r'cmd (?:==|in) \(?"(/[a-z0-9_-]+)"', src))
    handled |= {w for t in re.findall(r'cmd in \(([^)]*)\)', src) for w in re.findall(r'"(/[a-z0-9_-]+)"', t)}
    assert sorted(c for c in handled if cr.lookup(c) is None) == []


def test_every_command_mentioned_anywhere_resolves(conversation):
    texts = [cr.render_help()]
    if otc is not None:
        texts.append(" ".join(" ".join(items) for _title, items in otc.HELP_SECTIONS))
        texts.append(" ".join(c for c in otc.IMMEDIATE_COMMANDS if c.startswith("/")))
        texts.append(" ".join(c.split()[0] for c in otc.READ_ONLY_COMMANDS))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        osiris_repl.execute_architecture("")
    texts.append(ANSI.sub("", buf.getvalue()))
    mentioned = {m for t in texts for m in re.findall(r"(?<![\w/.~-])(/[a-z][a-z0-9-]*)\b", t)}
    not_commands = {"/data", "/sdcard", "/home", "/tmp"} - {"/home"}   # /home is a command; paths are not
    unresolved = sorted(m for m in mentioned - not_commands if cr.lookup(m) is None)
    assert unresolved == []


def test_architecture_only_commands_are_now_in_help():
    help_text = cr.render_help()
    for name in ("/candidates", "/clusters", "/codebase", "/intent", "/models", "/propose", "/provenance",
                 "/provision", "/quarantine", "/readiness", "/repo", "/route"):
        assert f"    {name}" in help_text, name


def test_help_lists_every_form_with_its_risk(conversation):
    out = run("/help")
    for spec in cr.SPECS:
        for usage, _summary in spec.forms:
            assert usage in out, usage
    assert "/check system" in out and "[READ_ONLY]" in out and "[WORKSPACE_WRITE, typed_only]" in out


@pytest.mark.parametrize("line", ["/definitely-not-a-command", "/checkk system", "/chek"])
def test_unknown_commands_still_fail_closed(conversation, line):
    out = run(line)
    assert "Unknown command" in out
    assert conversation == []


def test_required_arguments_are_checked_before_any_handler(conversation, monkeypatch):
    routed = []
    if otc is not None:
        monkeypatch.setattr(otc, "run_command", lambda line: routed.append(line) or True)
    for name, example in cr.needs_argument().items():
        out = run(name)
        assert f"{name} needs more words" in out and example in out, out
    assert routed == [] and conversation == []


def test_derived_sets_follow_the_registry():
    assert osiris_repl.CONSOLE_COMMANDS == set(cr.names(route=["console"]))
    assert "/check" not in osiris_repl.CONSOLE_COMMANDS and "/check" in osiris_repl.REPL_COMMANDS
    assert osiris_repl.READ_ONLY_COMMANDS == set(cr.names(risk=["READ_ONLY"]))
    assert osiris_repl.NEEDS_ARGUMENT == cr.needs_argument()


def test_consequential_commands_are_never_offered_as_read_only():
    for spec in cr.SPECS:
        if spec.risk in ("WORKSPACE_WRITE", "EXTERNAL_WRITE", "SOFTWARE_UPDATE", "NETWORK", "SUBPROCESS"):
            assert spec.name not in osiris_repl.READ_ONLY_COMMANDS, spec.name
    assert cr.BY_NAME["/apply"].auth == "typed_only" and cr.BY_NAME["/apply"].risk == "WORKSPACE_WRITE"


def test_commands_doc_is_generated_from_the_registry():
    doc = (REPO / "docs" / "architecture" / "COMMANDS.md").read_text(encoding="utf-8")
    assert doc == cr.render_markdown(), "regenerate: python -m osiris_cli.command_registry --markdown"


@pytest.mark.parametrize("width", [76, 80, 100])
def test_help_fits_the_node_alpha_termux_viewport(width):
    assert max(len(line) for line in cr.render_help(width).splitlines()) <= width
