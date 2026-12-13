"""ACT-11: durable lease runtime, fencing boundaries, attenuation and recovery."""


import pytest

from osiris_cli import exec_kernel
from osiris_cli.orchestration import lease_contract as lc
from osiris_cli.orchestration import lease_runtime as lr

H = "a" * 64
REV = "5b20b122f16a5b6c25b8860d1f1378b3cef9afe8"


def acquire(store, *, task="task-1", worker="w1", now=1000, ttl=100, spawn=2, worktree=None):
    return store.acquire(
        task_id=task, worker_id=worker, agent_id="agent-1", node="beta", substrate="wsl2",
        source_revision=REV, policy_sha256=H, grant_digest="b" * 64, intent_digest="c" * 64,
        worktree=worktree or str(store.root / "work" / task), ttl_s=ttl, spawn_budget=spawn,
        now_epoch_s=now,
    )


def test_acquire_is_idempotent_for_the_same_worker_and_held_for_another(tmp_path):
    store = lr.LeaseStore(tmp_path)
    first = acquire(store)
    assert first["record"]["state"] == "ACTIVE" and first["record"]["fencing_token"] == 1
    again = acquire(store, now=1001)
    assert again["idempotent"] is True and again["record"]["lease_id"] == first["record"]["lease_id"]
    with pytest.raises(lc.LeaseError) as exc:
        acquire(store, worker="w2", now=1002)
    assert exc.value.code == "LEASE_HELD"


def test_stale_token_is_refused_after_transfer(tmp_path):
    store = lr.LeaseStore(tmp_path)
    first = acquire(store)
    lease_id = first["record"]["lease_id"]
    taken = store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="agent-2", now_epoch_s=1001)
    assert taken.fencing_token == 2 and taken.parent_fencing_token == 1
    with pytest.raises(lc.LeaseError) as exc:
        store.check_writer(lease_id, fencing_token=1, now_epoch_s=1002)
    assert exc.value.code == "STALE_FENCING_TOKEN"
    store.check_writer(lease_id, fencing_token=2, now_epoch_s=1002)


def test_heartbeat_extends_and_expired_lease_cannot_write(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store, ttl=10)["record"]["lease_id"]
    renewed = store.heartbeat(lease_id, fencing_token=1, extend_s=50, now_epoch_s=1005)
    assert renewed.expires_epoch_s == 1055
    with pytest.raises(lc.LeaseError) as exc:
        store.check_writer(lease_id, fencing_token=1, now_epoch_s=1056)
    assert exc.value.code == "LEASE_EXPIRED"


def test_cancel_is_terminal_and_blocks_writers(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    cancelled = store.cancel(lease_id, reason="operator stopped it", now_epoch_s=1005)
    assert cancelled.state == "CANCELLED"
    with pytest.raises(lc.LeaseError) as exc:
        store.check_writer(lease_id, fencing_token=1, now_epoch_s=1006)
    assert exc.value.code == "LEASE_NOT_ACTIVE"
    with pytest.raises(lc.LeaseError) as exc:
        store.cancel(lease_id, reason="again", now_epoch_s=1007)
    assert exc.value.code == "LEASE_TERMINAL"


def test_a_silent_lease_recovers_to_reconciling_not_failed(tmp_path):
    store = lr.LeaseStore(tmp_path, heartbeat_timeout_s=10)
    lease_id = acquire(store, ttl=1000)["record"]["lease_id"]
    assert store.recover(now_epoch_s=1011) == 1
    lost = store.get(lease_id)
    assert lost.state == "RECONCILING"
    done = store.reconcile(lease_id, outcome="VERIFIED", evidence_sha256="d" * 64, now_epoch_s=1012)
    assert done.state == "RECONCILED_VERIFIED" and done.last_outcome == "VERIFIED"


def test_an_expired_lease_recovers_to_reconciling(tmp_path):
    store = lr.LeaseStore(tmp_path, heartbeat_timeout_s=10_000)
    lease_id = acquire(store, ttl=5)["record"]["lease_id"]
    assert store.recover(now_epoch_s=1006) == 1
    assert store.get(lease_id).state == "RECONCILING"


def test_child_budgets_cannot_exceed_the_parent(tmp_path):
    store = lr.LeaseStore(tmp_path)
    parent = acquire(store, spawn=3)["record"]
    child = store.attenuate(parent["lease_id"], fencing_token=parent["fencing_token"],
                            task_id="task-child", worker_id="w3", agent_id="agent-3", ttl_s=5,
                            spawn_budget=2, memory_budget_mb=256, output_budget_bytes=100,
                            wall_budget_ms=1000, now_epoch_s=1001)
    assert child["record"]["parent_lease_id"] == parent["lease_id"]
    with pytest.raises(lc.LeaseError) as exc:
        store.attenuate(parent["lease_id"], fencing_token=parent["fencing_token"],
                        task_id="task-child-2", worker_id="w3", agent_id="agent-3", ttl_s=5,
                        spawn_budget=3, memory_budget_mb=256, output_budget_bytes=100,
                        wall_budget_ms=1000, now_epoch_s=1001)
    assert exc.value.code == "BUDGET_ATTENUATION"


def test_fenced_writer_refuses_stale_tokens_and_paths_outside_root(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    root = tmp_path / "work"
    writer = lr.FencedFileWriter(store, root)
    result = writer.write(lease_id=lease_id, fencing_token=1, path=root / "a.txt", data=b"ok",
                          now_epoch_s=1001)
    assert result["sha256"] == __import__("hashlib").sha256(b"ok").hexdigest()
    assert (root / "a.txt").read_bytes() == b"ok"
    store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1002)
    with pytest.raises(lc.LeaseError) as exc:
        writer.write(lease_id=lease_id, fencing_token=1, path=root / "b.txt", data=b"no",
                     now_epoch_s=1003)
    assert exc.value.code == "STALE_FENCING_TOKEN"
    with pytest.raises(lc.LeaseError) as exc:
        writer.write(lease_id=lease_id, fencing_token=2, path=tmp_path / "outside.txt", data=b"no",
                     now_epoch_s=1003)
    assert exc.value.code == "OUTSIDE_ROOT"


def test_a_lease_lost_during_a_kernel_effect_is_unknown_and_not_retried(tmp_path, monkeypatch):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]

    def fake_run(**kwargs):
        store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1001)
        return {"exit_code": 0, "decision": "ALLOW"}

    monkeypatch.setattr(exec_kernel, "run", fake_run)
    out = lr.LeaseBoundKernel(store).run(lease_id=lease_id, fencing_token=1, now_epoch_s=1001,
                                         req=None, confirm=None, journal=None)
    assert out["lease_state"] == "UNKNOWN" and out["retry"] is False


def test_task_graph_wrapper_refuses_a_stale_token_before_dispatch(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1001)
    calls = []

    class Engine:
        def execute_node(self, graph_id, node_id, **kwargs):
            calls.append((graph_id, node_id))
            return {"ok": True}

    wrapper = lr.LeaseBoundTaskGraph(Engine(), store)
    with pytest.raises(lc.LeaseError) as exc:
        wrapper.execute_node("graph-1", "node-1", lease_id=lease_id, fencing_token=1, now_epoch_s=1002)
    assert exc.value.code == "STALE_FENCING_TOKEN"
    assert calls == []
    out = wrapper.execute_node("graph-1", "node-1", lease_id=lease_id, fencing_token=2, now_epoch_s=1002)
    assert out["lease_state"] == "ACTIVE" and calls == [("graph-1", "node-1")]


def test_task_graph_wrapper_marks_a_lease_lost_during_dispatch_unknown(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]

    class Engine:
        def execute_node(self, graph_id, node_id, **kwargs):
            store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1001)
            return {"ok": True}

    out = lr.LeaseBoundTaskGraph(Engine(), store).execute_node(
        "graph-1", "node-1", lease_id=lease_id, fencing_token=1, now_epoch_s=1001)
    assert out["lease_state"] == "UNKNOWN" and out["retry"] is False


def test_stale_completion_is_refused(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1001)
    with pytest.raises(lc.LeaseError) as exc:
        store.complete(lease_id, fencing_token=1, outcome="VERIFIED", evidence_sha256="d" * 64,
                       now_epoch_s=1002)
    assert exc.value.code == "STALE_FENCING_TOKEN"
    done = store.complete(lease_id, fencing_token=2, outcome="VERIFIED", evidence_sha256="d" * 64,
                          now_epoch_s=1002)
    assert done.state == "RELEASED" and done.last_outcome == "VERIFIED"


def test_worker_restart_reconciles_the_old_lease_then_takes_over(tmp_path):
    store = lr.LeaseStore(tmp_path, heartbeat_timeout_s=10)
    old = acquire(store, worker="w1", ttl=1000)["record"]
    store.recover(now_epoch_s=1011)
    assert store.get(old["lease_id"]).state == "RECONCILING"
    new = acquire(store, worker="w2", now=1012)["record"]
    assert new["fencing_token"] == 2 and new["parent_lease_id"] == old["lease_id"]
    with pytest.raises(lc.LeaseError) as exc:
        store.complete(old["lease_id"], fencing_token=1, outcome="VERIFIED",
                       evidence_sha256="d" * 64, now_epoch_s=1013)
    assert exc.value.code == "LEASE_NOT_ACTIVE"


def test_cancellation_wins_over_a_late_completion(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    store.cancel(lease_id, reason="operator stopped it", now_epoch_s=1005)
    with pytest.raises(lc.LeaseError) as exc:
        store.complete(lease_id, fencing_token=1, outcome="VERIFIED", evidence_sha256="d" * 64,
                       now_epoch_s=1006)
    assert exc.value.code == "LEASE_NOT_ACTIVE"


def test_concurrent_acquisition_has_exactly_one_winner(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    store = lr.LeaseStore(tmp_path)
    barrier = threading.Barrier(2)

    def contender(worker):
        barrier.wait()
        try:
            out = acquire(store, worker=worker, now=1000)
            return ("ok", worker, out["record"]["lease_id"])
        except lc.LeaseError as exc:
            return ("denied", worker, exc.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(contender, ["w1", "w2"]))
    assert sorted(item[0] for item in results) == ["denied", "ok"]
    denied = [item for item in results if item[0] == "denied"][0]
    assert denied[2] == "LEASE_HELD"


def test_the_real_execution_kernel_runs_under_a_current_lease(tmp_path):
    from osiris_cli.exec_kernel import CommandRequest, ExecJournal

    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    out = lr.LeaseBoundKernel(store).run(
        lease_id=lease_id, fencing_token=1, now_epoch_s=1000,
        req=CommandRequest(argv=("git", "--version"), cwd=str(tmp_path),
                           origin="human", root=str(tmp_path)),
        confirm=lambda *_a, **_k: True, journal=ExecJournal(tmp_path / "exec.jsonl"),
    )
    assert out["lease_state"] == "ACTIVE"
    assert out["result"].decision in ("ALLOW", "ASK_APPROVED")
    assert store.get(lease_id).state == "ACTIVE"


def test_the_real_work_package_runs_under_a_current_lease(tmp_path):
    from osiris_cli.exec_kernel import ExecJournal
    from osiris_cli.research_ops import TaskCoordinator
    from osiris_cli.work_packages import WorkPackageRegistry

    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    registry = WorkPackageRegistry(
        TaskCoordinator(osiris_home=tmp_path / "home"),
        exec_journal=ExecJournal(tmp_path / "exec.jsonl"),
        artifacts_dir=tmp_path / "artifacts",
    )
    registry.ensure("T", wp_id="T", owner_role="repo_engineer", description="T",
                    allowed_write_paths=["x"], repository="osiris-cli")
    registry.update("T", status="IN_PROGRESS")
    out = lr.LeaseBoundWorkPackage(registry, store).run(
        "T", "version", ["git", "--version"], lease_id=lease_id, fencing_token=1,
        now_epoch_s=1000, cwd=tmp_path, acceptance="exit 0", origin="human",
        confirm=lambda *_a, **_k: True,
    )
    assert out["lease_state"] == "ACTIVE" and out["status"] == "PASSED"


def test_a_work_package_that_loses_its_lease_is_unknown(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]

    class Registry:
        def run_and_record(self, *args, **kwargs):
            store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1001)
            return {"status": "PASSED"}

    out = lr.LeaseBoundWorkPackage(Registry(), store).run(
        "T", "x", ["git", "--version"], lease_id=lease_id, fencing_token=1, now_epoch_s=1001)
    assert out["status"] == "UNKNOWN" and out["lease_state"] == "UNKNOWN" and out["retry"] is False


def test_a_stale_lease_is_refused_before_the_work_package_runs(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1001)
    calls = []

    class Registry:
        def run_and_record(self, *args, **kwargs):
            calls.append(True)
            return {"status": "PASSED"}

    with pytest.raises(lc.LeaseError) as exc:
        lr.LeaseBoundWorkPackage(Registry(), store).run(
            "T", "x", ["git"], lease_id=lease_id, fencing_token=1, now_epoch_s=1002)
    assert exc.value.code == "STALE_FENCING_TOKEN"
    assert calls == []


def test_fenced_mutation_blocks_a_transfer_until_the_write_completes(tmp_path):
    import threading
    import time

    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    order = []
    started = threading.Event()
    release = threading.Event()

    def mutate(_record):
        started.set()
        release.wait(2)
        order.append("write")

    writer = threading.Thread(target=lambda: store.fenced_mutation(
        lease_id, fencing_token=1, now_epoch_s=1000, mutate=mutate))
    writer.start()
    assert started.wait(1)

    def transfer():
        store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1000)
        order.append("transfer")

    contender = threading.Thread(target=transfer)
    contender.start()
    time.sleep(0.1)
    assert order == []          # the transfer cannot interleave with the protected write
    release.set()
    writer.join(2)
    contender.join(2)
    assert order == ["write", "transfer"]


def test_fenced_artifact_promotion_refuses_a_stale_token(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store)["record"]["lease_id"]
    root = tmp_path / "work"
    staging = tmp_path / "stage.txt"
    staging.write_bytes(b"staged")
    promo = lr.FencedArtifactPromotion(store, root)
    out = promo.promote(lease_id=lease_id, fencing_token=1, staging_path=staging,
                        target_path=root / "a.txt", now_epoch_s=1000)
    assert (root / "a.txt").read_bytes() == b"staged" and not staging.exists()
    assert out["sha256"] == __import__("hashlib").sha256(b"staged").hexdigest()

    staging2 = tmp_path / "stage2.txt"
    staging2.write_bytes(b"stale")
    store.transfer(lease_id, new_token=2, worker_id="w2", agent_id="a2", now_epoch_s=1001)
    with pytest.raises(lc.LeaseError) as exc:
        promo.promote(lease_id=lease_id, fencing_token=1, staging_path=staging2,
                      target_path=root / "b.txt", now_epoch_s=1002)
    assert exc.value.code == "STALE_FENCING_TOKEN"
    assert not (root / "b.txt").exists()


def test_a_corrupt_store_is_refused(tmp_path):
    import json

    store = lr.LeaseStore(tmp_path)
    record = acquire(store)["record"]
    store.path.write_text(json.dumps({"records": [record, record]}), encoding="utf-8")
    with pytest.raises(lc.LeaseError) as exc:
        store.get(record["lease_id"])
    assert exc.value.code == "CORRUPT_LEASE_STORE"
    store.path.write_text("{not json", encoding="utf-8")
    with pytest.raises(lc.LeaseError) as exc:
        store.records()
    assert exc.value.code == "CORRUPT_LEASE_STORE"


def test_tokens_remain_monotonic_across_store_instances(tmp_path):
    first = lr.LeaseStore(tmp_path)
    lease_id = acquire(first, worker="w1")["record"]["lease_id"]
    first.cancel(lease_id, reason="restart", now_epoch_s=1001)
    second = lr.LeaseStore(tmp_path)
    record = acquire(second, worker="w2", now=1002)["record"]
    assert record["fencing_token"] == 2 and record["parent_fencing_token"] == 1


def test_an_expired_lease_cannot_enter_a_fenced_mutation(tmp_path):
    store = lr.LeaseStore(tmp_path)
    lease_id = acquire(store, ttl=5)["record"]["lease_id"]
    with pytest.raises(lc.LeaseError) as exc:
        store.fenced_mutation(lease_id, fencing_token=1, now_epoch_s=1006,
                              mutate=lambda _record: None)
    assert exc.value.code == "LEASE_EXPIRED"
