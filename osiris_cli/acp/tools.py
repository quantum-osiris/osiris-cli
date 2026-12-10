"""A minimal, safe file toolset for ACP sessions.

Only read-only operations are provided here; they are confined to the session working
directory and reject any path that escapes it. Writable, terminal and code-execution
tools belong to the governed runtime and are wired by the operator, not defaulted on.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .server import ACPTool

_MAX_READ_BYTES = 256_000


def _resolve_within(cwd: Optional[str], relative: str) -> Path:
    if not cwd:
        raise ValueError("this tool requires a session working directory")
    if not isinstance(relative, str):
        raise ValueError("path must be a string")
    root = Path(cwd).resolve()
    target = (root / relative).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"path escapes the session directory: {relative!r}")
    return target


def _read_file(arguments: Dict[str, Any], *, cwd: Optional[str] = None) -> str:
    target = _resolve_within(cwd, arguments.get("path", ""))
    if not target.is_file():
        raise FileNotFoundError(f"not a file: {target.name}")
    data = target.read_bytes()[:_MAX_READ_BYTES]
    return data.decode("utf-8", errors="replace")


def _list_files(arguments: Dict[str, Any], *, cwd: Optional[str] = None) -> List[str]:
    target = _resolve_within(cwd, arguments.get("path", "."))
    if not target.is_dir():
        raise NotADirectoryError(f"not a directory: {target.name}")
    return sorted(entry.name for entry in target.iterdir())


def read_only_file_tools() -> List[ACPTool]:
    """Return the default read-only file tools, confined to the session cwd."""
    return [
        ACPTool(
            name="read_file",
            description="Read a UTF-8 text file from the session workspace (read-only, size-capped).",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Path relative to the session cwd."}},
                "required": ["path"],
            },
            handler=_read_file,
            toolset="file",
            wants_cwd=True,
        ),
        ACPTool(
            name="list_files",
            description="List entries of a directory in the session workspace (read-only).",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Directory relative to the session cwd; defaults to '.'."}},
            },
            handler=_list_files,
            toolset="file",
            wants_cwd=True,
        ),
    ]
