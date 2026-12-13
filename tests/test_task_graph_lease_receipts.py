"""Task-graph lease receipts: 1.1 fields, fencing denial, historical 1.0 bytes."""

import hashlib
import subprocess

import pytest

from osiris_cli.orchestration.lease_contract import LeaseError
from osiris_cli.orchestration.lease_runtime import LeaseStore
from osiris_cli.task_graph import TaskGraphEngine, TaskGraphError
from osiris_cli.task_receipts import build_transition_body

H = "a" * 64
REV = "5b20b122f16a5b6c25b8860d1f1378b3cef9afe8"


def engine(tmp_path):
    return TaskGraphEngine(
        graphs_dir=tmp_path / "graphs",
        receipts_path=tmp_path / "receipts.jsonl",
        exec_journal_path=tmp_path / "exec.jsonl",
        artifacts_dir=tmp_path / "artifacts",
        default_workdir=str(tmp_path),
    )


def graph(eng, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return eng.create_graph(
        objective="lease receipt probe",
        nodes=[{
            "node_id": "node-1",
            "kind": "run_command",
            "argv": ["git", "status", "--short"],
            "acceptance_criteria": ["exit_code_zero"],
        }],
        workdir=str(tmp_path),
        origin="model",
    )


def lease(store, *, task="graph-task", now=1000):
    return store.acquire(
        task_id=task, worker_id="worker-1", agent_id="agent-1", node="beta", substrate="wsl2",
        source_revision=REV, policy_sha256=H, grant_digest="b" * 64, intent_digest="c" * 64,
        worktree=str(store.root / "work"), ttl_s=300, spawn_budget=1, now_epoch_s=now,
    )["record"]


def test_a_leased_execution_writes_1_1_receipts_and_verifies(tmp_path):
    eng = engine(tmp_path)
    created = graph(eng, tmp_path)
    store = LeaseStore(tmp_path / "home")
    acquired = lease(store)
    result = eng.execute_node(
        created["graph"]["graph_id"], "node-1",
        lease_store=store, lease_id=acquired["lease_id"], fencing_token=1, now_epoch_s=1000,
    )
    assert result["node"]["state"] == "VERIFIED"
    assert result["chain_valid"] is True
    rows = eng.receipts.rows(graph_id=created["graph"]["graph_id"], limit=100)
    leased = [row for row in rows if row["body"].get("receipt_version") == "1.1"]
    assert leased, "no 1.1 receipt was written"
    assert all(row["body"]["lease"]["lease_id"] == acquired["lease_id"] for row in leased)
    assert all(row["body"]["lease"]["fencing_token"] == 1 for row in leased)
    assert {row["body"]["lease"]["disposition"] for row in leased} <= {
        "EXECUTING", "VERIFYING", "VERIFIED", "FAILED"
    }
    verified = [row for row in leased if row["body"]["lease"]["disposition"] == "VERIFIED"]
    assert verified and verified[-1]["body"]["lease"]["artifact_sha256"]


def test_a_stale_lease_is_refused_before_the_node_runs(tmp_path):
    eng = engine(tmp_path)
    created = graph(eng, tmp_path)
    store = LeaseStore(tmp_path / "home")
    acquired = lease(store)
    store.transfer(acquired["lease_id"], new_token=2, worker_id="worker-2", agent_id="agent-2",
                   now_epoch_s=1000)
    with pytest.raises(LeaseError) as exc:
        eng.execute_node(
            created["graph"]["graph_id"], "node-1",
            lease_store=store, lease_id=acquired["lease_id"], fencing_token=1, now_epoch_s=1001,
        )
    assert exc.value.code == "STALE_FENCING_TOKEN"
    current = eng.get_graph(created["graph"]["graph_id"])["graph"]["nodes"][0]
    assert current["state"] == "AUTHORIZED"


def test_historical_1_0_body_is_unchanged_and_has_no_lease_key():
    body = build_transition_body(
        graph_id="graph-0123456789ab", node_id="node-1",
        state_before="AUTHORIZED", state_after="EXECUTING",
        actor_role="orchestrator", actor_origin="system",
        action_digest="a" * 64, reason="fixture", evidence_class="COMPUTED",
        hardware=False, recorded_ms=1700000000000, receipt_id="trcpt-0000000000000000",
    )
    assert body["receipt_version"] == "1.0"
    assert "lease" not in body
    assert hashlib.sha256(__import__("osiris_cli.exec_kernel", fromlist=["canon"]).canon(body).encode()).hexdigest() == \
        "ce186f90e8844959223862dbe6ad6f00f03c438ec3b4c20a9465a6872f8e714c"


def test_a_lease_requires_all_three_bindings(tmp_path):
    eng = engine(tmp_path)
    created = graph(eng, tmp_path)
    with pytest.raises(TaskGraphError) as exc:
        eng.execute_node(created["graph"]["graph_id"], "node-1", lease_id="lease-x")
    assert exc.value.code == "LEASE_REQUIRED"
