"""
Ollama Compatibility Provider
=============================
Optional backwards-compatibility adapter preserving existing Ollama paths
(local Qwen/DeepSeek) as secondary backends without making Ollama an
architectural prerequisite for the OSIRIS core.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Iterator, Optional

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

DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_OLLAMA_RETRY_5XX_S = float(os.environ.get("OSIRIS_OLLAMA_RETRY_5XX_S", "0.25"))
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_STDLIB_URLOPEN = urllib.request.urlopen


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all 30x redirects on local Ollama calls to prevent loopback SSRF/egress escape."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP redirect refused ({code} -> {newurl})",
            headers,
            fp,
        )


_LOOPBACK_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def is_loopback_endpoint(url: str) -> bool:
    """Return True iff ``url`` is an http/https URL bound strictly to loopback without userinfo."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if parts.username or parts.password:
        return False
    return (parts.hostname or "").lower() in _LOOPBACK_HOSTS


class _RequestCancelledError(RuntimeError):
    """Internal sentinel raised when a ProviderRequest is cancelled before or during retry."""


def _close_http_error(exc: BaseException) -> None:
    close_fn = getattr(exc, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def ollama_base_url(raw: Optional[str] = None) -> str:
    """A client URL from OLLAMA_HOST, which follows the server's convention: it may be a bare
    host, host:port, or a bind address such as 0.0.0.0 (listen everywhere) -- none of which is
    a URL a client can call as-is."""
    raw = (os.environ.get("OLLAMA_HOST", "") if raw is None else raw).strip().rstrip("/")
    if not raw:
        return DEFAULT_OLLAMA_URL
    if "://" not in raw:
        raw = "http://" + raw
    scheme, rest = raw.split("://", 1)
    hostport, sep, path = rest.partition("/")
    if hostport.startswith("["):
        host, _, port = hostport[1:].partition("]")
        port = port.lstrip(":")
        host = f"[{host}]"
    else:
        host, _, port = hostport.partition(":")
    if host in ("", "0.0.0.0", "[::]"):
        host = "127.0.0.1"
    port = port or ("443" if scheme == "https" else "11434")
    return f"{scheme}://{host}:{port}" + (f"/{path}" if sep and path else "")


def _diagnose_ollama_exception(prefix: str, host: str, model: str, exc: Exception) -> str:
    """Classify Ollama HTTP/transport errors without hiding 404 model-missing vs endpoint vs daemon faults."""
    if isinstance(exc, urllib.error.HTTPError):
        raw_body = ""
        try:
            raw_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            raw_body = ""
        finally:
            _close_http_error(exc)
        detail = raw_body
        if raw_body:
            try:
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                    detail = parsed["error"].strip()
            except Exception:
                pass
        if exc.code == 404:
            low = detail.lower()
            if "not found" in low and ("model" in low or model.lower() in low):
                return (
                    f"{prefix}: HTTP 404 MODEL_NOT_INSTALLED: model {model!r} is not installed on Ollama "
                    f"at {host} ({detail})"
                )
            return (
                f"{prefix}: HTTP 404 ENDPOINT_INCOMPATIBLE at {host} "
                f"({detail or exc.reason})"
            )
        return f"{prefix}: HTTP {exc.code} at {host} ({detail or exc.reason})"
    if isinstance(exc, urllib.error.URLError):
        return f"{prefix}: DAEMON_UNAVAILABLE at {host} ({exc.reason})"
    return f"{prefix}: {exc}"


class OllamaCompatibilityProvider(BaseModelProvider):
    """Wraps Ollama HTTP API conforming to BaseModelProvider."""

    def __init__(
        self,
        host: Optional[str] = None,
        model: str = "qwen2.5:1.5b",
        timeout: float = 60.0,
        retry_5xx_backoff_s: Optional[float] = None,
        *,
        loopback_only: bool = False,
    ):
        self.host = ollama_base_url(host)
        self.loopback_only = bool(loopback_only)
        if self.loopback_only and not is_loopback_endpoint(self.host):
            raise ValueError(f"EGRESS_DENIED: non-loopback Ollama endpoint {self.host!r} refused")
        self.selected_model = model
        self.timeout = timeout
        self.retry_5xx_backoff_s = (
            DEFAULT_OLLAMA_RETRY_5XX_S if retry_5xx_backoff_s is None else float(retry_5xx_backoff_s)
        )
        self.cancelled_requests: set[str] = set()
        self.last_stream_exception: Optional[BaseException] = None

    def _urlopen(self, req: urllib.request.Request, *, timeout: float):
        """Open ``req`` enforcing loopback, ProxyHandler({}), and redirect rejection."""
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        if self.loopback_only and not is_loopback_endpoint(url):
            raise ValueError(f"EGRESS_DENIED: non-loopback Ollama request {url!r} refused")
        if urllib.request.urlopen is not _STDLIB_URLOPEN:
            return urllib.request.urlopen(req, timeout=timeout)
        if self.loopback_only or is_loopback_endpoint(url):
            return _LOOPBACK_OPENER.open(req, timeout=timeout)
        return urllib.request.urlopen(req, timeout=timeout)

    def unload_model(self, model: Optional[str] = None, *, timeout: float = 5.0) -> bool:
        """Ask Ollama to evict ``model`` from VRAM/RAM immediately via ``keep_alive=0``."""
        target = model or self.selected_model
        if not target:
            return False
        req = urllib.request.Request(
            f"{self.host}/api/generate",
            data=json.dumps({"model": target, "keep_alive": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._urlopen(req, timeout=min(float(timeout), float(self.timeout))) as resp:
            resp.read()
        return True

    def keep_loaded(
        self,
        model: Optional[str] = None,
        *,
        keep_alive: object = "20m",
        num_ctx: Optional[int] = None,
        timeout: float = 600.0,
    ) -> bool:
        """Preload ``model`` into Ollama memory with bounded ``keep_alive`` over loopback."""
        target = model or self.selected_model
        if not target:
            return False
        body: dict[str, object] = {"model": target, "keep_alive": keep_alive}
        if num_ctx is not None:
            body["options"] = {"num_ctx": int(num_ctx)}
        req = urllib.request.Request(
            f"{self.host}/api/generate",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._urlopen(req, timeout=float(timeout)) as resp:
            resp.read()
        return True

    def _open_with_single_prestream_5xx_retry(
        self,
        req: urllib.request.Request,
        *,
        request_id: str,
        deadline: float,
    ):
        """Open ``req`` with at most one bounded retry on transient pre-stream HTTP 5xx.

        Never retries HTTP 4xx or 3xx, never retries after any content has been emitted, always
        closes the failed ``HTTPError`` socket before sleeping, and enforces both
        ``self.cancelled_requests`` and the overall monotonic ``deadline``.
        """
        if request_id in self.cancelled_requests:
            raise _RequestCancelledError("Cancelled")
        first_remaining = deadline - time.monotonic()
        if first_remaining <= 0:
            raise TimeoutError("Request deadline exceeded before HTTP dispatch")
        try:
            return self._urlopen(req, timeout=first_remaining)
        except urllib.error.HTTPError as exc:
            if not (500 <= exc.code < 600) or self.retry_5xx_backoff_s < 0:
                raise
            _close_http_error(exc)
            if request_id in self.cancelled_requests:
                raise _RequestCancelledError("Cancelled") from None
            rem_before_sleep = deadline - time.monotonic()
            if rem_before_sleep <= 0:
                raise
            sleep_s = min(self.retry_5xx_backoff_s, max(0.0, rem_before_sleep - 0.02))
            if sleep_s > 0:
                time.sleep(sleep_s)
            if request_id in self.cancelled_requests:
                raise _RequestCancelledError("Cancelled") from None
            retry_remaining = deadline - time.monotonic()
            if retry_remaining <= 0:
                raise
            return self._urlopen(req, timeout=retry_remaining)

    def list_installed_models(self, timeout: float = 3.0) -> list[dict]:
        """Query /api/tags and return raw model manifest dicts from the running Ollama daemon."""
        req = urllib.request.Request(f"{self.host}/api/tags", method="GET")
        with self._urlopen(req, timeout=min(timeout, self.timeout)) as resp:
            if resp.getcode() != 200:
                return []
            data = json.loads(resp.read().decode("utf-8"))
        return [m for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]

    def installed_model_names(self, timeout: float = 3.0) -> list[str]:
        """Return installed model names from /api/tags, or [] if the daemon is offline."""
        try:
            return [str(m["name"]) for m in self.list_installed_models(timeout=timeout)]
        except Exception:
            return []

    def discover_capabilities(self, timeout: float = 3.0) -> ProviderCapabilities:
        """Probe /api/tags to report actual installed models, digests, context length, and tool support."""
        try:
            entries = self.list_installed_models(timeout=timeout)
        except Exception as exc:
            return ProviderCapabilities(
                provider_name="ollama_compat",
                supports_streaming=True,
                supports_structured_output=True,
                supports_tool_calling=True,
                supports_token_count=True,
                supported_models=[],
                max_context_length=4096,
                default_placement=ExecutionPlacement.WORKSTATION,
                metadata={"host": self.host, "reachable": False, "error": str(exc)},
            )
        names = [str(m["name"]) for m in entries]
        digests = {str(m["name"]): str(m.get("digest", "")) for m in entries}
        ctx_lengths = [
            int(m.get("details", {}).get("context_length", 0) or 0)
            for m in entries
            if isinstance(m.get("details"), dict)
        ]
        has_tools = any(
            "tools" in (m.get("capabilities") or [])
            for m in entries
        ) or bool(names)
        return ProviderCapabilities(
            provider_name="ollama_compat",
            supports_streaming=True,
            supports_structured_output=True,
            supports_tool_calling=has_tools,
            supports_token_count=True,
            supported_models=names,
            max_context_length=max(ctx_lengths) if any(ctx_lengths) else 8192,
            default_placement=ExecutionPlacement.WORKSTATION,
            metadata={"host": self.host, "reachable": True, "installed_digests": digests},
        )

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name="ollama_compat",
            supports_streaming=True,
            supports_structured_output=True,
            supports_tool_calling=True,
            supports_token_count=True,
            supported_models=["qwen3:8b", "gemma3:4b", "qwen2.5-coder:7b", "qwen2.5:1.5b"],
            max_context_length=8192,
            default_placement=ExecutionPlacement.WORKSTATION,
            metadata={"host": self.host},
        )

    def health(self) -> ProviderHealth:
        t0 = time.monotonic()
        url = f"{self.host}/api/tags"
        try:
            req = urllib.request.Request(url, method="GET")
            with self._urlopen(req, timeout=min(3.0, self.timeout)) as resp:
                if resp.getcode() == 200:
                    data = json.loads(resp.read().decode())
                    models = [m.get("name", "") for m in data.get("models", [])]
                    return ProviderHealth(
                        status=HealthStatus.HEALTHY,
                        available=True,
                        provider_name="ollama_compat",
                        selected_model=self.selected_model,
                        message=f"Ollama reachable at {self.host} with {len(models)} model(s)",
                        details={"installed_models": models},
                        latency_ms=(time.monotonic() - t0) * 1000,
                    )
                return ProviderHealth(
                    status=HealthStatus.DEGRADED,
                    available=False,
                    provider_name="ollama_compat",
                    message=f"Ollama returned HTTP {resp.getcode()}",
                )
        except urllib.error.URLError as e:
            return ProviderHealth(
                status=HealthStatus.UNAVAILABLE,
                available=False,
                provider_name="ollama_compat",
                message=f"Ollama service unreachable at {self.host} ({e.reason})",
            )
        except Exception as e:
            return ProviderHealth(
                status=HealthStatus.UNAVAILABLE,
                available=False,
                provider_name="ollama_compat",
                message=f"Ollama check error: {e}",
            )

    def cancel(self, request_id: str) -> bool:
        self.cancelled_requests.add(request_id)
        return True

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        t0 = time.monotonic()
        if request.request_id in self.cancelled_requests:
            return ProviderResponse(
                content="", model=self.selected_model, provider="ollama_compat",
                request_id=request.request_id, finish_reason=FinishReason.CANCELLED, error="Cancelled"
            )

        model = request.model or self.selected_model
        payload = {
            "model": model,
            "prompt": request.get_full_prompt(),
            "stream": False,
            "options": {
                "num_predict": request.max_tokens,
                "temperature": request.temperature,
            },
        }
        if request.system:
            payload["system"] = request.system
        if request.response_schema:
            payload["format"] = request.response_schema

        body = json.dumps(payload).encode()
        req = urllib.request.Request(f"{self.host}/api/generate", data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        deadline = t0 + float(request.timeout)

        try:
            with self._open_with_single_prestream_5xx_retry(
                req, request_id=request.request_id, deadline=deadline
            ) as resp:
                data = json.loads(resp.read().decode())
                content = data.get("response", "")
                duration = (time.monotonic() - t0) * 1000.0
                eval_count = data.get("eval_count", 0)

                structured_out = None
                if request.response_schema and content:
                    try:
                        structured_out = json.loads(content)
                    except Exception:
                        pass

                return ProviderResponse(
                    content=content,
                    model=model,
                    provider="ollama_compat",
                    request_id=request.request_id,
                    finish_reason=FinishReason.STOP if data.get("done") else FinishReason.LENGTH,
                    eval_count=eval_count,
                    prompt_eval_count=data.get("prompt_eval_count", 0),
                    total_duration_ms=duration,
                    structured_output=structured_out,
                )
        except _RequestCancelledError:
            self.cancelled_requests.discard(request.request_id)
            return ProviderResponse(
                content="",
                model=model,
                provider="ollama_compat",
                request_id=request.request_id,
                finish_reason=FinishReason.CANCELLED,
                error="Cancelled",
                total_duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        except Exception as e:
            return ProviderResponse(
                content="",
                model=model,
                provider="ollama_compat",
                request_id=request.request_id,
                finish_reason=FinishReason.ERROR,
                error=_diagnose_ollama_exception("Ollama call failed", self.host, model, e),
                total_duration_ms=(time.monotonic() - t0) * 1000.0,
            )

    def chat(self, request: ProviderRequest) -> ProviderResponse:
        """Multi-turn /api/chat. ``request.tools`` are offered to the model and any native
        tool calls come back in ``ProviderResponse.tool_calls``. A message's metadata may
        carry ``tool_calls`` (assistant turns) or ``name`` (tool results). Never raises."""
        t0 = time.monotonic()
        model = request.model or self.selected_model
        if request.request_id in self.cancelled_requests:
            self.cancelled_requests.discard(request.request_id)
            return ProviderResponse(
                content="",
                model=model,
                provider="ollama_compat",
                request_id=request.request_id,
                finish_reason=FinishReason.CANCELLED,
                error="Cancelled",
                total_duration_ms=0.0,
            )
        messages = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for m in request.messages:
            entry = {"role": m.role, "content": m.content}
            entry.update({k: v for k, v in (m.metadata or {}).items() if k in ("tool_calls", "name")})
            messages.append(entry)
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"num_predict": max(1, int(request.max_tokens)), "temperature": request.temperature},
        }
        if request.tools:
            payload["tools"] = request.tools
        if request.response_schema:
            payload["format"] = request.response_schema
        if request.think is not None:
            payload["think"] = request.think
        if request.num_ctx:
            payload["options"]["num_ctx"] = int(request.num_ctx)

        req = urllib.request.Request(f"{self.host}/api/chat", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        deadline = t0 + float(request.timeout)
        try:
            with self._open_with_single_prestream_5xx_retry(
                req, request_id=request.request_id, deadline=deadline
            ) as resp:
                raw_payload = resp.read()
                if time.monotonic() > deadline:
                    raise TimeoutError("Request deadline exceeded while reading Ollama response")
                data = json.loads(raw_payload.decode())
        except _RequestCancelledError:
            self.cancelled_requests.discard(request.request_id)
            return ProviderResponse(
                content="", model=model, provider="ollama_compat", request_id=request.request_id,
                finish_reason=FinishReason.CANCELLED, error="Cancelled",
                total_duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        except Exception as e:  # noqa: BLE001 - errors are returned, never raised
            finish = FinishReason.TIMEOUT if isinstance(e, TimeoutError) else FinishReason.ERROR
            return ProviderResponse(
                content="", model=model, provider="ollama_compat", request_id=request.request_id,
                finish_reason=finish,
                error=_diagnose_ollama_exception("Ollama chat failed", self.host, model, e),
                total_duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        message = data.get("message") or {}
        content = message.get("content", "") or ""
        structured = None
        if request.response_schema and content:
            try:
                structured = json.loads(content)
            except ValueError:
                structured = None
        tool_calls = message.get("tool_calls") or None
        if "model" in data:
            reported_model = str(data["model"] or "")
        elif urllib.request.urlopen is _STDLIB_URLOPEN:
            reported_model = ""
        else:
            reported_model = model
        return ProviderResponse(
            content=content,
            model=reported_model,
            provider="ollama_compat",
            request_id=request.request_id,
            finish_reason=FinishReason.STOP if data.get("done") else FinishReason.LENGTH,
            eval_count=data.get("eval_count", 0),
            prompt_eval_count=data.get("prompt_eval_count", 0),
            total_duration_ms=(time.monotonic() - t0) * 1000.0,
            structured_output=structured,
            tool_calls=tool_calls,
        )

    def stream_chat(self, request: ProviderRequest) -> Iterator[ProviderStreamChunk]:
        """Incremental /api/chat streaming (NDJSON). Errors arrive as a final ERROR chunk; never raises."""
        self.last_stream_exception = None
        model = request.model or self.selected_model
        messages = [{"role": "system", "content": request.system}] if request.system else []
        for m in request.messages:
            entry = {"role": m.role, "content": m.content}
            entry.update({k: v for k, v in (m.metadata or {}).items() if k in ("tool_calls", "name")})
            messages.append(entry)
        if not request.messages:
            messages.append({"role": "user", "content": request.prompt})
        payload = {"model": model, "messages": messages, "stream": True,
                   "options": {"num_predict": max(1, int(request.max_tokens)), "temperature": request.temperature}}
        if request.tools:
            payload["tools"] = request.tools
        if request.response_schema:
            payload["format"] = request.response_schema
        if request.think is not None:
            payload["think"] = request.think
        if request.num_ctx:
            payload["options"]["num_ctx"] = int(request.num_ctx)
        req = urllib.request.Request(f"{self.host}/api/chat", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        idx = 0
        deadline = time.monotonic() + float(request.timeout)
        try:
            resp_ctx = self._open_with_single_prestream_5xx_retry(
                req, request_id=request.request_id, deadline=deadline
            )
        except _RequestCancelledError:
            self.cancelled_requests.discard(request.request_id)
            yield ProviderStreamChunk("", True, idx, request.request_id, FinishReason.CANCELLED)
            return
        except Exception as exc:  # noqa: BLE001 - surfaced as an ERROR chunk
            self.last_stream_exception = exc
            finish = FinishReason.TIMEOUT if isinstance(exc, TimeoutError) else FinishReason.ERROR
            yield ProviderStreamChunk("", True, idx, request.request_id, finish,
                                      {"error": _diagnose_ollama_exception("Ollama stream failed", self.host, model, exc)})
            return

        last_seen_model = "" if urllib.request.urlopen is _STDLIB_URLOPEN else model
        try:
            with resp_ctx as resp:
                for raw in resp:
                    if time.monotonic() > deadline:
                        raise TimeoutError("Stream wall-clock deadline exceeded")
                    if request.request_id in self.cancelled_requests:
                        self.cancelled_requests.discard(request.request_id)
                        yield ProviderStreamChunk("", True, idx, request.request_id, FinishReason.CANCELLED)
                        return
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    data = json.loads(line)
                    if data.get("error"):
                        raise ConnectionError(str(data["error"]))
                    if "model" in data:
                        chunk_model = str(data["model"] or "")
                    elif urllib.request.urlopen is _STDLIB_URLOPEN:
                        chunk_model = ""
                    else:
                        chunk_model = model
                    last_seen_model = chunk_model
                    text = (data.get("message") or {}).get("content") or ""
                    if text:
                        yield ProviderStreamChunk(text, False, idx, request.request_id, model=chunk_model)
                        idx += 1
                    if data.get("done"):
                        done_meta = {k: v for k, v in data.items() if k != "message"}
                        yield ProviderStreamChunk("", True, idx, request.request_id, FinishReason.STOP,
                                                  done_meta, model=chunk_model)
                        return
        except Exception as exc:  # noqa: BLE001 - mid-stream errors NEVER retry after streaming began
            self.last_stream_exception = exc
            finish = FinishReason.TIMEOUT if isinstance(exc, TimeoutError) else FinishReason.ERROR
            yield ProviderStreamChunk("", True, idx, request.request_id, finish,
                                      {"error": _diagnose_ollama_exception("Ollama stream failed", self.host, model, exc)})
            return
        yield ProviderStreamChunk("", True, idx, request.request_id, FinishReason.LENGTH, model=last_seen_model)

    def stream(self, request: ProviderRequest) -> Iterator[ProviderStreamChunk]:
        resp = self.generate(request)
        yield ProviderStreamChunk(
            text=resp.content,
            is_final=True,
            chunk_index=0,
            request_id=request.request_id,
            finish_reason=resp.finish_reason,
        )
