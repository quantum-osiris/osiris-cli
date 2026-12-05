"""Per-skill model routing: which provider and model runs each OSIRIS skill, and why.

Deterministic; no model is consulted. A decision depends only on the skill's entry in
``SKILL_ROUTES``, the operator's flags (``--provider``, ``--model``, ``--local-only``), the
environment (``OSIRIS_LOCAL_ONLY`` / ``OSIRIS_NO_CLOUD``) and live discovery of installed or
configured models (policy_router.discover). Every decision is sealed with policy_router.seal
(RFC 8785 canonical JSON + SHA-256), like ``osiris route explain``.

Tiers
  edge         lightweight parsing/validation. Local only; smallest installed model first (fits
               Node Alpha), in the skill's family order.
  workstation  local only; largest model that fits free RAM/VRAM first (Node Beta).
  frontier     complex tool/deployment orchestration and long synthesis. Cloud first (Gemini,
               Mistral, Qwen in the skill's family order) when a credential is configured and nothing
               forbids it; local Ollama models follow as the offline fallback.

Cloud is never used for an edge or workstation skill unless the operator names a cloud provider,
and never at all under ``--local-only``, ``OSIRIS_LOCAL_ONLY`` or ``OSIRIS_NO_CLOUD``: an explicit
cloud provider then makes the decision REFUSED instead of silently local.

Within a cloud family the order is: the operator's ``OSIRIS_<PROVIDER>_MODEL`` pin, then the
vendor's own tier naming (e.g. "pro", "large", "max"), then the model id. The decision labels the
naming hint as a vendor convention; it is not a measured quality ranking.

For skills that set "family_hints", ids naming those hints (e.g. "coder", "codestral") rank above
the vendor tier naming within the same family -- again a naming convention, not a measured ranking.

    python -m osiris_cli.skill_router deploy-to-vercel --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from osiris_cli.providers import policy_router as pr
from osiris_cli.providers.unified import CLOUD_PROVIDERS, PROVIDERS, Target, env_discovery

SCHEMA = "osiris.skill-route-decision.v1"
ROUTER_VERSION = "osiris.skill-router.v1"
TIERS = ("edge", "workstation", "frontier")
VENDOR_TIER_HINTS: Dict[str, Tuple[str, ...]] = {"gemini": ("pro",), "mistral": ("large", "medium"),
                                                  "qwen": ("max", "plus"), "openai": ()}
LOCAL_FAMILIES = ("qwen", "gemma", "llama", "mistral", "deepseek", "phi", "nemotron")
CACHE_TTL_S = 60.0


@dataclass(frozen=True)
class SkillRoute:
    task_class: str
    tier: str
    families: Tuple[str, ...]
    local_families: Tuple[str, ...] = ()
    family_hints: Tuple[str, ...] = ()
    needs_tools: bool = False
    needs_json: bool = False
    rationale: str = ""

    def __post_init__(self) -> None:
        if self.tier not in TIERS:
            raise ValueError(f"tier {self.tier!r} is not one of {TIERS}")

    @property
    def cloud_by_default(self) -> bool:
        return self.tier == "frontier"

    @property
    def fallback_families(self) -> Tuple[str, ...]:
        return self.local_families or self.families

    def to_dict(self) -> Dict[str, Any]:
        return {"task_class": self.task_class, "tier": self.tier, "families": list(self.families),
                "local_families": list(self.fallback_families), "family_hints": list(self.family_hints),
                "needs_tools": self.needs_tools,
                "needs_json": self.needs_json, "cloud_by_default": self.cloud_by_default,
                "rationale": self.rationale}


SKILL_ROUTES: Dict[str, SkillRoute] = {
    "osiris-preflight-check": SkillRoute(
        "validation", "edge", ("gemma", "qwen", "llama", "phi", "smollm"),
        rationale="Deterministic read-only audit; the model only summarizes probe output, so the "
                  "smallest installed local model is enough."),
    "osiris-claims-grounding-audit": SkillRoute(
        "validation", "edge", ("qwen", "gemma", "llama"),
        rationale="Verdicts come from the SYS-024 register and the grounding audit, not from the model; "
                  "exchanges under audit stay on device."),
    "osiris-dual-node-sync": SkillRoute(
        "parsing", "edge", ("gemma", "qwen", "llama"),
        rationale="Parses transport and commit-SHA status on Node Alpha; stays local."),
    "osiris-sandbox-patch": SkillRoute(
        "code", "workstation", ("qwen", "deepseek", "nemotron", "llama", "gemma", "mistral"),
        family_hints=("coder", "codestral"),
        rationale="Source code stays on device unless the operator names a cloud provider; the largest "
                  "local model that fits free memory is tried first. Within a family, ids naming "
                  "code-tuned variants (coder/codestral) rank first -- a naming convention, not a "
                  "measured quality ranking."),
    "deep-research": SkillRoute(
        "research", "frontier", ("gemini", "mistral", "qwen"), LOCAL_FAMILIES,
        rationale="Long multi-source synthesis: a frontier cloud model when permitted, local models offline."),
    "exotic-physics-paper": SkillRoute(
        "writing", "frontier", ("gemini", "mistral", "qwen"), LOCAL_FAMILIES,
        rationale="Long-form scientific drafting; the SYS-024 claims firewall still runs before any model."),
    "deploy-to-vercel": SkillRoute(
        "orchestration", "frontier", ("gemini", "mistral", "qwen"), ("qwen", "llama", "mistral", "gemma"),
        needs_tools=True, needs_json=True,
        rationale="Tool and deployment orchestration. The model only proposes a plan; osiris_cli.vercel_deploy "
                  "validates it against a strict schema and runs nothing without operator approval."),
}
DEFAULT_ROUTE = SkillRoute("general", "edge", ("qwen", "gemma", "llama"),
                           rationale="Skill without a route entry: local only.")

_CACHE: Dict[bool, Tuple[float, pr.Discovery]] = {}


def _truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes")


def live_discovery(cloud: bool, env: Mapping[str, str]) -> pr.Discovery:
    """policy_router.discover, cached for CACHE_TTL_S. With ``cloud`` False no cloud provider is
    contacted at all (not even its /models listing)."""
    hit = _CACHE.get(cloud)
    if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    probe_env = dict(env)
    if not cloud:
        probe_env["OSIRIS_NO_CLOUD"] = "1"
    disc = pr.discover(probe_env)
    _CACHE[cloud] = (time.monotonic(), disc)
    return disc


def clear_cache() -> None:
    _CACHE.clear()


def _gemini_model_ok(model_id: str) -> bool:
    from osiris_cli.gemini_gateway import MODEL_RE
    return bool(MODEL_RE.match(model_id))


def resolve(skill: str, *, provider: Optional[str] = None, model: Optional[str] = None, local_only: bool = False,
            discovery: Optional[pr.Discovery] = None, env: Optional[Mapping[str, str]] = None,
            resources: Optional[pr.Resources] = None) -> Dict[str, Any]:
    """Decide which targets run ``skill``. Returns a sealed ``osiris.skill-route-decision.v1`` record."""
    env = os.environ if env is None else env
    route = SKILL_ROUTES.get(skill, DEFAULT_ROUTE)
    local_only_source = ("--local-only" if local_only else "OSIRIS_LOCAL_ONLY" if _truthy(env.get("OSIRIS_LOCAL_ONLY"))
                         else "OSIRIS_NO_CLOUD" if _truthy(env.get("OSIRIS_NO_CLOUD")) else None)
    explicit_cloud = provider in CLOUD_PROVIDERS
    cloud_allowed = local_only_source is None and (route.cloud_by_default or explicit_cloud)
    base: Dict[str, Any] = {
        "schema": SCHEMA, "router_version": ROUTER_VERSION, "policy_version": pr.POLICY_VERSION,
        "request_id": str(uuid.uuid4()), "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "skill": skill, "known_skill": skill in SKILL_ROUTES, "route": route.to_dict(),
        "constraints": {"provider": provider, "model": model, "local_only": local_only_source is not None,
                        "local_only_source": local_only_source, "cloud_allowed": cloud_allowed},
    }

    def finish(status: str, rationale: str, targets: Sequence[Target], rejected: List[Dict[str, str]],
               disc: Optional[pr.Discovery], res: Optional[pr.Resources]) -> Dict[str, Any]:
        rec = dict(base)
        rec.update({
            "status": status, "rationale": rationale,
            "selected": targets[0].to_dict() if targets else None,
            "fallbacks": [t.to_dict() for t in targets[1:]],
            "left_device": bool(targets) and targets[0].placement == "cloud",
            "rejected": rejected[:50],
            "providers": disc.providers if disc else {},
            "resources": ({"free_ram_bytes": res.free_ram_bytes, "free_vram_bytes": res.vram_bytes} if res else None),
        })
        return pr.seal(rec)

    if provider is not None and provider not in PROVIDERS:
        return finish("REFUSED", f"unknown provider {provider!r}; expected one of {sorted(PROVIDERS)}", [], [], None, None)
    if explicit_cloud and local_only_source:
        return finish("REFUSED", f"{provider} runs off-device but {local_only_source} is set", [], [], None, None)

    disc = discovery if discovery is not None else live_discovery(cloud_allowed, env)
    res = resources or pr.Resources.probe()
    rejected: List[Dict[str, str]] = []
    cloud: List[pr.ModelRecord] = []
    local: List[pr.ModelRecord] = []
    for m in disc.models:
        if not m.chat or (provider and m.provider != provider) or (model and model not in (m.model_id, m.key)):
            continue
        if m.provider not in PROVIDERS:
            rejected.append({"model": m.key, "reason": "provider_not_supported_by_unified_client"})
        elif m.placement == "cloud" and not cloud_allowed:
            rejected.append({"model": m.key, "reason": f"cloud_not_permitted ({local_only_source or route.tier + ' tier'})"})
        elif m.provider == "gemini" and not _gemini_model_ok(m.model_id):
            rejected.append({"model": m.key, "reason": "gemini_gateway_serves_gemini_models_only"})
        elif (m.placement == "local" and m.size_bytes and (res.free_ram_bytes or res.vram_bytes)
              and m.size_bytes > res.free_ram_bytes + res.vram_bytes):
            rejected.append({"model": m.key, "reason": "insufficient_memory"})
        else:
            (cloud if m.placement == "cloud" else local).append(m)

    def rank(families: Sequence[str]):
        order = {f: i for i, f in enumerate(families)}
        return lambda m: order.get(m.family, len(order))

    def pinned(m: pr.ModelRecord) -> int:
        return 0 if env.get(f"OSIRIS_{m.provider.upper()}_MODEL", "").strip() == m.model_id else 1

    def named_tier(m: pr.ModelRecord) -> int:
        return 0 if any(h in m.model_id.lower() for h in VENDOR_TIER_HINTS.get(m.provider, ())) else 1

    def hinted(m: pr.ModelRecord) -> int:
        return 0 if any(h in m.model_id.lower() for h in route.family_hints) else 1

    cloud_rank, local_rank = rank(route.families), rank(route.fallback_families)
    cloud.sort(key=lambda m: (pinned(m), cloud_rank(m), hinted(m), named_tier(m), m.model_id))
    if route.tier == "edge":
        local.sort(key=lambda m: (local_rank(m), hinted(m), m.size_bytes or float("inf"), m.key))
    else:
        local.sort(key=lambda m: (local_rank(m), hinted(m), -(m.size_bytes or 0), m.key))
    if cloud:
        # The second cloud target comes from another provider when there is one: if the first
        # provider is down, another model behind the same API usually is too.
        second = next((m for m in cloud[1:] if m.provider != cloud[0].provider), cloud[1] if len(cloud) > 1 else None)
        chosen = [cloud[0]] + ([second] if second else []) + local[:2]
    else:
        chosen = local[:3]
    targets = [Target(m.provider, m.model_id, m.placement) for m in chosen]

    if not targets and provider and model:
        # An explicit provider + model the discovery did not list (e.g. a provider without /models):
        # honoured as the operator's own declaration if that provider is configured and permitted.
        info = env_discovery(env)["providers"].get(provider, {})
        placement = "cloud" if provider in CLOUD_PROVIDERS else info.get("placement", "local")
        if info.get("configured") and (placement == "local" or cloud_allowed):
            targets = [Target(provider, model, placement)]
            return finish("SELECTED", "operator_override (provider and model named; not in discovery)",
                          targets, rejected, disc, res)

    if not targets:
        reason = "no eligible model"
        if provider or model:
            reason += f" for --provider {provider or '*'} --model {model or '*'}"
        return finish("UNAVAILABLE", reason, [], rejected, disc, res)

    if provider or model:
        rationale = "operator_override"
    elif targets[0].placement == "cloud":
        rationale = ("family_preference+vendor_tier_naming (a naming convention, not a measured quality ranking); "
                     "local models follow as the offline fallback")
    elif route.cloud_by_default:
        why = local_only_source or "no permitted cloud model was discovered"
        rationale = f"local_fallback ({why}); " + ("smallest_installed" if route.tier == "edge" else "largest_that_fits")
    else:
        rationale = "family_preference+" + ("smallest_installed" if route.tier == "edge" else "largest_that_fits")
    return finish("SELECTED", rationale, targets, rejected, disc, res)


def targets_of(decision: Mapping[str, Any]) -> List[Target]:
    if decision.get("status") != "SELECTED" or not decision.get("selected"):
        return []
    return [Target.from_dict(decision["selected"])] + [Target.from_dict(t) for t in decision.get("fallbacks", [])]


def verify(decision: Mapping[str, Any]) -> bool:
    """True when ``decision_sha256`` matches the record's canonical bytes (it was not edited)."""
    payload = {k: v for k, v in decision.items() if k not in ("canonicalization", "decision_sha256")}
    raw, how = pr._canonical_bytes(payload)
    return how == decision.get("canonicalization") and hashlib.sha256(raw).hexdigest() == decision.get("decision_sha256")


def summary(decision: Mapping[str, Any]) -> str:
    sel = decision.get("selected")
    head = f"{decision['skill']}: {decision['status']}"
    if sel:
        head += f" -> {sel['provider']}:{sel['model']} ({sel['placement']})"
        if decision.get("fallbacks"):
            head += " | fallbacks: " + ", ".join(f"{t['provider']}:{t['model']}" for t in decision["fallbacks"])
    return f"{head}\n  why: {decision['rationale']}\n  decision_sha256: {decision['decision_sha256']}"


def add_route_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--provider", choices=sorted(PROVIDERS), help="run on this provider only")
    parser.add_argument("--model", help="run this model id only (must be installed or listed, or pair it with --provider)")
    parser.add_argument("--local-only", action="store_true",
                        help="never leave the device (same as OSIRIS_LOCAL_ONLY=1)")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m osiris_cli.skill_router", description="explain a skill's model route")
    ap.add_argument("skill")
    add_route_flags(ap)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    decision = resolve(a.skill, provider=a.provider, model=a.model, local_only=a.local_only)
    print(json.dumps(decision, indent=2, sort_keys=True) if a.json else summary(decision))
    return 0 if decision["status"] == "SELECTED" else 3  # models_cli.EXIT_UNAVAILABLE


if __name__ == "__main__":
    sys.exit(main())
