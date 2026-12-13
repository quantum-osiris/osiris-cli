"""One inference-admission boundary: capability, provider identity, eligibility and egress.

This is not a second router. A broker evaluates trusted observations and the existing
``model_eligibility`` contract, then signs a short-lived admission token. The gateway
consumes that token and performs exactly one call. A caller cannot mint an ``ELIGIBLE``
object and use it as authorization: without the broker's secret it cannot produce a valid
token, and a token is bound to the provider, endpoint, model digest, task family,
capability, resource limits and egress policy.

Capability classes resolve the qualification deadlock:
  DISCOVERY      list installed models; no inference
  QUALIFICATION  bounded synthetic prompts; installation + service evidence
  BENCHMARK      frozen manifest; inference readiness
  OPERATIONAL    task-family inference; benchmarked evidence
  PROMOTION      operator decision; never issued to a model or agent

The module is offline: no socket, no subprocess, no file write. It calls only the callable
the caller supplies, after admission.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from dataclasses import dataclass, fields
from typing import Any, Callable, Dict, List, Mapping, MutableSet, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from .model_eligibility import (
    TASK_FAMILIES,
    Observation,
    evaluate,
)

SCHEMA = "osiris.inference-admission/v1"
AUDIT_SCHEMA = "osiris.inference-dispatch/v1"
CAPABILITIES = ("DISCOVERY", "QUALIFICATION", "BENCHMARK", "OPERATIONAL", "PROMOTION")
CAPABILITY_REQUIRED_STATE = {
    "DISCOVERY": "INSTALLED",
    "QUALIFICATION": "SERVICE_UP",
    "BENCHMARK": "INFERENCE_READY",
    "OPERATIONAL": "BENCHMARKED",
    "PROMOTION": "BENCHMARKED",
}
MAX_TOKEN_TTL_S = 120
DEFAULT_MAX_TOKENS = 2048
DEFAULT_MAX_WALL_S = 300
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_AGENT_PRINCIPALS = ("model", "agent", "skill", "claude_code")


class AdmissionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _loopback(endpoint: str) -> bool:
    try:
        host = urlsplit(endpoint).hostname
    except ValueError:
        return False
    return host in _LOOPBACK


@dataclass(frozen=True)
class AdmissionRequest:
    capability: str
    provider: str
    endpoint: str
    model: str
    digest: str
    task_family: str
    max_tokens: int
    max_wall_s: int
    cloud_allowed: bool = False
    manifest_sha256: str = ""

    def __post_init__(self) -> None:
        if self.capability not in CAPABILITIES:
            raise AdmissionError("BAD_CAPABILITY", f"capability must be one of {CAPABILITIES}")
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise AdmissionError("BAD_PROVIDER", "provider must be non-empty")
        if self.provider != "ollama":
            raise AdmissionError("EGRESS_DENIED", "this gateway admits local Ollama only")
        if not isinstance(self.endpoint, str) or not self.endpoint.strip():
            raise AdmissionError("BAD_ENDPOINT", "endpoint must be non-empty")
        if not isinstance(self.model, str) or not self.model.strip():
            raise AdmissionError("BAD_MODEL", "model must be non-empty")
        if not isinstance(self.digest, str) or not self.digest.strip():
            raise AdmissionError("BAD_DIGEST", "digest must be non-empty")
        if self.task_family and self.task_family not in TASK_FAMILIES:
            raise AdmissionError("BAD_TASK_FAMILY", f"unknown task family {self.task_family!r}")
        if self.capability == "DISCOVERY":
            if not _loopback(self.endpoint):
                raise AdmissionError("EGRESS_DENIED", "discovery is loopback only")
        elif not self.digest.strip():
            raise AdmissionError("BAD_DIGEST", "inference needs a model digest")
        if self.capability in ("BENCHMARK", "PROMOTION"):
            if not (len(self.manifest_sha256) == 64 and all(c in "0123456789abcdef" for c in self.manifest_sha256)):
                raise AdmissionError("BAD_MANIFEST", "this capability needs a frozen manifest SHA-256")
        if self.max_tokens <= 0 or self.max_wall_s <= 0:
            raise AdmissionError("BAD_BUDGET", "max_tokens and max_wall_s must be positive")
        if self.cloud_allowed:
            raise AdmissionError("EGRESS_DENIED", "cloud egress is not admitted in this gateway")

    def to_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


@dataclass(frozen=True)
class AdmissionToken:
    schema: str
    token_id: str
    capability: str
    provider: str
    endpoint: str
    model: str
    digest: str
    task_family: str
    max_tokens: int
    max_wall_s: int
    cloud_allowed: bool
    manifest_sha256: str
    issued_epoch_s: int
    expires_epoch_s: int
    evidence_sha256: str
    signature: str

    def body(self) -> Dict[str, Any]:
        return {
            "schema": self.schema, "token_id": self.token_id, "capability": self.capability,
            "provider": self.provider, "endpoint": self.endpoint, "model": self.model,
            "digest": self.digest, "task_family": self.task_family,
            "max_tokens": self.max_tokens, "max_wall_s": self.max_wall_s,
            "cloud_allowed": self.cloud_allowed, "manifest_sha256": self.manifest_sha256,
            "issued_epoch_s": self.issued_epoch_s, "expires_epoch_s": self.expires_epoch_s,
            "evidence_sha256": self.evidence_sha256,
        }

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.body(), signature=self.signature)


class AdmissionBroker:
    """Evaluate observations and policy, then sign one short-lived admission token."""

    def __init__(self, secret: bytes, *, max_tokens: int = DEFAULT_MAX_TOKENS,
                 max_wall_s: int = DEFAULT_MAX_WALL_S, token_ttl_s: int = MAX_TOKEN_TTL_S) -> None:
        if not isinstance(secret, (bytes, bytearray)) or len(secret) < 32:
            raise AdmissionError("BAD_SECRET", "the broker secret must be at least 32 bytes")
        if token_ttl_s <= 0 or token_ttl_s > MAX_TOKEN_TTL_S:
            raise AdmissionError("BAD_TTL", f"token_ttl_s must be within 1..{MAX_TOKEN_TTL_S}")
        self._secret = bytes(secret)
        self.max_tokens = max_tokens
        self.max_wall_s = max_wall_s
        self.token_ttl_s = token_ttl_s
        self._used: MutableSet[str] = set()

    def _sign(self, body: Mapping[str, Any]) -> str:
        from ..exec_kernel import canon

        return hmac.new(self._secret, canon(body).encode("utf-8"), hashlib.sha256).hexdigest()

    def issue(self, request: AdmissionRequest, observations: Sequence[Observation], *,
              now_epoch_s: Optional[int] = None, operator_grant: Optional[Mapping[str, Any]] = None) -> AdmissionToken:
        now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
        if request.max_tokens > self.max_tokens or request.max_wall_s > self.max_wall_s:
            raise AdmissionError("BUDGET_EXCEEDED", "the request exceeds the gateway budget")
        if request.capability == "PROMOTION":
            if not operator_grant or str(operator_grant.get("promoted_by") or "") in _AGENT_PRINCIPALS:
                raise AdmissionError("PROMOTION_NOT_AUTHORIZED", "promotion needs an operator grant")
            if not operator_grant.get("grant_id"):
                raise AdmissionError("PROMOTION_NOT_AUTHORIZED", "promotion grant has no id")
        required = CAPABILITY_REQUIRED_STATE[request.capability]
        if request.capability == "DISCOVERY":
            evidence = _sha256(b"discovery:" + request.endpoint.encode())
        else:
            verdict = evaluate(request.model, request.digest, request.task_family, observations,
                               now_epoch_s=now, required_state=required)
            if not verdict.eligible:
                raise AdmissionError("NOT_ELIGIBLE", f"{verdict.outcome}: {'; '.join(verdict.reasons)}")
            evidence = _sha256(
                (verdict.evidence.get("installation", "") + ":" + verdict.evidence.get("service", "")
                 + ":" + verdict.evidence.get("inference", "") + ":" + request.model + ":" + request.digest)
                .encode("utf-8")
            )
        body = {
            "schema": SCHEMA, "capability": request.capability, "provider": request.provider,
            "endpoint": request.endpoint, "model": request.model, "digest": request.digest,
            "task_family": request.task_family, "max_tokens": request.max_tokens,
            "max_wall_s": request.max_wall_s, "cloud_allowed": False,
            "manifest_sha256": request.manifest_sha256, "issued_epoch_s": now,
            "expires_epoch_s": now + self.token_ttl_s, "evidence_sha256": evidence,
        }
        nonce = os.urandom(8).hex()
        token_id = "adm-" + _sha256((canon_for_id(body) + nonce).encode("utf-8"))[:20]
        body["token_id"] = token_id
        token = AdmissionToken(schema=SCHEMA, token_id=token_id, capability=request.capability,
                               provider=request.provider, endpoint=request.endpoint, model=request.model,
                               digest=request.digest, task_family=request.task_family,
                               max_tokens=request.max_tokens, max_wall_s=request.max_wall_s,
                               cloud_allowed=False, manifest_sha256=request.manifest_sha256,
                               issued_epoch_s=now, expires_epoch_s=now + self.token_ttl_s,
                               evidence_sha256=evidence, signature="")
        return AdmissionToken(**dict(token.to_dict(), signature=self._sign(token.body())))

    def verify(self, token: AdmissionToken, request: AdmissionRequest, *,
               now_epoch_s: Optional[int] = None) -> None:
        if not isinstance(token, AdmissionToken) or token.schema != SCHEMA:
            raise AdmissionError("BAD_TOKEN", "not an osiris inference-admission token")
        expected = self._sign(token.body())
        if not hmac.compare_digest(expected, token.signature):
            raise AdmissionError("FORGED_TOKEN", "the token signature does not match")
        now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
        if now >= token.expires_epoch_s:
            raise AdmissionError("TOKEN_EXPIRED", "the admission token has expired")
        if token.token_id in self._used:
            raise AdmissionError("TOKEN_REPLAYED", "the admission token was already used")
        for field in ("capability", "provider", "endpoint", "model", "digest", "task_family",
                      "max_tokens", "max_wall_s", "manifest_sha256"):
            if getattr(token, field) != getattr(request, field):
                raise AdmissionError("TOKEN_MISMATCH", f"{field} does not match the request")
        if token.cloud_allowed or request.cloud_allowed:
            raise AdmissionError("EGRESS_DENIED", "cloud egress is not admitted")
        if token.max_tokens > self.max_tokens or token.max_wall_s > self.max_wall_s:
            raise AdmissionError("BUDGET_EXCEEDED", "the token budget exceeds the gateway budget")

    def consume(self, token: AdmissionToken, request: AdmissionRequest, *,
                now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        self.verify(token, request, now_epoch_s=now_epoch_s)
        self._used.add(token.token_id)
        return token.to_dict()


class InferenceGateway:
    """Consume one admission token, then make exactly one caller-supplied call."""

    def __init__(self, broker: AdmissionBroker) -> None:
        self.broker = broker

    def dispatch(self, token: AdmissionToken, request: AdmissionRequest,
                 call: Callable[[], Any], *, now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        admitted = self.broker.consume(token, request, now_epoch_s=now_epoch_s)
        t0 = time.monotonic()
        try:
            result = call()
        except Exception as exc:  # noqa: BLE001 - recorded, never retried here
            return {"schema": AUDIT_SCHEMA, "ok": False, "admission": admitted,
                    "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                    "duration_ms": int((time.monotonic() - t0) * 1000)}
        return {"schema": AUDIT_SCHEMA, "ok": True, "admission": admitted, "result": result,
                "duration_ms": int((time.monotonic() - t0) * 1000)}


def local_broker(secret: Optional[bytes] = None, *, max_tokens: int = DEFAULT_MAX_TOKENS,
                 max_wall_s: int = DEFAULT_MAX_WALL_S, token_ttl_s: int = MAX_TOKEN_TTL_S) -> AdmissionBroker:
    """Create the process-local broker used by the local slice and CLI entrypoints."""
    return AdmissionBroker(secret if secret is not None else os.urandom(32),
                           max_tokens=max_tokens, max_wall_s=max_wall_s, token_ttl_s=token_ttl_s)


QUALIFICATION_SCHEMA = "osiris.qualification-result/v1"


class LocalOllamaTransport:
    """The concrete local transport behind an admission token.

    It constructs the existing Ollama provider, sends the bounded request, verifies the
    response identifies the admitted model, and returns the gateway audit. No retry and no
    cloud fallback.
    """

    def __init__(self, broker: AdmissionBroker, gateway: InferenceGateway,
                 endpoint: str = "http://127.0.0.1:11434") -> None:
        if not _loopback(endpoint):
            raise AdmissionError("EGRESS_DENIED", "the local transport is loopback only")
        self.broker = broker
        self.gateway = gateway
        self.endpoint = endpoint

    def chat(self, *, model: str, digest: str, messages: Sequence[Mapping[str, str]],
             observations: Sequence[Observation], capability: str = "QUALIFICATION",
             task_family: str = "code", max_tokens: int = 128, timeout_s: int = 120,
             manifest_sha256: str = "", now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        request = AdmissionRequest(
            capability=capability, provider="ollama", endpoint=self.endpoint, model=model,
            digest=digest, task_family=task_family, max_tokens=max_tokens,
            max_wall_s=timeout_s, manifest_sha256=manifest_sha256,
        )
        token = self.broker.issue(request, observations, now_epoch_s=now_epoch_s)
        t0 = time.monotonic()

        def call() -> Dict[str, Any]:
            from ..providers.base import Message, ProviderRequest
            from ..providers.ollama_compat import OllamaCompatibilityProvider

            provider = OllamaCompatibilityProvider(model=model, timeout=float(timeout_s))
            response = provider.chat(ProviderRequest(
                messages=[Message(str(m.get("role", "user")), str(m.get("content", ""))) for m in messages],
                model=model, max_tokens=max_tokens, temperature=0.0, timeout=float(timeout_s),
                num_ctx=2048,
            ))
            if response.error:
                raise RuntimeError(response.error)
            if response.model != model:
                raise AdmissionError("MODEL_IDENTITY_UNVERIFIED",
                                     f"requested {model!r}, answered {response.model!r}")
            return {
                "model": response.model,
                "content": response.content,
                "eval_count": int(response.eval_count or 0),
                "prompt_eval_count": int(response.prompt_eval_count or 0),
            }

        out = self.gateway.dispatch(token, request, call, now_epoch_s=now_epoch_s)
        out["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        out["capability"] = capability
        return out


class QualificationRunner:
    """Run a frozen qualification manifest through the admission gateway.

    It plans one QUALIFICATION token per prompt, sequentially, with the manifest's bounded
    token/wall limits. It never downloads, never calls a cloud provider and never promotes.
    """

    def __init__(self, broker: AdmissionBroker, gateway: InferenceGateway) -> None:
        self.broker = broker
        self.gateway = gateway

    @staticmethod
    def _manifest(manifest: Mapping[str, Any]) -> Tuple[str, str, str, str, Sequence[Mapping[str, Any]]]:
        if not isinstance(manifest, Mapping):
            raise AdmissionError("BAD_MANIFEST", "the qualification manifest must be an object")
        if manifest.get("schema") != "osiris.model-qualification/v1":
            raise AdmissionError("BAD_MANIFEST", "not an osiris.model-qualification/v1 manifest")
        if manifest.get("status") not in ("PREPARED_NOT_RUN", "RUNNING"):
            raise AdmissionError("BAD_MANIFEST", "the manifest is not prepared for a run")
        provider = str(manifest.get("provider", {}).get("runtime") or "")
        endpoint = str(manifest.get("provider", {}).get("endpoint") or "")
        if provider != "ollama" or not _loopback(endpoint):
            raise AdmissionError("EGRESS_DENIED", "qualification is local Ollama only")
        if manifest.get("provider", {}).get("cloud_allowed") is not False:
            raise AdmissionError("EGRESS_DENIED", "cloud must be false")
        if manifest.get("provider", {}).get("downloads") is not False:
            raise AdmissionError("EGRESS_DENIED", "downloads must be false")
        prompts = manifest.get("prompts")
        if not isinstance(prompts, list) or not prompts:
            raise AdmissionError("BAD_MANIFEST", "prompts must be a non-empty list")
        for prompt in prompts:
            if not isinstance(prompt, Mapping) or prompt.get("synthetic") is not True \
                    or prompt.get("sensitive") is not False:
                raise AdmissionError("BAD_MANIFEST", "every prompt must be synthetic and non-sensitive")
        evaluator = str(manifest.get("evaluator_revision") or "")
        if not evaluator:
            raise AdmissionError("BAD_MANIFEST", "evaluator_revision is required")
        return provider, endpoint, evaluator, str(manifest.get("task_manifest_sha256") or ""), prompts

    def plan(self, manifest: Mapping[str, Any], *, model: str, digest: str, observations: Sequence[Observation],
             task_family: str = "code", max_tokens: int = 128, max_wall_s: int = 120,
             now_epoch_s: Optional[int] = None) -> List[Tuple[Mapping[str, Any], AdmissionRequest, AdmissionToken]]:
        provider, endpoint, _evaluator, manifest_sha, prompts = self._manifest(manifest)
        if not manifest_sha:
            raise AdmissionError("BAD_MANIFEST", "task_manifest_sha256 is required")
        planned = []
        for prompt in prompts:
            request = AdmissionRequest(capability="QUALIFICATION", provider=provider, endpoint=endpoint,
                                       model=model, digest=digest, task_family=task_family,
                                       max_tokens=max_tokens, max_wall_s=max_wall_s,
                                       manifest_sha256=manifest_sha)
            token = self.broker.issue(request, observations, now_epoch_s=now_epoch_s)
            planned.append((prompt, request, token))
        return planned

    def run(self, manifest: Mapping[str, Any], *, model: str, digest: str,
            observations: Sequence[Observation], call: Callable[[str], Mapping[str, Any]],
            task_family: str = "code", max_tokens: int = 128, max_wall_s: int = 120,
            now_epoch_s: Optional[int] = None) -> Dict[str, Any]:
        planned = self.plan(manifest, model=model, digest=digest, observations=observations,
                            task_family=task_family, max_tokens=max_tokens, max_wall_s=max_wall_s,
                            now_epoch_s=now_epoch_s)
        tasks = []
        for prompt, request, token in planned:
            out = self.gateway.dispatch(token, request, lambda text=prompt["text"]: call(text),
                                        now_epoch_s=now_epoch_s)
            result = out.get("result") or {}
            identity = str(result.get("model") or "") if isinstance(result, Mapping) else ""
            tasks.append({
                "prompt_id": prompt.get("id"),
                "ok": bool(out.get("ok")) and identity == model,
                "admission_ok": out.get("ok"),
                "model_identity": identity or None,
                "duration_ms": out.get("duration_ms"),
                "error": out.get("error"),
                "telemetry": dict(result.get("telemetry") or {}) if isinstance(result, Mapping) else {},
            })
        return {"schema": QUALIFICATION_SCHEMA, "model": model, "digest": digest,
                "evaluator_revision": manifest.get("evaluator_revision"),
                "tasks": tasks, "complete": all(task["ok"] for task in tasks),
                "promotion": False}


def canon_for_id(body: Mapping[str, Any]) -> str:
    import json

    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
