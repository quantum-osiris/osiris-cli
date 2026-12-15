"""``osiris-acp`` / ``python -m osiris_cli.acp``: run the ACP stdio server.

stdout carries only JSON-RPC frames; logs and errors go to stderr. ``--check`` prints a
one-shot JSON health report and exits, for non-interactive verification.
"""

from __future__ import annotations

import json
import sys
from typing import List, Optional, Sequence

from .server import ACPServer, build_server
from .tools import read_only_file_tools

_USAGE = """osiris-acp -- Agent Client Protocol server over stdio

Usage:
  osiris-acp                 Run the stdio ACP server (JSON-RPC on stdin/stdout).
  osiris-acp --agent         Answer prompts with a governed OSIRIS runtime Agent (needs a provider).
  osiris-acp --model NAME    Same, answered by Ollama model NAME (e.g. qwen3:8b); implies --agent.
  osiris-acp --check         Print a JSON health report and exit (with --agent: the model too).
  osiris-acp --version       Print the version and exit.
  osiris-acp --help          Show this message.

With --agent, a real model must be available before the server starts: an installed Ollama
model named by --model or OSIRIS_ACP_MODEL, or else an active provider that is not in mock
mode. Otherwise it exits with status 2 and the reason on stderr; it never answers with a mock.

Environment:
  OSIRIS_ACP_MODEL           Ollama model for --agent when --model is not given.
  OLLAMA_HOST                Ollama server (default http://localhost:11434).
  OSIRIS_ACP_TOOLSETS        Comma-separated toolset override for the default toolset list.
  OSIRIS_ACP_DISABLED        Comma-separated toolsets to remove from the enabled set.
"""


def _split_csv(value: Optional[str]) -> Optional[List[str]]:
    if not value:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def _option_value(args: Sequence[str], name: str) -> Optional[str]:
    """Return the value of ``NAME VALUE`` or ``NAME=VALUE``; ``None`` when the option is absent."""
    for i, arg in enumerate(args):
        if arg == name:
            if i + 1 >= len(args) or args[i + 1].startswith("-"):
                raise ValueError(f"{name} needs a value")
            return args[i + 1]
        if arg.startswith(name + "="):
            value = arg[len(name) + 1:]
            if not value:
                raise ValueError(f"{name} needs a value")
            return value
    return None


def _build_default_server(prompt_handler=None) -> ACPServer:
    import os

    return build_server(
        tools=read_only_file_tools(),
        platform_toolsets=_split_csv(os.environ.get("OSIRIS_ACP_TOOLSETS")),
        disabled_toolsets=_split_csv(os.environ.get("OSIRIS_ACP_DISABLED")),
        prompt_handler=prompt_handler,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if "--help" in args or "-h" in args:
        print(_USAGE)
        return 0
    if "--version" in args:
        print(f"osiris-acp {ACPServer.server_version}")
        return 0

    try:
        model = _option_value(args, "--model")
    except ValueError as exc:
        print(f"osiris-acp: {exc}", file=sys.stderr)
        return 2

    prompt_handler = None
    agent_info = None
    if "--agent" in args or model is not None:
        from .agent_bridge import AgentModelError, build_agent_prompt_handler, resolve_agent_client

        try:
            client, agent_info = resolve_agent_client(model)
        except AgentModelError as exc:
            print(f"osiris-acp: --agent: {exc}", file=sys.stderr)
            return 2
        prompt_handler = build_agent_prompt_handler(client=client)

    server = _build_default_server(prompt_handler=prompt_handler)

    if "--check" in args:
        report = {
            "server": {"name": server.server_name, "version": server.server_version},
            "protocolVersion": server.protocol_version,
            "toolsets": list(server.enabled_toolsets),
            "tools": [t.name for t in server.list_tools()],
            "transport": "stdio",
        }
        if agent_info is not None:
            report["agent"] = agent_info
        print(json.dumps(report, ensure_ascii=False))
        return 0

    try:
        server.serve_forever(sys.stdin, sys.stdout)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
