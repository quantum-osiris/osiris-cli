"""A governed agent with one tool, end to end.

    python -m osiris_cli.runtime.demo --fake                 # scripted model, no Ollama needed
    python -m osiris_cli.runtime.demo --model qwen2.5-coder:7b

The agent may call ``count_lines`` (a read-only tool confined to the workspace) to answer how many
lines a file has. With a real model the demo first checks that Ollama is reachable and the model is
installed; nothing is written to the task ledger unless that check passes. It prints the answer,
the run's status, what governance decided, and whether the task ledger still verifies.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List, Optional, Sequence

from . import Agent, GovernanceConfig, ProviderChatClient, tool
from ._types import (
    FINISH_TOOL_CALLS,
    ROLE_ASSISTANT,
    ROLE_TOOL,
    ChatResponse,
    Content,
    Message,
    UsageDetails,
)
from .testing import FakeChatClient


def make_count_lines(root: Path):
    @tool(effects=("read",), path_params=("path",))
    def count_lines(path: str) -> int:
        """Count the lines in a text file in the workspace (path relative to the workspace)."""
        with open(root / path, encoding="utf-8", errors="replace") as f:
            return sum(1 for _ in f)
    return count_lines


def fake_model(target: str) -> FakeChatClient:
    def first(messages: Sequence[Message], tools: Sequence[Any], options: Any) -> ChatResponse:
        call = Content.from_function_call("call_1", "count_lines", {"path": target})
        return ChatResponse([Message(ROLE_ASSISTANT, [call])], model_id="fake-model",
                            finish_reason=FINISH_TOOL_CALLS, usage=UsageDetails(40, 12))

    def second(messages: Sequence[Message], tools: Sequence[Any], options: Any) -> ChatResponse:
        results = [c for m in messages if m.role == ROLE_TOOL for c in m.function_results]
        last = results[-1]
        text = (f"{target} has {last.result} lines." if not last.exception
                else f"I could not count the lines: {last.exception}")
        return ChatResponse([Message.assistant(text)], model_id="fake-model", usage=UsageDetails(60, 9))

    return FakeChatClient([first, second], model_id="fake-model")


def ollama_model(model: str, host: Optional[str]) -> ProviderChatClient:
    from osiris_cli.providers.ollama_compat import OllamaCompatibilityProvider

    provider = OllamaCompatibilityProvider(host=host, model=model, timeout=180.0)
    installed = provider.installed_model_names()
    if not installed:
        raise SystemExit(f"Ollama is not reachable at {provider.host}; start it (ollama serve) and retry.")
    if model not in installed:
        raise SystemExit(f"Model {model!r} is not installed in Ollama (installed: {', '.join(installed)}); "
                         f"run: ollama pull {model}")
    return ProviderChatClient(provider, model=model, flavor="ollama", timeout=180.0)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m osiris_cli.runtime.demo", description=__doc__.split("\n\n")[0])
    parser.add_argument("--fake", action="store_true", help="use a scripted model instead of Ollama")
    parser.add_argument("--model", default="qwen2.5-coder:7b", help="Ollama model tag (default: %(default)s)")
    parser.add_argument("--host", default=None, help="Ollama base URL (default: $OLLAMA_HOST or localhost)")
    parser.add_argument("--workspace", default=".", help="workspace root the tool may read (default: cwd)")
    parser.add_argument("--file", default="README.md", help="file to ask about (default: %(default)s)")
    args = parser.parse_args(argv)

    root = Path(args.workspace).resolve()
    client = fake_model(args.file) if args.fake else ollama_model(args.model, args.host)
    config = GovernanceConfig(workspace_root=str(root))
    agent = Agent(client, name="runtime-demo", tools=[make_count_lines(root)], governance=config,
                  instructions="Answer with the count_lines tool; never guess a number.")
    response = agent.run_sync(f"How many lines are in {args.file}? Use the count_lines tool.")

    from osiris_cli.task_context import TaskLedger
    verification = TaskLedger(config.resolved_ledger_path()).verify()
    print(response.text or "(no answer)")
    print(json.dumps({
        "status": response.status, "run_id": response.run_id, "model": response.model_id,
        "evidence": response.governance.get("evidence", {}).get("decision"),
        "refusals": response.governance.get("refusals", []),
        "spans": [f"{s['operation']}:{s['status']}" for s in response.telemetry],
        "ledger": config.resolved_ledger_path(),
        "ledger_intact": verification.get("intact"),
    }, indent=2))
    return 0 if response.status == "SUCCESS" and verification.get("intact") else 1


if __name__ == "__main__":
    sys.exit(main())
