# Portions adapted from microsoft/agent-framework@567e4d458b59b83ac9b19088a43a2853094c6df1
# python/packages/core/agent_framework/_clients.py (the chat-client protocol: one async call for a
# whole response and one for streamed updates) and python/packages/anthropic (message and tool-use
# mapping for the Anthropic Messages API). MIT License, Copyright (c) Microsoft Corporation.
# See THIRD_PARTY_NOTICES.md and PORT_MAP.md.
"""Chat clients: the runtime's view of a model.

``ProviderChatClient`` wraps any existing ``osiris_cli.providers`` provider (Ollama,
OpenAI-compatible, Gemini compatibility, Gemma) instead of replacing it: messages and tools are
translated to the provider's ``ProviderRequest`` and tool wire format by ``tool_shim``, and tool
calls coming back are normalized by ``tool_shim.normalize`` (malformed ones fail closed).
``AnthropicChatClient`` talks to the Anthropic Messages API through the official ``anthropic``
package when it is installed; nothing here reads or prints an API key.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Sequence, Tuple

from osiris_cli.providers.base import FinishReason, ProviderRequest
from osiris_cli.providers.base import Message as ProviderMessage
from osiris_cli.providers.tool_shim import ToolCallError, normalize, wire_tools

from ._types import (
    FINISH_ERROR,
    FINISH_LENGTH,
    FINISH_STOP,
    FINISH_TOOL_CALLS,
    ROLE_ASSISTANT,
    ROLE_SYSTEM,
    ROLE_TOOL,
    ROLE_USER,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    UsageDetails,
    canonical_json,
)


class ChatClientError(RuntimeError):
    """The model call failed or returned something that cannot be trusted."""


class ChatClient(ABC):
    """A model. ``provider_name`` and ``model_id`` feed telemetry and provenance."""

    provider_name: str = "unknown"
    model_id: str = ""

    @abstractmethod
    async def get_response(self, messages: Sequence[Message], *, tools: Sequence[Any] = (),
                           options: Optional[Mapping[str, Any]] = None) -> ChatResponse:
        """One complete model response to ``messages``, offering ``tools`` (FunctionTools)."""

    async def get_streaming_response(self, messages: Sequence[Message], *, tools: Sequence[Any] = (),
                                     options: Optional[Mapping[str, Any]] = None) -> AsyncIterator[ChatResponseUpdate]:
        """Streamed updates. Clients without native streaming yield their whole response once."""
        response = await self.get_response(messages, tools=tools, options=options)
        for message in response.messages:
            yield ChatResponseUpdate(contents=list(message.contents), role=message.role,
                                     model_id=response.model_id, finish_reason=response.finish_reason)


_FINISH_FROM_PROVIDER = {
    FinishReason.STOP: FINISH_STOP, FinishReason.LENGTH: FINISH_LENGTH, FinishReason.TOOL_CALL: FINISH_TOOL_CALLS,
}


def split_system(messages: Sequence[Message]) -> Tuple[str, List[Message]]:
    """System messages joined into one instruction text, and the rest in order."""
    system = "\n\n".join(m.text for m in messages if m.role == ROLE_SYSTEM and m.text)
    return system, [m for m in messages if m.role != ROLE_SYSTEM]


class ProviderChatClient(ChatClient):
    """Adapts a ``BaseModelProvider`` to the chat-client protocol.

    ``flavor`` is the tool wire format: ``"ollama"`` for the Ollama provider (whose ``chat`` method
    carries tools), ``"openai"`` for OpenAI-compatible servers. Provider calls are blocking, so they
    run in a worker thread."""

    def __init__(self, provider: Any, *, model: Optional[str] = None, flavor: Optional[str] = None,
                 temperature: float = 0.2, max_tokens: int = 1024, timeout: float = 60.0) -> None:
        self.provider = provider
        self.flavor = flavor or ("ollama" if type(provider).__name__.lower().startswith("ollama") else "openai")
        if self.flavor not in ("ollama", "openai"):
            raise ValueError("flavor must be 'ollama' or 'openai'")
        self.model_id = model or getattr(provider, "model", "") or getattr(provider, "selected_model", "") or ""
        self.provider_name = getattr(provider, "name", "") or type(provider).__name__
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout

    def _wire_call(self, call: Content) -> Dict[str, Any]:
        args: Any = call.arguments if self.flavor == "ollama" else canonical_json(call.arguments)
        return {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": args}}

    def to_request(self, messages: Sequence[Message], tools: Sequence[Any] = (),
                   options: Optional[Mapping[str, Any]] = None) -> ProviderRequest:
        opts = dict(options or {})
        system, rest = split_system(messages)
        out: List[ProviderMessage] = []
        for m in rest:
            if m.role == ROLE_TOOL:
                for r in m.function_results:
                    meta = {"tool_call_id": r.call_id}
                    if r.name:
                        meta["name"] = r.name
                    out.append(ProviderMessage("tool", r.result_text(), meta))
                continue
            meta: Dict[str, Any] = {}
            if m.role == ROLE_ASSISTANT and m.function_calls:
                meta["tool_calls"] = [self._wire_call(c) for c in m.function_calls]
            out.append(ProviderMessage(m.role, m.text, meta))
        specs = [t.spec for t in tools]
        return ProviderRequest(
            messages=out, system=system, model=opts.get("model") or self.model_id or None,
            temperature=float(opts.get("temperature", self.temperature)),
            max_tokens=int(opts.get("max_tokens", self.max_tokens)),
            tools=wire_tools(self.flavor, specs) if specs else None, timeout=float(opts.get("timeout", self.timeout)),
        )

    def _call(self):
        chat = getattr(self.provider, "chat", None)
        return chat if callable(chat) else self.provider.generate

    async def get_response(self, messages: Sequence[Message], *, tools: Sequence[Any] = (),
                           options: Optional[Mapping[str, Any]] = None) -> ChatResponse:
        request = self.to_request(messages, tools, options)
        response = await asyncio.to_thread(self._call(), request)
        if response.error or not response.is_success:
            raise ChatClientError(f"{self.provider_name}: {response.error or response.finish_reason.value}")
        try:
            calls = normalize(response.tool_calls, self.flavor)
        except ToolCallError as exc:
            raise ChatClientError(f"{self.provider_name}: malformed tool call ({exc})") from None
        contents: List[Content] = []
        if response.content:
            contents.append(Content.from_text(response.content))
        contents.extend(Content.from_function_call(c.id, c.name, c.arguments) for c in calls)
        usage = UsageDetails(response.prompt_eval_count or None, response.eval_count or None)
        finish = FINISH_TOOL_CALLS if calls else _FINISH_FROM_PROVIDER.get(response.finish_reason, FINISH_ERROR)
        return ChatResponse([Message(ROLE_ASSISTANT, contents)], model_id=response.model or self.model_id,
                            finish_reason=finish, usage=usage, response_id=response.request_id)

    async def get_streaming_response(self, messages: Sequence[Message], *, tools: Sequence[Any] = (),
                                     options: Optional[Mapping[str, Any]] = None) -> AsyncIterator[ChatResponseUpdate]:
        """Text chunks as the provider produces them. Streaming carries text only; the tool loop
        uses ``get_response``."""
        request = self.to_request(messages, tools, options)
        request.stream = True
        stream_fn = getattr(self.provider, "stream_chat", None) if request.messages else None
        if not callable(stream_fn):
            stream_fn = self.provider.stream
        loop = asyncio.get_running_loop()
        queue: "asyncio.Queue[Any]" = asyncio.Queue()
        done = object()

        def produce() -> None:
            try:
                for chunk in stream_fn(request):
                    loop.call_soon_threadsafe(queue.put_nowait, chunk)
            except Exception as exc:  # surfaced to the consumer below
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, done)

        worker = loop.run_in_executor(None, produce)
        try:
            while True:
                item = await queue.get()
                if item is done:
                    break
                if isinstance(item, Exception):
                    raise ChatClientError(f"{self.provider_name}: stream failed ({item})") from item
                finish = _FINISH_FROM_PROVIDER.get(item.finish_reason) if item.finish_reason else None
                if item.finish_reason is not None and finish is None:
                    raise ChatClientError(f"{self.provider_name}: stream ended with {item.finish_reason.value}")
                yield ChatResponseUpdate(contents=[Content.from_text(item.text)] if item.text else [],
                                         model_id=self.model_id, finish_reason=finish)
        finally:
            await worker


_ANTHROPIC_STOP = {"end_turn": FINISH_STOP, "stop_sequence": FINISH_STOP, "tool_use": FINISH_TOOL_CALLS,
                   "max_tokens": FINISH_LENGTH}


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


class AnthropicChatClient(ChatClient):
    """The Anthropic Messages API. ``model`` is required: no model id is assumed. Pass ``client``
    (an ``anthropic.Anthropic`` or any object with the same ``messages.create``) to inject one;
    otherwise the ``anthropic`` package is imported on first use."""

    provider_name = "anthropic"

    def __init__(self, model: str, *, client: Any = None, max_tokens: int = 1024,
                 temperature: Optional[float] = None) -> None:
        if not model:
            raise ValueError("AnthropicChatClient needs an explicit model id")
        self.model_id = model
        self._client = client
        self.max_tokens = max_tokens
        self.temperature = temperature

    def _sdk(self) -> Any:
        if self._client is None:
            try:
                import anthropic  # type: ignore[import-not-found]
            except ImportError as exc:
                raise ChatClientError("the 'anthropic' package is not installed") from exc
            self._client = anthropic.Anthropic()
        return self._client

    def to_request(self, messages: Sequence[Message], tools: Sequence[Any] = (),
                   options: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        opts = dict(options or {})
        system, rest = split_system(messages)
        wire: List[Dict[str, Any]] = []
        for m in rest:
            if m.role == ROLE_TOOL:
                role = ROLE_USER
                blocks = [{"type": "tool_result", "tool_use_id": r.call_id, "content": r.result_text(),
                           **({"is_error": True} if r.exception else {})} for r in m.function_results]
            else:
                role = m.role
                blocks = [{"type": "text", "text": m.text}] if m.text else []
                if m.role == ROLE_ASSISTANT:
                    blocks += [{"type": "tool_use", "id": c.call_id, "name": c.name, "input": c.arguments}
                               for c in m.function_calls]
            if not blocks:
                continue
            if wire and wire[-1]["role"] == role:
                wire[-1]["content"].extend(blocks)
            else:
                wire.append({"role": role, "content": blocks})
        request: Dict[str, Any] = {"model": opts.get("model") or self.model_id,
                                   "max_tokens": int(opts.get("max_tokens", self.max_tokens)), "messages": wire}
        if system:
            request["system"] = system
        temperature = opts.get("temperature", self.temperature)
        if temperature is not None:
            request["temperature"] = float(temperature)
        if tools:
            request["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                                for t in tools]
        return request

    async def get_response(self, messages: Sequence[Message], *, tools: Sequence[Any] = (),
                           options: Optional[Mapping[str, Any]] = None) -> ChatResponse:
        request = self.to_request(messages, tools, options)
        sdk = self._sdk()
        try:
            response = await asyncio.to_thread(sdk.messages.create, **request)
        except ChatClientError:
            raise
        except Exception as exc:
            raise ChatClientError(f"anthropic: {type(exc).__name__}") from exc
        contents: List[Content] = []
        for block in _field(response, "content", []) or []:
            kind = _field(block, "type")
            if kind == "text":
                contents.append(Content.from_text(_field(block, "text", "")))
            elif kind == "tool_use":
                arguments = _field(block, "input", {}) or {}
                if not isinstance(arguments, Mapping):
                    raise ChatClientError("anthropic: tool_use input is not an object")
                contents.append(Content.from_function_call(_field(block, "id"), _field(block, "name"), dict(arguments)))
        usage_obj = _field(response, "usage")
        usage = UsageDetails(_field(usage_obj, "input_tokens"), _field(usage_obj, "output_tokens")) \
            if usage_obj is not None else UsageDetails()
        stop = _field(response, "stop_reason") or "end_turn"
        finish = _ANTHROPIC_STOP.get(stop, FINISH_ERROR)
        return ChatResponse([Message(ROLE_ASSISTANT, contents)], model_id=_field(response, "model", "") or self.model_id,
                            finish_reason=finish, usage=usage, response_id=_field(response, "id", "") or "")
