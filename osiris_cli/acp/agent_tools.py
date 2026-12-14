"""Read-only file tools for ACP-agent sessions, built per session working directory.

The runtime's ``ToolPolicyMiddleware`` confines ``path_params`` to the governance
``workspace_root``, but the tool body must resolve the same way (the process cwd may
differ). Each factory call closes over the resolved root so the check and the open agree.
Only ``read`` effects are declared; nothing here writes, execs or reaches the network.
"""

from __future__ import annotations

from pathlib import Path
from typing import List

from osiris_cli.runtime import FunctionTool, tool

from .tools import is_secret_path

_MAX_READ_BYTES = 256_000


def _resolve(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or "\x00" in relative:
        raise ValueError("path must be a string without NUL bytes")
    raw_target = (root / relative) if not Path(relative).is_absolute() else Path(relative)
    target = raw_target.resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"path escapes the workspace: {relative!r}")
    if is_secret_path(raw_target, root=root) or is_secret_path(target, root=root):
        raise PermissionError(f"SYS-025 blocked secret/credential path: {target.name!r}")
    return target


def build_readonly_file_tools(workspace_root: str) -> List[FunctionTool]:
    """Return ``read_file`` and ``list_files`` tools confined to ``workspace_root``."""
    root = Path(workspace_root).resolve()

    def read_file(path: str) -> str:
        """Read a UTF-8 text file from the session workspace (read-only, size-capped)."""
        target = _resolve(root, path)
        if not target.is_file():
            raise FileNotFoundError(f"not a file: {target.name}")
        return target.read_bytes()[:_MAX_READ_BYTES].decode("utf-8", errors="replace")

    def list_files(path: str = ".") -> List[str]:
        """List entries of a directory in the session workspace (read-only)."""
        target = _resolve(root, path)
        if not target.is_dir():
            raise NotADirectoryError(f"not a directory: {target.name}")
        return sorted(entry.name for entry in target.iterdir() if not is_secret_path(entry, root=root))

    return [
        tool(effects=("read",), path_params=("path",), name="read_file")(read_file),
        tool(effects=("read",), path_params=("path",), name="list_files")(list_files),
    ]
