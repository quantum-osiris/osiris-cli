"""S118 P0-07: explicit input states, and pasted text never runs commands or confirms writes.

Observed defects:

1. A multi-line paste into an `/experiment` field had its tail drained into the REPL's type-ahead capture. The
   field waited for a paste end that never came; Ctrl-C cancelled the form, and the tail went to the
   conversation. `test_a_multiline_paste_into_an_experiment_field_*` reproduces this on a real pseudo-terminal.
2. Multi-line command sequences were routed to conversational inference.
3. A single-line paste of `/apply`, or a menu key mapped to it, could run a typed-only write.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import select
import sys
import time
from pathlib import Path

import pytest

from osiris_cli import command_registry as cr
from osiris_cli import input_states as ist
from osiris_cli import osiris_repl

try:
    import osiris_termux_console as otc
except Exception:  # pragma: no cover
    otc = None

REPO = Path(__file__).resolve().parents[1]
needs_console = pytest.mark.skipif(otc is None, reason="console not importable")


@pytest.mark.parametrize("text, state", [
    ("", ist.EMPTY), ("  \n ", ist.EMPTY), ("3", ist.MENU_KEY), ("J", ist.MENU_KEY),
    ("/check system", ist.SINGLE_COMMAND), ("/status\n/check git", ist.COMMAND_SEQUENCE),
    ("/status\nwhat does this mean?", ist.CONVERSATION), ("hello there", ist.CONVERSATION),
    ("/nonexistent thing", ist.CONVERSATION), (" /status", ist.SINGLE_COMMAND),
])
def test_classify(text, state):
    assert ist.classify(text).state == state


def test_only_typed_input_authorizes_a_typed_only_command():
    apply_spec = cr.BY_NAME["/apply"]
    assert ist.authorizes(apply_spec, transport="typed", via_menu_key=False) == (True, "")
    for transport in ("bracketed_paste", "unknown"):
        assert ist.authorizes(apply_spec, transport=transport, via_menu_key=False)[0] is False
    assert ist.authorizes(apply_spec, transport="typed", via_menu_key=True)[0] is False
    assert ist.authorizes(cr.BY_NAME["/status"], transport="bracketed_paste", via_menu_key=True) == (True, "")


@pytest.fixture
def repl(tmp_path, monkeypatch):
    if otc is None:
        pytest.skip("console not importable")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / ".osiris"))
    monkeypatch.chdir(tmp_path)
    seen = {"conversation": [], "applied": 0, "ran": []}
    monkeypatch.setattr(osiris_repl, "handle_livlm_prompt", lambda _s, t: seen["conversation"].append(str(t)))
    monkeypatch.setattr(otc, "_apply_pending_write", lambda: seen.__setitem__("applied", seen["applied"] + 1))
    monkeypatch.setattr(otc, "_pending_write", dict(otc._pending_write, path="osiris_cli/x.py"))
    monkeypatch.setattr(otc, "_pending_suggestions", {})
    monkeypatch.setattr(otc, "_last_input", {"pasted": False})
    from osiris_cli import code_agent
    monkeypatch.setattr(code_agent, "after_console_apply", lambda: None)
    return seen


def run(line: str) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        osiris_repl.dispatch_command(osiris_repl.OsirisReplState(), line)
    return buf.getvalue()


def test_a_command_sequence_runs_nothing_and_reaches_no_model(repl):
    out = run("/status\n/check git\n/apply")
    assert "3 commands in one input -- none was run" in out
    assert repl["conversation"] == [] and repl["applied"] == 0
    assert otc._pending_suggestions == {"1": "/status", "2": "/check git"}     # read-only lines only
    assert "/apply  -- WORKSPACE_WRITE: type it yourself" in out


def test_a_pasted_command_sequence_is_still_not_conversation(repl):
    otc._last_input["pasted"] = True
    run("/check system\n/check evidence")
    assert repl["conversation"] == [] and otc._pending_suggestions == {"1": "/check system", "2": "/check evidence"}


def test_a_pasted_apply_does_not_write(repl):
    otc._last_input["pasted"] = True
    out = run("/apply")
    assert repl["applied"] == 0 and "/apply was pasted; it runs only when typed" in out


def test_a_menu_key_never_runs_apply(repl):
    otc._pending_suggestions.update({"1": "/apply"})
    out = run("1")
    assert repl["applied"] == 0 and "runs only when typed in full, never from a menu key" in out


def test_a_typed_apply_still_writes(repl):
    run("/apply")
    assert repl["applied"] == 1


def test_a_multiline_paste_that_is_prose_is_still_conversation(repl):
    otc._last_input["pasted"] = True
    from osiris_cli.living import Held
    osiris_repl.dispatch_command(osiris_repl.OsirisReplState(), Held("/apply was run yesterday\nand it failed", pasted=True))
    assert repl["applied"] == 0 and len(repl["conversation"]) == 1


def test_the_inline_reader_records_a_bracketed_paste():
    pt = pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from osiris_cli import tui_inline
    if not tui_inline.HAS_PROMPT_TOOLKIT:
        pytest.skip("prompt_toolkit unavailable to tui_inline")
    assert pt is not None
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        viewport = tui_inline.InlineViewport(state=osiris_repl.SESSION, living_getter=lambda: None, prompt_text="> ")
        session = viewport._ensure_pt_session()
        viewport._pasted_this_prompt = False
        pipe.send_text("\x1b[200~/apply\x1b[201~\r")
        assert session.prompt("> ") == "/apply"
        assert viewport._pasted_this_prompt is True
        viewport._pasted_this_prompt = False
        pipe.send_text("/apply\r")
        assert session.prompt("> ") == "/apply" and viewport._pasted_this_prompt is False


# ── the observed /experiment failure, on a real pseudo-terminal ──────────────────────────────────────────────

CHILD = r'''
import json, os, sys
sys.path.insert(0, REPO)
os.chdir(WS)
from osiris_cli import osiris_repl as r
held, conversation = [], []
class Living:
    held = []
    def _hold(self, text):
        held.append(text)
r._LIVING = Living()
r.handle_livlm_prompt = lambda _s, t: conversation.append(str(t))
try:
    r.dispatch_capturing(r.OsirisReplState(), "/experiment")
except KeyboardInterrupt:
    held.append("<form interrupted>")
print("\nRESULT " + json.dumps({"held": held, "conversation": conversation}), flush=True)
'''


@pytest.mark.skipif(not hasattr(os, "fork") or sys.platform == "win32", reason="needs a POSIX pseudo-terminal")
def test_a_multiline_paste_into_an_experiment_field_is_refused_and_never_reaches_the_conversation(tmp_path):
    import pty
    env = dict(os.environ, HOME=str(tmp_path), OSIRIS_HOME=str(tmp_path / ".osiris"), OSIRIS_TUI="plain")
    code = CHILD.replace("REPO", repr(str(REPO))).replace("WS", repr(str(tmp_path)))
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - child
        os.execve(sys.executable, [sys.executable, "-c", code], env)
    out = b""

    def pump(until: bytes, seconds: float) -> bool:
        nonlocal out
        end = time.time() + seconds
        while time.time() < end:
            if until in out:
                return True
            ready, _, _ = select.select([fd], [], [], 0.05)
            if ready:
                try:
                    out += os.read(fd, 65536)
                except OSError:
                    return until in out
        return until in out

    def pump_until(done, seconds: float) -> bool:
        end = time.time() + seconds
        while time.time() < end and not done():
            pump(b"\x00never\x00", 0.05)
        return done()

    try:
        assert pump(b"What are you testing?", 60), out.decode("utf-8", "replace")[-800:]
        os.write(fd, b"\x1b[200~Does XY4 beat CPMG?\nline two of the paste\nline three\x1b[201~\n")
        refused = pump(b"This answer takes one line", 10)
        # The operator answers the question once it is asked again. Keys typed before a question
        # appears are type-ahead by design (paused() keeps them out of the answer), so typing "0"
        # on the refusal text alone raced the re-ask on slow CI runners (3.9/3.10, 2026-12-10).
        asked_again = pump_until(lambda: out.count(b"What are you testing?") >= 2, 10)
        time.sleep(0.3)
        os.write(fd, b"0\n")                                  # the operator cancels the form explicitly
        if not pump(b"RESULT", 15):
            os.write(fd, b"\x03")                             # a regression: the field is still waiting
            pump(b"RESULT", 10)
    finally:
        os.waitpid(pid, 0)
        os.close(fd)
    text = out.decode("utf-8", "replace")
    result = json.loads(text[text.index("RESULT ") + 7:].splitlines()[0])
    assert refused and asked_again, text[-1200:]
    assert result == {"held": [], "conversation": []}, result
