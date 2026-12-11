"""What OSIRIS may hand to the terminal, judged by the existing execution policy.

The terminal shows every command and waits for the operator, so this does not decide whether a
command runs. It decides whether OSIRIS puts it in front of them one keypress from running:
deleting, privileged, credential-reading and opaque commands are explained in text instead.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, FrozenSet, List, Optional, Sequence, Tuple

from osiris_cli.exec_policy import CommandRequest, PolicyError, classify

from .context import POSIX

_SHELL_MARK = "__osiris_shell__"
_BUILTINS = frozenset(
    "cd export echo printf test [ true false pwd type command alias unalias set unset history jobs fg bg wait "
    "read exit return pushd popd dirs ulimit umask hash time".split())
_KEYWORDS = frozenset("for while until if then else elif fi do done case esac function { } [[ !".split())
_DESTRUCTIVE = (
    (re.compile(r"\bgit\b.*\bpush\b.*(?:\s-f\b|--force|--mirror|--delete|\s:\S|\s\+\S)"), "rewrites or deletes a remote branch"),
    (re.compile(r"\bgit\b.*\b(?:reset\s+--hard|clean\s+-\w*f|checkout\s+(?:--\s|\.)|restore\s+\.|branch\s+-D)"),
     "discards local work"),
    (re.compile(r"\b(?:curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b.*\|\s*(?:sudo\s+)?"
                r"(?:ba|z|da)?(?:sh|iex|Invoke-Expression)\b", re.I), "pipes a download into a shell"),
    (re.compile(r"(?:^|[;|&({]\s*)(?:Remove-Item|ri|rm|rmdir|del|erase|rd|Format-Volume|Clear-Disk|diskpart|"
                r"Stop-Computer|Restart-Computer)\b", re.I), "deletes data or stops the machine"),
    (re.compile(r"(?:^|[;|&({]\s*)(?:shutdown|reboot|halt|poweroff)\b|\bsystemctl\s+(?:poweroff|reboot|halt)\b"
                r"|\bwsl(?:\.exe)?\s+--(?:shutdown|unregister)\b"), "stops the machine or the WSL distribution"),
    (re.compile(r":\s*\(\)\s*\{"), "is a fork bomb"),
    (re.compile(r">\s*/dev/(?:sd|nvme|mmcblk)"), "writes to a raw disk"),
)


@dataclass(frozen=True)
class CommandVerdict:
    allowed: bool  # OSIRIS may hand it to the terminal
    tier: str  # READ | VERIFY | MUTATE | NETWORK | FORBIDDEN | UNCHECKED
    reason: str = ""
    repair: str = ""  # set when the command itself is wrong: what to tell the model


@functools.lru_cache(maxsize=1)
def operator_shell() -> Tuple[str, FrozenSet[str]]:
    """The PATH and the alias and function names of the operator's interactive bash.

    A process started by ``wsl.exe`` reads no shell startup files, so without this OSIRIS would call
    programs missing that work fine in the pane."""
    path = os.environ.get("PATH", "")
    script = f'printf "\\n%s\\n%s\\n" {_SHELL_MARK} "$PATH"; compgen -a; compgen -A function'
    try:
        r = subprocess.run(["bash", "-ic", script], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=8, start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        return path, frozenset()
    _, mark, tail = r.stdout.rpartition(f"\n{_SHELL_MARK}\n")
    lines = tail.splitlines()
    if not mark or not lines:
        return path, frozenset()
    return lines[0] or path, frozenset(lines[1:])


def which(program: str) -> Optional[str]:
    path, names = operator_shell()
    return program if program in names else shutil.which(program, path=path)


def _segments(command: str) -> List[List[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    out: List[List[str]] = [[]]
    skip_target = False
    for tok in lexer:
        if skip_target:
            skip_target = False
            continue
        if re.fullmatch(r"[<>&|]*[<>][<>&|]*", tok):  # a redirection: the next token is its target
            if out[-1] and out[-1][-1].isdigit():
                out[-1].pop()
            skip_target = True
        elif re.fullmatch(r"[();|&]+", tok):
            out.append([])
        else:
            out[-1].append(tok)
    cleaned = []
    for seg in out:
        while seg and re.match(r"^[A-Za-z_]\w*=", seg[0]):
            seg = seg[1:]
        if seg:
            cleaned.append(seg)
    return cleaned


def _syntax_error(command: str) -> str:
    bash = shutil.which("bash")
    if not bash:
        return ""
    try:  # -n parses without running anything
        r = subprocess.run([bash, "-n", "-c", command], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return "" if r.returncode == 0 else (r.stderr.strip().splitlines() or ["syntax error"])[0][:200]


_RANK = ("READ", "VERIFY", "MUTATE", "NETWORK")


# Git writes the policy keeps from models, and the words by which an operator asks for one. The
# terminal still shows the command and waits.
_GIT_ASKED = {
    "add": r"add|stage|commit|push", "commit": r"commit|push", "push": r"push|publish", "pull": r"pull|sync|update",
    "fetch": r"fetch|pull|sync|update", "switch": r"switch|checkout|branch", "checkout": r"checkout|switch|branch",
    "branch": r"branch", "stash": r"stash", "merge": r"merge", "tag": r"tag", "init": r"init|new repo", "reset": r"reset|undo|unstage", "revert": r"revert|undo", "rebase": r"rebase", "clone": r"clone",
}


def _asked_for(reasons: Sequence[str], words: str) -> bool:
    m = re.search(r"git write operation: ([\w-]+)", "; ".join(reasons))
    pattern = _GIT_ASKED.get(m.group(1)) if m else None
    return bool(pattern and re.search(rf"\b(?:{pattern})(?:e?d|es|ing)?\b", words, re.I))


def judge(command: str, family: str, cwd: Optional[str] = None, *, words: str = "", typed: bool = False,
          find: Callable[[str], Optional[str]] = which) -> CommandVerdict:
    """Whether OSIRIS may hand ``command`` to the terminal.

    ``words`` is what the operator asked; ``typed`` means they wrote the command themselves, so the
    rules for models do not apply (the rules for everyone still do)."""
    command = (command or "").strip()
    if not command:
        return CommandVerdict(False, "FORBIDDEN", "there is no command", "give a command")
    if re.search(r"[\u2500-\u259f]", command):
        return CommandVerdict(False, "UNCHECKED", "it contains box-drawing characters",
                              "remove the box-drawing characters copied from the screen")
    if re.search(r"<[A-Za-z][\w -]*>|\bpath/to/|\bYOUR_|(?<![\w./])\.\.\.(?![\w./])", command) and not re.search(r"<<", command):
        return CommandVerdict(False, "UNCHECKED", "it has a placeholder to fill in",
                              "use real values from the context, or use kind=ask to get the missing one")
    for pattern, what in _DESTRUCTIVE:
        if pattern.search(command):
            return CommandVerdict(False, "FORBIDDEN", f"it {what}")
    if family != POSIX:
        return CommandVerdict(True, "UNCHECKED", f"OSIRIS has no policy rules for {family} commands")
    error = _syntax_error(command)
    if error:
        return CommandVerdict(False, "UNCHECKED", "it is not valid shell syntax", f"fix the shell syntax ({error})")
    try:
        segments = _segments(command)
    except ValueError as exc:
        return CommandVerdict(False, "UNCHECKED", "it could not be parsed", f"fix the quoting ({exc})")
    where = cwd if cwd and os.path.isdir(cwd) else os.sep
    tier, notes = "READ", []  # type: Tuple[str, List[str]]
    unchecked = bool(re.search(r"\$\(|`|<<|<\(|>\(|\$\{", command))
    for argv in segments:
        head = argv[0]
        if head in _KEYWORDS:
            unchecked = True
            continue
        if head in _BUILTINS:
            continue
        if head in ("source", "."):
            if len(argv) > 1 and os.path.basename(argv[1]) == "activate":  # a Python environment
                tier = "MUTATE" if tier in ("READ", "VERIFY") else tier
                continue
        elif not find(os.path.expanduser(head)) and not os.path.exists(os.path.join(where, os.path.expanduser(head))):
            return CommandVerdict(False, "UNCHECKED", f"{head} is not installed here",
                                  f"'{head}' is not installed on this machine; use a program that is")
        if head == "ping" and not any(a.startswith(("-c", "-w")) for a in argv):
            return CommandVerdict(False, "UNCHECKED", "it never stops", "ping never stops by itself; add -c 4")
        try:
            cls = classify(CommandRequest(tuple(argv), where, "human", root=os.sep))
            agent = classify(CommandRequest(tuple(argv), where, "model", root=os.sep))
        except PolicyError as exc:
            return CommandVerdict(False, "FORBIDDEN", f"the execution policy cannot be read ({exc})")
        if any("is not installed on this system" in r for r in cls.reasons):
            tier = "MUTATE" if tier in ("READ", "VERIFY") else tier  # ``find`` knows better: the pane has it
            continue
        substitution = any("substitution" in r for r in cls.reasons)
        if substitution:
            unchecked = True
            continue
        refused = agent.decision == "DENY" and agent.tier != "NETWORK"
        if cls.decision == "DENY" or (refused and not typed and not _asked_for(agent.reasons, words)):
            why = "; ".join(dict.fromkeys(agent.reasons or cls.reasons))[:200]
            if agent.tier == "FORBIDDEN":  # root or credentials: no other way to do it
                return CommandVerdict(False, "FORBIDDEN", why)
            return CommandVerdict(False, "FORBIDDEN", why, f"the policy refuses it ({why}); do it another way")
        if _RANK.index(cls.tier) > _RANK.index(tier):
            tier = cls.tier
        # "ls read" and "nvidia-smi is not on any known list" tell the operator nothing.
        notes.extend(r for r in cls.reasons[-1:] if "not on any known list" not in r and cls.tier != "READ")
    if re.search(r"(?<![0-9&>])>{1,2}(?!\s*(?:/dev/null|&))", command) and tier in ("READ", "VERIFY"):
        tier = "MUTATE"
        notes.append("writes a file")
    if unchecked:
        return CommandVerdict(True, "UNCHECKED", "it uses shell substitution or control flow OSIRIS cannot classify")
    return CommandVerdict(True, tier, "; ".join(dict.fromkeys(notes))[:200])
