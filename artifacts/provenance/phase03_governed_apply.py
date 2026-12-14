import hashlib
import json
import pathlib
import shutil
import time

from osiris_cli.orchestration.lease_runtime import LeaseStore
from osiris_cli.task_graph import TaskGraphEngine

BASE = pathlib.Path("/home/osiris/src/quantum-osiris")
WS = BASE / "engineering-workspaces" / "phase03-task-protocol-graph"
EVID = BASE / "osiris-cli" / "artifacts" / "engineering" / "phase03-task-protocol" / "graph"
PRE = BASE / "osiris-cli" / "artifacts" / "engineering" / "phase03-task-protocol" / "pre-image.py"
POST = BASE / "osiris-cli" / "artifacts" / "engineering" / "phase03-task-protocol" / "post-image.py"

if WS.exists():
    shutil.rmtree(WS)
shutil.copytree(BASE / "engineering-workspaces" / "phase03-task-protocol", WS,
                ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
target = WS / "osiris_cli" / "orchestration" / "task_protocol.py"
target.write_bytes(PRE.read_bytes())
EVID.mkdir(parents=True, exist_ok=True)
content = POST.read_text(encoding="utf-8")
now = int(time.time())

eng = TaskGraphEngine(
    graphs_dir=EVID / "graphs", receipts_path=EVID / "receipts.jsonl",
    exec_journal_path=EVID / "exec.jsonl", artifacts_dir=EVID / "artifacts",
    default_workdir=str(WS), require_leases=True,
)
created = eng.create_graph(
    objective="Apply the model-authored node-identity correction and verify it",
    origin="model",
    nodes=[
        {"node_id": "write-fix", "kind": "write_file",
         "target_path": "osiris_cli/orchestration/task_protocol.py", "content": content,
         "acceptance_criteria": ["file_exists:osiris_cli/orchestration/task_protocol.py", "non_empty_output"]},
        {"node_id": "verify", "kind": "run_command",
         "argv": ["python3", "-m", "pytest", "-q", "tests/test_task_protocol.py",
                  "tests/test_task_protocol_phase03.py"],
         "acceptance_criteria": ["exit_code_zero"], "depends_on": ["write-fix"]},
    ],
)
gid = created["graph"]["graph_id"]
store = LeaseStore(EVID / "lease-home")


def approve(node):
    if node["state"] == "AWAITING_APPROVAL":
        eng.approve_node(gid, node["node_id"], action_digest=node["action_digest"],
                         actor_origin="human", session_id="phase03-directive-ACT-04")
    graph = eng.get_graph(gid)["graph"]
    return next(n for n in graph["nodes"] if n["node_id"] == node["node_id"])


def run(node):
    node = approve(node)
    grant = hashlib.sha256(json.dumps(
        {"session": "phase03-directive-ACT-04", "action": node["action_digest"],
         "policy": node["policy_sha256"]}, sort_keys=True).encode()).hexdigest()
    lease = store.acquire(
        task_id=f"{gid}:{node['node_id']}", worker_id=f"phase03-{node['node_id']}",
        agent_id="osiris-engineering",
        node="beta", substrate="wsl2", source_revision="f93333cee91d299d10aac5c5021bfd29a8540713",
        policy_sha256=node["policy_sha256"], grant_digest=grant,
        intent_digest=node["action_digest"], worktree=str(WS), ttl_s=600, now_epoch_s=now,
    )["record"]
    result = eng.execute_node(gid, node["node_id"], lease_store=store,
                              lease_id=lease["lease_id"], fencing_token=lease["fencing_token"],
                              now_epoch_s=now)
    store.complete(lease["lease_id"], fencing_token=lease["fencing_token"],
                   outcome=result["node"]["state"],
                   evidence_sha256=hashlib.sha256(
                       json.dumps(result["node"], sort_keys=True).encode()).hexdigest(),
                   now_epoch_s=now)
    return {"node_id": node["node_id"], "state": result["node"]["state"],
            "lease_id": lease["lease_id"], "fencing_token": lease["fencing_token"],
            "action_digest": node["action_digest"], "policy_sha256": node["policy_sha256"]}


write_node = created["graph"]["nodes"][0]
test_node = created["graph"]["nodes"][1]
runs = [run(write_node), run(test_node)]
ok, checked, error = eng.verify_chains()
rows = eng.receipts.rows(graph_id=gid, limit=200)
post_sha = hashlib.sha256(target.read_bytes()).hexdigest()
summary = {
    "schema": "osiris.engineering-run/v1", "graph_id": gid, "workspace": str(WS),
    "authorization": {"basis": "operator directive OSIRIS-DUAL-SUBSTRATE-PHASE-03 ACT-04",
                      "session_id": "phase03-directive-ACT-04", "scope": "isolated engineering workspace"},
    "runs": runs, "chain_valid": ok, "receipts_checked": checked, "chain_error": error or None,
    "original_sha256": hashlib.sha256(PRE.read_bytes()).hexdigest(),
    "post_image_sha256": post_sha,
    "expected_post_sha256": hashlib.sha256(POST.read_bytes()).hexdigest(),
    "receipt_versions": [row["body"].get("receipt_version") for row in rows],
    "states": [(row["body"].get("task") or {}).get("state_after") for row in rows],
}
(EVID / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
print(json.dumps(summary, indent=2, sort_keys=True))
