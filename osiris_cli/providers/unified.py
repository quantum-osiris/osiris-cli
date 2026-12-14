"""One client interface over every model provider OSIRIS can route to.

Providers: ``ollama`` (local), ``gemini`` (through osiris_cli.gemini_gateway only), ``mistral``,
``qwen`` (DashScope), ``nvidia`` (NVIDIA NIM), ``openai`` and the keyless local OpenAI-compatible servers ``local`` and
``gemma`` (see openai_compat.LOCAL_ENDPOINTS). Which provider and model to use is decided elsewhere
(osiris_cli.skill_router or policy_router); this client only executes an ordered list of targets.

Guarantees, for every provider:
  * structured output: the schema is stated in the system prompt, requested natively where the
    provider supports it, and always enforced locally with schema_guard; a reply that does not
    validate is a failed attempt, never a result;
  * tool calls: offered in each provider's wire format, normalized to ToolCall, and validated
    against the offered schema (tool_shim); unoffered tools and bad arguments are failed attempts;
  * fallback: targets are tried in order; every failure is recorded in ``attempts`` with its reason,
    so a fallback is never silent; when all fail the result is not ok (fail closed);
  * a provider's canned mock output (``is_mock``) is never accepted as a model answer;
  * streaming is incremental for Ollama and OpenAI-compatible servers; Gemini's gateway is
    request/response, so it arrives as one chunk. A stream falls back to the next target only
    before its first text chunk: text already shown is never silently replaced.
"""

from __future__ import annotations

import dataclasses
import json
import os
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence

from .base import BaseModelProvider, FinishReason, Message, ProviderRequest, ProviderResponse
from .openai_compat import (
    KNOWN_ENDPOINTS,
    LOCAL_ENDPOINTS,
    OpenAICompatProvider,
    is_on_device_url,
    local_base_url,
)
from .schema_guard import check_schema, parse_json_text, validate
from .tool_shim import ToolCall, ToolCallError, ToolSpec, normalize, validate_calls, wire_tools

PROVIDERS: Dict[str, str] = {  # name -> tool/wire flavor
    "ollama": "ollama",
    "gemini": "gemini",
    "mistral": "openai",
    "qwen": "openai",
    "nvidia": "openai",
    "openai": "openai",
    "local": "openai",
    "gemma": "openai",
}
CLOUD_PROVIDERS = frozenset({"gemini", "mistral", "qwen", "openai", "nvidia"})

# Names-only environment discovery: these are the variables the router reads. Values are never
# returned; URLs are reported without any userinfo.
ENV_VARIABLES = (
    ("GEMINI_API_KEY", "gemini", True), ("GOOGLE_API_KEY", "gemini", True),
    ("MISTRAL_API_KEY", "mistral", True), ("DASHSCOPE_API_KEY", "qwen", True),
    ("NVIDIA_API_KEY", "nvidia", True),
    ("OPENAI_API_KEY", "openai", True), ("OLLAMA_HOST", "ollama", False),
    ("OSIRIS_LOCAL_BASE_URL", "local", False), ("OSIRIS_GEMMA_ENDPOINT", "gemma", False),
    ("OSIRIS_NO_CLOUD", "policy", False), ("OSIRIS_LOCAL_ONLY", "policy", False),
)


def flavor_of(provider: str) -> str:
    try:
        return PROVIDERS[provider]
    except KeyError:
        raise ValueError(f"unknown provider {provider!r}; expected one of {sorted(PROVIDERS)}") from None


@dataclass(frozen=True)
class Target:
    provider: str
    model: str
    placement: str = "local"

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Target":
        return cls(str(d["provider"]), str(d["model"]), str(d.get("placement", "local")))

    def to_dict(self) -> Dict[str, str]:
        return {"provider": self.provider, "model": self.model, "placement": self.placement}


@dataclass
class Attempt:
    provider: str
    model: str
    ok: bool
    error: str = ""
    duration_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class UnifiedResult:
    ok: bool
    target: Optional[Target]
    content: str = ""
    structured: Any = None
    tool_calls: List[ToolCall] = field(default_factory=list)
    attempts: List[Attempt] = field(default_factory=list)
    raw_tool_calls: Optional[List[Any]] = None
    error: str = ""

    @property
    def fallback_used(self) -> bool:
        return self.ok and len(self.attempts) > 1

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "target": self.target.to_dict() if self.target else None, "content": self.content,
                "structured": self.structured, "tool_calls": [c.to_dict() for c in self.tool_calls],
                "attempts": [a.to_dict() for a in self.attempts], "fallback_used": self.fallback_used,
                "error": self.error}


def default_provider(name: str, model: str) -> BaseModelProvider:
    flavor_of(name)
    if name == "ollama":
        from .ollama_compat import OllamaCompatibilityProvider
        return OllamaCompatibilityProvider(model=model)
    if name == "gemini":
        from .gemini_gateway_provider import GeminiGatewayProvider
        return GeminiGatewayProvider(model=model)
    return OpenAICompatProvider(name, model=model)


def schema_instruction(schema: Mapping[str, Any]) -> str:
    return ("Reply with exactly one JSON object and nothing else. It must validate against this JSON Schema:\n"
            + json.dumps(schema, sort_keys=True, separators=(",", ":")))


class _Rejected(Exception):
    pass


class UnifiedClient:
    def __init__(self, factory: Optional[Callable[[str, str], BaseModelProvider]] = None) -> None:
        self._factory = factory or default_provider

    @classmethod
    def from_broker(cls, broker: Any, *,
                    scopes: Optional[Mapping[str, str]] = None) -> "UnifiedClient":
        """Build providers with only the credentials allowed for each adapter scope.

        ``broker`` is a ``CredentialBroker``-shaped object exposing ``child_env(scope)``.
        No global environment is inherited by the cloud providers.
        """
        mapping = dict(scopes or {"openai": "openai", "mistral": "mistral", "qwen": "qwen",
                                  "nvidia": "nvidia", "gemini": "gemini"})

        def factory(name: str, model: str) -> BaseModelProvider:
            flavor_of(name)
            if name == "ollama":
                from .ollama_compat import OllamaCompatibilityProvider
                return OllamaCompatibilityProvider(model=model)
            if name == "gemini":
                from .gemini_gateway_provider import GeminiGatewayProvider
                return GeminiGatewayProvider(model=model, env=broker.child_env(mapping["gemini"]))
            if name in mapping:
                return OpenAICompatProvider(name, model=model, env=broker.child_env(mapping[name]))
            return default_provider(name, model)

        return cls(factory=factory)

    def _prepare(self, request: ProviderRequest, target: Target, tools: Sequence[ToolSpec],
                 schema: Optional[Mapping[str, Any]]) -> ProviderRequest:
        flavor = flavor_of(target.provider)
        system = request.system
        if schema is not None:
            system = (system + "\n\n" if system else "") + schema_instruction(schema)
        messages = list(request.messages) or [Message("user", request.prompt)]
        return dataclasses.replace(request, model=target.model, system=system, messages=messages, prompt="",
                                   response_schema=dict(schema) if schema is not None else None,
                                   tools=wire_tools(flavor, tools) if tools else None)

    @staticmethod
    def _check(resp: ProviderResponse, flavor: str, tools: Sequence[ToolSpec],
               schema: Optional[Mapping[str, Any]]) -> tuple:
        if resp.is_mock:
            raise _Rejected("mock output is not a model answer")
        if resp.error or not resp.is_success:
            raise _Rejected(resp.error or f"finish_reason={resp.finish_reason.value}")
        calls: List[ToolCall] = []
        if resp.tool_calls:
            if not tools:
                raise _Rejected("the model returned tool calls but no tools were offered")
            try:
                calls = validate_calls(normalize(resp.tool_calls, flavor), tools)
            except ToolCallError as exc:
                raise _Rejected(f"tool call rejected: {exc}") from None
        structured = None
        if schema is not None and not calls:
            try:
                value = resp.structured_output if resp.structured_output is not None else parse_json_text(resp.content)
            except ValueError as exc:
                raise _Rejected(f"reply is not the requested JSON: {exc}") from None
            errors = validate(value, schema)
            if errors:
                raise _Rejected("reply failed its schema: " + "; ".join(errors[:5]))
            structured = value
        return calls, structured

    def complete(self, request: ProviderRequest, targets: Sequence[Target], *, tools: Sequence[ToolSpec] = (),
                 response_schema: Optional[Mapping[str, Any]] = None) -> UnifiedResult:
        """Try ``targets`` in order; return the first reply that passes every check."""
        if response_schema is not None:
            check_schema(response_schema)
        attempts: List[Attempt] = []
        for target in targets:
            t0 = time.monotonic()
            try:
                flavor = flavor_of(target.provider)
                provider = self._factory(target.provider, target.model)
                req = self._prepare(request, target, tools, response_schema)
                chat = getattr(provider, "chat", None) if flavor == "ollama" else None
                resp = chat(req) if callable(chat) else provider.generate(req)
                calls, structured = self._check(resp, flavor, tools, response_schema)
            except (_Rejected, ValueError) as exc:
                attempts.append(Attempt(target.provider, target.model, False, str(exc)[:500],
                                        (time.monotonic() - t0) * 1000))
                continue
            attempts.append(Attempt(target.provider, target.model, True, "", (time.monotonic() - t0) * 1000))
            return UnifiedResult(True, target, resp.content, structured, calls, attempts,
                                 raw_tool_calls=list(resp.tool_calls or []) or None)
        reason = "no targets to try" if not attempts else "every target failed"
        return UnifiedResult(False, None, attempts=attempts, error=reason)

    def stream(self, request: ProviderRequest, targets: Sequence[Target]) -> "StreamRun":
        return StreamRun(self, request, list(targets))


class StreamRun:
    """Iterate to receive text chunks. ``target`` is the provider that produced the text and
    ``attempts`` records every failed provider before it."""

    def __init__(self, client: UnifiedClient, request: ProviderRequest, targets: List[Target]) -> None:
        self._client, self._request, self._targets = client, request, targets
        self.target: Optional[Target] = None
        self.attempts: List[Attempt] = []
        self.error = ""
        self.finish_reason: Optional[FinishReason] = None

    def __iter__(self) -> Iterator[str]:
        for target in self._targets:
            t0 = time.monotonic()
            started = False
            try:
                provider = self._client._factory(target.provider, target.model)
                req = dataclasses.replace(self._client._prepare(self._request, target, (), None), stream=True)
                chunks = provider.stream_chat(req) if hasattr(provider, "stream_chat") else provider.stream(req)
                for chunk in chunks:
                    if chunk.is_final and chunk.finish_reason in (FinishReason.ERROR, FinishReason.TIMEOUT):
                        error = str((chunk.metadata or {}).get("error") or chunk.finish_reason.value)
                        if started:  # text was already shown: report, do not switch providers mid-answer
                            self.target, self.error, self.finish_reason = target, error, chunk.finish_reason
                            self.attempts.append(Attempt(target.provider, target.model, False, error[:500],
                                                         (time.monotonic() - t0) * 1000))
                            return
                        raise _Rejected(error)
                    if chunk.text:
                        if not started:
                            started, self.target = True, target
                        yield chunk.text
                    if chunk.is_final:
                        break
            except (_Rejected, ValueError, OSError) as exc:
                self.attempts.append(Attempt(target.provider, target.model, False, str(exc)[:500],
                                             (time.monotonic() - t0) * 1000))
                if started:  # never replace text that was already shown with another provider's
                    self.target, self.error, self.finish_reason = target, str(exc)[:500], FinishReason.ERROR
                    return
                continue
            if not started:
                self.attempts.append(Attempt(target.provider, target.model, False, "empty reply",
                                             (time.monotonic() - t0) * 1000))
                continue
            self.attempts.append(Attempt(target.provider, target.model, True, "", (time.monotonic() - t0) * 1000))
            self.finish_reason = FinishReason.STOP
            return
        self.error = "every target failed" if self._targets else "no targets to try"


# ── multi-round tool conversations ──
def assistant_turn(flavor: str, content: str, calls: Sequence[ToolCall]) -> Message:
    """The model's tool-calling turn, in the shape its provider expects to see replayed."""
    if flavor == "gemini":
        return Message("assistant", content, {"gemini_parts": [
            {"functionCall": {"name": c.name, "args": c.arguments}} for c in calls]})
    if flavor == "ollama":
        return Message("assistant", content, {"tool_calls": [
            {"function": {"name": c.name, "arguments": c.arguments}} for c in calls]})
    return Message("assistant", content, {"tool_calls": [
        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
        for c in calls]})


def tool_turn(call: ToolCall, result: Any) -> Message:
    return Message("tool", json.dumps(result, sort_keys=True, ensure_ascii=False),
                   {"tool_call_id": call.id, "name": call.name})


# ── names-only environment discovery ──
def _public_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def env_discovery(env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Which provider credentials and endpoints are configured. Never returns a secret value."""
    from .ollama_compat import ollama_base_url
    from .policy_router import cloud_disabled
    env = os.environ if env is None else env
    variables = [{"name": name, "provider": prov, "secret": secret, "set": bool((env.get(name) or "").strip())}
                 for name, prov, secret in ENV_VARIABLES]
    no_cloud = cloud_disabled(env)
    providers: Dict[str, Dict[str, Any]] = {
        "ollama": {"configured": True, "placement": "local",
                   "endpoint": _public_url(ollama_base_url(env.get("OLLAMA_HOST", ""))),
                   "via": "OLLAMA_HOST" if (env.get("OLLAMA_HOST") or "").strip() else "default"},
    }
    gem = any((env.get(k) or "").strip() for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"))
    providers["gemini"] = {"configured": gem, "placement": "cloud", "via": "osiris_cli.gemini_gateway"}
    for name, spec in KNOWN_ENDPOINTS.items():
        providers[name] = {"configured": bool((env.get(spec["key_env"]) or "").strip()), "placement": "cloud",
                           "key_env": spec["key_env"],
                           "endpoint": _public_url(env.get(f"OSIRIS_{name.upper()}_BASE_URL") or spec["base_url"])}
    for name in LOCAL_ENDPOINTS:
        url = local_base_url(name, env)
        placement = None if not url else ("local" if is_on_device_url(url) else "cloud")
        providers[name] = {"configured": bool(url), "placement": placement,
                           "endpoint": _public_url(url) if url else None,
                           "base_url_env": LOCAL_ENDPOINTS[name]["base_url_env"]}
    for info in providers.values():
        # "permitted": configured and allowed by policy. Reachability is not checked here
        # (no network); `osiris providers health` probes it.
        info["permitted"] = bool(info["configured"]) and not (no_cloud and info["placement"] == "cloud")
    return {"schema": "osiris.provider-env.v1", "network_checked": False, "cloud_disabled": no_cloud,
            "variables": variables, "providers": providers}
