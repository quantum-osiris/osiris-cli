"""OpenAI-compatible chat provider (OpenAI, Mistral AI, and other authorized compatible endpoints).

Credentials are read from the environment only and are never logged or returned. Model ids come
from the provider's live ``/models`` listing; nothing is hard-coded or invented here.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterator, List, Optional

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

# name -> (base_url, api-key env var). Only well-known public endpoints; others need an explicit base_url.
KNOWN_ENDPOINTS: Dict[str, Dict[str, str]] = {
    "openai": {"base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY"},
    "mistral": {"base_url": "https://api.mistral.ai/v1", "key_env": "MISTRAL_API_KEY"},
}


class OpenAICompatProvider(BaseModelProvider):
    def __init__(self, name: str = "openai", base_url: Optional[str] = None, key_env: Optional[str] = None,
                 model: Optional[str] = None, **_ignored: Any) -> None:
        known = KNOWN_ENDPOINTS.get(name, {})
        self.name = name
        self.base_url = (base_url or os.environ.get(f"OSIRIS_{name.upper()}_BASE_URL") or known.get("base_url", "")).rstrip("/")
        self.key_env = key_env or known.get("key_env", f"{name.upper()}_API_KEY")
        self.model = model or os.environ.get(f"OSIRIS_{name.upper()}_MODEL") or ""
        self._cancelled: set = set()

    @property
    def configured(self) -> bool:
        return bool(self.base_url and os.environ.get(self.key_env, "").strip())

    def _request(self, path: str, body: Optional[dict] = None, timeout: float = 30.0):
        headers = {"Authorization": f"Bearer {os.environ.get(self.key_env, '').strip()}",
                   "Content-Type": "application/json", "User-Agent": "osiris-cli"}
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
        return urllib.request.urlopen(req, timeout=timeout)

    def list_models(self, timeout: float = 15.0) -> List[Dict[str, Any]]:
        """Live discovery: the provider's own model listing, passed through unmodified."""
        with self._request("/models", timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return [m for m in payload.get("data", []) if isinstance(m, dict) and m.get("id")]

    def health(self) -> ProviderHealth:
        if not self.base_url:
            return ProviderHealth(HealthStatus.NOT_CONFIGURED, False, self.name, message="no base_url")
        if not os.environ.get(self.key_env, "").strip():
            return ProviderHealth(HealthStatus.NOT_CONFIGURED, False, self.name,
                                  message=f"{self.key_env} is not set")
        t0 = time.monotonic()
        try:
            models = self.list_models(timeout=10.0)
        except urllib.error.HTTPError as exc:
            status = HealthStatus.AUTH_FAILURE if exc.code in (401, 403) else HealthStatus.DEGRADED
            return ProviderHealth(status, False, self.name, message=f"HTTP {exc.code}",
                                  latency_ms=(time.monotonic() - t0) * 1000)
        except Exception as exc:  # noqa: BLE001
            return ProviderHealth(HealthStatus.UNAVAILABLE, False, self.name, message=type(exc).__name__,
                                  latency_ms=(time.monotonic() - t0) * 1000)
        return ProviderHealth(HealthStatus.HEALTHY, True, self.name, selected_model=self.model,
                              details={"model_count": len(models)}, latency_ms=(time.monotonic() - t0) * 1000)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name=self.name, supports_streaming=True, supports_structured_output=True,
            supports_tool_calling=True, supports_token_count=False, supported_models=[],
            max_context_length=0, default_placement=ExecutionPlacement.CLOUD,
            metadata={"base_url": self.base_url, "context_length": "per-model; query list_models()"},
        )

    def _body(self, request: ProviderRequest, stream: bool) -> dict:
        model = request.model or self.model
        if not model:
            raise ValueError("model is required; choose one from `osiris models discover`")
        msgs = [{"role": "system", "content": request.system}] if request.system else []
        msgs += [{"role": m.role, "content": m.content} for m in request.messages] or \
                [{"role": "user", "content": request.prompt}]
        body: Dict[str, Any] = {"model": model, "messages": msgs, "temperature": request.temperature,
                                "max_tokens": request.max_tokens, "stream": stream}
        if request.stop_sequences:
            body["stop"] = request.stop_sequences
        if request.tools:
            body["tools"] = request.tools
        if request.response_schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "osiris_output", "schema": request.response_schema}}
        return body

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        t0 = time.monotonic()
        model = request.model or self.model
        try:
            with self._request("/chat/completions", self._body(request, False), request.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            reason = FinishReason.TIMEOUT if "timed out" in str(exc).lower() else FinishReason.ERROR
            return ProviderResponse("", model or "", self.name, request.request_id, reason,
                                    error=f"{type(exc).__name__}: {exc}"[:300],
                                    total_duration_ms=(time.monotonic() - t0) * 1000)
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = data.get("usage") or {}
        content = message.get("content") or ""
        structured = None
        if request.response_schema and content:
            try:
                structured = json.loads(content)
            except ValueError:
                structured = None
        finish = {"length": FinishReason.LENGTH, "tool_calls": FinishReason.TOOL_CALL}.get(
            choice.get("finish_reason"), FinishReason.STOP)
        return ProviderResponse(content, data.get("model", model or ""), self.name, request.request_id, finish,
                                eval_count=int(usage.get("completion_tokens", 0)),
                                prompt_eval_count=int(usage.get("prompt_tokens", 0)),
                                total_duration_ms=(time.monotonic() - t0) * 1000,
                                structured_output=structured, tool_calls=message.get("tool_calls"))

    def stream(self, request: ProviderRequest) -> Iterator[ProviderStreamChunk]:
        idx = 0
        try:
            with self._request("/chat/completions", self._body(request, True), request.timeout) as resp:
                for raw in resp:
                    if request.request_id in self._cancelled:
                        self._cancelled.discard(request.request_id)
                        yield ProviderStreamChunk("", True, idx, request.request_id, FinishReason.CANCELLED)
                        return
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    delta = ((json.loads(payload).get("choices") or [{}])[0].get("delta") or {}).get("content")
                    if delta:
                        yield ProviderStreamChunk(delta, False, idx, request.request_id)
                        idx += 1
        except Exception as exc:  # noqa: BLE001
            yield ProviderStreamChunk("", True, idx, request.request_id, FinishReason.ERROR,
                                      {"error": f"{type(exc).__name__}: {exc}"[:300]})
            return
        yield ProviderStreamChunk("", True, idx, request.request_id, FinishReason.STOP)

    def embeddings(self, texts: List[str], model: str, timeout: float = 30.0) -> List[List[float]]:
        with self._request("/embeddings", {"model": model, "input": texts}, timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return [row["embedding"] for row in data.get("data", [])]

    def cancel(self, request_id: str) -> bool:
        self._cancelled.add(request_id)
        return True
