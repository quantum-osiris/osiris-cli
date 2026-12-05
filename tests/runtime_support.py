"""Shared helpers for the osiris_cli.runtime tests: a workspace, a private ledger and a governance
config that never touches the real $OSIRIS_HOME."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from osiris_cli.runtime import GovernanceConfig
from osiris_cli.task_context import TaskLedger


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def governed(tmp_path: Path, **overrides: Any) -> GovernanceConfig:
    """A GovernanceConfig whose workspace, task ledger and exchange log all live under tmp_path."""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    fields = dict(workspace_root=str(workspace), ledger_path=str(tmp_path / "home" / "tasks" / "task_runs.jsonl"),
                  exchange_log=str(tmp_path / "home" / "living" / "exchanges.jsonl"))
    fields.update(overrides)
    return GovernanceConfig(**fields)


def ledger(config: GovernanceConfig) -> TaskLedger:
    return TaskLedger(config.resolved_ledger_path())


def entries(config: GovernanceConfig) -> list:
    return list(ledger(config).entries())
