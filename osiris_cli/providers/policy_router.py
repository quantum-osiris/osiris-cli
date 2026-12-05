"""Policy-governed model discovery and routing across local and remote providers.

Principles: local first; remote only when the policy, the credential, the spending constraint and
OSIRIS_NO_CLOUD all permit it; never silently downgrade privacy; never invent model ids, context
limits or prices (anything unmeasured is reported as unmeasured); every decision yields a
canonicalized, hashable record.
"""

from __future__ import annotations

import enum
import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .openai_compat import KNOWN_ENDPOINTS, LOCAL_ENDPOINTS, OpenAICompatProvider, is_on_device_url, local_base_url

POLICY_VERSION = "osiris.model-routing.v1"
FAMILY_PREFIXES = ("gemma", "qwen", "deepseek", "nemotron", "nvidia", "mistral", "mixtral", "codestral",
                   "ministral", "magistral", "devstral", "llama", "phi", "gemini", "gpt", "o1", "o3", "o4",
                   "smollm")


class Policy(str, enum.Enum):
    LOCAL_ONLY = "LOCAL_ONLY"
    OFFLINE_ONLY = "OFFLINE_ONLY"
    PRIVACY_FIRST = "PRIVACY_FIRST"
    LOW_LATENCY = "LOW_LATENCY"
    LOW_COST = "LOW_COST"
    CODE_GENERATION = "CODE_GENERATION"
    SCIENTIFIC_REASONING = "SCIENTIFIC_REASONING"
    QUANTUM_RESEARCH = "QUANTUM_RESEARCH"
    MULTI_MODEL_VERIFICATION = "MULTI_MODEL_VERIFICATION"
    MAXIMUM_VERIFIED_QUALITY = "MAXIMUM_VERIFIED_QUALITY"


LOCAL_ONLY_POLICIES = {Policy.LOCAL_ONLY, Policy.OFFLINE_ONLY, Policy.PRIVACY_FIRST}
TASK_POLICIES = {Policy.CODE_GENERATION: "code", Policy.SCIENTIFIC_REASONING: "science",
                 Policy.QUANTUM_RESEARCH: "quantum"}


@dataclass
class ModelRecord:
    provider: str
    model_id: str
    family: str
    placement: str  # "local" | "cloud"
    size_bytes: Optional[int] = None
    parameter_size: Optional[str] = None
    modified_at: Optional[str] = None
    chat: bool = True
    source: str = "listing"  # "listing" (the provider's own model list) | "operator_pin" (OSIRIS_<NAME>_MODEL)

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model_id}"


@dataclass
class Discovery:
    models: List[ModelRecord] = field(default_factory=list)
    providers: Dict[str, Dict[str, Any]] = field(default_factory=dict)


NON_CHAT_HINTS = ("embed", "moderation", "tts", "whisper", "transcribe", "dall-e", "image", "realtime",
                  "audio", "ocr", "search", "sora", "computer-use", "davinci", "babbage")


def is_chat_model(entry: Mapping[str, Any]) -> bool:
    """Use the provider's own capability flags when given (Mistral); otherwise a name heuristic."""
    caps = entry.get("capabilities")
    if isinstance(caps, Mapping) and "completion_chat" in caps:
        return bool(caps["completion_chat"])
    return not any(h in str(entry.get("id", "")).lower() for h in NON_CHAT_HINTS)


def classify_family(model_id: str) -> str:
    base = model_id.lower().split("/")[-1]
    for prefix in FAMILY_PREFIXES:
        if base.startswith(prefix):
            return "mistral" if prefix in ("mixtral", "codestral", "ministral", "magistral", "devstral") else prefix
    return "other"


def _get_json(url: str, headers: Optional[Mapping[str, str]] = None, timeout: float = 5.0) -> Any:
    req = urllib.request.Request(url, headers=dict(headers or {}))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def cloud_disabled(env: Mapping[str, str]) -> bool:
    """OSIRIS_NO_CLOUD and OSIRIS_LOCAL_ONLY both mean: nothing leaves the device."""
    return any(env.get(name, "").strip().lower() in ("1", "true", "yes")
               for name in ("OSIRIS_NO_CLOUD", "OSIRIS_LOCAL_ONLY"))


def _pinned(env: Mapping[str, str], name: str, placement: str) -> List[ModelRecord]:
    """An operator-pinned model for a provider whose /models listing is unavailable. The id is the
    operator's, never invented here, and is marked so it cannot pass as a listed model."""
    pin = env.get(f"OSIRIS_{name.upper()}_MODEL", "").strip()
    return [ModelRecord(name, pin, classify_family(pin), placement, source="operator_pin")] if pin else []


def discover(env: Optional[Mapping[str, str]] = None, timeout: float = 5.0) -> Discovery:
    """Query every configured provider; failures degrade that provider only."""
    env = os.environ if env is None else env
    out = Discovery()

    from .ollama_compat import ollama_base_url
    base = ollama_base_url(env.get("OLLAMA_HOST", ""))
    try:
        tags = _get_json(base + "/api/tags", timeout=timeout)
        for m in tags.get("models", []):
            name = m.get("name") or m.get("model")
            if not name:
                continue
            det = m.get("details") or {}
            out.models.append(ModelRecord("ollama", name, classify_family(name), "local", m.get("size"),
                                          det.get("parameter_size"), m.get("modified_at")))
        out.providers["ollama"] = {"status": "healthy", "endpoint": base, "models": len(tags.get("models", []))}
    except Exception as exc:  # noqa: BLE001
        out.providers["ollama"] = {"status": "unavailable", "endpoint": base, "reason": type(exc).__name__}

    no_cloud = cloud_disabled(env)
    for name, spec in KNOWN_ENDPOINTS.items():
        if no_cloud:
            out.providers[name] = {"status": "disabled", "reason": "OSIRIS_NO_CLOUD"}
        elif not env.get(spec["key_env"], "").strip():
            out.providers[name] = {"status": "not_configured", "key_env": spec["key_env"]}
        else:
            try:
                prov = OpenAICompatProvider(name)
                for m in prov.list_models(timeout=timeout):
                    out.models.append(ModelRecord(name, m["id"], classify_family(m["id"]), "cloud",
                                                  chat=is_chat_model(m)))
                out.providers[name] = {"status": "healthy", "models": sum(1 for r in out.models if r.provider == name)}
            except urllib.error.HTTPError as exc:
                out.providers[name] = {"status": "auth_failure" if exc.code in (401, 403) else "degraded",
                                       "reason": f"HTTP {exc.code}"}
            except Exception as exc:  # noqa: BLE001
                out.providers[name] = {"status": "unavailable", "reason": type(exc).__name__}
            if out.providers[name]["status"] in ("degraded", "unavailable"):
                pins = _pinned(env, name, "cloud")
                out.models.extend(pins)
                if pins:
                    out.providers[name]["operator_pin"] = pins[0].model_id

    for name in LOCAL_ENDPOINTS:
        base_url = local_base_url(name, env)
        if not base_url:
            continue
        placement = "local" if is_on_device_url(base_url) else "cloud"
        if placement == "cloud" and no_cloud:
            out.providers[name] = {"status": "disabled", "reason": "OSIRIS_NO_CLOUD", "placement": placement}
            continue
        try:
            prov = OpenAICompatProvider(name, base_url=base_url)
            listed = prov.list_models(timeout=timeout)
            for m in listed:
                out.models.append(ModelRecord(name, m["id"], classify_family(m["id"]), placement, chat=is_chat_model(m)))
            out.providers[name] = {"status": "healthy", "endpoint": base_url, "placement": placement, "models": len(listed)}
        except Exception as exc:  # noqa: BLE001 - a local server that is down degrades that provider only
            reason = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
            out.providers[name] = {"status": "unavailable", "endpoint": base_url, "placement": placement, "reason": reason}
            pins = _pinned(env, name, placement)
            out.models.extend(pins)
            if pins:
                out.providers[name]["operator_pin"] = pins[0].model_id

    gem_key = env.get("GEMINI_API_KEY", "").strip() or env.get("GOOGLE_API_KEY", "").strip()
    if no_cloud:
        out.providers["gemini"] = {"status": "disabled", "reason": "OSIRIS_NO_CLOUD"}
    elif not gem_key:
        out.providers["gemini"] = {"status": "not_configured", "key_env": "GEMINI_API_KEY"}
    else:
        try:
            from osiris_cli import gemini_gateway
            mids = gemini_gateway.list_models(gem_key, timeout=timeout)
            for mid in mids:
                out.models.append(ModelRecord("gemini", mid, classify_family(mid), "cloud"))
            out.providers["gemini"] = {"status": "healthy", "models": len(mids)}
        except urllib.error.HTTPError as exc:
            out.providers["gemini"] = {"status": "auth_failure" if exc.code in (400, 401, 403) else "degraded",
                                       "reason": f"HTTP {exc.code}"}
        except Exception as exc:  # noqa: BLE001
            out.providers["gemini"] = {"status": "unavailable", "reason": type(exc).__name__}
    return out


@dataclass
class Resources:
    free_ram_bytes: int
    vram_bytes: int

    @classmethod
    def probe(cls) -> "Resources":
        ram = 0
        try:
            with open("/proc/meminfo") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        ram = int(line.split()[1]) * 1024
        except OSError:
            pass
        vram = 0
        if shutil.which("nvidia-smi"):
            try:
                txt = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                                     capture_output=True, text=True, timeout=5).stdout
                vram = sum(int(x) for x in txt.split()) * 1024 * 1024
            except Exception:  # noqa: BLE001
                pass
        return cls(ram, vram)


def _canonical_bytes(obj: Any) -> (bytes, str):
    try:
        import rfc8785
        return rfc8785.dumps(obj), "rfc8785"
    except ImportError:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(), "json-sorted-fallback"


def seal(record: Dict[str, Any]) -> Dict[str, Any]:
    payload = {k: v for k, v in record.items() if k not in ("canonicalization", "decision_sha256")}
    raw, how = _canonical_bytes(payload)
    record["canonicalization"] = how
    record["decision_sha256"] = hashlib.sha256(raw).hexdigest()
    return record


def route(policy: Policy, discovery: Discovery, *, task: str = "", allow_cloud: bool = False,
          max_cost_usd: Optional[float] = None, privacy: str = "normal", resources: Optional[Resources] = None,
          benchmarks: Optional[Mapping[str, Mapping[str, float]]] = None, env: Optional[Mapping[str, str]] = None,
          requested_model: Optional[str] = None, commit_sha: Optional[str] = None) -> Dict[str, Any]:
    """Select model(s). ``benchmarks`` maps ``provider:model`` -> {metric: value}; absent means unmeasured."""
    env = os.environ if env is None else env
    res = resources or Resources.probe()
    benchmarks = benchmarks or {}
    rejected: List[Dict[str, str]] = []
    candidates: List[ModelRecord] = []

    cloud_permitted = (allow_cloud and policy not in LOCAL_ONLY_POLICIES and privacy != "restricted"
                       and not cloud_disabled(env))
    # Cloud cost is never estimated from invented prices; a spending cap therefore blocks cloud unless 0 is irrelevant.
    cost_blocked = max_cost_usd is not None and max_cost_usd <= 0
    for m in discovery.models:
        if requested_model and requested_model not in (m.model_id, m.key):
            continue
        if not m.chat:
            continue
        if m.placement == "cloud":
            if not cloud_permitted:
                rejected.append({"model": m.key, "reason": "cloud_not_permitted_by_policy_or_flags"})
                continue
            if cost_blocked or policy == Policy.LOW_COST:
                rejected.append({"model": m.key, "reason": "cloud_cost_unknown_under_spending_constraint"})
                continue
        elif m.size_bytes and (res.free_ram_bytes or res.vram_bytes) and m.size_bytes > res.free_ram_bytes + res.vram_bytes:
            rejected.append({"model": m.key, "reason": "insufficient_memory"})
            continue
        candidates.append(m)

    def metric(m: ModelRecord, name: str) -> Optional[float]:
        return benchmarks.get(m.key, {}).get(name)

    task_key = TASK_POLICIES.get(policy)
    basis = "unmeasured_deterministic_tiebreak"
    if policy == Policy.LOW_LATENCY and any(metric(m, "tokens_per_second") is not None for m in candidates):
        candidates.sort(key=lambda m: (m.placement != "local", -(metric(m, "tokens_per_second") or 0), m.key))
        basis = "measured:tokens_per_second"
    elif task_key and any(metric(m, f"score_{task_key}") is not None for m in candidates):
        candidates.sort(key=lambda m: (m.placement != "local", -(metric(m, f"score_{task_key}") or -1), m.key))
        basis = f"measured:score_{task_key}"
    elif policy == Policy.MAXIMUM_VERIFIED_QUALITY:
        scored = [m for m in candidates if metric(m, "verified_quality") is not None]
        candidates = sorted(scored, key=lambda m: (-(metric(m, "verified_quality") or 0), m.key))
        basis = "measured:verified_quality"
    else:
        candidates.sort(key=lambda m: (m.placement != "local", -(m.size_bytes or 0), m.key))

    selected: List[ModelRecord]
    if policy == Policy.MULTI_MODEL_VERIFICATION:
        selected, seen = [], set()
        for m in candidates:
            if m.family not in seen:
                selected.append(m)
                seen.add(m.family)
            if len(selected) == 2:
                break
        if len(selected) < 2:
            selected = []
    else:
        selected = candidates[:1]

    status, reason = "SELECTED", basis
    if not selected:
        status = "UNAVAILABLE"
        if policy == Policy.MAXIMUM_VERIFIED_QUALITY and not any(
                metric(m, "verified_quality") is not None for m in discovery.models):
            reason = "no_measured_benchmark_evidence"
        elif policy == Policy.MULTI_MODEL_VERIFICATION:
            reason = "fewer_than_two_distinct_families"
        else:
            reason = "no_eligible_model"
    return seal({
        "schema": "osiris.route-decision.v1",
        "request_id": str(uuid.uuid4()),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "policy": policy.value,
        "policy_version": POLICY_VERSION,
        "task": task,
        "privacy": privacy,
        "status": status,
        "rationale": reason,
        "selected": [{"provider": m.provider, "model": m.model_id, "family": m.family,
                      "placement": m.placement} for m in selected],
        "left_device": any(m.placement == "cloud" for m in selected),
        "consensus_is_not_proof": policy == Policy.MULTI_MODEL_VERIFICATION or None,
        "rejected": rejected,
        "providers": discovery.providers,
        "resources": {"free_ram_bytes": res.free_ram_bytes, "free_vram_bytes": res.vram_bytes},
        "repo_commit_sha": commit_sha,
    })
