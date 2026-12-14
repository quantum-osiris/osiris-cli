"""OSIRIS chooses which model answers a role, and records which one actually did.

A route policy lists, per role, the candidates in order. A candidate is a runtime and a model:

    ollama:gemma3:4b      a local model served by Ollama on this machine
    gemini                Google's hosted model, through ``osiris_cli.gemini_gateway``

The rules are code, not a prompt:

  * A cloud candidate is eligible only when the caller passed ``cloud_allowed=True``. Without it
    the request stays on this machine, and an unavailable local model is reported as unavailable.
    It never turns into a cloud call.
  * A local model must be installed under exactly the requested name. A missing model is
    ``MODEL_UNAVAILABLE``; no other installed model is substituted for it.
  * The next candidate is tried only because the policy lists it. Every candidate that was
    skipped or failed is recorded with its reason.
  * The route record keeps the requested model and the resolved model apart, with the local
    model's digest, the runtime, and whether the request left the device.

This reuses the existing provider contract (``providers.base``), the Ollama adapter
(``providers.ollama_compat``) and the Gemini gateway (redaction, token budget, call ledger).
It selects a model. It grants nothing: no route gives a model authority to execute.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import time
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .inference_gateway import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_MAX_WALL_S,
    AdmissionError,
    AdmittedStream,
    InferenceGateway,
    LocalOllamaTransport,
    local_broker,
)
from .model_eligibility import EligibilityError, Observation, evaluate, parse_context

POLICY_VERSION = "osiris-model-routes/v1"

# Starting choices for a laptop with one 8 GB GPU: one small local model for proposing and
# briefing, one local reasoning model for review. They are defaults, not benchmark winners.
DEFAULT_ROUTES: Dict[str, List[str]] = {
    "AURA": ["ollama:gemma3:4b", "gemini"],
    "AIDEN": ["ollama:qwen3:8b", "gemini"],
    "IRIS": ["ollama:gemma3:4b", "gemini"],
}

OLLAMA_TIMEOUT = 300.0
OLLAMA_CONTEXT = 8192   # tokens; the council's review and brief prompts carry the earlier roles' text


class RouteUnavailable(Exception):
    """No eligible candidate produced text. ``route`` holds what was tried and why."""

    def __init__(self, message: str, route: Dict[str, Any]):
        super().__init__(message)
        self.route = route


class EligibilityContextError(RouteUnavailable):
    """The governed dispatch context is missing or malformed. Nothing was called."""

    def __init__(self, code: str, message: str):
        super().__init__(message, {
            "policy": POLICY_VERSION, "status": "ELIGIBILITY_INVALID", "cloud_allowed": False,
            "attempts": [], "code": code, "reason": message,
        })


def load_routes(path: Optional[str] = None) -> Dict[str, List[str]]:
    """The route table: ``OSIRIS_MODEL_ROUTES`` (a JSON file ``{"ROLE": ["candidate", ...]}``)
    when set, else the defaults. A malformed file is an error, not a silent return to defaults."""
    path = path or os.environ.get("OSIRIS_MODEL_ROUTES", "")
    if not path:
        return {k: list(v) for k, v in DEFAULT_ROUTES.items()}
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or not all(
            isinstance(k, str) and isinstance(v, list) and v and all(isinstance(c, str) for c in v)
            for k, v in data.items()):
        raise ValueError(f"{path}: expected {{role: [candidate, ...]}}")
    for cands in data.values():
        for c in cands:
            parse_candidate(c)
    return data


def parse_candidate(candidate: str) -> Tuple[str, Optional[str]]:
    """``ollama:<model>`` -> ("ollama", model); ``gemini`` or ``gemini:<model>`` -> ("gemini", model)."""
    runtime, _, model = candidate.partition(":")
    if runtime == "ollama" and model:
        return "ollama", model
    if runtime == "gemini":
        return "gemini", model or None
    raise ValueError(f"unknown route candidate {candidate!r}")


class RoleNotAdmitted(ValueError):
    """The advertisement does not admit this model to this engineering role."""


def admit_role(advertisement: Any, role: str, *, runtime: str = "ollama",
               now_epoch_s: Optional[int] = None) -> List[str]:
    """Return the models admitted to one role, or raise before any inference call."""
    from .role_qualification import ROLES

    if role not in ROLES:
        raise RoleNotAdmitted(f"unknown engineering role {role!r}")
    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    if getattr(advertisement, "expires_epoch_s", 0) <= now:
        raise RoleNotAdmitted("capability advertisement has expired")
    candidates: List[str] = []
    for model in getattr(advertisement, "models", ()):
        if role in getattr(model, "capabilities", ()):
            candidate = f"{runtime}:{model.model}"
            if candidate not in candidates:
                candidates.append(candidate)
    if not candidates:
        raise RoleNotAdmitted(f"no model is qualified for {role!r}")
    return candidates


def routes_from_advertisement(advertisement: Any, *, runtime: str = "ollama",
                              now_epoch_s: Optional[int] = None) -> Dict[str, List[str]]:
    """Turn signed role evidence into the existing per-role candidate table.

    Expired advertisements and unqualified models contribute nothing. Roles keep the
    qualification spelling, uppercased, so ``code_generation`` becomes ``CODE_GENERATION``.
    """
    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    if getattr(advertisement, "expires_epoch_s", 0) <= now:
        raise ValueError("capability advertisement has expired")
    routes: Dict[str, List[str]] = {}
    from .role_qualification import ROLES

    for model in getattr(advertisement, "models", ()):
        # ``qualified`` is the overall threshold; the role list is the per-role evidence.
        for role in getattr(model, "capabilities", ()):
            if role not in ROLES:
                continue
            key = str(role).upper()
            candidate = f"{runtime}:{model.model}"
            routes.setdefault(key, [])
            if candidate not in routes[key]:
                routes[key].append(candidate)
    return routes


def routes_from_registry(registry_root: Optional[str] = None, *, node: str = "node-beta",
                         runtime: str = "ollama",
                         now_epoch_s: Optional[int] = None) -> Dict[str, List[str]]:
    from ..capability_registry import CapabilityRegistry

    registry = CapabilityRegistry(registry_root)
    advertisement = registry.latest(node)
    if advertisement is None:
        raise ValueError(f"no capability advertisement for {node}")
    return routes_from_advertisement(advertisement, runtime=runtime, now_epoch_s=now_epoch_s)


def ollama_installed(host: Optional[str] = None, timeout: float = 3.0) -> Dict[str, str]:
    """Installed Ollama models, name -> digest. Raises when the service does not answer."""
    from ..providers.ollama_compat import OllamaCompatibilityProvider, ollama_base_url
    base = ollama_base_url(host)
    prov = OllamaCompatibilityProvider(host=base, timeout=timeout)
    req = urllib.request.Request(f"{base}/api/tags", method="GET")
    with prov._urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())
    return {m.get("name", ""): m.get("digest", "") for m in data.get("models", [])}


def ollama_capabilities(host: Optional[str] = None, timeout: float = 3.0) -> Dict[str, List[str]]:
    """Installed Ollama model capabilities, name -> list of capability strings (e.g. 'completion', 'tools', 'vision').
    Reads 'capabilities' from /api/tags and queries POST /api/show when an entry omits capabilities."""
    from ..providers.ollama_compat import OllamaCompatibilityProvider, ollama_base_url
    base = ollama_base_url(host)
    prov = OllamaCompatibilityProvider(host=base, timeout=timeout)
    tags_req = urllib.request.Request(f"{base}/api/tags", method="GET")
    with prov._urlopen(tags_req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())
    out: Dict[str, List[str]] = {}
    for m in data.get("models", []):
        name = m.get("name", "")
        if not name:
            continue
        caps = m.get("capabilities")
        if isinstance(caps, list):
            out[name] = [str(c) for c in caps]
        else:
            try:
                req = urllib.request.Request(
                    f"{base}/api/show",
                    data=json.dumps({"model": name}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with prov._urlopen(req, timeout=timeout) as sresp:
                    sdata = json.loads(sresp.read().decode())
                scaps = sdata.get("capabilities")
                out[name] = [str(c) for c in scaps] if isinstance(scaps, list) else ["completion"]
            except Exception:
                out[name] = ["completion"]
    return out


def ensure_single_model_residency(
    target_model: str,
    host: Optional[str] = None,
    timeout: float = 5.0,
) -> List[str]:
    """8 GB VRAM guard: query /api/ps and unload any currently resident model != target_model
    via keep_alive=0 so two 4B/8B models never thrash GPU VRAM simultaneously."""
    from ..providers.ollama_compat import (
        _STDLIB_URLOPEN,
        OllamaCompatibilityProvider,
        ollama_base_url,
    )
    base = ollama_base_url(host)
    prov = OllamaCompatibilityProvider(host=base, timeout=timeout)
    evicted: List[str] = []
    try:
        ps_url = f"{base}/api/ps"
        if urllib.request.urlopen is not _STDLIB_URLOPEN:
            resp_ctx = urllib.request.urlopen(ps_url, timeout=timeout)
        else:
            resp_ctx = prov._urlopen(urllib.request.Request(ps_url, method="GET"), timeout=timeout)
        with resp_ctx as resp:
            ps_data = json.loads(resp.read().decode())
    except Exception:
        return evicted
    for m in ps_data.get("models", []):
        loaded_name = m.get("name") or m.get("model") or ""
        if loaded_name and loaded_name != target_model:
            try:
                OllamaCompatibilityProvider(host=base, model=loaded_name, timeout=timeout).unload_model(
                    loaded_name, timeout=timeout
                )
                evicted.append(loaded_name)
            except Exception:
                pass
    return evicted


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _resolve_osiris_home(osiris_home: Optional[str] = None) -> Tuple[pathlib.Path, bool]:
    """Return ``(resolved_home, is_explicit_override)``."""
    if osiris_home:
        return pathlib.Path(osiris_home).expanduser().resolve(), True
    env = (os.environ.get("OSIRIS_HOME") or "").strip()
    if env:
        resolved = pathlib.Path(env).expanduser().resolve()
        default_home = (pathlib.Path.home() / ".osiris").resolve()
        return resolved, resolved != default_home
    return (pathlib.Path.home() / ".osiris").resolve(), False


def _load_stored_observations(
    *,
    observations_path: Optional[str] = None,
    osiris_home: Optional[str] = None,
) -> Tuple[List[Observation], Optional[str]]:
    """Load validated ``Observation`` records from ``$OSIRIS_MODEL_OBSERVATIONS`` or
    ``$OSIRIS_HOME/model_observations.json``. Malformed files fail closed."""
    explicit_path = observations_path or (os.environ.get("OSIRIS_MODEL_OBSERVATIONS") or "").strip()
    home, _ = _resolve_osiris_home(osiris_home)
    cand = pathlib.Path(explicit_path).expanduser().resolve() if explicit_path else (home / "model_observations.json")
    if not cand.is_file():
        if explicit_path:
            raise EligibilityContextError(
                "ELIGIBILITY_MALFORMED",
                f"configured model observations file does not exist: {cand}",
            )
        return [], None
    try:
        raw = json.loads(cand.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EligibilityContextError(
            "ELIGIBILITY_MALFORMED",
            f"cannot parse model observations at {cand}: {exc}",
        ) from None
    req_state: Optional[str] = None
    if isinstance(raw, dict):
        items = raw.get("observations")
        if raw.get("required_state") is not None:
            req_state = str(raw["required_state"])
    elif isinstance(raw, list):
        items = raw
    else:
        raise EligibilityContextError("ELIGIBILITY_MALFORMED", f"{cand}: expected JSON object or array")
    if not isinstance(items, list):
        raise EligibilityContextError("ELIGIBILITY_MALFORMED", f"{cand}: observations must be a list")
    parsed: List[Observation] = []
    for item in items:
        try:
            parsed.append(item if isinstance(item, Observation) else Observation.from_dict(item))
        except EligibilityError as exc:
            raise EligibilityContextError(exc.code, f"{cand}: {exc.message}") from None
    return parsed, req_state


def _load_live_slice_observations(
    installed_map: Mapping[str, str],
    *,
    osiris_home: Optional[str] = None,
) -> List[Observation]:
    """Derive digest-pinned ``inference`` and ``benchmark`` observations from verified
    ``osiris.live-slice/v1`` artifacts matching currently installed digests."""
    home, is_hermetic = _resolve_osiris_home(osiris_home)
    search_roots = [home / "live-slice", home / "artifacts" / "live-slice"]
    if not is_hermetic:
        repo_root = pathlib.Path(__file__).resolve().parents[2]
        search_roots.append(repo_root / "artifacts" / "live-slice")

    runner_sha = hashlib.sha256(b"live-slice-runner/1").hexdigest()
    found: List[Observation] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        for sub in sorted(root.iterdir()):
            summary_path = sub / "summary.json"
            if not summary_path.is_file():
                continue
            try:
                raw_bytes = summary_path.read_bytes()
                data = json.loads(raw_bytes.decode("utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("schema") != "osiris.live-slice/v1":
                continue
            model = str(data.get("model") or "")
            digest = str(data.get("digest") or "")
            if not model or not digest or installed_map.get(model) != digest:
                continue
            qual = data.get("qualification") if isinstance(data.get("qualification"), dict) else {}
            adm = qual.get("admission") if isinstance(qual.get("admission"), dict) else {}
            obs_ts = adm.get("issued_epoch_s")
            if not isinstance(obs_ts, int) or isinstance(obs_ts, bool) or obs_ts <= 0:
                if sub.name.isdigit() and int(sub.name) > 0:
                    obs_ts = int(sub.name)
                else:
                    continue
            file_sha = hashlib.sha256(raw_bytes).hexdigest()
            if qual.get("ok") is True:
                try:
                    found.append(
                        Observation(
                            kind="inference",
                            model=model,
                            digest=digest,
                            observed_epoch_s=obs_ts,
                            evidence_sha256=file_sha,
                            source="probe",
                            valid=True,
                            detail="live-slice qualification",
                        )
                    )
                except EligibilityError:
                    pass
            bench = data.get("benchmark") if isinstance(data.get("benchmark"), dict) else {}
            verdict = str(bench.get("verdict") or "")
            manifest_sha = str(bench.get("manifest_sha256") or "")
            total = bench.get("total")
            passed = bench.get("passed")
            if (
                verdict in ("PASS", "FAIL", "INCONCLUSIVE")
                and len(manifest_sha) == 64
                and isinstance(total, int)
                and not isinstance(total, bool)
                and total >= 1
                and isinstance(passed, int)
                and not isinstance(passed, bool)
                and 0 <= passed <= total
            ):
                try:
                    found.append(
                        Observation(
                            kind="benchmark",
                            model=model,
                            digest=digest,
                            observed_epoch_s=obs_ts,
                            evidence_sha256=file_sha,
                            source="bench",
                            task_family="code",
                            verdict=verdict,
                            evaluator_revision="live-slice/1",
                            task_manifest_sha256=manifest_sha,
                            runner_sha256=runner_sha,
                            sample_count=total,
                            passed_count=passed,
                        )
                    )
                except EligibilityError:
                    pass
    return found


def discover_eligibility_context(
    *,
    cloud_allowed: bool = False,
    task_family: str = "code",
    required_state: str = "INFERENCE_READY",
    endpoint: Optional[str] = None,
    installed: Optional[Callable[[], Dict[str, str]]] = None,
    observations_path: Optional[str] = None,
    osiris_home: Optional[str] = None,
    now_epoch_s: Optional[int] = None,
) -> Dict[str, Any]:
    """Build a governed ``EligibilityContext`` dictionary from stored observations, live
    ``/api/tags`` digest discovery, and verified local qualification/benchmark artifacts.

    Never fabricates readiness when Ollama is offline or a model has no verified digest/inference
    evidence: missing rungs remain absent so ``model_router.route`` fails closed honestly.
    """
    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    stored, stored_req_state = _load_stored_observations(
        observations_path=observations_path,
        osiris_home=osiris_home,
    )
    observations: List[Observation] = list(stored)
    effective_required = stored_req_state or required_state

    probe_fn = installed or (lambda: ollama_installed(host=endpoint))
    live_installed: Dict[str, str] = {}
    try:
        raw_installed = probe_fn()
        if isinstance(raw_installed, Mapping):
            live_installed = {
                str(k): str(v)
                for k, v in raw_installed.items()
                if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            }
    except Exception:
        live_installed = {}

    for name, digest in sorted(live_installed.items()):
        observations.append(
            Observation(
                kind="installation",
                model=name,
                digest=digest,
                observed_epoch_s=now,
                evidence_sha256=_sha256_text(f"ollama:tags:installation:{name}:{digest}"),
                source="probe",
            )
        )
        observations.append(
            Observation(
                kind="service",
                model=name,
                digest=digest,
                observed_epoch_s=now,
                evidence_sha256=_sha256_text(f"ollama:tags:service:{name}:{digest}:{now}"),
                source="probe",
            )
        )

    if live_installed and not observations_path and not (os.environ.get("OSIRIS_MODEL_OBSERVATIONS") or "").strip():
        observations.extend(_load_live_slice_observations(live_installed, osiris_home=osiris_home))

    return {
        "observations": [obs.to_dict() for obs in observations],
        "now_epoch_s": now,
        "required_state": effective_required,
        "cloud_allowed": bool(cloud_allowed),
        "task_family": task_family,
    }


def _resolve_admitted_observations(
    *,
    model: str,
    endpoint: str,
    digest: Optional[str],
    task_family: str,
    capability: Optional[str],
    observations: Optional[Sequence[Observation]],
    now: int,
    timeout_s: float,
) -> Tuple[str, List[Observation], str]:
    """Resolve ``(digest, observations, capability)`` for governed local Ollama admission."""
    obs_list: List[Observation] = []
    if observations is not None:
        for item in observations:
            obs_list.append(item if isinstance(item, Observation) else Observation.from_dict(item))
    else:
        stored, _ = _load_stored_observations()
        obs_list.extend(stored)

    resolved_digest = (digest or "").strip()
    if not resolved_digest:
        for item in reversed(obs_list):
            if item.model == model and item.digest:
                resolved_digest = item.digest
                break
    if not resolved_digest:
        try:
            installed_map = ollama_installed(host=endpoint, timeout=min(3.0, max(0.5, float(timeout_s))))
        except Exception as exc:
            raise AdmissionError("DAEMON_UNAVAILABLE", f"Ollama unreachable at {endpoint}: {exc}") from None
        if model not in installed_map:
            raise AdmissionError(
                "MODEL_NOT_INSTALLED",
                f"{model!r} is not installed in Ollama at {endpoint}; no other model was substituted",
            )
        resolved_digest = str(installed_map.get(model) or "").strip() or _sha256_text(f"installed:{model}")

    if observations is None:
        obs_list.append(
            Observation(
                kind="installation",
                model=model,
                digest=resolved_digest,
                observed_epoch_s=now,
                evidence_sha256=_sha256_text(f"ollama:install:{model}:{resolved_digest}"),
                source="probe",
            )
        )
        obs_list.append(
            Observation(
                kind="service",
                model=model,
                digest=resolved_digest,
                observed_epoch_s=now,
                evidence_sha256=_sha256_text(f"ollama:service:{model}:{resolved_digest}:{now}"),
                source="probe",
            )
        )
        obs_list.extend(_load_live_slice_observations({model: resolved_digest}))

    resolved_cap = capability
    if not resolved_cap:
        bench_eval = evaluate(
            model,
            resolved_digest,
            task_family or "code",
            obs_list,
            now_epoch_s=now,
            required_state="BENCHMARKED",
        )
        resolved_cap = "OPERATIONAL" if bench_eval.eligible else "QUALIFICATION"
    return resolved_digest, obs_list, resolved_cap


def admitted_ollama_chat(
    *,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    endpoint: Optional[str] = None,
    digest: Optional[str] = None,
    system: str = "",
    tools: Optional[Sequence[Mapping[str, Any]]] = None,
    max_tokens: int = 1024,
    temperature: float = 0.0,
    timeout_s: float = 120.0,
    num_ctx: int = 8192,
    think: Optional[bool] = None,
    response_schema: Optional[Mapping[str, Any]] = None,
    task_family: str = "code",
    capability: Optional[str] = None,
    observations: Optional[Sequence[Observation]] = None,
    now_epoch_s: Optional[int] = None,
    admission_broker: Optional[Any] = None,
) -> Dict[str, Any]:
    """Dispatch one local Ollama chat through ``AdmissionBroker`` + ``InferenceGateway`` + ``LocalOllamaTransport``."""
    from ..providers.ollama_compat import ollama_base_url

    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    resolved_endpoint = ollama_base_url(endpoint)
    wall_s = max(1, int(timeout_s))
    tok_budget = max(1, int(max_tokens))
    broker = admission_broker or local_broker(
        max_tokens=max(DEFAULT_MAX_TOKENS, tok_budget),
        max_wall_s=max(DEFAULT_MAX_WALL_S, wall_s),
    )
    gateway = InferenceGateway(broker)
    transport = LocalOllamaTransport(broker, gateway, endpoint=resolved_endpoint)
    resolved_digest, obs_list, resolved_cap = _resolve_admitted_observations(
        model=model,
        endpoint=resolved_endpoint,
        digest=digest,
        task_family=task_family,
        capability=capability,
        observations=observations,
        now=now,
        timeout_s=float(timeout_s),
    )
    return transport.chat(
        model=model,
        digest=resolved_digest,
        messages=messages,
        observations=obs_list,
        capability=resolved_cap,
        task_family=task_family or "code",
        max_tokens=tok_budget,
        timeout_s=wall_s,
        now_epoch_s=now,
        tools=tools,
        system=system,
        temperature=float(temperature),
        num_ctx=num_ctx,
        think=think,
        response_schema=response_schema,
    )


def admitted_ollama_stream(
    *,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    endpoint: Optional[str] = None,
    digest: Optional[str] = None,
    system: str = "",
    tools: Optional[Sequence[Mapping[str, Any]]] = None,
    max_tokens: int = 1024,
    temperature: float = 0.0,
    timeout_s: float = 120.0,
    num_ctx: int = 4096,
    think: Optional[bool] = None,
    retry_5xx_backoff_s: Optional[float] = None,
    task_family: str = "code",
    capability: Optional[str] = None,
    observations: Optional[Sequence[Observation]] = None,
    now_epoch_s: Optional[int] = None,
    admission_broker: Optional[Any] = None,
) -> AdmittedStream:
    """Dispatch one local Ollama streaming chat consuming 1 ``AdmissionToken`` via ``LocalOllamaTransport``."""
    from ..providers.ollama_compat import ollama_base_url

    now = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    resolved_endpoint = ollama_base_url(endpoint)
    wall_s = max(1, int(timeout_s))
    tok_budget = max(1, int(max_tokens))
    broker = admission_broker or local_broker(
        max_tokens=max(DEFAULT_MAX_TOKENS, tok_budget),
        max_wall_s=max(DEFAULT_MAX_WALL_S, wall_s),
    )
    gateway = InferenceGateway(broker)
    transport = LocalOllamaTransport(broker, gateway, endpoint=resolved_endpoint)
    resolved_digest, obs_list, resolved_cap = _resolve_admitted_observations(
        model=model,
        endpoint=resolved_endpoint,
        digest=digest,
        task_family=task_family,
        capability=capability,
        observations=observations,
        now=now,
        timeout_s=float(timeout_s),
    )
    return transport.stream_chat(
        model=model,
        digest=resolved_digest,
        messages=messages,
        observations=obs_list,
        capability=resolved_cap,
        task_family=task_family or "code",
        max_tokens=tok_budget,
        timeout_s=wall_s,
        now_epoch_s=now,
        tools=tools,
        system=system,
        temperature=float(temperature),
        num_ctx=num_ctx,
        think=think,
        retry_5xx_backoff_s=retry_5xx_backoff_s,
    )


def _call_ollama(
    model: str,
    system: str,
    prompt: str,
    max_tokens: int,
    temperature: float,
    *,
    digest: Optional[str] = None,
    observations: Optional[Sequence[Observation]] = None,
    capability: Optional[str] = None,
    task_family: str = "code",
    now_epoch_s: Optional[int] = None,
    admission_broker: Optional[Any] = None,
) -> Dict[str, Any]:
    evicted = ensure_single_model_residency(model)
    dispatch_out = admitted_ollama_chat(
        model=model,
        digest=digest,
        messages=[{"role": "user", "content": prompt}],
        system=system,
        max_tokens=max_tokens,
        temperature=temperature,
        timeout_s=OLLAMA_TIMEOUT,
        num_ctx=OLLAMA_CONTEXT,
        think=False,
        task_family=task_family or "code",
        capability=capability,
        observations=observations,
        now_epoch_s=now_epoch_s,
        admission_broker=admission_broker,
    )
    if not dispatch_out.get("ok"):
        raise RuntimeError(str(dispatch_out.get("error") or "admission dispatch failed"))
    res = dispatch_out.get("result") or {}
    return {
        "text": res.get("content", ""),
        "model": res.get("model"),
        "is_mock": bool(res.get("is_mock", False)),
        "evicted_models": evicted,
        "admission": dispatch_out.get("admission"),
    }


def _call_gemini(model: Optional[str], system: str, prompt: str, max_tokens: int, temperature: float,
                 purpose: str) -> Dict[str, Any]:
    from .. import gemini_gateway
    out = gemini_gateway.generate(prompt, purpose=purpose, model=model, system=system,
                                  max_output_tokens=max_tokens, temperature=temperature)
    return {"text": out["text"], "model": f"{out['backend']}:{out.get('model_version') or model or 'gemini'}"}


def route(role: str, system: str, prompt: str, *, cloud_allowed: bool = False,
          routes: Optional[Dict[str, List[str]]] = None, max_tokens: int = 1500, temperature: float = 0.3,
          required_capabilities: Optional[List[str]] = None,
          installed: Optional[Callable[[], Dict[str, str]]] = None,
          capabilities: Optional[Callable[[], Dict[str, List[str]]]] = None,
          call_ollama: Optional[Callable[..., Dict[str, Any]]] = None,
          call_gemini: Optional[Callable[..., Dict[str, Any]]] = None,
          eligibility: Mapping[str, Any],
          task_family: str = "",
          admission_broker: Optional[Any] = None) -> Tuple[str, Dict[str, Any]]:
    """Run the first eligible candidate for ``role`` that answers. Returns (text, route record);
    raises RouteUnavailable (carrying the record) when none does.

    ``eligibility`` is required. A missing or malformed context raises
    EligibilityContextError before any model is called; a local candidate with no fresh,
    matching eligibility evidence is skipped, never dispatched on trust.
    """
    try:
        context = parse_context(eligibility, task_family=task_family)
    except EligibilityError as exc:
        raise EligibilityContextError(exc.code, exc.message) from None
    routes = load_routes() if routes is None else routes
    candidates = routes.get(role)
    if not candidates:
        raise RouteUnavailable(f"no route is configured for role {role}",
                               {"policy": POLICY_VERSION, "role": role, "status": "NO_ROUTE",
                                "cloud_allowed": bool(cloud_allowed), "attempts": []})
    installed = installed or ollama_installed
    injected_call_ollama = call_ollama
    call_gemini = call_gemini or _call_gemini
    attempts: List[Dict[str, Any]] = []
    local: Optional[Dict[str, str]] = None
    local_caps: Optional[Dict[str, List[str]]] = None
    local_error: Optional[str] = None

    for index, candidate in enumerate(candidates):
        runtime, model = parse_candidate(candidate)
        attempt: Dict[str, Any] = {"candidate": candidate, "runtime": runtime, "requested_model": model}
        attempts.append(attempt)
        if runtime == "gemini":
            if not cloud_allowed or not context.cloud_allowed:
                attempt.update(status="NOT_PERMITTED",
                               reason="cloud use was not allowed by the caller and the eligibility context")
                continue
            try:
                out = call_gemini(model, system, prompt, max_tokens, temperature, f"agents.task/{role}")
            except Exception as e:  # noqa: BLE001 - recorded, then the next listed candidate
                attempt.update(status="FAILED", reason=f"{type(e).__name__}: {str(e)[:200]}")
                continue
            digest = None
        else:
            if local is None and local_error is None:
                try:
                    local = installed()
                except Exception as e:  # noqa: BLE001
                    local_error = f"Ollama is not reachable: {type(e).__name__}: {str(e)[:120]}"
            if local is None:
                attempt.update(status="RUNTIME_UNAVAILABLE", reason=local_error)
                continue
            if model not in local:
                attempt.update(status="MODEL_UNAVAILABLE",
                               reason=f"{model} is not installed in Ollama; no other model was substituted")
                continue
            try:
                verdict = evaluate(
                    model, local.get(model, ""), context.task_family,
                    context.observations,
                    now_epoch_s=context.now_epoch_s,
                    required_state=context.required_state,
                )
            except EligibilityError as exc:
                attempt.update(status="INELIGIBLE", reason=f"eligibility refused: {exc.code}")
                continue
            attempt["eligibility_state"] = verdict.state
            attempt["eligibility_outcome"] = verdict.outcome
            if not verdict.eligible:
                attempt.update(status="INELIGIBLE",
                               reason=f"{verdict.outcome}: {'; '.join(verdict.reasons)}")
                continue
            if required_capabilities:
                if local_caps is None:
                    try:
                        local_caps = (capabilities or ollama_capabilities)()
                    except Exception:
                        local_caps = {}
                model_caps = set(local_caps.get(model, []))
                missing_caps = [c for c in required_capabilities if c not in model_caps]
                if missing_caps:
                    attempt.update(
                        status="CAPABILITY_UNSUPPORTED",
                        reason=f"{model} lacks required capability {missing_caps!r} (reported: {sorted(model_caps)})",
                    )
                    continue
            adm_cap = (
                "OPERATIONAL"
                if (
                    context.required_state in ("BENCHMARKED", "PROMOTED")
                    or verdict.state in ("BENCHMARKED", "PROMOTED")
                )
                else "QUALIFICATION"
            )
            try:
                if injected_call_ollama is None:
                    out = _call_ollama(
                        model,
                        system,
                        prompt,
                        max_tokens,
                        temperature,
                        digest=local.get(model, ""),
                        observations=context.observations,
                        capability=adm_cap,
                        task_family=context.task_family or "code",
                        now_epoch_s=context.now_epoch_s,
                        admission_broker=admission_broker,
                    )
                elif admission_broker is not None:
                    from ..providers.ollama_compat import ollama_base_url
                    from .inference_gateway import AdmissionRequest

                    adm_req = AdmissionRequest(
                        capability=adm_cap,
                        provider="ollama",
                        endpoint=ollama_base_url(),
                        model=model,
                        digest=local.get(model, "") or _sha256_text(f"installed:{model}"),
                        task_family=context.task_family or "code",
                        max_tokens=max(1, int(max_tokens)),
                        max_wall_s=max(1, int(OLLAMA_TIMEOUT)),
                    )
                    adm_tok = admission_broker.issue(
                        adm_req, context.observations, now_epoch_s=context.now_epoch_s
                    )
                    gw_out = InferenceGateway(admission_broker).dispatch(
                        adm_tok,
                        adm_req,
                        lambda m=model: injected_call_ollama(m, system, prompt, max_tokens, temperature),
                        now_epoch_s=context.now_epoch_s,
                    )
                    if not gw_out.get("ok"):
                        raise RuntimeError(str(gw_out.get("error") or "admission dispatch failed"))
                    out = dict(gw_out["result"], admission=gw_out.get("admission"))
                else:
                    out = injected_call_ollama(model, system, prompt, max_tokens, temperature)
            except Exception as e:  # noqa: BLE001
                attempt.update(status="FAILED", reason=f"{type(e).__name__}: {str(e)[:200]}")
                continue
            if out.get("admission") is not None:
                attempt["admission"] = out["admission"]
            if out.get("model") != model:
                attempt.update(status="FAILED",
                               reason=f"the runtime answered as {out.get('model')!r}, not the requested {model!r}")
                continue
            digest = local[model] or None
        if out.get("is_mock") is True:
            attempt.update(status="FAILED", reason="mock output cannot masquerade as live model output")
            continue
        text = (out.get("text") or "").strip()
        if not text:
            attempt.update(status="FAILED", reason="the model returned no text")
            continue
        if "[gemma:mock" in text.lower() or "deterministic mock response" in text.lower():
            attempt.update(status="FAILED", reason="mock output cannot masquerade as live model output")
            continue
        attempt.update(status="ANSWERED")
        route_rec: Dict[str, Any] = {
            "policy": POLICY_VERSION, "role": role, "status": "ANSWERED", "cloud_allowed": bool(cloud_allowed),
            "runtime": runtime, "requested_model": model, "resolved_model": out.get("model"),
            "resolved_digest": digest, "left_device": runtime == "gemini",
            "fallback_used": index > 0,
            "reason": "first listed candidate" if index == 0 else
                      f"candidate {index + 1} in the route policy; earlier candidates are in attempts",
            "eligibility_context": {
                "now_epoch_s": context.now_epoch_s, "required_state": context.required_state,
                "task_family": context.task_family, "cloud_allowed": context.cloud_allowed,
                "observations": len(context.observations),
            },
            "attempts": attempts,
        }
        if out.get("admission") is not None:
            route_rec["admission"] = out["admission"]
        return text, route_rec

    status = "NO_ELIGIBLE_MODEL" if any(a["status"] == "INELIGIBLE" for a in attempts) else "MODEL_UNAVAILABLE"
    record = {"policy": POLICY_VERSION, "role": role, "status": status,
              "cloud_allowed": bool(cloud_allowed), "runtime": None, "requested_model": parse_candidate(candidates[0])[1],
              "resolved_model": None, "resolved_digest": None, "left_device": False, "fallback_used": False,
              "eligibility_context": {
                  "now_epoch_s": context.now_epoch_s, "required_state": context.required_state,
                  "task_family": context.task_family, "cloud_allowed": context.cloud_allowed,
                  "observations": len(context.observations),
              },
              "attempts": attempts}
    raise RouteUnavailable("; ".join(f"{a['candidate']}: {a['status']} ({a.get('reason')})" for a in attempts), record)
