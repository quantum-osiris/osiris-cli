"""``python -m osiris_cli.acp.terminal``: OSIRIS as Intelligent Terminal's agent, over stdio."""

from __future__ import annotations

import argparse
import io
import json
import sys
from typing import Optional, Sequence

from .server import TerminalServer


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="osiris-terminal-agent", description=__doc__)
    parser.add_argument("--check", action="store_true", help="print which models would be used, and exit")
    parser.add_argument("--explain", metavar="REQUEST", help="show how OSIRIS reads a request, without a model, and exit")
    args = parser.parse_args(argv)
    if args.check or args.explain is not None:
        from . import intent, routing
        from .context import PLANNER, TerminalTurn

        if args.explain is not None:
            import os

            turn = TerminalTurn(PLANNER, args.explain, "wsl:bash", os.getcwd())
            print(json.dumps(intent.summary(intent.deduce(turn)), indent=2))
            return 0
        routes = {}
        for kind in routing.ROLE:
            try:
                route = routing.choose(kind, "")
                routes[kind] = {"model": route.model, "why": route.why}
            except routing.NoModel as exc:
                routes[kind] = {"error": str(exc)}
        print(json.dumps({"server": TerminalServer.server_name, "routes": routes}, indent=2))
        return 0 if all("model" in r for r in routes.values()) else 1
    # The protocol is UTF-8 whatever the locale wsl.exe started us with.
    reader = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    writer = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    sys.stdout = sys.stderr  # a stray print must not corrupt the protocol
    try:
        TerminalServer().serve_forever(reader, writer)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
