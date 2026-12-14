"""ACT-17: every local/cloud inference call site is classified, and new ones fail the audit.

This is a containment inventory, not a claim that the legacy sites are governed. The
GOVERNED set is the router plus the admission gateway; the LEGACY set is GC-08.
"""

import ast
import os

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.join(BIN, "osiris_cli")

LOCAL_MARKERS = {"OllamaCompatibilityProvider", "OllamaMentor"}
CLOUD_MARKERS = {"gemini_gateway"}

LOCAL = {
    "orchestration/model_router.py": "GOVERNED_ELIGIBILITY",
    "acp/terminal/engine.py": "GOVERNED_ADMISSION",
    "orchestration/inference_gateway.py": "GOVERNED_ADMISSION_BOUNDARY",
    "orchestration/role_qualification.py": "GOVERNED_ADMISSION",
    "engineering_lifecycle.py": "GOVERNED_ADMISSION",
    "orchestration/live_slice.py": "GOVERNED_ADMISSION",
    "code_agent.py": "GOVERNED_ADMISSION",
    "code_critic.py": "GOVERNED_ADMISSION",
    "living.py": "GOVERNED_ADMISSION",
    "train.py": "GOVERNED_ADMISSION",
    "osiris_repl.py": "GOVERNED_ADMISSION",
    "quantinuum_gate.py": "GOVERNED_ADMISSION",
    "mobile_cli_worker.py": "GOVERNED_ADMISSION",
    "edge_ipc_client.py": "EDGE_IPC_BRIDGE",
    "runtime/demo.py": "DEMO_ONLY",
    "providers/unified.py": "PROVIDER_SELECTION",
    "providers/registry.py": "PROVIDER_SELECTION",
    "providers/__init__.py": "PROVIDER_EXPORT",
    "providers/ollama_compat.py": "PROVIDER_IMPLEMENTATION",
}

CLOUD = {
    "orchestration/model_router.py": "GOVERNED_ELIGIBILITY",
    "orchestration/council.py": "GATEWAY_PENDING",
    "providers/gemini_gateway_provider.py": "CLOUD_PROVIDER_IMPLEMENTATION",
    "providers/policy_router.py": "CLOUD_PROVIDER_ROUTING",
    "env_check.py": "NON_INFERENCE_PREFLIGHT",
    "gcp_secrets.py": "NON_INFERENCE_PREFLIGHT",
    "osiris_repl.py": "LEGACY_UNQUALIFIED",
}


def _scan(markers):
    found = {}
    for base, _dirs, files in os.walk(ROOT):
        for name in files:
            if not name.endswith(".py") or "__pycache__" in base:
                continue
            path = os.path.join(base, name)
            rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=path)
            hits = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id in markers:
                    hits.add(node.id)
                elif isinstance(node, ast.Attribute) and node.attr in markers:
                    hits.add(node.attr)
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name in markers:
                            hits.add(alias.name)
                elif isinstance(node, ast.ClassDef) and node.name in markers:
                    hits.add(node.name)
            if hits:
                found[rel] = sorted(hits)
    return found


def test_every_local_inference_call_site_is_classified():
    found = _scan(LOCAL_MARKERS)
    unclassified = sorted(set(found) - set(LOCAL))
    assert unclassified == [], unclassified
    assert set(LOCAL) <= set(found), sorted(set(LOCAL) - set(found))


def test_every_cloud_call_site_is_classified():
    found = _scan(CLOUD_MARKERS)
    unclassified = sorted(set(found) - set(CLOUD))
    assert unclassified == [], unclassified
    assert set(CLOUD) <= set(found), sorted(set(CLOUD) - set(found))


def test_only_the_gateway_mints_admission_tokens():
    allowed = {"orchestration/inference_gateway.py"}
    offenders = []
    for base, _dirs, files in os.walk(ROOT):
        for name in files:
            if not name.endswith(".py") or "__pycache__" in base:
                continue
            path = os.path.join(base, name)
            rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            if "AdmissionBroker(" in text and rel not in allowed:
                offenders.append(rel)
    assert offenders == [], offenders


def test_the_governed_set_contains_the_router_and_the_gateway():
    assert LOCAL["orchestration/model_router.py"] == "GOVERNED_ELIGIBILITY"
    assert LOCAL["orchestration/inference_gateway.py"] == "GOVERNED_ADMISSION_BOUNDARY"
    assert CLOUD["orchestration/model_router.py"] == "GOVERNED_ELIGIBILITY"
    assert CLOUD["orchestration/council.py"] == "GATEWAY_PENDING"
