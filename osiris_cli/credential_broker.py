"""Scoped credential broker: adapters get named values; models and logs get none.

The broker reads a dotenv file at runtime, keeps values in memory, and exposes them only
through a named scope. ``describe`` reports name, length and a short SHA-256 prefix;
``get`` is scope-checked and appends a value-free receipt. There is no ``all`` scope.

This module never prints a value, never serializes one, and never sends one to a model.
Tests use fake dotenv files; the real ``.env.local`` is not read by the repository tests.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple

SCHEMA = "osiris.credential-broker/v1"
MAX_FILE_BYTES = 1024 * 1024
_KEY = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")

#: Named adapters only. There is deliberately no wildcard/all scope.
DEFAULT_SCOPES: Mapping[str, Tuple[str, ...]] = {
    "github": ("GITHUB_TOKEN", "GH_TOKEN"),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "openai": ("OPENAI_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "qwen": ("DASHSCOPE_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY",),
    "supabase": ("SUPABASE_URL", "SUPABASE_ANON_KEY", "OSIRIS_SUPABASE_URL", "OSIRIS_SUPABASE_ANON_KEY"),
    "supabase_service": ("OSIRIS_SUPABASE_URL", "OSIRIS_SUPABASE_SERVICE_KEY"),
    "supabase_local": ("OSIRIS_SUPABASE_LOCAL_URL", "OSIRIS_SUPABASE_LOCAL_SECRET_KEY",
                       "OSIRIS_SUPABASE_LOCAL_ANON_KEY"),
    "vercel": ("VERCEL_TOKEN", "VERCEL_API_TOKEN"),
}


class CredentialError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _home() -> Path:
    env = os.environ.get("OSIRIS_HOME")
    return (Path(env).expanduser() if env else Path.home() / ".osiris").resolve()


def _digest10(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


@dataclass(frozen=True)
class CredentialEntry:
    name: str
    length: int
    sha256_10: str


class CredentialBroker:
    def __init__(self, env_file: Path | str, *, scopes: Optional[Mapping[str, Sequence[str]]] = None,
                 receipt_path: Optional[Path | str] = None) -> None:
        self.env_file = Path(env_file).expanduser().resolve()
        self.scopes: Dict[str, Tuple[str, ...]] = {
            str(scope): tuple(str(name) for name in names)
            for scope, names in (scopes or DEFAULT_SCOPES).items()
        }
        if "all" in self.scopes or "*" in self.scopes:
            raise CredentialError("WILDCARD_SCOPE_REFUSED", "an all/* credential scope is not allowed")
        self.receipt_path = Path(receipt_path).expanduser().resolve() if receipt_path else \
            _home() / "credentials" / "access.jsonl"
        self._values: Dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.env_file.is_file():
            raise CredentialError("ENV_FILE_MISSING", f"{self.env_file.name} is not present")
        size = self.env_file.stat().st_size
        if size > MAX_FILE_BYTES:
            raise CredentialError("ENV_FILE_TOO_LARGE", f"{size} bytes")
        values: Dict[str, str] = {}
        for lineno, raw in enumerate(self.env_file.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            match = _KEY.match(line)
            if not match:
                raise CredentialError("MALFORMED_LINE", f"line {lineno} is not KEY=VALUE")
            name, value = match.group(1), _unquote(match.group(2))
            if name in values:
                raise CredentialError("DUPLICATE_KEY", f"{name} appears more than once")
            values[name] = value
        self._values = values

    def __repr__(self) -> str:
        return f"CredentialBroker(names={len(self._values)}, scopes={sorted(self.scopes)})"

    def __str__(self) -> str:
        return self.__repr__()

    def describe(self) -> Tuple[CredentialEntry, ...]:
        return tuple(
            CredentialEntry(name, len(value), _digest10(value))
            for name, value in sorted(self._values.items())
        )

    def names(self) -> Tuple[str, ...]:
        return tuple(sorted(self._values))

    def get(self, name: str, scope: str) -> str:
        if scope not in self.scopes:
            raise CredentialError("UNKNOWN_SCOPE", f"scope {scope!r} is not configured")
        if name not in self.scopes[scope]:
            raise CredentialError("SCOPE_DENIED", f"{name} is not allowed for scope {scope!r}")
        if name not in self._values:
            raise CredentialError("CREDENTIAL_MISSING", f"{name} is not present")
        value = self._values[name]
        self._receipt(name, scope, value)
        return value

    def child_env(self, scope: str) -> Dict[str, str]:
        """Only the names allowed for one adapter; never the whole environment."""
        if scope not in self.scopes:
            raise CredentialError("UNKNOWN_SCOPE", f"scope {scope!r} is not configured")
        return {name: self._values[name] for name in self.scopes[scope] if name in self._values}

    def _receipt(self, name: str, scope: str, value: str) -> None:
        self.receipt_path.parent.mkdir(parents=True, exist_ok=True)
        row = (f'{{"schema":"{SCHEMA}","ts":{int(time.time())},"name":"{name}",'
               f'"scope":"{scope}","sha256_10":"{_digest10(value)}"}}\n')
        fd = os.open(self.receipt_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(row)
            handle.flush()
            os.fsync(handle.fileno())


def describe_file(env_file: Path | str) -> str:
    """Names, lengths and prefixes only; safe to show an operator."""
    broker = CredentialBroker(env_file)
    lines = ["NAME  LEN  SHA256_10"]
    lines.extend(f"{e.name}  {e.length}  {e.sha256_10}" for e in broker.describe())
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="python -m osiris_cli.credential_broker")
    parser.add_argument("--env-file", required=True)
    parser.add_argument("--describe", action="store_true", help="names, lengths and prefixes only")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.describe:
            print(describe_file(args.env_file))
            return 0
    except CredentialError as exc:
        print(f"REFUSED {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    parser.error("choose --describe; values are never printed")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
