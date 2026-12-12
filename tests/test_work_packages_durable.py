"""S118 P1 durable execution on the existing work-package registry: dependencies, claims, resumption, retry bounds."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from osiris_cli import work_packages as wpm
from osiris_cli.research_ops import TaskCoordinator
from osiris_cli.work_packages import MAX_ATTEMPTS, WorkPackageError, WorkPackageRegistry


@pytest.fixture()
def reg(tmp_path):
    return WorkPackageRegistry(TaskCoordinator(osiris_home=tmp_path / "home"))


def _wp(reg, tid, *, paths=("osiris_cli/x.py",), status="IN_PROGRESS", **kw):
    reg.ensure(tid, wp_id=tid, owner_role="repo_engineer", description=tid,
               allowed_write_paths=list(paths), repository="osiris-cli")
    return reg.update(tid, status=status, **kw)


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _set_ops(reg, tid, ops):
    def mut(t, wp):
        wp["operations"] = ops
    reg._mutate(tid, mut)


def _rows(reg):
    return {r["id"]: r for r in reg.runnable()}


def _run(reg, *args, **kwargs):
    """A test-local operator confirmation, so ASK commands reach the kernel."""
    kwargs.setdefault("origin", "human")
    kwargs.setdefault("confirm", lambda *_a, **_k: True)
    return reg.run_and_record(*args, **kwargs)


# ------------------------------------------------------------------ dependencies


def test_dependencies_order_the_schedule_and_gate_runnability(reg):
    _wp(reg, "A")
    _wp(reg, "B")
    reg.update("A", append={"depends_on": ["B"]})
    order = [r["id"] for r in reg.runnable()]
    assert order.index("B") < order.index("A")
    rows = _rows(reg)
    assert rows["B"]["runnable"] and not rows["A"]["runnable"]
    assert rows["A"]["reasons"] == ["waits on B (IN_PROGRESS)"]
    reg.update("B", status="INTEGRATED")
    assert _rows(reg)["A"]["runnable"] and "B" not in _rows(reg)


def test_cycles_unknown_dependencies_authorization_and_blockers_are_reported(reg):
    _wp(reg, "A")
    _wp(reg, "B")
    reg.update("A", append={"depends_on": ["B"]})
    reg.update("B", append={"depends_on": ["A"]})
    _wp(reg, "C")
    reg.update("C", append={"depends_on": ["GHOST"], "authorization_required": ["Zenodo publication"],
                            "blockers": ["Node Alpha unavailable"]})
    rows = _rows(reg)
    assert "dependency cycle" in rows["A"]["reasons"] and "dependency cycle" in rows["B"]["reasons"]
    assert set(rows["C"]["reasons"]) == {"depends on unknown GHOST", "needs operator authorization",
                                         "1 open blockers"}


def test_a_blocker_is_resolved_with_a_note_and_kept(reg):
    _wp(reg, "A")
    reg.update("A", append={"blockers": ["dnalang checkout behind pin"]})
    with pytest.raises(WorkPackageError):
        reg.resolve_blocker("A", "dnalang checkout behind pin", "  ")
    with pytest.raises(WorkPackageError):
        reg.resolve_blocker("A", "not a blocker", "x")
    wp = reg.resolve_blocker("A", "dnalang checkout behind pin", "operator updated it")["work_package"]
    assert wp["blockers"] == [] and wp["resolutions"][0]["item"] == "dnalang checkout behind pin"
    assert _rows(reg)["A"]["runnable"]


# ------------------------------------------------------------------ claims


def test_a_live_claim_excludes_other_agents_and_overlapping_write_scopes(reg):
    _wp(reg, "A", paths=["osiris_cli/work_packages.py"])
    _wp(reg, "B", paths=["osiris_cli/"])
    _wp(reg, "C", paths=["docs/"])
    reg.claim("A", "claude")
    assert reg.get("A")["work_package"]["claim"]["agent"] == "claude"
    with pytest.raises(WorkPackageError, match="claimed by claude"):
        reg.claim("A", "agy")
    with pytest.raises(WorkPackageError, match="overlaps"):
        reg.claim("B", "agy")                                   # osiris_cli/ contains A's scope
    reg.claim("C", "agy")                                       # disjoint scope
    reg.claim("B", "claude")                                    # the same agent may hold both
    assert _rows(reg)["A"]["claimed_by"] == "claude"


def test_a_dead_claim_is_taken_over_and_kept_in_history(reg):
    _wp(reg, "A")
    reg.claim("A", "claude", pid=_dead_pid())
    reg.claim("A", "agy")
    wp = reg.get("A")["work_package"]
    assert wp["claim"]["agent"] == "agy" and wp["agent"] == "agy"
    assert wp["claim_history"][-1]["agent"] == "claude" and "process gone" in wp["claim_history"][-1]["ended"]


def test_a_claim_from_another_host_cannot_be_checked_so_it_holds(reg):
    _wp(reg, "A")

    def mut(t, wp):
        wp["claim"] = {"agent": "termux", "pid": 1, "host": "node-alpha", "claimed_utc": "2026-12-10T00:00:00Z"}
    reg._mutate("A", mut)
    with pytest.raises(WorkPackageError, match="claimed by termux"):
        reg.claim("A", "claude")


def test_release_is_only_for_the_claim_holder_and_finished_work_cannot_be_claimed(reg):
    _wp(reg, "A")
    reg.claim("A", "claude")
    with pytest.raises(WorkPackageError):
        reg.release("A", "agy")
    wp = reg.release("A", "claude")["work_package"]
    assert wp["claim"] is None and wp["claim_history"][-1]["ended"] == "released"
    reg.update("A", status="INTEGRATED")
    with pytest.raises(WorkPackageError, match="nothing left to claim"):
        reg.claim("A", "claude")
    with pytest.raises(WorkPackageError):
        reg.claim("A", "not a valid id!")


def test_operations_respect_a_live_claim(reg, tmp_path):
    _wp(reg, "A")
    reg.claim("A", "claude")
    with pytest.raises(WorkPackageError, match="claimed by claude"):
        _run(reg, "A", "x", [sys.executable, "-c", "pass"], cwd=tmp_path, acceptance="exit 0", agent="agy")
    r = _run(reg, "A", "x", [sys.executable, "-c", "pass"], cwd=tmp_path, acceptance="exit 0",
             agent="claude")
    assert r["status"] == "PASSED" and r["agent"] == "claude" and r["attempt"] == 1


# ------------------------------------------------------------------ persistence and resumption


def test_state_is_persisted_before_the_command_runs(reg, tmp_path):
    _wp(reg, "A")
    envelope = reg.coord.task_path("A")
    probe = ("import json,sys; op=json.load(open(sys.argv[1]))['work_package']['operations'][-1]; "
             "sys.exit(0 if op['status']=='STARTED' and op['attempt']==1 else 7)")
    r = _run(reg, "A", "probe", [sys.executable, "-c", probe, str(envelope)], cwd=tmp_path,
             acceptance="the child sees its own STARTED receipt")
    assert r["status"] == "PASSED"
    op = reg.get("A")["work_package"]["operations"][-1]
    assert op["timeout_s"] == 3600.0 and op["lease_workload"] is None and op["exit_code"] == 0


def test_an_interrupted_operation_is_resumed_with_its_recorded_command(reg, tmp_path):
    _wp(reg, "A")
    marker = tmp_path / "ran"
    argv = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    _set_ops(reg, "A", [{"name": "suite", "argv": argv, "cwd": str(tmp_path), "acceptance": "exit 0",
                         "status": "STARTED", "started_utc": "2026-12-10T00:00:00Z", "pid": _dead_pid(),
                         "timeout_s": 60.0, "lease_workload": None, "origin": "human"}])
    r = reg.resume_operation("A", confirm=lambda *_a, **_k: True)
    assert r["status"] == "PASSED" and r["attempt"] == 2 and marker.exists()
    ops = reg.get("A")["work_package"]["operations"]
    assert [o["status"] for o in ops] == ["INTERRUPTED", "PASSED"]
    with pytest.raises(WorkPackageError, match="nothing to resume"):
        reg.resume_operation("A")


def test_resume_reuses_the_recorded_lease_and_refuses_to_guess_an_old_one(reg, tmp_path, monkeypatch):
    _wp(reg, "A")
    base = {"name": "suite", "argv": [sys.executable, "-c", "pass"], "cwd": str(tmp_path), "acceptance": "exit 0",
            "status": "INTERRUPTED", "started_utc": "2026-12-10T00:00:00Z", "pid": _dead_pid()}
    seen = {}
    monkeypatch.setattr(reg, "run_and_record", lambda *a, **k: seen.update(k) or {"status": "PASSED"})
    _set_ops(reg, "A", [dict(base, lease_workload="pytest_full", timeout_s=900.0)])
    reg.resume_operation("A")
    assert seen["lease_workload"] == "pytest_full" and seen["timeout"] == 900.0
    _set_ops(reg, "A", [dict(base)])                               # receipt from before leases were recorded
    with pytest.raises(WorkPackageError, match="predates lease recording"):
        reg.resume_operation("A")
    reg.resume_operation("A", lease_workload=None)
    assert seen["lease_workload"] is None


def test_retries_are_bounded_and_the_package_is_blocked(reg, tmp_path):
    _wp(reg, "A")
    for code in (3, 4, 5):                                          # three different failures
        _run(reg, "A", "suite", [sys.executable, "-c", f"raise SystemExit({code})"], cwd=tmp_path,
                           acceptance="exit 0")
    with pytest.raises(WorkPackageError, match=f"{MAX_ATTEMPTS} attempts used"):
        reg.resume_operation("A")
    wp = reg.get("A")["work_package"]
    assert wp["status"] == "BLOCKED" and any("attempts used" in b for b in wp["blockers"])
    with pytest.raises(WorkPackageError, match="only PENDING or IN_PROGRESS"):
        reg.resume_operation("A")


def test_the_same_failure_twice_stops_at_once(reg, tmp_path):
    _wp(reg, "A")
    for _ in range(2):
        _run(reg, "A", "suite", [sys.executable, "-c", "raise SystemExit(3)"], cwd=tmp_path,
                           acceptance="exit 0")
    with pytest.raises(WorkPackageError, match="same failure twice"):
        reg.resume_operation("A")
    assert reg.get("A")["work_package"]["status"] == "BLOCKED"


def test_different_failures_may_be_retried_within_the_bound(reg, tmp_path):
    _wp(reg, "A")
    for code in (3, 4):
        _run(reg, "A", "suite", [sys.executable, "-c", f"raise SystemExit({code})"], cwd=tmp_path,
                           acceptance="exit 0")
    r = reg.resume_operation("A", confirm=lambda *_a, **_k: True)
    assert r["attempt"] == 3 and r["status"] == "FAILED"


# ------------------------------------------------------------------ CLI


def test_cli_schedules_claims_and_refuses_with_exit_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "home"))
    reg = WorkPackageRegistry()
    _wp(reg, "A")
    _wp(reg, "B")
    assert wpm.main(["depend", "A", "B"]) == 0
    assert wpm.main(["next"]) == 0
    out = capsys.readouterr().out
    assert "B                        RUNNABLE" in out and "waits on B (IN_PROGRESS)" in out
    assert wpm.main(["claim", "A", "--agent", "claude"]) == 0
    assert wpm.main(["claim", "A", "--agent", "agy"]) == 2
    assert "refused: A is claimed by claude" in capsys.readouterr().err
    assert wpm.main(["resume", "A"]) == 2
    assert json.loads(json.dumps(reg.get("A")["work_package"]["depends_on"])) == ["B"]
