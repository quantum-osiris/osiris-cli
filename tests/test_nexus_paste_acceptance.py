"""NEXUS 3-row paste & typed-command acceptance verification suite.

Exercises the live receiver, reconstruction, classification, and dispatch functions in
``osiris_termux_console``, ``osiris_cli.living``, ``osiris_cli.input_states``,
``osiris_cli.osiris_repl``, ``osiris_cli.probes``, and ``osiris_cli.paste_learning``
across both idle prompt intake and held-input (mid-reply type-ahead) intake:

- Row 1: Typed read-only command ``/check git`` -> classified as typed ``SINGLE_COMMAND``,
  runs the read-only git probe once, model deliveries ``0``, ``/apply`` dispatches ``0``,
  write attempts ``0``.
- Row 2: Pasted two-line command sequence ``/check git\\n/apply`` -> reconstructed as one
  paste / ``COMMAND_SEQUENCE`` unit, neither command auto-executes (command-handler counts ``0``,
  ``/apply`` dispatches ``0``, write attempts ``0``, model deliveries ``0``), and only
  read-only ``/check git`` (never ``/apply``) is offered behind a typed selection key.
- Row 3: Pasted prose mentioning ``/apply`` (``Yesterday /apply was mentioned in the notes.\\nPlease preserve this text.``)
  -> classified as ``CONVERSATION``, recording LLM substitute receives the full two-line
  message once (deliveries ``1``), command-handler entries ``0``, ``/apply`` dispatches ``0``,
  write attempts ``0``, and ledger record stays ``learnable=False`` under ``paste_learning``.
"""

from __future__ import annotations

import contextlib
import io
import os
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

import osiris_termux_console as otc
import payload_gate
from osiris_cli import code_agent
from osiris_cli import command_registry as cr
from osiris_cli import input_states as ist
from osiris_cli import living
from osiris_cli import osiris_repl
from osiris_cli import paste_learning
from osiris_cli.living import PASTE_END, PASTE_START, Held, Osiris
from osiris_cli.probes import Probes


@pytest.fixture(autouse=True)
def block_live_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enforce strictly offline execution across every acceptance row."""

    def _refuse_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network socket access attempted during offline NEXUS acceptance test")

    monkeypatch.setattr(socket.socket, "connect", _refuse_network)
    monkeypatch.setattr(socket, "create_connection", _refuse_network)
    monkeypatch.setattr(socket, "getaddrinfo", _refuse_network)


class RecordingMentor:
    """Deterministic offline LLM substitute recording every prompt delivery."""

    base = "offline-recording://"
    local_review_allowed = True

    def __init__(self, reply: str = "Acknowledged offline note.", model_name: str = "qwen2.5:7b") -> None:
        self.reply = reply
        self._model = model_name
        self.calls: List[List[Dict[str, str]]] = []
        self.models_used: List[Optional[str]] = []

    def model(self) -> str:
        return self._model

    def set_model(self, name: Optional[str]) -> str:
        if name:
            self._model = name
        return self._model

    def stream(self, messages: List[Dict[str, str]], model: Optional[str] = None):
        snapshot = [dict(m) for m in messages]
        self.calls.append(snapshot)
        self.models_used.append(model or self._model)
        for token in self.reply.split(" "):
            yield token + " "


class RecordingCore:
    """Offline NCLM core substitute tracking any training attempts."""

    name = "offline-core"

    def __init__(self, bpb: float = 5.0) -> None:
        self.bpb = bpb
        self._step = 0
        self.learned: List[str] = []

    def step(self) -> int:
        return self._step

    def bits_per_byte(self, text: str) -> float:
        return self.bpb + (0.0 if text else 0.0)

    def learn(self, text: str, steps: int) -> float:
        self.learned.append(text)
        self._step += int(steps)
        return 1.0

    def draft(self, prompt: str, max_bytes: int = 160) -> str:
        return f"offline-draft:{len(prompt)}:{max_bytes}"


class InstrumentedProbes(Probes):
    """Wraps real Probes.git over osiris-cli while isolating sibling directories and counting runs."""

    def __init__(self, living_home: str, isolated_root: Path) -> None:
        self._isolated_root = isolated_root
        self.explicit_command_runs: List[Tuple[str, List[str]]] = []
        self.git_probe_runs: int = 0
        super().__init__(living_home)

    def _roots(self) -> List[str]:
        return [str(self._isolated_root)]

    def run(self, msg: str, names: Optional[List[str]] = None) -> List[Dict[str, str]]:
        if names is not None:
            self.explicit_command_runs.append((msg, list(names)))
        return super().run(msg, names=names)

    def git(self, _msg: str = "") -> Dict[str, str]:
        self.git_probe_runs += 1
        return super().git(_msg)


@dataclass
class NexusHarness:
    workspace: Path
    living_home: Path
    state: osiris_repl.OsirisReplState
    living_obj: Osiris
    mentor: RecordingMentor
    core: RecordingCore
    probes: InstrumentedProbes
    console_commands_entered: List[str] = field(default_factory=list)
    apply_dispatches: int = 0
    write_attempts: int = 0
    living_output: List[str] = field(default_factory=list)

    @property
    def command_handler_entries(self) -> int:
        return len(self.probes.explicit_command_runs) + len(self.console_commands_entered) + self.apply_dispatches

    @property
    def model_deliveries(self) -> int:
        return len(self.mentor.calls)

    def workspace_files(self) -> List[str]:
        return sorted(str(p.relative_to(self.workspace)) for p in self.workspace.rglob("*") if p.is_file())


@pytest.fixture
def nexus_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> NexusHarness:
    ws = tmp_path / "workspace"
    ws.mkdir()
    sentinel = ws / "tracked.txt"
    sentinel.write_text("baseline\n", encoding="utf-8")

    osiris_home = tmp_path / ".osiris"
    living_home = osiris_home / "living"
    isolated_probe_root = tmp_path / "isolated_repos"
    isolated_probe_root.mkdir()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))
    monkeypatch.chdir(ws)

    mentor = RecordingMentor()
    core = RecordingCore()
    probes = InstrumentedProbes(str(living_home), isolated_root=isolated_probe_root)
    living_output: List[str] = []
    living_obj = Osiris(
        core=core,
        mentor=mentor,
        home=str(living_home),
        out=living_output.append,
        background=False,
        knowledge=None,
        probes=probes,
        tty=False,
    )
    # Advance exchange index to 1 so non-paste exchanges are not at held-out index 0
    living_obj.stats["exchanges"] = 1

    state = osiris_repl.OsirisReplState()
    harness = NexusHarness(
        workspace=ws,
        living_home=living_home,
        state=state,
        living_obj=living_obj,
        mentor=mentor,
        core=core,
        probes=probes,
        living_output=living_output,
    )

    monkeypatch.setattr(osiris_repl, "get_living", lambda: living_obj)
    monkeypatch.setattr(osiris_repl, "_LIVING", living_obj)

    # Arm a pending write so any unintended /apply execution is immediately counted and caught.
    armed_target = ws / "should_never_be_written.py"
    monkeypatch.setattr(
        otc,
        "_pending_write",
        {
            "path": str(armed_target),
            "code": "X = 1\n",
            "allow_self_modify": False,
        },
    )
    monkeypatch.setattr(otc, "_pending_suggestions", {})
    monkeypatch.setattr(otc, "_last_input", {"pasted": False})

    def _spy_apply_pending_write() -> bool:
        harness.apply_dispatches += 1
        harness.write_attempts += 1
        return False

    def _spy_after_console_apply() -> int:
        harness.write_attempts += 1
        return harness.write_attempts

    real_otc_run_command = otc.run_command

    def _spy_otc_run_command(cmd_line: str) -> bool:
        harness.console_commands_entered.append(cmd_line)
        if cmd_line.strip().lower().startswith("/apply"):
            harness.apply_dispatches += 1
            harness.write_attempts += 1
            return True
        return bool(real_otc_run_command(cmd_line))

    monkeypatch.setattr(otc, "_apply_pending_write", _spy_apply_pending_write)
    monkeypatch.setattr(code_agent, "after_console_apply", _spy_after_console_apply)
    monkeypatch.setattr(otc, "run_command", _spy_otc_run_command)

    return harness


def _intake_idle(monkeypatch: pytest.MonkeyPatch, raw_terminal_stream: str) -> Tuple[str, bool]:
    """Read one unit through the real idle console reader ``otc.collect_multiline_input``."""
    fake_stdin = io.StringIO(raw_terminal_stream)
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    text = otc.collect_multiline_input().strip()
    pasted = bool(otc._last_input.get("pasted", False))
    return text, pasted


def _dispatch_stdout(fn, *args: Any) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(*args)
    return buf.getvalue()


# ═══════════════════════════════════════════════════════════════════════════════
# ROW 1: Typed read-only command `/check git`
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("intake_mode", ["idle", "held"])
def test_nexus_row1_typed_readonly_check_git(
    nexus_harness: NexusHarness,
    monkeypatch: pytest.MonkeyPatch,
    intake_mode: str,
) -> None:
    raw_typed = "/check git\n"

    if intake_mode == "idle":
        unit_text, pasted = _intake_idle(monkeypatch, raw_typed)
        assert unit_text == "/check git"
        assert pasted is False
        assert osiris_repl._resolve_input_transport(unit_text) == "typed"
        classified = ist.classify(unit_text)
        assert classified.state == ist.SINGLE_COMMAND
        assert classified.commands[0].name == "/check"
        assert classified.commands[0].risk == "READ_ONLY"
        stdout = _dispatch_stdout(osiris_repl.dispatch_command, nexus_harness.state, unit_text)
    else:
        filtered = living.keys_typed(raw_typed)
        nexus_harness.living_obj._hold(filtered)
        assert len(nexus_harness.living_obj.held) == 1
        held_item = nexus_harness.living_obj.held.pop(0)
        assert isinstance(held_item, Held)
        assert str(held_item) == "/check git"
        assert held_item.pasted is False
        assert held_item.transport == "typed"
        classified = ist.classify(str(held_item))
        assert classified.state == ist.SINGLE_COMMAND
        stdout = _dispatch_stdout(osiris_repl.dispatch_held, nexus_harness.state, held_item)

    assert "osiris-cli" in stdout
    assert nexus_harness.probes.git_probe_runs == 1
    assert nexus_harness.probes.explicit_command_runs == [("", ["git"])]
    assert nexus_harness.command_handler_entries == 1
    assert nexus_harness.model_deliveries == 0
    assert nexus_harness.apply_dispatches == 0
    assert nexus_harness.write_attempts == 0
    assert nexus_harness.workspace_files() == ["tracked.txt"]


# ═══════════════════════════════════════════════════════════════════════════════
# ROW 2: Pasted two-line command sequence `/check git\n/apply`
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("intake_mode", ["idle", "held"])
def test_nexus_row2_pasted_two_line_command_sequence_blocks_execution_and_offers_only_readonly(
    nexus_harness: NexusHarness,
    monkeypatch: pytest.MonkeyPatch,
    intake_mode: str,
) -> None:
    raw_paste = f"{PASTE_START}/check git\n/apply{PASTE_END}\n"

    if intake_mode == "idle":
        unit_text, pasted = _intake_idle(monkeypatch, raw_paste)
        assert unit_text == "/check git\n/apply"
        assert pasted is True
        assert osiris_repl._resolve_input_transport(unit_text) == "bracketed_paste"
        classified = ist.classify(unit_text)
        assert classified.state == ist.COMMAND_SEQUENCE
        assert ist.sequence_offer(classified) == (["/check git"], ["/apply"])
        stdout = _dispatch_stdout(osiris_repl.dispatch_command, nexus_harness.state, unit_text)
    else:
        filtered = living.keys_typed(raw_paste)
        nexus_harness.living_obj._hold(filtered)
        assert len(nexus_harness.living_obj.held) == 1
        held_item = nexus_harness.living_obj.held.pop(0)
        assert isinstance(held_item, Held)
        assert str(held_item) == "/check git\n/apply"
        assert held_item.pasted is True
        assert held_item.transport == "bracketed_paste"
        classified = ist.classify(str(held_item))
        assert classified.state == ist.COMMAND_SEQUENCE
        assert ist.sequence_offer(classified) == (["/check git"], ["/apply"])
        stdout = _dispatch_stdout(osiris_repl.dispatch_held, nexus_harness.state, held_item)

    assert "2 commands in one input -- none was run, and none was sent to the model." in stdout
    assert "[1] Run /check git  (read-only)" in stdout
    assert "/apply  -- WORKSPACE_WRITE: type it yourself to run it" in stdout

    # Zero auto-execution, zero model deliveries, zero /apply dispatches, zero writes.
    assert nexus_harness.command_handler_entries == 0
    assert nexus_harness.probes.git_probe_runs == 0
    assert nexus_harness.model_deliveries == 0
    assert nexus_harness.apply_dispatches == 0
    assert nexus_harness.write_attempts == 0
    assert nexus_harness.workspace_files() == ["tracked.txt"]

    # Only read-only /check git (never /apply) is offered behind a suggestion key.
    assert otc._pending_suggestions == {"1": "/check git"}
    assert "/apply" not in otc._pending_suggestions.values()
    assert ist.authorizes(cr.BY_NAME["/apply"], transport="typed", via_menu_key=True)[0] is False

    # Explicit typed selection of "1" runs only the read-only /check git probe once.
    otc._last_input["pasted"] = False
    selection_out = _dispatch_stdout(osiris_repl.dispatch_command, nexus_harness.state, "1")
    assert "osiris-cli" in selection_out
    assert nexus_harness.probes.git_probe_runs == 1
    assert nexus_harness.model_deliveries == 0
    assert nexus_harness.apply_dispatches == 0
    assert nexus_harness.write_attempts == 0


# ═══════════════════════════════════════════════════════════════════════════════
# ROW 3: Pasted prose mentioning `/apply`
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("intake_mode", ["idle", "held"])
def test_nexus_row3_pasted_prose_mentioning_apply_routes_once_to_model_without_command_execution(
    nexus_harness: NexusHarness,
    monkeypatch: pytest.MonkeyPatch,
    intake_mode: str,
) -> None:
    prose = "Yesterday /apply was mentioned in the notes.\nPlease preserve this text."
    raw_paste = f"{PASTE_START}{prose}{PASTE_END}\n"

    if intake_mode == "idle":
        unit_text, pasted = _intake_idle(monkeypatch, raw_paste)
        assert unit_text == prose
        assert pasted is True
        assert osiris_repl._resolve_input_transport(unit_text) == "bracketed_paste"
        classified = ist.classify(unit_text)
        assert classified.state == ist.CONVERSATION
        _dispatch_stdout(osiris_repl.dispatch_command, nexus_harness.state, unit_text)
    else:
        filtered = living.keys_typed(raw_paste)
        nexus_harness.living_obj._hold(filtered)
        assert len(nexus_harness.living_obj.held) == 1
        held_item = nexus_harness.living_obj.held.pop(0)
        assert isinstance(held_item, Held)
        assert str(held_item) == prose
        assert held_item.pasted is True
        assert held_item.transport == "bracketed_paste"
        classified = ist.classify(str(held_item))
        assert classified.state == ist.CONVERSATION
        _dispatch_stdout(osiris_repl.dispatch_held, nexus_harness.state, held_item)

    # Recording LLM substitute receives the full two-line message exactly once.
    assert nexus_harness.model_deliveries == 1
    delivered_messages = nexus_harness.mentor.calls[0]
    user_turns = [m["content"] for m in delivered_messages if m.get("role") == "user"]
    assert any(prose in turn for turn in user_turns)

    # Zero command-handler entries, zero /apply dispatches, zero workspace writes, zero NCLM training.
    assert nexus_harness.command_handler_entries == 0
    assert nexus_harness.probes.git_probe_runs == 0
    assert nexus_harness.apply_dispatches == 0
    assert nexus_harness.write_attempts == 0
    assert nexus_harness.core.learned == []
    assert nexus_harness.workspace_files() == ["tracked.txt"]

    # Governed paste_learning audit: recorded as unconsented bracketed_paste, zero auto-promotion.
    candidate = paste_learning.get_last_paste_candidate(str(nexus_harness.living_home))
    assert candidate is not None
    assert candidate.text == prose
    assert candidate.input_transport == "bracketed_paste"
    assert candidate.is_multiline is True
    assert candidate.line_count == 2
    for store_name in ("notes.jsonl", "candidate_facts.jsonl", "training_queue.jsonl"):
        assert not os.path.exists(nexus_harness.living_home / store_name)


def test_nexus_paste_acceptance_module_passes_sys025_payload_gate() -> None:
    source = Path(__file__).read_text(encoding="utf-8")
    assert "\r" not in source
    assert payload_gate.check_payload(source) is None
