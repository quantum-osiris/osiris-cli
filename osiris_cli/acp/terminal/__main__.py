"""``python -m osiris_cli.acp.terminal``: OSIRIS as Intelligent Terminal's agent, over stdio."""

from __future__ import annotations

import argparse
import io
import json
import logging
import logging.handlers
import sys
import time
from typing import Callable, Optional, Sequence

from . import routing
from .server import TerminalServer


def _file_log() -> Callable[[str], None]:
    """Lines to ``$OSIRIS_HOME/logs/terminal-agent.log``: the terminal shows an agent's stderr only
    when it fails to start."""
    path = routing.bench_path().parent.parent / "logs" / "terminal-agent.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=512_000, backupCount=1, encoding="utf-8")
    except OSError:
        return lambda line: print(line, file=sys.stderr, flush=True)
    formatter = logging.Formatter("%(asctime)sZ [%(process)d] %(message)s", "%Y-%m-%dT%H:%M:%S")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logger = logging.getLogger("osiris.terminal")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    return logger.info


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="osiris-terminal-agent", description=__doc__)
    parser.add_argument("--check", action="store_true", help="print which models would be used, and exit")
    parser.add_argument("--explain", metavar="REQUEST", help="show how OSIRIS reads a request, without a model, and exit")
    args = parser.parse_args(argv)
    if args.check or args.explain is not None:
        from . import intent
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
        TerminalServer(log=_file_log()).serve_forever(reader, writer)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
