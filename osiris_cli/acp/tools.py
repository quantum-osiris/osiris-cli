"""A minimal, safe file toolset for ACP sessions.

Only read-only operations are provided here; they are confined to the session working
directory and reject any path that escapes it. Writable, terminal and code-execution
tools belong to the governed runtime and are wired by the operator, not defaulted on.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from osiris_cli.code_workspace import is_archive_name
from osiris_cli.probes import is_forbidden_secret_parts

from .server import ACPTool

_MAX_READ_BYTES = 256_000
_SECRET_DIR_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".kube"})
_SECRET_SUBPATH_PAIRS = (
    (".osiris", "keys"),
    (".osiris", "enclave"),
    (".config", "gcloud"),
    (".config", "gh"),
)
_SECRET_EXACT_NAMES = frozenset(
    {
        ".env",
        ".netrc",
        "credentials.db",
        "trusted_clients.json",
        "trusted_keys.json",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
    }
)
_SECRET_PREFIXES = (
    ".env.",
    "github-recovery-codes",
    "id_rsa_",
    "id_ed25519_",
    "id_ecdsa_",
    "id_dsa_",
)
_SECRET_SUFFIXES = (
    ".seed",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".keystore",
    ".jks",
    ".age",
    "_history",
)


def is_secret_path(target: Path, *, root: Optional[Path] = None) -> bool:
    """Return True if target matches SYS-025 secret/credential or frozen archive denylist."""
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    name_candidates = {target.name.lower(), resolved.name.lower()}
    if name_candidates == {".env.example"}:
        return False

    # Always enforce credential directories, subpath pairs, and archives across full raw + resolved paths.
    for candidate_parts in (target.parts, resolved.parts):
        parts = [p.lower() for p in candidate_parts]
        if any(is_archive_name(p) for p in parts):
            return True
        if any(p in _SECRET_DIR_NAMES for p in parts):
            return True
        for i in range(len(parts) - 1):
            if (parts[i], parts[i + 1]) in _SECRET_SUBPATH_PAIRS:
                return True

    # Evaluate FORBIDDEN_SECRET_RE on workspace-relative segments when root is known (and full parts if escaping root).
    if root is not None:
        try:
            root_resolved = root.resolve()
        except OSError:
            root_resolved = root
        for candidate, base in ((target, root), (resolved, root_resolved)):
            try:
                rel_parts = candidate.relative_to(base).parts
            except ValueError:
                rel_parts = candidate.parts
            if is_forbidden_secret_parts(rel_parts):
                return True
    else:
        if is_forbidden_secret_parts(target.parts) or is_forbidden_secret_parts(resolved.parts):
            return True

    for name in name_candidates:
        if name == ".env.example":
            continue
        if name in _SECRET_EXACT_NAMES:
            return True
        if any(name.startswith(pfx) for pfx in _SECRET_PREFIXES):
            return True
        if name.startswith(".") and name.endswith("_history"):
            return True
        if "apikey" in name and name.endswith(".json"):
            return True
        if any(name.endswith(sfx) for sfx in _SECRET_SUFFIXES):
            return True
    return False


def _resolve_within(cwd: Optional[str], relative: str) -> Path:
    if not cwd:
        raise ValueError("this tool requires a session working directory")
    if not isinstance(relative, str) or "\x00" in relative:
        raise ValueError("path must be a string without NUL bytes")
    root = Path(cwd).resolve()
    raw_target = root / relative
    target = raw_target.resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"path escapes the session directory: {relative!r}")
    if is_secret_path(raw_target, root=root) or is_secret_path(target, root=root):
        raise PermissionError(f"SYS-025 blocked secret/archive path: {target.name!r}")
    return target


def _read_file(arguments: Dict[str, Any], *, cwd: Optional[str] = None) -> str:
    target = _resolve_within(cwd, arguments.get("path", ""))
    if not target.is_file():
        raise FileNotFoundError(f"not a file: {target.name}")
    data = target.read_bytes()[:_MAX_READ_BYTES]
    return data.decode("utf-8", errors="replace")


def _list_files(arguments: Dict[str, Any], *, cwd: Optional[str] = None) -> List[str]:
    root = Path(cwd).resolve() if cwd else None
    target = _resolve_within(cwd, arguments.get("path", "."))
    if not target.is_dir():
        raise NotADirectoryError(f"not a directory: {target.name}")
    return sorted(
        entry.name
        for entry in target.iterdir()
        if not is_secret_path(entry, root=root)
    )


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
            description="List entries of a directory in the session workspace (read-only, secret-filtered).",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Directory relative to the session cwd; defaults to '.'."}},
            },
            handler=_list_files,
            toolset="file",
            wants_cwd=True,
        ),
    ]
