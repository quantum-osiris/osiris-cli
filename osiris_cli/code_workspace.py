"""Which repository a /code agent may touch, and how a tool path is checked against it (P0-02).

The agent used to be confined to ``os.getcwd()``. Started in the home directory, that
confinement covered every repository and archive below it: on one observed run the agent
searched ``_osiris_attic`` and then proposed replacing a 230-line module with a 43-line
placeholder. A workspace is now:

- a directory inside a git work tree. The root is the directory /code was started in, or the
  one the operator named; a subdirectory narrows the scope and never widens it;
- never the home directory, a directory that contains it, or the filesystem root;
- never inside an archive directory (``ARCHIVE_DIR_NAMES``);
- bound to the commit checked out when it was opened (``base_commit``). Every proposal carries
  it and an apply refuses once HEAD has moved.

A workspace derived from the current directory must be inside a git work tree; outside one
the agent abstains and asks for a workspace. A root given explicitly by a caller is held to the
location rules and records git identity when there is one (library callers and tests pass
temporary directories); the operator entrypoints (/code and ``python -m
osiris_cli.code_task``) require git for explicit roots too.

Tool paths are repository-relative: absolute paths, ``~``, backslashes and every ``..``
segment are refused before anything is resolved, then the resolved path must stay inside the
root (a symlink cannot lead out), and no segment may name an archive directory or a credential
file. There is no grant path for another repository in this module: a path that resolves
outside the workspace is refused.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from osiris_cli.probes import is_forbidden_secret_parts

#: Directory names that hold archived copies, quarantined scripts or historical snapshots. The
#: agent neither reads, lists, searches nor writes below them (osiris-cli keeps ``attic/`` and
#: ``archive/`` for the record; ``_osiris_attic`` holds whole archived repositories).
ARCHIVE_DIR_NAMES = frozenset({
    "_osiris_attic", ".osiris_attic", "attic", "_attic", ".attic",
    "archive", "_archive", ".archive", "archived",
})

_GIT_TIMEOUT_S = 10.0


class WorkspaceError(Exception):
    """The requested workspace, or a path in it, is refused. The message says why."""


def is_archive_name(segment: str) -> bool:
    s = str(segment).lower()
    return s in ARCHIVE_DIR_NAMES or s.startswith("_osiris_attic")


def _git(args: List[str], cwd: str) -> Optional[str]:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                              timeout=_GIT_TIMEOUT_S, env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def git_identity(path: str) -> Optional[Dict[str, Optional[str]]]:
    """The git work tree containing ``path``: its top level, HEAD commit and branch; None outside one."""
    if _git(["rev-parse", "--is-inside-work-tree"], path) != "true":
        return None
    top = _git(["rev-parse", "--show-toplevel"], path)
    if not top:
        return None
    head = _git(["rev-parse", "--verify", "-q", "HEAD^{commit}"], path) or None
    branch = _git(["symbolic-ref", "-q", "--short", "HEAD"], path) or None
    return {"repo_root": os.path.realpath(top), "base_commit": head, "branch": branch}


def location_problem(root: str, home: Optional[str] = None) -> Optional[str]:
    """Why ``root`` may not be a workspace, or None."""
    real = os.path.realpath(root)
    if real == os.path.realpath(os.sep):
        return "it is the filesystem root"
    home_real = os.path.realpath(home if home is not None else os.path.expanduser("~"))
    if real == home_real:
        return "it is the home directory"
    if home_real.startswith(real.rstrip(os.sep) + os.sep):
        return "it contains the home directory"
    parts = [p for p in real.split(os.sep) if p]
    archived = [p for p in parts if is_archive_name(p)]
    if archived:
        return f"it is inside an archive directory ({archived[0]})"
    return None


@dataclass(frozen=True)
class Workspace:
    root: str
    repo_root: Optional[str]
    base_commit: Optional[str]
    branch: Optional[str]
    selected: str  # "derived" (from the current directory) or "explicit"

    def identity(self) -> Dict[str, Any]:
        return {"root": self.root, "repo_root": self.repo_root, "base_commit": self.base_commit,
                "branch": self.branch, "selected": self.selected}

    def head_now(self) -> Optional[str]:
        if not self.repo_root:
            return None
        return _git(["rev-parse", "--verify", "-q", "HEAD^{commit}"], self.root) or None

    def head_moved(self) -> Optional[str]:
        """A reason when HEAD is no longer ``base_commit``; None when it is (or there is no git)."""
        if not self.repo_root or not self.base_commit:
            return None
        now = self.head_now()
        if now != self.base_commit:
            return (f"repository HEAD moved from {self.base_commit[:12]} to "
                    f"{(now or 'nothing')[:12]} since the proposal was made")
        return None


def select_workspace(root: Optional[str] = None, *, cwd: Optional[str] = None,
                     home: Optional[str] = None, require_git: Optional[bool] = None) -> Workspace:
    """The workspace for a /code run, or WorkspaceError saying why there is none.

    ``root=None`` derives it from ``cwd`` (default: the current directory), which must be inside
    a git work tree. ``require_git`` (default: True when derived) also requires git for an
    explicit root.
    """
    explicit = root is not None
    raw = root if explicit else (cwd if cwd is not None else os.getcwd())
    path = os.path.realpath(os.path.expanduser(str(raw)))
    if not os.path.isdir(path):
        raise WorkspaceError(f"workspace '{raw}' is not a directory")
    problem = location_problem(path, home)
    if problem:
        raise WorkspaceError(
            f"refusing workspace {path}: {problem}. Start /code inside one repository, or name one "
            f"with --root PATH (python -m osiris_cli.code_task).")
    ident = git_identity(path)
    if require_git is None:
        require_git = not explicit
    if ident is None and require_git:
        raise WorkspaceError(
            f"{path} is not inside a git repository, so /code has no workspace to confine itself "
            f"to. Start it inside the repository you want changed, or name one with --root PATH "
            f"(python -m osiris_cli.code_task).")
    ident = ident or {}
    return Workspace(root=path, repo_root=ident.get("repo_root"), base_commit=ident.get("base_commit"),
                     branch=ident.get("branch"), selected="explicit" if explicit else "derived")


def relative_parts(raw: Any) -> List[str]:
    """The segments of a repository-relative tool path, or WorkspaceError. ``.``/empty -> []."""
    text = "." if raw is None else str(raw)
    if "\x00" in text:
        raise WorkspaceError("path contains a NUL byte")
    stripped = text.strip()
    if "\\" in stripped:
        raise WorkspaceError(f"'{text}' uses backslashes; give a repository-relative path with /")
    if stripped.startswith(("/", "~")) or (len(stripped) > 1 and stripped[1] == ":"):
        raise WorkspaceError(f"'{text}' is not repository-relative; give the path from the "
                             f"repository root (for example osiris_cli/code_agent.py)")
    parts = [p for p in stripped.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise WorkspaceError(f"'{text}' contains '..'; paths may not climb outside the working "
                             f"directory")
    archived = [p for p in parts if is_archive_name(p)]
    if archived:
        raise WorkspaceError(f"'{text}' is inside an archive directory ({archived[0]}); archived "
                             f"copies are not sources for a change")
    if is_forbidden_secret_parts(parts):
        raise WorkspaceError(f"'{text}' names a credential or secret path")
    return parts


def confine(root: str, raw: Any) -> str:
    """The real path of repository-relative ``raw`` under ``root``, or WorkspaceError."""
    parts = relative_parts(raw)
    root_real = os.path.realpath(root)
    candidate = os.path.realpath(os.path.join(root_real, *parts)) if parts else root_real
    if candidate != root_real and not candidate.startswith(root_real.rstrip(os.sep) + os.sep):
        raise WorkspaceError(f"'{raw}' resolves outside the working directory ({root_real})")
    rel = os.path.relpath(candidate, root_real)
    rel_parts = [] if rel == "." else rel.split(os.sep)
    archived = [p for p in rel_parts if is_archive_name(p)]
    if archived:
        raise WorkspaceError(f"'{raw}' resolves into an archive directory ({archived[0]})")
    if is_forbidden_secret_parts(rel_parts):
        raise WorkspaceError(f"'{raw}' resolves to a credential or secret path")
    return candidate


def excluded_rel(rel_posix: str) -> bool:
    """True for a workspace-relative path the agent must not list or search."""
    parts = [p for p in rel_posix.split("/") if p and p != "."]
    return any(is_archive_name(p) for p in parts) or is_forbidden_secret_parts(parts)
