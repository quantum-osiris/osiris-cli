"""Gemini through ``osiris_cli.gemini_gateway`` only.

The gateway is the one module allowed to call Google model APIs (enforced by
tests/test_gemini_gateway.py::test_only_the_gateway_talks_to_google_model_apis). This adapter only
builds ``generateContent`` payloads and parses responses; key selection, redaction, the token
budget and the hash-chained call ledger all stay in the gateway.

A model id is always explicit (from routing or the caller): the gateway's built-in default model is
never relied on. ``stream`` returns the whole reply as one chunk, because the gateway is
request/response; ``capabilities().supports_streaming`` says so.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterator, List, Mapping, Optional

from .base import (
    BaseModelProvider,
    ExecutionPlacement,
    FinishReason,
    HealthStatus,
    ProviderCapabilities,
    ProviderHealth,
    ProviderRequest,
    ProviderResponse,
    ProviderStreamChunk,
)
from .tool_shim import gemini_schema

_FINISH = {"STOP": FinishReason.STOP, "MAX_TOKENS": FinishReason.LENGTH}


def build_payload(request: ProviderRequest) -> Dict[str, Any]:
    """ProviderRequest -> generateContent body. ``request.tools`` must already be Gemini-format
    (tool_shim.to_gemini); assistant turns may carry the model's functionCall parts in
    ``metadata["gemini_parts"]`` and tool results are sent back as functionResponse parts."""
    contents: List[Dict[str, Any]] = []
    system_parts = [request.system] if request.system else []
    messages = request.messages or []
    if not messages:
        contents.append({"role": "user", "parts": [{"text": request.prompt}]})
    for m in messages:
        meta = m.metadata or {}
        if m.role == "system":
            system_parts.append(m.content)
        elif m.role == "tool":
            try:
                response: Any = json.loads(m.content)
            except ValueError:
                response = m.content
            if not isinstance(response, dict):
                response = {"content": response}
            contents.append({"role": "user", "parts": [{"functionResponse": {
                "name": meta.get("name", ""), "response": response}}]})
        elif m.role == "assistant" and meta.get("gemini_parts"):
            contents.append({"role": "model", "parts": list(meta["gemini_parts"])})
        else:
            contents.append({"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.content}]})
    config: Dict[str, Any] = {"temperature": request.temperature, "maxOutputTokens": request.max_tokens}
    if request.stop_sequences:
        config["stopSequences"] = list(request.stop_sequences)
    if request.response_schema:
        config["responseMimeType"] = "application/json"
        config["responseSchema"] = gemini_schema(request.response_schema)
    payload: Dict[str, Any] = {"contents": contents, "generationConfig": config}
    if system_parts:
        payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
    if request.tools:
        payload["tools"] = list(request.tools)
    return payload


class GeminiGatewayProvider(BaseModelProvider):
    name = "gemini"

    def __init__(self, model: Optional[str] = None, *, purpose: str = "osiris unified client",
                 env: Optional[Mapping[str, str]] = None, transport: Any = None, ledger: Any = None,
                 budget: Any = None, backend: Optional[str] = None, **_ignored: Any) -> None:
        self.model = model or ""
        self.purpose = purpose
        self.env = env
        self.backend = backend
        self._send_kw: Dict[str, Any] = {k: v for k, v in (("transport", transport), ("ledger", ledger),
                                                             ("budget", budget)) if v is not None}

    def health(self) -> ProviderHealth:
        from osiris_cli import gemini_gateway
        name = gemini_gateway.choose_backend(self.env, self.backend)
        if name is None:
            return ProviderHealth(HealthStatus.NOT_CONFIGURED, False, self.name,
                                  message="no usable Gemini credential (GEMINI_API_KEY / GOOGLE_API_KEY / gcloud)")
        return ProviderHealth(HealthStatus.HEALTHY, True, self.name, selected_model=self.model,
                              details={"backend": name, "network_checked": False})

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(provider_name=self.name, supports_streaming=False,
                                    supports_structured_output=True, supports_tool_calling=True,
                                    supports_token_count=False, supported_models=[], max_context_length=0,
                                    default_placement=ExecutionPlacement.CLOUD,
                                    metadata={"transport": "osiris_cli.gemini_gateway"})

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        from osiris_cli import gemini_gateway
        t0 = time.monotonic()
        model = request.model or self.model
        if not model:
            return ProviderResponse("", "", self.name, request.request_id, FinishReason.ERROR,
                                    error="a Gemini model id is required (route it or pass --model)")
        try:
            resp, meta = gemini_gateway.send(build_payload(request), purpose=self.purpose, model=model,
                                             backend=self.backend, timeout=request.timeout, env=self.env,
                                             **self._send_kw)
        except gemini_gateway.GatewayError as exc:
            return ProviderResponse("", model, self.name, request.request_id, FinishReason.ERROR,
                                    error=str(exc)[:300], total_duration_ms=(time.monotonic() - t0) * 1000)
        cand = (resp.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought"))
        calls = [p for p in parts if "functionCall" in p]
        reason = cand.get("finishReason") or "STOP"
        finish = _FINISH.get(reason, FinishReason.ERROR)
        error = "" if finish != FinishReason.ERROR else f"Gemini finished with {reason}"
        if calls and finish == FinishReason.STOP:
            finish = FinishReason.TOOL_CALL
        structured = None
        if request.response_schema and text:
            try:
                structured = json.loads(text)
            except ValueError:
                structured = None
        usage = meta.get("tokens") or {}
        return ProviderResponse(text, meta.get("model", model), self.name, request.request_id, finish,
                                eval_count=int(usage.get("candidatesTokenCount", 0) or 0),
                                prompt_eval_count=int(usage.get("promptTokenCount", 0) or 0),
                                total_duration_ms=(time.monotonic() - t0) * 1000,
                                structured_output=structured, tool_calls=calls or None, error=error)

    def stream(self, request: ProviderRequest) -> Iterator[ProviderStreamChunk]:
        resp = self.generate(request)
        meta = {"streaming": "single_chunk"}
        if resp.error:
            meta["error"] = resp.error
        if resp.content:
            yield ProviderStreamChunk(resp.content, False, 0, request.request_id, metadata=meta)
        yield ProviderStreamChunk("", True, 1 if resp.content else 0, request.request_id, resp.finish_reason, meta)
