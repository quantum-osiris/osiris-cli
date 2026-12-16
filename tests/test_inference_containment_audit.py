"""ACT-17: every local/cloud inference call site is classified, and new ones fail the audit.

Scans both symbol references and raw HTTP inference endpoint strings (``/api/generate``,
``/api/chat``, ``/v1/chat/completions``) so direct ``urllib`` bypasses cannot evade the inventory.
"""

import ast
import os

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.join(BIN, "osiris_cli")

LOCAL_MARKERS = {
    "OllamaCompatibilityProvider",
    "OllamaMentor",
    "LocalOllamaTransport",
    "admitted_ollama_chat",
    "admitted_ollama_stream",
}
RAW_HTTP_ENDPOINTS = ("/api/generate", "/api/chat", "/v1/chat/completions")
RAW_HTTP_ALLOWED = {
    "providers/ollama_compat.py",
    "providers/gemma.py",
    "providers/openai_compat.py",
    "edge_ipc_client.py",
}
CLOUD_MARKERS = {"gemini_gateway"}

LOCAL = {
    "orchestration/model_router.py": "GOVERNED_ELIGIBILITY",
    "acp/terminal/routing.py": "GOVERNED_ELIGIBILITY",
    "acp/terminal/engine.py": "GOVERNED_ADMISSION",
    "acp/agent_bridge.py": "GOVERNED_ADMISSION",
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
    "providers/gemma.py": "PROVIDER_IMPLEMENTATION",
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


def _docstring_ids(tree):
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docs.add(id(first.value))
    return docs


def _scan(markers, *, raw_endpoints=()):
    found = {}
    for base, _dirs, files in os.walk(ROOT):
        for name in files:
            if not name.endswith(".py") or "__pycache__" in base:
                continue
            path = os.path.join(base, name)
            rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=path)
            docs = _docstring_ids(tree) if raw_endpoints else set()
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
                elif (
                    raw_endpoints
                    and isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in docs
                ):
                    for ep in raw_endpoints:
                        if ep in node.value:
                            hits.add(f"http:{ep}")
            if hits:
                found[rel] = sorted(hits)
    return found


def test_every_local_inference_call_site_is_classified():
    found = _scan(LOCAL_MARKERS, raw_endpoints=RAW_HTTP_ENDPOINTS)
    unclassified = sorted(set(found) - set(LOCAL))
    assert unclassified == [], unclassified
    assert set(LOCAL) <= set(found), sorted(set(LOCAL) - set(found))
    assert "LEGACY_UNQUALIFIED" not in LOCAL.values()


def test_no_raw_inference_http_bypass_outside_provider_transports():
    raw_found = _scan(set(), raw_endpoints=RAW_HTTP_ENDPOINTS)
    bypasses = {rel: hits for rel, hits in raw_found.items() if rel not in RAW_HTTP_ALLOWED}
    assert bypasses == {}, bypasses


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
