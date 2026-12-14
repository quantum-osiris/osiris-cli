"""Handlers for the engineering groups of the existing ``osiris`` CLI.

These are not a separate command surface: ``models_cli`` parses them and ``osiris`` dispatches
them. Every handler is read-only unless it is explicitly asked to write an artifact. The
natural-language ``engineering plan`` path runs the existing intake compiler and produces a
proposal; it does not create or execute a task graph.
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .capability_registry import Advertisement, CapabilityRegistry
from .engineering_intake import compile_request
from .memory_sync import plan_transfer, snapshot, write_plan
from .orchestration.lease_runtime import LeaseStore
from .orchestration.role_qualification import ROLES, qualify
from .task_graph import TaskGraphEngine, TaskGraphError
from .task_receipts import TaskReceiptLedger


def _home() -> Path:
    return Path(os.environ.get("OSIRIS_HOME") or (Path.home() / ".osiris")).expanduser().resolve()


def _runs_root_hint(run_id: str) -> str:
    return str(_home() / "engineering" / run_id / "evidence.json")


def _registry() -> CapabilityRegistry:
    override = os.environ.get("OSIRIS_CAPABILITY_REGISTRY_ROOT")
    if override:
        return CapabilityRegistry(override)
    return CapabilityRegistry(_home())


def _advertisement(ad: Advertisement) -> Dict[str, Any]:
    return {
        "node": ad.node, "substrate": ad.substrate,
        "logical_node_id": ad.identity.logical_node_id,
        "physical_device": ad.identity.physical_device,
        "physical_identity_sha256": ad.identity.physical_identity_sha256,
        "runtime_identity": ad.identity.runtime_identity,
        "signing_key_sha256": ad.identity.signing_key_sha256,
        "source_revision": ad.source_revision, "source_digest": ad.source_digest,
        "sequence": ad.sequence, "expires_epoch_s": ad.expires_epoch_s,
        "manifest_sha256": ad.manifest_sha256,
        "models": [{"model": m.model, "digest": m.digest, "qualified": m.qualified,
                    "capabilities": list(m.capabilities),
                    "qualification_evidence_sha256": m.qualification_evidence_sha256}
                   for m in ad.models],
    }


def nodes_report() -> Tuple[int, Dict[str, Any], str]:
    registry = _registry()
    nodes = []
    for node in registry.nodes():
        ad = registry.latest(node)
        if ad is not None:
            nodes.append(_advertisement(ad))
    payload = {"schema": "osiris.nodes-report/v1", "registry": str(registry.path), "nodes": nodes}
    lines = []
    for row in nodes:
        qualified = sum(1 for m in row["models"] if m["qualified"])
        lines.append(f"{row['node']:<11} {row['physical_device'][:18]:<18} "
                     f"models={len(row['models']):<2} qualified={qualified} "
                     f"key={row['signing_key_sha256'][:12]} src={row['source_digest'][:12]}")
    if not lines:
        tail = "/".join(registry.path.parts[-3:])
        lines.append(f"no verified advertisements in …/{tail}")
    return 0, payload, "\n".join(lines)


def _graph_rows() -> List[Dict[str, Any]]:
    engine = TaskGraphEngine()
    rows = []
    if engine.graphs_dir.is_dir():
        for path in sorted(engine.graphs_dir.glob("graph-*.json")):
            try:
                graph = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            nodes = graph.get("nodes") or []
            rows.append({
                "graph_id": graph.get("graph_id", path.stem),
                "objective": str(graph.get("objective") or "")[:80],
                "workdir": graph.get("workdir"),
                "nodes": len(nodes),
                "states": sorted({str(node.get("state")) for node in nodes}),
                "created_ms": graph.get("created_ms"),
            })
    return rows


def tasks_report(action: str, graph_id: Optional[str] = None) -> Tuple[int, Dict[str, Any], str]:
    engine = TaskGraphEngine()
    if action == "list":
        rows = _graph_rows()
        ok, checked, error = engine.verify_chains()
        payload = {"schema": "osiris.tasks-report/v1", "graphs_dir": str(engine.graphs_dir),
                   "chain_valid": ok, "receipts_checked": checked, "chain_error": error or None,
                   "graphs": rows}
        lines = [f"{row['graph_id']}  {','.join(row['states']):<24} nodes={row['nodes']}  {row['objective']}"
                 for row in rows]
        lines.append(f"chain_valid={ok} receipts={checked}" + (f" error={error}" if error else ""))
        return (0 if ok else 3), payload, "\n".join(lines)
    if not graph_id:
        raise TaskGraphError("BAD_GRAPH_ID", "tasks show/verify needs a graph id", 400)
    graph = engine.load_graph(graph_id)
    ok, checked, error = engine.verify_chains()
    rows = [{"node_id": node.get("node_id"), "state": node.get("state"), "kind": node.get("kind"),
             "tier": node.get("tier"), "action_digest": node.get("action_digest"),
             "approved_action_digest": node.get("approved_action_digest")}
            for node in graph.get("nodes") or []]
    payload = {"schema": "osiris.task-report/v1", "graph_id": graph_id,
               "objective": graph.get("objective"), "workdir": graph.get("workdir"),
               "chain_valid": ok, "receipts_checked": checked, "chain_error": error or None,
               "nodes": rows}
    lines = [f"{graph_id}  chain_valid={ok}", f"objective: {graph.get('objective')}",
             f"workdir: {graph.get('workdir')}",
             *[f"  {row['node_id']:<12} {row['state']:<10} {row['kind']:<12} {row['tier']}"
               for row in rows]]
    return (0 if ok else 3), payload, "\n".join(lines)


def leases_report() -> Tuple[int, Dict[str, Any], str]:
    store = LeaseStore()
    rows = store.records()
    payload = {"schema": "osiris.leases-report/v1", "store": str(store.path), "leases": rows}
    lines = [f"{row.get('lease_id')}  {row.get('state'):<11} task={row.get('task_id')} "
             f"token={row.get('fencing_token')} expires={row.get('expires_epoch_s')}"
             for row in rows]
    if not lines:
        tail = "/".join(store.path.parts[-3:])
        lines.append(f"no leases in …/{tail}")
    return 0, payload, "\n".join(lines)


def receipts_report() -> Tuple[int, Dict[str, Any], str]:
    ledger = TaskReceiptLedger()
    rows = ledger.rows(limit=50)
    ok, checked, error = ledger.verify()
    payload = {"schema": "osiris.receipts-report/v1", "path": str(ledger.path),
               "chain_valid": ok, "checked": checked, "error": error or None,
               "recent": [{"receipt_version": row["body"].get("receipt_version"),
                           "graph_id": (row["body"].get("task") or {}).get("graph_id"),
                           "node_id": (row["body"].get("task") or {}).get("node_id"),
                           "state": (row["body"].get("task") or {}).get("state_after")}
                          for row in rows[-10:]]}
    lines = [f"chain_valid={ok} checked={checked}" + (f" error={error}" if error else ""),
             *[f"  {row['receipt_version']} {row['graph_id']} {row['node_id']} {row['state']}"
               for row in payload["recent"][-10:]]]
    return (0 if ok else 3), payload, "\n".join(lines)


def memory_status() -> Tuple[int, Dict[str, Any], str]:
    data = snapshot(_home())
    existing = [shard for shard in data["shards"] if shard["exists"]]
    payload = {"schema": "osiris.memory-status/v1", "home": data["root"],
               "manifest_sha256": data["manifest_sha256"], "shards": data["shards"]}
    tail = "/".join(Path(data["root"]).parts[-3:])
    lines = [f"home=…/{tail} manifest={data['manifest_sha256'][:16]}",
             *[f"  {shard['relative_path']:<34} lines={shard['lines']:<5} {shard['sha256'][:12]}"
               for shard in existing]]
    if not existing:
        lines.append("  no canonical ledger present")
    return 0, payload, "\n".join(lines)


def memory_diff(left_path: str, right_path: str, out: str) -> Tuple[int, Dict[str, Any], str]:
    left = json.loads(Path(left_path).read_text(encoding="utf-8"))
    right = json.loads(Path(right_path).read_text(encoding="utf-8"))
    plan = plan_transfer(left, right)
    write_plan(plan, out)
    payload = {"schema": plan["schema"], "out": str(Path(out).resolve()),
               "source_manifest_sha256": plan["source_manifest_sha256"],
               "target_manifest_sha256": plan["target_manifest_sha256"],
               "actions": plan["actions"], "conflicts": plan["conflicts"]}
    lines = [f"plan={out} conflicts={len(plan['conflicts'])}",
             *[f"  {row['action']:<12} {row['relative_path']}" for row in plan["actions"]]]
    return (0 if not plan["conflicts"] else 3), payload, "\n".join(lines)


def engineering_plan(objective: str, workdir: Optional[str] = None) -> Tuple[int, Dict[str, Any], str]:
    epic = compile_request(objective, workdir=workdir or os.getcwd())
    payload = {"schema": "osiris.engineering-plan/v1", "epic": dataclasses.asdict(epic)}
    lines = [f"epic {epic.epic_id} template={epic.template} stories={len(epic.stories)}",
             f"objective: {epic.objective}",
             f"plan_digest: {epic.plan_digest}",
             f"blockers: {', '.join(epic.blockers) or 'none'}",
             *[f"  {story.story_id:<12} {story.title[:56]}" for story in epic.stories]]
    return 0, payload, "\n".join(lines)


def models_qualify(model: str, *, roles: Sequence[str], timeout: float, node: str, digest: str,
                   out: str) -> Tuple[int, Dict[str, Any], str]:
    result = qualify(model, roles=tuple(roles) if roles else ROLES, timeout=timeout,
                     node=node, digest=digest)
    if out:
        Path(out).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    payload = dict(result, out=out or None)
    lines = [f"{model} qualified={result['qualified']} passed={len(result['passed_roles'])}/"
             f"{len(result['roles'])} total_ms={result['total_latency_ms']}",
             *[f"  {row['role']:<16} {'PASS' if row['passed'] else 'FAIL':<4} "
               f"{row.get('latency_ms', 0):>6}ms {row.get('tokens_per_s', 0):>4} tok/s"
               for row in result["roles"]],
             f"evidence: {result['evidence_sha256']}"]
    return (0 if result["qualified"] else 3), payload, "\n".join(lines)


def model_routes(node: str, out: str = "") -> Tuple[int, Dict[str, Any], str]:
    from .orchestration.model_router import routes_from_registry

    root = os.environ.get("OSIRIS_CAPABILITY_REGISTRY_ROOT") or str(_home())
    routes = routes_from_registry(root, node=node)
    if out:
        Path(out).write_text(json.dumps(routes, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    payload = {"schema": "osiris.model-routes/v1", "node": node, "routes": routes,
               "out": out or None}
    lines = [f"{node}: {len(routes)} roles" + (f" -> {out}" if out else "")]
    lines.extend(f"  {role:<20} {', '.join(candidates)}" for role, candidates in sorted(routes.items()))
    if not routes:
        lines.append("  no qualified role in the latest advertisement")
    return (0 if routes else 3), payload, "\n".join(lines)


def dispatch(args: Any) -> Tuple[int, Dict[str, Any], str]:
    group = getattr(args, "group", "")
    action = getattr(args, "action", "")
    if group == "nodes":
        return nodes_report()
    if group == "tasks":
        try:
            return tasks_report(action, getattr(args, "graph_id", None))
        except TaskGraphError as exc:
            payload = {"schema": "osiris.cli-error/v1", "code": exc.code, "message": str(exc)}
            return 3, payload, f"error: {exc.code}: {exc}"
    if group == "leases":
        return leases_report()
    if group == "receipts":
        return receipts_report()
    if group == "memory":
        if action == "status":
            return memory_status()
        return memory_diff(args.left, args.right, args.out)
    if group == "engineering":
        if action == "plan":
            return engineering_plan(args.objective, getattr(args, "workdir", None))
        from . import engineering_lifecycle as lifecycle

        if action == "run":
            evidence = lifecycle.run(
                args.objective, workspace=args.workspace or os.getcwd(), target=args.target,
                test=args.test, authorize=args.authorize, timeout=args.timeout,
                registry_root=args.registry_root, focus=args.focus, model_name=args.model,
            )
            lines = [f"{evidence['run_id']}  {evidence['state']}",
                     f"target: {evidence['target']}  model: {evidence.get('model', {}).get('model', '-')}",
                     f"attempts: {len(evidence['attempts'])}  evidence: "
                     f"{_runs_root_hint(evidence['run_id'])}"]
            return (0 if evidence["state"] == "VERIFIED" else 3), evidence, "\n".join(lines)
        if action == "status":
            result = lifecycle.status(args.run_id)
            lines = [f"{result['run_id']}  {result['state']}  attempts={result['attempts']}",
                     f"target: {result['target']}"]
            return 0, result, "\n".join(lines)
        if action == "verify":
            result = lifecycle.verify(args.run_id, timeout=args.timeout)
            lines = [f"{result['run_id']}  verified={result['verified']}",
                     f"test_exit={result.get('test', {}).get('exit_code')} "
                     f"post={str(result.get('post_image_sha256'))[:16]}"]
            return (0 if result["verified"] else 3), result, "\n".join(lines)
        result = lifecycle.cancel(args.run_id, reason=args.reason)
        return 0, result, f"{result['run_id']}  {result['state']}"
    if group == "models" and action == "qualify":
        return models_qualify(args.model, roles=tuple(args.role), timeout=args.timeout,
                              node=args.node, digest=args.digest, out=args.out)
    if group == "models" and action == "routes":
        return model_routes(args.node, args.out)
    raise ValueError(f"unknown engineering group {group!r}")


__all__ = ["dispatch", "nodes_report", "tasks_report", "leases_report", "receipts_report",
           "memory_status", "memory_diff", "engineering_plan", "models_qualify", "model_routes"]
