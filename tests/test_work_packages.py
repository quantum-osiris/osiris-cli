"""Durable work-package state layered on research_ops task envelopes (S117 §13)."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from osiris_cli.research_ops import TaskCoordinator
from osiris_cli.work_packages import (
    WorkPackageError,
    WorkPackageRegistry,
    git_observation,
    pytest_counts,
)


@pytest.fixture()
def reg(tmp_path):
    return WorkPackageRegistry(TaskCoordinator(osiris_home=tmp_path / "home"))


def ALLOW(*_args, **_kwargs):
    """A test-local operator confirmation."""
    return True


def _ensure(reg, tid="S117-WP-01"):
    return reg.ensure(tid, wp_id="WP-01", owner_role="repo_engineer", description="exact QASM",
                      allowed_write_paths=["dnalang/"], repository="dnalang-core")


def test_ensure_is_idempotent_and_sealed(reg):
    a = _ensure(reg)
    b = _ensure(reg)
    assert a["work_package"]["schema"] == "osiris.work-package.v1" and a["work_package"]["status"] == "PENDING"
    assert b["envelope_sha256"] == a["envelope_sha256"]
    assert reg.get("S117-WP-01")["envelope_sha256"] == a["envelope_sha256"]


def test_update_validates_and_maps_status(reg):
    _ensure(reg)
    t = reg.update("S117-WP-01", status="IN_PROGRESS", next_step="fix emitter",
                   append={"completed_steps": ["recovered 688ca5b"], "blockers": []})
    assert t["status"] == "IN_PROGRESS" and t["work_package"]["completed_steps"] == ["recovered 688ca5b"]
    reg.update("S117-WP-01", append={"completed_steps": "recovered 688ca5b"})
    assert reg.get("S117-WP-01")["work_package"]["completed_steps"] == ["recovered 688ca5b"]
    assert reg.update("S117-WP-01", status="INTEGRATED")["status"] == "AUDITOR_REVIEW"
    assert reg.update("S117-WP-01", status="AWAITING_AUTHORIZATION")["status"] == "GATE_WAITING"
    with pytest.raises(WorkPackageError):
        reg.update("S117-WP-01", status="DONE")
    with pytest.raises(WorkPackageError):
        reg.update("S117-WP-01", head_sha="abc123")          # not a full SHA read from git
    with pytest.raises(WorkPackageError):
        reg.update("S117-WP-01", owner="someone-else")       # unknown field


def test_run_and_record_persists_intent_result_and_log(reg, tmp_path):
    _ensure(reg)
    ok = reg.run_and_record("S117-WP-01", "echo", [sys.executable, "-c", "print('== 3 passed, 1 skipped in 0.1s ==')"],
                            cwd=tmp_path, acceptance="exit 0", origin="human", confirm=ALLOW)
    bad = reg.run_and_record("S117-WP-01", "fail", [sys.executable, "-c", "raise SystemExit(3)"],
                             cwd=tmp_path, acceptance="exit 0", origin="human", confirm=ALLOW)
    assert (ok["status"], ok["exit_code"], ok["pytest"]) == ("PASSED", 0, {"passed": 3, "skipped": 1})
    assert (bad["status"], bad["exit_code"]) == ("FAILED", 3)
    ops = reg.get("S117-WP-01")["work_package"]["operations"]
    assert [o["status"] for o in ops] == ["PASSED", "FAILED"]
    assert all(o["log"].startswith(str(reg.logs_root)) for o in ops)


def test_interrupted_operation_is_detected_and_duplicates_refused(reg, tmp_path):
    _ensure(reg)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()

    def plant(pid):
        def mut(t, wp):
            wp["operations"] = [{"name": "suite", "status": "STARTED", "pid": pid, "started_utc": "x"}]
        reg._mutate("S117-WP-01", mut)

    plant(dead.pid)
    t = reg.reconcile("S117-WP-01")
    assert t["work_package"]["operations"][0]["status"] == "INTERRUPTED"
    plant(__import__("os").getpid())                        # a live owner
    with pytest.raises(WorkPackageError, match="already running"):
        reg.run_and_record("S117-WP-01", "suite", [sys.executable, "-c", "pass"], cwd=tmp_path, acceptance="x")


def test_git_observation_detects_integration(tmp_path):
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for args in (["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"],
                 ["commit", "-q", "--allow-empty", "-m", "a"], ["branch", "feature"],
                 ["commit", "-q", "--allow-empty", "-m", "b"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    obs = git_observation(repo, main_ref="main")
    assert obs["head_in_main"] is True and obs["dirty_count"] == 0 and len(obs["head_sha"]) == 40
    (repo / "x.txt").write_text("x", encoding="utf-8")
    assert git_observation(repo, main_ref="feature")["head_in_main"] is False
    assert git_observation(repo, main_ref="main")["dirty_count"] == 1
    assert git_observation(tmp_path / "missing") == {"worktree_exists": False}


def test_pytest_counts():
    assert pytest_counts("x\n==== 3 failed, 4262 passed, 42 skipped, 43 warnings in 694.25s (0:11:34) ====\n") == \
        {"failed": 3, "passed": 4262, "skipped": 42}
    assert pytest_counts("....  [100%]\n297 passed in 24.43s\n") == {"passed": 297}   # -q, no warnings: no banner
    assert pytest_counts("x 3 passed in the log\nno summary") is None
    assert pytest_counts("no summary") is None
    assert json.dumps(pytest_counts("== 1 error in 0.1s ==")) == '{"error": 1}'
