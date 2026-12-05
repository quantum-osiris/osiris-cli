"""osiris_cli.skill_router: deterministic, sealed per-skill model routing (no network: discovery is injected)."""

import copy

import pytest

from osiris_cli import skill_router as sr
from osiris_cli.providers import policy_router as pr

GB = 1024 ** 3
ENV_KEYS = ("OSIRIS_NO_CLOUD", "OSIRIS_LOCAL_ONLY", "OSIRIS_GEMINI_MODEL", "OSIRIS_MISTRAL_MODEL", "OSIRIS_QWEN_MODEL",
            "MISTRAL_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "DASHSCOPE_API_KEY")


def disc(cloud=True):
    models = [
        pr.ModelRecord("ollama", "gemma3:1b", "gemma", "local", size_bytes=int(0.8 * GB)),
        pr.ModelRecord("ollama", "qwen2.5:7b", "qwen", "local", size_bytes=int(4.7 * GB)),
        pr.ModelRecord("ollama", "qwen2.5-coder:14b", "qwen", "local", size_bytes=9 * GB),
        pr.ModelRecord("ollama", "llama3.2:3b", "llama", "local", size_bytes=2 * GB),
        pr.ModelRecord("ollama", "nomic-embed-text", "other", "local", chat=False),
    ]
    if cloud:
        models += [
            pr.ModelRecord("gemini", "gemini-2.5-flash", "gemini", "cloud"),
            pr.ModelRecord("gemini", "gemini-2.5-pro", "gemini", "cloud"),
            pr.ModelRecord("gemini", "gemma-3-27b-it", "gemma", "cloud"),
            pr.ModelRecord("mistral", "mistral-small-latest", "mistral", "cloud"),
            pr.ModelRecord("mistral", "mistral-large-latest", "mistral", "cloud"),
            pr.ModelRecord("qwen", "qwen-max", "qwen", "cloud"),
            pr.ModelRecord("openai", "gpt-4o", "gpt", "cloud"),
        ]
    return pr.Discovery(models=models, providers={"ollama": {"status": "healthy"}})


RES = pr.Resources(free_ram_bytes=8 * GB, vram_bytes=0)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    sr.clear_cache()
    yield
    sr.clear_cache()


def route(skill, **kw):
    kw.setdefault("discovery", disc())
    kw.setdefault("resources", RES)
    return sr.resolve(skill, **kw)


def picks(decision):
    return [f"{t.provider}:{t.model}" for t in sr.targets_of(decision)]


def test_docs_route_table_matches_the_code():
    from pathlib import Path

    doc = (Path(__file__).resolve().parent.parent / "docs" / "MODEL_ROUTING.md").read_text(encoding="utf-8")
    for name, r in sr.SKILL_ROUTES.items():
        row = next((line for line in doc.splitlines() if line.startswith(f"| `{name}` |")), None)
        assert row is not None, f"{name} missing from docs/MODEL_ROUTING.md"
        cells = [c.strip() for c in row.strip("|").split("|")]
        assert cells[2] == r.tier and cells[4] == ", ".join(r.families), row


def test_route_table_tiers():
    frontier = {name for name, r in sr.SKILL_ROUTES.items() if r.tier == "frontier"}
    assert frontier == {"deep-research", "exotic-physics-paper", "deploy-to-vercel"}
    assert sr.SKILL_ROUTES["deploy-to-vercel"].needs_tools and sr.SKILL_ROUTES["deploy-to-vercel"].needs_json
    assert all(r.families for r in sr.SKILL_ROUTES.values())


def test_edge_skill_stays_local_and_prefers_the_smallest_model():
    d = route("osiris-preflight-check")
    assert d["status"] == "SELECTED" and picks(d) == ["ollama:gemma3:1b", "ollama:qwen2.5:7b", "ollama:llama3.2:3b"]
    assert d["left_device"] is False and d["constraints"]["cloud_allowed"] is False
    assert {r["model"] for r in d["rejected"] if r["reason"].startswith("cloud_not_permitted")} >= {"gemini:gemini-2.5-pro"}
    assert "smallest_installed" in d["rationale"]


def test_workstation_skill_takes_the_largest_model_that_fits():
    d = route("osiris-sandbox-patch")
    assert picks(d)[0] == "ollama:qwen2.5:7b"
    assert {"model": "ollama:qwen2.5-coder:14b", "reason": "insufficient_memory"} in d["rejected"]


def test_frontier_skill_goes_cloud_first_with_local_offline_fallback():
    d = route("deploy-to-vercel")
    # cloud: best Gemini, then the best model of the next provider (not a second Gemini); then local fallbacks
    assert picks(d) == ["gemini:gemini-2.5-pro", "mistral:mistral-large-latest", "ollama:qwen2.5:7b", "ollama:llama3.2:3b"]
    assert d["left_device"] is True and "not a measured quality ranking" in d["rationale"]
    assert {"model": "gemini:gemma-3-27b-it", "reason": "gemini_gateway_serves_gemini_models_only"} in d["rejected"]


def test_operator_pin_wins_within_a_cloud_family(monkeypatch):
    monkeypatch.setenv("OSIRIS_GEMINI_MODEL", "gemini-2.5-flash")
    assert picks(route("deep-research"))[0] == "gemini:gemini-2.5-flash"


def test_family_order_applies_when_the_first_family_is_absent():
    no_gemini = disc()
    no_gemini.models = [m for m in no_gemini.models if m.provider != "gemini"]
    assert picks(route("deep-research", discovery=no_gemini))[:2] == ["mistral:mistral-large-latest", "qwen:qwen-max"]
    only_mistral = disc()
    only_mistral.models = [m for m in only_mistral.models if m.placement == "local" or m.provider == "mistral"]
    assert picks(route("deep-research", discovery=only_mistral))[:2] == ["mistral:mistral-large-latest",
                                                                           "mistral:mistral-small-latest"]


@pytest.mark.parametrize("how,source", [("flag", "--local-only"), ("OSIRIS_LOCAL_ONLY", "OSIRIS_LOCAL_ONLY"),
                                        ("OSIRIS_NO_CLOUD", "OSIRIS_NO_CLOUD")])
def test_local_only_keeps_a_frontier_skill_on_device(monkeypatch, how, source):
    if how != "flag":
        monkeypatch.setenv(how, "1")
    d = route("deploy-to-vercel", local_only=(how == "flag"))
    assert d["status"] == "SELECTED" and all(t.placement == "local" for t in sr.targets_of(d))
    assert d["constraints"]["local_only_source"] == source and d["left_device"] is False
    assert d["rationale"].startswith(f"local_fallback ({source})")


def test_explicit_cloud_provider_with_local_only_is_refused_not_run_locally():
    d = route("deep-research", provider="gemini", local_only=True)
    assert d["status"] == "REFUSED" and sr.targets_of(d) == [] and "gemini runs off-device" in d["rationale"]


def test_explicit_cloud_provider_is_allowed_for_an_edge_skill():
    d = route("osiris-claims-grounding-audit", provider="mistral")
    assert picks(d)[0] == "mistral:mistral-large-latest" and d["rationale"] == "operator_override" and d["left_device"]


def test_unknown_provider_is_refused():
    assert route("deep-research", provider="openrouter")["status"] == "REFUSED"


def test_explicit_model_not_listed_is_honoured_only_for_a_configured_provider(monkeypatch):
    empty = pr.Discovery()
    assert route("deep-research", provider="mistral", model="mistral-medium-2508", discovery=empty)["status"] == "UNAVAILABLE"
    monkeypatch.setenv("MISTRAL_API_KEY", "m-test")
    d = route("deep-research", provider="mistral", model="mistral-medium-2508", discovery=empty)
    assert picks(d) == ["mistral:mistral-medium-2508"] and d["rationale"].startswith("operator_override")


def test_nothing_discovered_is_unavailable():
    d = route("osiris-preflight-check", discovery=pr.Discovery())
    assert d["status"] == "UNAVAILABLE" and d["selected"] is None and d["rationale"] == "no eligible model"


def test_unknown_skill_gets_the_local_only_default_route():
    d = route("some-new-skill")
    assert d["known_skill"] is False and d["route"]["tier"] == "edge" and not d["left_device"]


def test_decisions_are_sealed_and_tampering_is_detected():
    d = route("deploy-to-vercel")
    assert d["schema"] == sr.SCHEMA and len(d["decision_sha256"]) == 64 and sr.verify(d)
    forged = copy.deepcopy(d)
    forged["selected"]["model"] = "gemini-ultra-forged"
    assert not sr.verify(forged)


def test_live_discovery_never_contacts_cloud_for_local_routes(monkeypatch):
    seen = []

    def fake_discover(env):
        seen.append(dict(env))
        return disc(cloud=False)

    monkeypatch.setattr(pr, "discover", fake_discover)
    sr.resolve("osiris-preflight-check", resources=RES)
    sr.resolve("osiris-preflight-check", resources=RES)          # cached: no second probe
    assert len(seen) == 1 and seen[0]["OSIRIS_NO_CLOUD"] == "1"
    sr.resolve("deploy-to-vercel", resources=RES)
    assert len(seen) == 2 and "OSIRIS_NO_CLOUD" not in seen[1]


def test_code_family_hints_rank_coder_variants_first_within_a_family():
    models = [
        pr.ModelRecord("ollama", "qwen2.5:7b", "qwen", "local", size_bytes=5 * GB),
        pr.ModelRecord("ollama", "qwen2.5-coder:7b", "qwen", "local", size_bytes=5 * GB),
        pr.ModelRecord("ollama", "nemotron-mini", "nemotron", "local", size_bytes=3 * GB),
        pr.ModelRecord("ollama", "llama3.2:3b", "llama", "local", size_bytes=2 * GB),
    ]
    d = sr.resolve("osiris-sandbox-patch",
                   discovery=pr.Discovery(models=models, providers={"ollama": {"status": "healthy"}}),
                   resources=RES)
    assert d["status"] == "SELECTED"
    # A local-only route is capped at three targets (resolve(): chosen = local[:3]);
    # the cap, not the ranking, is what leaves llama3.2:3b out.
    assert picks(d) == ["ollama:qwen2.5-coder:7b", "ollama:qwen2.5:7b", "ollama:nemotron-mini"]


def test_codestral_cloud_code_mentor_ranks_first_in_the_mistral_family(monkeypatch):
    models = [
        pr.ModelRecord("mistral", "codestral-latest", "mistral", "cloud"),
        pr.ModelRecord("mistral", "mistral-large-latest", "mistral", "cloud"),
    ]
    disc_mistral = pr.Discovery(models=models, providers={"mistral": {"status": "healthy"}})
    d = sr.resolve("osiris-sandbox-patch", provider="mistral", discovery=disc_mistral, resources=RES)
    assert picks(d)[0] == "mistral:codestral-latest"
    monkeypatch.setenv("OSIRIS_MISTRAL_MODEL", "mistral-large-latest")
    d = sr.resolve("osiris-sandbox-patch", provider="mistral", discovery=disc_mistral, resources=RES)
    assert picks(d)[0] == "mistral:mistral-large-latest"  # the operator pin still wins
