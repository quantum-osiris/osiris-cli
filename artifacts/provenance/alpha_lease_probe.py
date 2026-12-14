"""Focused Alpha lease-contract probe: binding, refusal, and a verified leased run."""

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

HOME = pathlib.Path(os.path.expanduser("~"))
sys.path.insert(0, str(HOME / "src" / "osiris-cli"))

from osiris_cli.orchestration.lease_runtime import LeaseStore  # noqa: E402
from osiris_cli.task_graph import TaskGraphEngine, TaskGraphError  # noqa: E402

repo = pathlib.Path.cwd()
root = pathlib.Path(tempfile.mkdtemp(prefix="osiris-alpha-lease-"))
eng = TaskGraphEngine(
    graphs_dir=root / "graphs", receipts_path=root / "receipts.jsonl",
    exec_journal_path=root / "exec.jsonl", artifacts_dir=root / "artifacts",
    default_workdir=str(repo), require_leases=True,
)
store = LeaseStore(root / "lease-home")
revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


def new_graph(label):
    return eng.create_graph(
        objective=f"alpha lease probe: {label}",
        nodes=[{"node_id": "node-1", "kind": "run_command", "argv": ["git", "status", "--short"],
                "acceptance_criteria": ["exit_code_zero"]}],
        workdir=str(repo), origin="model",
    )


def acquire(graph, worker, *, task=None, intent=None):
    node = graph["graph"]["nodes"][0]
    return store.acquire(
        task_id=task or graph["graph"]["graph_id"], worker_id=worker, agent_id="alpha-probe",
        node="alpha", substrate="termux", source_revision=revision if len(revision) == 40 else "UNKNOWN",
        policy_sha256=node["policy_sha256"],
        grant_digest=hashlib.sha256(b"alpha-probe-grant").hexdigest(),
        intent_digest=intent or node["action_digest"], worktree=str(repo), ttl_s=300,
    )["record"]


out = {"node": "node-alpha", "revision": revision}

foreign_graph = new_graph("foreign task")
foreign = acquire(foreign_graph, "foreign", task="graph-000000000000")
try:
    eng.execute_node(foreign_graph["graph"]["graph_id"], "node-1", lease_store=store,
                     lease_id=foreign["lease_id"], fencing_token=foreign["fencing_token"])
except TaskGraphError as exc:
    out["foreign_task"] = {"refused": True, "code": exc.code}
out["foreign_task_state"] = eng.get_graph(foreign_graph["graph"]["graph_id"])["graph"]["nodes"][0]["state"]

unleased_graph = new_graph("unleased")
try:
    eng.execute_node(unleased_graph["graph"]["graph_id"], "node-1")
except TaskGraphError as exc:
    out["unleased"] = {"refused": True, "code": exc.code}

wrong_intent_graph = new_graph("wrong intent")
wrong = acquire(wrong_intent_graph, "wrong-intent", intent="c" * 64)
try:
    eng.execute_node(wrong_intent_graph["graph"]["graph_id"], "node-1", lease_store=store,
                     lease_id=wrong["lease_id"], fencing_token=wrong["fencing_token"])
except TaskGraphError as exc:
    out["wrong_intent"] = {"refused": True, "code": exc.code}

good_graph = new_graph("verified")
good = acquire(good_graph, "alpha-lease-probe")
result = eng.execute_node(good_graph["graph"]["graph_id"], "node-1", lease_store=store,
                          lease_id=good["lease_id"], fencing_token=good["fencing_token"])
rows = eng.receipts.rows(graph_id=good_graph["graph"]["graph_id"], limit=100)
out["verified"] = {
    "graph_id": good_graph["graph"]["graph_id"], "state": result["node"]["state"],
    "chain_valid": result["chain_valid"], "lease_id": good["lease_id"],
    "receipt_versions": [row["body"].get("receipt_version") for row in rows],
    "dispositions": [(row["body"].get("lease") or {}).get("disposition") for row in rows],
}
print(json.dumps(out, indent=2, sort_keys=True))
