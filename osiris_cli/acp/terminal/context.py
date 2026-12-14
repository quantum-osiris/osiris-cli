"""Read the prompt Intelligent Terminal sends, separating the operator's words from pane output.

Two shapes are sent (observed on 0.3.3301, 2026-12-10):

* planner: instructions, ``### Terminal Context JSON`` and then ``## User Request``;
* autofix: instructions, ``### Shell Context`` JSON, ``### Terminal Output`` and ``## Failure Summary``.

The instructions come only with a session's first prompt of each shape. Pane output is untrusted:
it can contain any text, including these headings. In a planner prompt it is inside JSON, so it
cannot forge a heading. In an autofix prompt it is raw, so a ``## User Request`` is believed only
when it comes before the output starts.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from typing import Any, Dict, Optional, Tuple

PLANNER, AUTOFIX, PLAIN = "planner", "autofix", "plain"
POSIX, POWERSHELL, CMD, UNKNOWN = "posix", "powershell", "cmd", "unknown"

# Exit codes of a run the operator stopped (128 + SIGHUP/INT/QUIT/TERM/TSTP): nothing to repair.
INTERRUPTED = {129: "hangup", 130: "Ctrl+C", 131: "Ctrl+\\", 143: "terminated", 148: "suspended"}

BUFFER_LIMIT = 6000  # characters of pane output kept, newest last

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_BOX_ONLY = re.compile(r"^[\s\u2500-\u259f]*$")
_SECRETS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}"
    r"|\b(?:sk|pk|rk)-[A-Za-z0-9_-]{20,}"
    r"|\bAIza[A-Za-z0-9_-]{30,}|\bya29\.[A-Za-z0-9_-]{20,}|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bhf_[A-Za-z0-9]{20,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]*)?"
    r"|(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"
    r"|(?i:(?<=bearer )[A-Za-z0-9._~+/=-]{12,})"
    r"|(?i:\b[A-Z0-9_]*(?:token|secret|passw(?:or)?d|api_?key|private_?key)[A-Z0-9_]*\s*[=:]\s*)"
    r"['\"]?[^\s'\"]{6,}['\"]?",
    re.S)

_PROMPTS = (
    re.compile(r"^(?:\([^)\s]+\)\s*)*[\w.+-]+@[\w.-]+:[^$#\n]*[$#]\s+(?P<cmd>\S.*)$"),
    re.compile(r"^(?:\([^)\s]+\)\s*)*PS [^>\n]*>\s*(?P<cmd>\S.*)$"),
    re.compile(r"^[A-Za-z]:\\[^>\n]*>\s*(?P<cmd>\S.*)$"),
    re.compile(r"^[$\u276f\u279c]\s+(?P<cmd>\S.*)$"),
)


@dataclass(frozen=True)
class TerminalTurn:
    kind: str
    request: str  # the operator's own words, unchanged; empty for an unprompted autofix
    shell: str = ""
    cwd: str = ""
    window_title: str = ""
    buffer: str = ""  # cleaned and redacted pane output, newest last
    has_active_target: bool = True
    exit_code: Optional[int] = None

    @property
    def family(self) -> str:
        return shell_family(self.shell)

    @property
    def local_cwd(self) -> Optional[str]:
        return local_path(self.cwd)

    @property
    def interrupted(self) -> Optional[str]:
        if self.exit_code == 129 and self.last_command.startswith("git "):  # git's code for a usage error
            return None
        return INTERRUPTED.get(self.exit_code) if self.exit_code is not None else None

    @property
    def venv(self) -> str:
        """The name in the newest prompt's ``(name)`` prefix, which is how an active environment shows."""
        for line in reversed(self.buffer.split("\n")):
            m = re.match(r"^\((?P<name>[\w.-]+)\)\s+\S*[\w.-]*@?[^\n]*[$#>]", line.strip())
            if m:
                return m.group("name")
            if any(p.match(line.strip()) for p in _PROMPTS) or re.match(r"^[\w.+-]+@[\w.-]+:[^$#]*[$#]$", line.strip()):
                return ""
        return ""

    @property
    def last_command(self) -> str:
        return split_last_command(self.buffer)[0]

    @property
    def last_output(self) -> str:
        return split_last_command(self.buffer)[1]


def shell_family(shell: str) -> str:
    low = (shell or "").lower()
    if low.startswith("wsl") or any(s in low for s in ("bash", "zsh", "fish", "ubuntu", "debian")):
        return POSIX
    if "pwsh" in low or "powershell" in low:
        return POWERSHELL
    if low in ("cmd", "cmd.exe") or "command prompt" in low:
        return CMD
    return POSIX if low in ("sh", "dash", "ksh") else UNKNOWN


def local_path(path: str) -> Optional[str]:
    """``path`` as a directory on this Linux side, or None when it is not one.

    The terminal reports Windows paths for Windows panes (and for sessions it opens itself)."""
    raw = (path or "").strip()
    if not raw:
        return None
    unc = re.match(r"^[\\/]{2}wsl(?:\.localhost|\$)[\\/](?P<distro>[^\\/]+)(?P<rest>.*)$", raw, re.I)
    drive = re.match(r"^(?P<d>[A-Za-z]):[\\/]?(?P<rest>.*)$", raw)
    if unc:
        mine = os.environ.get("WSL_DISTRO_NAME", "")
        if mine and unc.group("distro").lower() != mine.lower():
            return None
        out = unc.group("rest").replace("\\", "/") or "/"
    elif drive:
        out = f"/mnt/{drive.group('d').lower()}/" + drive.group("rest").replace("\\", "/")
    elif raw.startswith("~"):
        out = os.path.expanduser(raw)
    elif raw.startswith("/"):
        out = raw
    else:
        return None
    return out if os.path.isdir(out) else None


def redact(text: str) -> Tuple[str, int]:
    return _SECRETS.subn("[REDACTED]", text or "")


def clean_buffer(text: str, limit: int = BUFFER_LIMIT) -> str:
    """Pane output with escapes, control bytes, frame-only lines and credentials removed."""
    plain = _CONTROL.sub("", _ANSI.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n")))
    lines = []
    for line in plain.split("\n"):
        line = line.rstrip()
        if line and _BOX_ONLY.match(line):
            continue
        if not line and (not lines or not lines[-1]):
            continue
        lines.append(line)
    out = redact("\n".join(lines).strip())[0]
    if len(out) > limit:
        out = out[-limit:]
        out = "[earlier output omitted]\n" + out[out.find("\n") + 1:]
    return out


def split_last_command(buffer: str) -> Tuple[str, str]:
    """The newest command typed at a recognizable prompt, and what it printed."""
    lines = buffer.split("\n")
    for i in range(len(lines) - 1, -1, -1):
        for pattern in _PROMPTS:
            m = pattern.match(lines[i].strip())
            if m:
                return m.group("cmd").strip(), "\n".join(lines[i + 1:]).strip()
    return "", buffer


def _heading(text: str, title: str) -> int:
    m = re.search(rf"^{re.escape(title)}[ \t]*$", text, re.M)
    return m.start() if m else -1


def _json_after(text: str, start: int) -> Tuple[Dict[str, Any], int]:
    brace = text.find("{", start)
    if brace < 0:
        return {}, start
    try:
        value, end = json.JSONDecoder().raw_decode(text, brace)
    except ValueError:
        return {}, start
    return (value, end) if isinstance(value, dict) else ({}, start)


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def parse_prompt(text: str) -> TerminalTurn:
    text = (text or "").replace("\r\n", "\n")
    planner, autofix = _heading(text, "### Terminal Context JSON"), _heading(text, "### Shell Context")
    if planner >= 0 and (autofix < 0 or planner < autofix):
        ctx, end = _json_after(text, planner)
        m = re.compile(r"^## User Request[ \t]*\n", re.M).search(text, end)
        if ctx and m:
            return TerminalTurn(
                PLANNER, text[m.end():].strip(), _str(ctx.get("shell")), _str(ctx.get("cwd")),
                _str(ctx.get("window_title")), clean_buffer(_str(ctx.get("buffer"))),
                bool(ctx.get("activeTarget")))
    if autofix >= 0 and "## Failure Summary" in text:
        ctx, _end = _json_after(text, autofix)
        out_at = _heading(text, "### Terminal Output")
        # Pane output can contain this heading, so the real one is the last.
        fail_at = text.rfind("\n## Failure Summary")
        raw = ""
        if 0 <= out_at < fail_at:
            raw = text[out_at:fail_at].split("\n", 1)[-1].strip()
            raw = re.sub(r"^`{3,}[^\n]*\n|\n?`{3,}\s*$", "", raw)
        ask = re.search(r"^## User Request[ \t]*\n(.*?)(?=^#{2,3} |\Z)",
                        text[:out_at if out_at >= 0 else fail_at], re.M | re.S)
        code = re.search(r"exit(?: code)?\s+(-?\d+)", text[fail_at:]) if fail_at >= 0 else None
        return TerminalTurn(
            AUTOFIX, ask.group(1).strip() if ask else "", _str(ctx.get("shell")), _str(ctx.get("cwd")),
            buffer=clean_buffer(raw), exit_code=int(code.group(1)) if code else None)
    return TerminalTurn(PLAIN, text.strip(), has_active_target=False)


def with_request(turn: TerminalTurn, request: str) -> TerminalTurn:
    return replace(turn, request=request)
