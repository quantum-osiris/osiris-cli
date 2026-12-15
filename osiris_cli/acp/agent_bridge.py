"""Wire ACP ``session/prompt`` to a governed ``osiris_cli.runtime.Agent``.

This module is the seam between the protocol layer and the model. It is import-light: the
runtime and a chat provider are resolved only when needed, so the stdio server still starts
(and ``--check`` still works) on a host with no credentials when ``--agent`` is not used. The
``--agent`` CLI resolves the model before serving, so a misconfiguration fails at startup.

Only real models answer. ``--model``/``OSIRIS_ACP_MODEL`` names an Ollama model that must be
installed in the running daemon; without one, the active OSIRIS provider is used only if it is
not in mock mode. Nothing here falls back to a mock or a different model.

Governance is not bypassed: each prompt builds an ``Agent`` with a ``GovernanceConfig``
whose ``workspace_root`` is the ACP session's working directory, so tool calls and ledger
writes stay inside the run's governance stack.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from .server import PromptHandler
from .session import Session

# Reasoning models (e.g. qwen3) spend output tokens and seconds thinking before they answer;
# the runtime's 60 s / 1024-token client defaults cut longer answers off.
DEFAULT_ACP_TIMEOUT_S = 300.0
DEFAULT_ACP_MAX_TOKENS = 4096


class AgentModelError(RuntimeError):
    """No real model is available for the ACP agent. Raised instead of answering with a mock."""


DEFAULT_ACP_INSTRUCTIONS = (
    "You are OSIRIS answering inside an editor session. Be concise, precise and grounded; "
    "prefer evidence from the workspace over guesses. Do not claim to have run anything you did not run."
)


def _default_governance_factory(cwd: str) -> Any:
    from osiris_cli.runtime import GovernanceConfig

    return GovernanceConfig(workspace_root=cwd)


def _is_mock(provider: Any) -> bool:
    # GemmaProvider is the only provider with a canned-output mode (it sets ``is_mock``).
    return getattr(provider, "mode", None) == "mock"


def _is_installed(name: str, installed: Sequence[str]) -> bool:
    accepted = {name} if ":" in name else {name, f"{name}:latest"}
    return any(candidate in accepted for candidate in installed)


def resolve_agent_client(model: Optional[str] = None) -> Tuple[Any, Dict[str, Any]]:
    """Return ``(chat_client, info)`` backed by a real model, or raise :class:`AgentModelError`.

    ``model`` (else ``OSIRIS_ACP_MODEL``) is an Ollama model name, checked against the models
    installed in the daemon at ``OLLAMA_HOST`` (default ``http://localhost:11434``). With no
    model named, the active OSIRIS provider is accepted unless it is in mock mode.
    """
    from osiris_cli.runtime import ProviderChatClient

    name = model or os.environ.get("OSIRIS_ACP_MODEL") or None
    if name:
        from osiris_cli.providers.ollama_compat import OllamaCompatibilityProvider

        provider = OllamaCompatibilityProvider(model=name, timeout=DEFAULT_ACP_TIMEOUT_S)
        installed = provider.installed_model_names()
        if not installed:
            raise AgentModelError(
                f"no Ollama models reachable at {provider.host}; start Ollama or set OLLAMA_HOST"
            )
        if not _is_installed(name, installed):
            raise AgentModelError(
                f"model {name!r} is not installed in Ollama at {provider.host}; "
                f"installed: {', '.join(sorted(installed))}"
            )
        client = ProviderChatClient(
            provider, model=name, timeout=DEFAULT_ACP_TIMEOUT_S, max_tokens=DEFAULT_ACP_MAX_TOKENS
        )
        return client, {"provider": "ollama", "model": name, "host": provider.host}

    from osiris_cli.providers.registry import get_active_provider

    provider = get_active_provider()
    if _is_mock(provider):
        raise AgentModelError(
            f"the active provider ({type(provider).__name__}) is in mock mode and will not answer; "
            "name a real model with --model <ollama model> (e.g. --model qwen3:8b) or OSIRIS_ACP_MODEL"
        )
    client = ProviderChatClient(
        provider, timeout=DEFAULT_ACP_TIMEOUT_S, max_tokens=DEFAULT_ACP_MAX_TOKENS
    )
    return client, {"provider": client.provider_name, "model": client.model_id}


def _default_client() -> Any:
    return resolve_agent_client()[0]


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
    model: Optional[str] = None,
) -> PromptHandler:
    """Return a ``PromptHandler`` that answers prompts with a governed ``Agent``.

    ``client`` may be supplied (offline tests use ``osiris_cli.runtime.testing.FakeChatClient``);
    otherwise :func:`resolve_agent_client` (``model``, else ``OSIRIS_ACP_MODEL``, else a non-mock
    active provider) is resolved on first use and fails the prompt if no real model is available.
    ``tools`` are passed as-is when given; otherwise ``tool_factory(session.cwd)`` supplies
    per-session tools (default: the read-only ``read_file``/``list_files``).
    ``governance_factory`` takes the session cwd and returns a ``GovernanceConfig`` or
    ``GovernanceStack``.
    """
    from osiris_cli.runtime import Agent

    from .agent_tools import build_readonly_file_tools

    state: dict = {"client": client}
    gov_factory = governance_factory or _default_governance_factory
    factory = tool_factory or build_readonly_file_tools

    def handler(session: Session, text: str) -> str:
        if state["client"] is None:
            state["client"] = resolve_agent_client(model)[0]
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
