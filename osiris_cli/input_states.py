"""Explicit REPL input states (S118 P0-07): what one unit of input is, and what it may authorize.

The REPL used to decide this case by case inside `dispatch_command`. The rules now live here as deterministic
functions, and the dispatcher and the tests both use them.

| state | what it is | what happens |
|---|---|---|
| EMPTY | blank input | nothing |
| MENU_KEY | one digit or letter | runs the command on the card on screen, with the checks a typed command gets |
| SINGLE_COMMAND | one line starting with a declared command | validated against its registry spec, then routed |
| COMMAND_SEQUENCE | several lines, each a declared command | **nothing runs and nothing reaches the model**; the read-only lines may be offered behind one typed key |
| CONVERSATION | anything else, including a multi-line paste that merely starts with "/" | goes to the conversation |

Transport is how the unit arrived:

- `typed`: typed at the prompt;
- `bracketed_paste`: delimited by the terminal's paste markers;
- `unknown`: arrived unmarked together with other lines, for example a held burst.

Only typed input can run a `typed_only` command such as `/apply`. A menu key never can, because the key is a
shortcut and the operator did not type the command.

Guided form answers and confirmations are protected where the line is read. `living.PausingStdin` keeps a
bracketed paste whole for the reader, so the paste cannot leak into the type-ahead capture and from there into the
conversation. `tui_inline.confirm` accepts only a bare typed `y` or `yes`; a pasted `y` keeps its paste markers
and therefore reads as "no".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from osiris_cli import command_registry

EMPTY, MENU_KEY, SINGLE_COMMAND, COMMAND_SEQUENCE, CONVERSATION = (
    "EMPTY", "MENU_KEY", "SINGLE_COMMAND", "COMMAND_SEQUENCE", "CONVERSATION")
TRANSPORTS = ("typed", "bracketed_paste", "unknown")
_MENU_KEY = re.compile(r"\d{1,2}|[A-Za-z]")


@dataclass(frozen=True)
class InputUnit:
    state: str
    lines: Tuple[str, ...] = ()
    commands: Tuple[command_registry.CommandSpec, ...] = ()


def classify(text: str) -> InputUnit:
    """The state of one unit of input. A command line must start with "/" at index 0 (L1 contract)."""
    stripped = (text or "").strip()
    if not stripped:
        return InputUnit(EMPTY)
    lines = tuple(ln.strip() for ln in stripped.splitlines() if ln.strip())
    if len(lines) == 1:
        line = lines[0]
        if _MENU_KEY.fullmatch(line):
            return InputUnit(MENU_KEY, lines)
        spec = command_registry.lookup(line.split()[0]) if line.startswith("/") else None
        return InputUnit(SINGLE_COMMAND, lines, (spec,)) if spec else InputUnit(CONVERSATION, lines)
    specs: List[command_registry.CommandSpec] = []
    for line in lines:
        spec = command_registry.lookup(line.split()[0]) if line.startswith("/") else None
        if spec is None:
            return InputUnit(CONVERSATION, lines)
        specs.append(spec)
    return InputUnit(COMMAND_SEQUENCE, lines, tuple(specs))


def authorizes(spec: Optional[command_registry.CommandSpec], *, transport: str, via_menu_key: bool) -> Tuple[bool, str]:
    """Whether this arrival may run this command. Only `typed_only` commands are restricted here; the
    other gates (EXEC_GATE, confirmations, signed grants) stay where they are enforced."""
    if spec is None or spec.auth != "typed_only":
        return True, ""
    if via_menu_key:
        return False, f"{spec.name} runs only when typed in full, never from a menu key"
    if transport != "typed":
        how = "pasted" if transport == "bracketed_paste" else "arrived unmarked with other input"
        return False, f"{spec.name} was {how}; it runs only when typed"
    return True, ""


def sequence_offer(unit: InputUnit) -> Tuple[List[str], List[str]]:
    """For a COMMAND_SEQUENCE: (read-only lines that may be offered behind one typed key, the rest)."""
    offer, rest = [], []
    for line, spec in zip(unit.lines, unit.commands):
        invocation = command_registry.check_invocation(line)
        (offer if spec.risk == "READ_ONLY" and invocation.ok else rest).append(line)
    return offer, rest
