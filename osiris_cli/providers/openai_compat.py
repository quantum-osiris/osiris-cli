"""OpenAI-compatible chat provider (OpenAI, Mistral AI, Qwen via DashScope, and local servers).

Credentials are read from the environment only and are never logged or returned. Model ids come
from the provider's live ``/models`` listing or an explicit operator pin; nothing is hard-coded or
invented here.

Keyless local servers (llama.cpp ``llama-server``, LM Studio, vLLM, a Gemma endpoint) are
``LOCAL_ENDPOINTS``. Such an endpoint only counts as on-device (``placement == "local"``) when its
host is loopback or a private/link-local address; any other host is treated as cloud, so a remote
URL can never be passed off as local.
"""

from __future__ import annotations

import ipaddress
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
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

# name -> (base_url, api-key env var). Only well-known public endpoints; others need an explicit base_url.
# Every base_url can be overridden with OSIRIS_<NAME>_BASE_URL (e.g. a DashScope region other than
# Singapore: https://dashscope.aliyuncs.com/compatible-mode/v1 for Beijing). ``json_mode`` is the
# response_format a provider is asked for when a schema is requested; the schema itself is always
# enforced locally by schema_guard.
KNOWN_ENDPOINTS: Dict[str, Dict[str, str]] = {
    "openai": {"base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY"},
    "mistral": {"base_url": "https://api.mistral.ai/v1", "key_env": "MISTRAL_API_KEY"},
    "qwen": {"base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "key_env": "DASHSCOPE_API_KEY",
             "json_mode": "json_object"},
    "nvidia": {"base_url": "https://integrate.api.nvidia.com/v1", "key_env": "NVIDIA_API_KEY"},
}

# Keyless OpenAI-compatible servers the operator runs. base_url comes only from the environment.
LOCAL_ENDPOINTS: Dict[str, Dict[str, str]] = {
    "local": {"base_url_env": "OSIRIS_LOCAL_BASE_URL", "key_env": "OSIRIS_LOCAL_API_KEY", "suffix": ""},
    "gemma": {"base_url_env": "OSIRIS_GEMMA_ENDPOINT", "key_env": "OSIRIS_GEMMA_API_KEY", "suffix": "/v1"},
}


def local_base_url(name: str, env: Optional[Mapping[str, str]] = None) -> str:
    """The configured base URL of a LOCAL_ENDPOINTS server, or "" when none is set."""
    spec = LOCAL_ENDPOINTS[name]
    raw = ((env if env is not None else os.environ).get(spec["base_url_env"]) or "").strip().rstrip("/")
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    if spec["suffix"] and not raw.endswith(spec["suffix"]):
        raw += spec["suffix"]
    return raw


def is_on_device_url(url: str) -> bool:
    """True only for loopback, private or link-local hosts (and the name 'localhost')."""
    host = (urllib.parse.urlsplit(url).hostname or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private or addr.is_link_local


class OpenAICompatProvider(BaseModelProvider):
    def __init__(self, name: str = "openai", base_url: Optional[str] = None, key_env: Optional[str] = None,
                 model: Optional[str] = None, key_required: Optional[bool] = None,
                 env: Optional[Mapping[str, str]] = None, **_ignored: Any) -> None:
        known = KNOWN_ENDPOINTS.get(name, {})
        local = LOCAL_ENDPOINTS.get(name)
        self.name = name
        self._env: Optional[Dict[str, str]] = dict(env) if env is not None else None
        default_url = local_base_url(name, self._env) if local else known.get("base_url", "")
        self.base_url = (base_url or self._get(f"OSIRIS_{name.upper()}_BASE_URL") or default_url).rstrip("/")
        self.key_env = key_env or (local or known).get("key_env", f"{name.upper()}_API_KEY")
        self.key_required = (local is None) if key_required is None else key_required
        self.json_mode = known.get("json_mode", "json_schema")
        self.model = model or self._get(f"OSIRIS_{name.upper()}_MODEL") or ""
        self._cancelled: set = set()

    def _get(self, name: str, default: str = "") -> str:
        source = self._env if self._env is not None else os.environ
        return (source.get(name, default) or default)

    @property
    def placement(self) -> str:
        return "local" if self.base_url and is_on_device_url(self.base_url) else "cloud"

    @property
    def configured(self) -> bool:
        return bool(self.base_url and (self._get(self.key_env).strip() or not self.key_required))

    def _request(self, path: str, body: Optional[dict] = None, timeout: float = 30.0):
        headers = {"Content-Type": "application/json", "User-Agent": "osiris-cli"}
        key = self._get(self.key_env).strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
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
        if self.key_required and not self._get(self.key_env).strip():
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
        placement = ExecutionPlacement.WORKSTATION if self.placement == "local" else ExecutionPlacement.CLOUD
        return ProviderCapabilities(
            provider_name=self.name, supports_streaming=True, supports_structured_output=True,
            supports_tool_calling=True, supports_token_count=False, supported_models=[],
            max_context_length=0, default_placement=placement,
            metadata={"base_url": self.base_url, "context_length": "per-model; query list_models()"},
        )

    def _body(self, request: ProviderRequest, stream: bool) -> dict:
        model = request.model or self.model
        if not model:
            raise ValueError("model is required; choose one from `osiris models discover`")
        msgs = [{"role": "system", "content": request.system}] if request.system else []
        for m in request.messages:
            entry: Dict[str, Any] = {"role": m.role, "content": m.content}
            entry.update({k: v for k, v in (m.metadata or {}).items() if k in ("tool_calls", "tool_call_id", "name")})
            msgs.append(entry)
        if not request.messages:
            msgs.append({"role": "user", "content": request.prompt})
        body: Dict[str, Any] = {"model": model, "messages": msgs, "temperature": request.temperature,
                                "max_tokens": request.max_tokens, "stream": stream}
        if request.stop_sequences:
            body["stop"] = request.stop_sequences
        if request.tools:
            body["tools"] = request.tools
        if request.response_schema:
            if self.json_mode == "json_object":
                body["response_format"] = {"type": "json_object"}
            else:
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
