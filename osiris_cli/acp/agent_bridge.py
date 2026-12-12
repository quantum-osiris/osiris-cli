"""Wire ACP ``session/prompt`` to a governed ``osiris_cli.runtime.Agent``.

This module is the seam between the protocol layer and the model. It is import-light and
lazy: the runtime and a chat provider are only resolved on the first prompt, so the stdio
server still starts (and ``--check`` still works) on a host with no credentials.

Governance is not bypassed: each prompt builds an ``Agent`` with a ``GovernanceConfig``
whose ``workspace_root`` is the ACP session's working directory, so tool calls and ledger
writes stay inside the run's governance stack.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Sequence

from .server import PromptHandler
from .session import Session

DEFAULT_ACP_INSTRUCTIONS = (
    "You are OSIRIS answering inside an editor session. Be concise, precise and grounded; "
    "prefer evidence from the workspace over guesses. Do not claim to have run anything you did not run."
)


def _default_governance_factory(cwd: str) -> Any:
    from osiris_cli.runtime import GovernanceConfig

    return GovernanceConfig(workspace_root=cwd)


def _default_client() -> Any:
    from osiris_cli.providers.registry import create_provider, get_active_provider
    from osiris_cli.runtime import ProviderChatClient

    try:
        provider = get_active_provider()
    except Exception:  # noqa: BLE001 - fall back to the local default provider
        provider = create_provider("ollama")
    return ProviderChatClient(provider)


def _history_messages(session: Session) -> list:
    """Rebuild prior turns as runtime messages so the Agent keeps multi-turn context."""
    from osiris_cli.runtime import Message

    out: list = []
    for turn in session.history:
        role = turn.get("role")
        text = turn.get("text", "")
        if role == "user":
            out.append(Message.user(text))
        elif role == "assistant":
            out.append(Message.assistant(text))
    return out


def build_agent_prompt_handler(
    *,
    client: Optional[Any] = None,
    tools: Optional[Sequence[Any]] = None,
    tool_factory: Optional[Callable[[str], Sequence[Any]]] = None,
    instructions: str = DEFAULT_ACP_INSTRUCTIONS,
    governance_factory: Optional[Callable[[str], Any]] = None,
    agent_name: str = "osiris-acp",
) -> PromptHandler:
    """Return a ``PromptHandler`` that answers prompts with a governed ``Agent``.

    ``client`` may be supplied (offline tests use ``osiris_cli.runtime.testing.FakeChatClient``);
    otherwise the active provider is resolved lazily on first use. ``tools`` are passed as-is when
    given; otherwise ``tool_factory(session.cwd)`` supplies per-session tools (default: the
    read-only ``read_file``/``list_files``). ``governance_factory`` takes the session cwd and
    returns a ``GovernanceConfig`` or ``GovernanceStack``.
    """
    from osiris_cli.runtime import Agent

    from .agent_tools import build_readonly_file_tools

    state: dict = {"client": client}
    gov_factory = governance_factory or _default_governance_factory
    factory = tool_factory or build_readonly_file_tools

    def handler(session: Session, text: str) -> str:
        if state["client"] is None:
            state["client"] = _default_client()
        agent_tools = list(tools) if tools is not None else list(factory(session.cwd))
        history = _history_messages(session)
        agent = Agent(
            state["client"],
            name=agent_name,
            instructions=instructions,
            tools=agent_tools,
            governance=gov_factory(session.cwd),
        )
        response = agent.run_sync(history if history else text)
        ev = (getattr(response, "governance", None) or {}).get("evidence") or {}
        if ev.get("decision") == "REJECT":
            findings = ev.get("findings") or []
            reasons = "; ".join(str(f.get("message") or f.get("rule_id") or "unverified claim") for f in findings[:3])
            return f"[SYS-024 CLAIMS FIREWALL REJECTED] Response withheld: {reasons or 'ungrounded claim'}"
        return response.text or ""

    return handler
