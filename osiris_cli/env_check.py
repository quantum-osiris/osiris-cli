"""Credential/environment awareness for OSIRIS: parse, classify, verify, and plan.

Values are never printed, logged or returned: reports carry only variable names,
presence, length class and the outcome of read-only provider authentication checks.
`VERCEL_OIDC_TOKEN` is classified as a Vercel-platform credential and is never handed
to a quantum provider.
"""

from __future__ import annotations

import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

DEFAULT_ENV_FILE = "~/.env.local"

# name -> (provider, secret?, scope). scope: server | public | platform
KNOWN: Dict[str, Dict[str, Any]] = {
    "OPENAI_API_KEY": {"provider": "openai", "secret": True, "scope": "server"},
    "MISTRAL_API_KEY": {"provider": "mistral", "secret": True, "scope": "server"},
    "DASHSCOPE_API_KEY": {"provider": "qwen", "secret": True, "scope": "server"},
    "OLLAMA_HOST": {"provider": "ollama", "secret": False, "scope": "server"},
    "OSIRIS_LOCAL_BASE_URL": {"provider": "local", "secret": False, "scope": "server"},
    "OSIRIS_GEMMA_ENDPOINT": {"provider": "gemma", "secret": False, "scope": "server"},
    "GEMINI_API_KEY": {"provider": "gemini", "secret": True, "scope": "server"},
    "GOOGLE_API_KEY": {"provider": "gemini", "secret": True, "scope": "server"},
    "ZENODO_TOKEN": {"provider": "zenodo", "secret": True, "scope": "server"},
    "IBM_QUANTUM_TOKEN": {"provider": "ibm_quantum", "secret": True, "scope": "server"},
    "BLUEQUBIT_API_TOKEN": {"provider": "bluequbit", "secret": True, "scope": "server"},
    "VERCEL_TOKEN": {"provider": "vercel", "secret": True, "scope": "platform"},
    "VERCEL_API_TOKEN": {"provider": "vercel", "secret": True, "scope": "platform"},
    "VERCEL_OIDC_TOKEN": {"provider": "vercel_oidc", "secret": True, "scope": "platform"},
    "SUPABASE_URL": {"provider": "supabase", "secret": False, "scope": "server"},
    "NEXT_PUBLIC_SUPABASE_ANON_KEY": {"provider": "supabase", "secret": False, "scope": "public"},
    "SUPABASE_PUBLISHABLE_KEY": {"provider": "supabase", "secret": False, "scope": "public"},
    "SUPABASE_SERVICE_ROLE_KEY": {"provider": "supabase", "secret": True, "scope": "server"},
    "SUPABASE_SECRET_KEY": {"provider": "supabase", "secret": True, "scope": "server"},
    "SUPABASE_JWT_SECRET": {"provider": "supabase", "secret": True, "scope": "server"},
    "SUPABASE_ACCESS_TOKEN": {"provider": "supabase", "secret": True, "scope": "platform"},
    "POSTGRES_URL": {"provider": "postgres", "secret": True, "scope": "server"},
    "POSTGRES_PRISMA_URL": {"provider": "postgres", "secret": True, "scope": "server"},
    "POSTGRES_URL_NON_POOLING": {"provider": "postgres", "secret": True, "scope": "server"},
    "POSTGRES_PASSWORD": {"provider": "postgres", "secret": True, "scope": "server"},
    "POSTGRES_USER": {"provider": "postgres", "secret": False, "scope": "server"},
    "POSTGRES_HOST": {"provider": "postgres", "secret": False, "scope": "server"},
    "POSTGRES_DATABASE": {"provider": "postgres", "secret": False, "scope": "server"},
}

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
_SECRETISH = re.compile(r"(SECRET|SERVICE_ROLE|PASSWORD|PRIVATE|TOKEN|_KEY$)", re.I)


def parse_env_file(path: str = DEFAULT_ENV_FILE) -> Dict[str, str]:
    """Parse KEY=VALUE lines. Lines that are not assignments (e.g. pasted snippets) are ignored."""
    p = Path(os.path.expanduser(path))
    out: Dict[str, str] = {}
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        v = m.group(2)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[m.group(1)] = v
    return out


def _suggest(name: str) -> Optional[str]:
    """Closest known name within edit distance 2 (catches e.g. SUPABASE_ACCCESS_TOKEN)."""
    def dist(a: str, b: str) -> int:
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            for j, cb in enumerate(b, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
            prev = cur
        return prev[-1]

    best = min(KNOWN, key=lambda k: dist(name, k))
    return best if dist(name, best) <= 2 else None


def audit(values: Mapping[str, str]) -> Dict[str, Any]:
    """Names-only audit: presence, empties, typos, public-scope leak risks."""
    entries: List[Dict[str, Any]] = []
    issues: List[Dict[str, str]] = []
    for name in sorted(values):
        v = values[name]
        meta = KNOWN.get(name)
        e: Dict[str, Any] = {
            "name": name,
            "provider": meta["provider"] if meta else None,
            "scope": meta["scope"] if meta else "unknown",
            "present": bool(v.strip()),
            "length_class": "empty" if not v.strip() else ("short" if len(v) < 16 else "ok"),
        }
        entries.append(e)
        if not v.strip():
            issues.append({"name": name, "issue": "empty_value"})
        if meta is None:
            hint = _suggest(name)
            if hint and name not in KNOWN:
                issues.append({"name": name, "issue": "probable_typo", "suggest": hint})
        if name.startswith("NEXT_PUBLIC_") and _SECRETISH.search(name[len("NEXT_PUBLIC_"):]) and not name.endswith("ANON_KEY"):
            issues.append({"name": name, "issue": "secret_named_variable_exposed_to_browser"})
    return {"schema": "osiris.env.audit.v1", "count": len(entries), "variables": entries, "issues": issues}


def missing_for_providers(values: Mapping[str, str]) -> List[str]:
    have = {KNOWN[k]["provider"] for k, v in values.items() if k in KNOWN and v.strip()}
    return sorted({"openai", "mistral", "qwen", "gemini", "zenodo", "ibm_quantum", "bluequbit"} - have)


def _http_status(url: str, headers: Dict[str, str], timeout: float = 12.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "osiris-cli", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https endpoints
            return {"http": r.status}
    except urllib.error.HTTPError as exc:
        return {"http": exc.code}
    except (urllib.error.URLError, OSError) as exc:
        return {"http": None, "error": type(exc).__name__}


def _classify(res: Dict[str, Any]) -> str:
    h = res.get("http")
    if h is None:
        return "unreachable"
    if 200 <= h < 300:
        return "authenticated"
    if h in (401, 403):
        return "auth_failure"
    return f"http_{h}"


def verify_live(values: Mapping[str, str], providers: Optional[List[str]] = None, quantum: bool = False) -> List[Dict[str, Any]]:
    """Read-only authentication checks. Never bills a job; never returns secrets."""
    want = set(providers) if providers else None
    out: List[Dict[str, Any]] = []

    def add(provider: str, status: str, **extra: Any) -> None:
        if want is None or provider in want:
            out.append({"provider": provider, "status": status, **extra})

    def val(*names: str) -> str:
        for n in names:
            if values.get(n, "").strip():
                return values[n].strip()
        return ""

    k = val("OPENAI_API_KEY")
    add("openai", _classify(_http_status("https://api.openai.com/v1/models", {"Authorization": f"Bearer {k}"})) if k else "not_configured")
    k = val("MISTRAL_API_KEY")
    add("mistral", _classify(_http_status("https://api.mistral.ai/v1/models", {"Authorization": f"Bearer {k}"})) if k else "not_configured")
    k = val("DASHSCOPE_API_KEY")
    if k:
        from osiris_cli.providers.openai_compat import KNOWN_ENDPOINTS
        base = (values.get("OSIRIS_QWEN_BASE_URL") or KNOWN_ENDPOINTS["qwen"]["base_url"]).rstrip("/")
        status = _classify(_http_status(base + "/models", {"Authorization": f"Bearer {k}"}))
        # A 404 means the endpoint has no /models listing, not a bad key: say so instead of guessing.
        add("qwen", "listing_unavailable" if status == "http_404" else status, endpoint=base,
            note="if /models is unavailable, pin a model with OSIRIS_QWEN_MODEL")
    else:
        add("qwen", "not_configured")
    k = val("GEMINI_API_KEY", "GOOGLE_API_KEY")
    if not k:
        add("gemini", "not_configured")
    else:
        try:
            from osiris_cli import gemini_gateway
            gemini_gateway.list_models(k, timeout=12.0)
            add("gemini", "authenticated")
        except urllib.error.HTTPError as exc:
            add("gemini", _classify({"http": exc.code}))
        except (urllib.error.URLError, OSError) as exc:
            add("gemini", _classify({"http": None, "error": type(exc).__name__}))
    k = val("ZENODO_TOKEN")
    add("zenodo", _classify(_http_status("https://zenodo.org/api/deposit/depositions?size=1", {"Authorization": f"Bearer {k}"})) if k else "not_configured",
        access="read-only listing of own depositions; no upload or publish")
    k = val("VERCEL_TOKEN", "VERCEL_API_TOKEN")
    add("vercel", _classify(_http_status("https://api.vercel.com/v2/user", {"Authorization": f"Bearer {k}"})) if k else "not_configured",
        note="VERCEL_OIDC_TOKEN is platform-only and is never used as a quantum-provider credential")
    url, anon = val("SUPABASE_URL"), val("NEXT_PUBLIC_SUPABASE_ANON_KEY", "SUPABASE_PUBLISHABLE_KEY")
    if url.startswith("https://") and anon:
        add("supabase", _classify(_http_status(url.rstrip("/") + "/auth/v1/settings", {"apikey": anon})), key_used="anon/publishable (never service role)")
    else:
        add("supabase", "not_configured")
    add("postgres", "configured_not_probed" if val("POSTGRES_URL") else "not_configured", note="no connection attempted")

    if quantum:
        tok = val("BLUEQUBIT_API_TOKEN")
        if not tok:
            add("bluequbit", "not_configured")
        else:
            try:
                import datetime

                import bluequbit

                since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)
                try:
                    jobs = bluequbit.BQClient(tok).search(created_later_than=since)
                except TypeError:
                    jobs = None  # SDK 0.19.1b1 raises TypeError iterating an empty result after a successful call
                add("bluequbit", "authenticated" if jobs else "authenticated_no_recent_jobs", access="job listing only; no job submitted")
            except Exception as exc:  # SDK error classes vary by version
                add("bluequbit", "auth_failure_or_error", error=type(exc).__name__)
        tok = val("IBM_QUANTUM_TOKEN")
        if not tok:
            add("ibm_quantum", "not_configured")
        else:
            try:
                from qiskit_ibm_runtime import QiskitRuntimeService

                n = len(QiskitRuntimeService(channel="ibm_quantum_platform", token=tok).backends())
                add("ibm_quantum", "authenticated", backends_visible=n, access="backend listing only; no job submitted")
            except Exception as exc:
                add("ibm_quantum", "auth_failure_or_error", error=type(exc).__name__)
    else:
        for p in ("bluequbit", "ibm_quantum"):
            add(p, "configured_not_probed" if val("BLUEQUBIT_API_TOKEN" if p == "bluequbit" else "IBM_QUANTUM_TOKEN") else "not_configured",
                note="pass --quantum for a read-only SDK auth check")
    return out


def vercel_sync_plan(values: Mapping[str, str]) -> Dict[str, Any]:
    """Names-only plan of what to place in a Vercel project, per environment. Pushes nothing."""
    plan: List[Dict[str, Any]] = []
    for name in sorted(values):
        meta = KNOWN.get(name)
        if not values[name].strip():
            continue
        if meta is None or meta["scope"] == "platform":
            reason = "unknown_name_review_first" if meta is None else "platform_credential_do_not_sync_to_project_runtime"
            plan.append({"name": name, "action": "skip", "reason": reason})
            continue
        plan.append({
            "name": name,
            "action": "add",
            "type": "sensitive" if meta["secret"] else "plain",
            "targets": ["production", "preview"] if meta["secret"] else ["production", "preview", "development"],
            "browser_exposed": meta["scope"] == "public",
        })
    return {
        "schema": "osiris.env.vercel_plan.v1",
        "executes": False,
        "note": "Plan only. Apply per variable with `vercel env add <NAME> <environment>` after review; secrets are never written to this plan.",
        "plan": plan,
    }
