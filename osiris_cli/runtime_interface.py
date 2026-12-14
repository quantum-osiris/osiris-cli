"""Versioned runtime interface for OSIRIS Terminal.

The Terminal consumes this interface; it does not embed a second engineering agent. All
methods are read-only except cancellation. Engineering execution still goes through
``engineering_lifecycle.run`` and therefore still needs an explicit authorization id.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import platform
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import engineering_knowledge, engineering_lifecycle
from .capability_registry import CapabilityRegistry, TrustStore
from .engineering_intake import compile_request

SCHEMA = "osiris.runtime-interface/v1"


def _home() -> pathlib.Path:
    return (pathlib.Path(os.environ.get("OSIRIS_HOME") or (pathlib.Path.home() / ".osiris"))).expanduser().resolve()


def console_status() -> Dict[str, Any]:
    return {"available": True, "entrypoint": "osiris", "repl": True,
            "termux": bool(os.environ.get("TERMUX_VERSION")),
            "python": platform.python_version()}


def node_status() -> List[Dict[str, Any]]:
    registry = CapabilityRegistry(_home())
    trust = TrustStore(_home())
    rows = []
    for node in registry.nodes():
        advertisement = registry.latest(node)
        if advertisement is None:
            continue
        try:
            fingerprint = trust.fingerprint(node)
            trusted = fingerprint == advertisement.identity.signing_key_sha256
        except Exception:  # noqa: BLE001 - absent trust is reported, not raised
            fingerprint, trusted = "", False
        rows.append({"node": node, "substrate": advertisement.substrate,
                     "physical_device": advertisement.identity.physical_device,
                     "expires_epoch_s": advertisement.expires_epoch_s,
                     "expired": advertisement.expires_epoch_s <= int(time.time()),
                     "trusted": trusted, "signing_key_sha256": fingerprint,
                     "source_digest": advertisement.source_digest,
                     "sequence": advertisement.sequence})
    return rows


def model_inventory() -> List[Dict[str, Any]]:
    registry = CapabilityRegistry(_home())
    models = []
    for node in registry.nodes():
        advertisement = registry.latest(node)
        if advertisement is None:
            continue
        for model in advertisement.models:
            models.append({"node": node, "model": model.model, "digest": model.digest,
                           "qualified": model.qualified, "roles": list(model.capabilities),
                           "evidence_sha256": model.qualification_evidence_sha256})
    return models


def qualified_roles() -> Dict[str, List[Dict[str, str]]]:
    result: Dict[str, List[Dict[str, str]]] = {}
    for item in model_inventory():
        for role in item["roles"]:
            result.setdefault(role, []).append({"node": item["node"], "model": item["model"]})
    return result


def engineering_intake(objective: str, workspace: Optional[str] = None) -> Dict[str, Any]:
    epic = compile_request(objective, workdir=workspace or os.getcwd())
    return {"schema": "osiris.runtime-intake/v1", "epic": dataclasses.asdict(epic)}


def authorization_request(objective: str, *, workspace: str, target: str,
                          test: Sequence[str]) -> Dict[str, Any]:
    body = {"objective": objective, "workspace": str(pathlib.Path(workspace).resolve()),
            "target": target, "test": list(test) if not isinstance(test, str) else test}
    return {"schema": "osiris.authorization-request/v1",
            "request_id": "auth-" + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12],
            "requires_operator": True, "scope": body,
            "note": "pass the returned request id to `osiris engineering run --authorize`"}


def task_status(run_id: str) -> Dict[str, Any]:
    return engineering_lifecycle.status(run_id)


def task_evidence(run_id: str) -> Dict[str, Any]:
    path = _home() / "engineering" / run_id / "evidence.json"
    if not path.is_file():
        raise engineering_lifecycle.EngineeringRunError("NO_RUN", f"no evidence for {run_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def cancel(run_id: str, reason: str = "terminal cancellation") -> Dict[str, Any]:
    return engineering_lifecycle.cancel(run_id, reason=reason)


def knowledge(query: str, limit: int = 3) -> List[Dict[str, Any]]:
    return engineering_knowledge.retrieve(query, limit=limit)


def diagnostics() -> Dict[str, Any]:
    registry = CapabilityRegistry(_home())
    trust = TrustStore(_home())
    ledger_ok, ledger_message = _ledger_status()
    return {"schema": "osiris.runtime-diagnostics/v1", "home": str(_home()),
            "python": platform.python_version(), "executable": sys.executable,
            "platform": platform.platform(), "registry": str(registry.path),
            "trust": str(trust.path), "ledger": {"ok": ledger_ok, "message": ledger_message}}


def _ledger_status() -> Tuple[bool, str]:
    try:
        from .retrieval.evidence import RetrievalLedger

        return RetrievalLedger(str(_home() / "retrieval" / "ledger.jsonl")).verify()
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def snapshot() -> Dict[str, Any]:
    return {"schema": SCHEMA, "console": console_status(), "nodes": node_status(),
            "models": model_inventory(), "roles": qualified_roles(),
            "diagnostics": diagnostics()}
