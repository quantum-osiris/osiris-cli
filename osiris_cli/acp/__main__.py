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
  osiris-acp --check         Print a JSON health report and exit.
  osiris-acp --version       Print the version and exit.
  osiris-acp --help          Show this message.

Environment:
  OSIRIS_ACP_TOOLSETS        Comma-separated toolset override for the default toolset list.
  OSIRIS_ACP_DISABLED        Comma-separated toolsets to remove from the enabled set.
"""


def _split_csv(value: Optional[str]) -> Optional[List[str]]:
    if not value:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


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

    prompt_handler = None
    if "--agent" in args:
        from .agent_bridge import build_agent_prompt_handler

        prompt_handler = build_agent_prompt_handler()

    server = _build_default_server(prompt_handler=prompt_handler)

    if "--check" in args:
        report = {
            "server": {"name": server.server_name, "version": server.server_version},
            "protocolVersion": server.protocol_version,
            "toolsets": list(server.enabled_toolsets),
            "tools": [t.name for t in server.list_tools()],
            "transport": "stdio",
        }
        print(json.dumps(report, ensure_ascii=False))
        return 0

    try:
        server.serve_forever(sys.stdin, sys.stdout)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
