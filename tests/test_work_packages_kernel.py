"""ACT-02: work-package effects cross the execution kernel, and bypasses fail closed.

Every test here uses a throwaway coordinator, journal and artifact root. Nothing reaches the
network, a model or the operator's real ~/.osiris.
"""

import sys

import pytest

from osiris.substrate import interactive_timeout_s
from osiris_cli import work_packages as wpm
from osiris_cli.exec_kernel import ExecJournal
from osiris_cli.exec_policy import CommandRequest
from osiris_cli.exec_policy import classify as policy_classify
from osiris_cli.research_ops import TaskCoordinator
from osiris_cli.work_packages import WorkPackageRegistry


def allow(*_args, **_kwargs):
    return True


@pytest.fixture()
def reg(tmp_path):
    coord = TaskCoordinator(osiris_home=tmp_path / "home")
    return WorkPackageRegistry(
        coord,
        exec_journal=ExecJournal(tmp_path / "exec.jsonl"),
        artifacts_dir=tmp_path / "artifacts",
    )


def _wp(reg, tid="A"):
    reg.ensure(tid, wp_id=tid, owner_role="repo_engineer", description=tid,
               allowed_write_paths=["osiris_cli/x.py"], repository="osiris-cli")
    reg.update(tid, status="IN_PROGRESS")


def test_unauthorized_inline_interpreter_is_denied(reg, tmp_path):
    _wp(reg)
    result = reg.run_and_record("A", "escape", [sys.executable, "-c", "print('should not run')"],
                                cwd=tmp_path, acceptance="never")
    assert result["status"] == "DENIED"
    assert result["exit_code"] is None
    assert result["kernel"]["decision"] == "DENY"
    assert any("opaque" in reason for reason in result["kernel"]["reasons"])
    op = reg.get("A")["work_package"]["operations"][-1]
    assert op["status"] == "DENIED" and "should not run" not in op["log"]


def test_unauthorized_shell_escape_is_denied(reg, tmp_path):
    _wp(reg)
    result = reg.run_and_record("A", "shell", ["sh", "-c", "echo should not run"],
                                cwd=tmp_path, acceptance="never")
    assert result["status"] == "DENIED"
    assert result["kernel"]["decision"] == "DENY"


def test_invalid_cwd_is_denied_before_spawn(reg, tmp_path):
    _wp(reg)
    missing = tmp_path / "does-not-exist"
    result = reg.run_and_record("A", "probe", ["git", "status"], cwd=missing, acceptance="never")
    assert result["status"] == "DENIED"
    assert result["exit_code"] is None
    assert any("cwd" in reason for reason in result["kernel"]["reasons"])


def test_traversal_outside_the_declared_root_is_denied(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    decision = policy_classify(CommandRequest(argv=("git", "status"), cwd=str(outside),
                                              origin="model", root=str(root)))
    assert decision.decision == "DENY"
    assert any("outside the execution root" in reason for reason in decision.reasons)


def test_environment_override_is_refused(reg, tmp_path):
    _wp(reg)
    result = reg.run_and_record("A", "env", ["git", "status"], cwd=tmp_path, acceptance="never",
                                env={"OSIRIS_PG_URL": "not-a-real-value"})
    assert result["status"] == "DENIED"
    assert "env overrides" in result["denied_reason"]
    assert result["kernel"]["decision"] == "DENY"


def test_timeout_is_capped_to_the_substrate_horizon(reg, tmp_path):
    _wp(reg)
    result = reg.run_and_record("A", "cap", ["git", "status"], cwd=tmp_path, acceptance="never",
                                origin="human", confirm=allow, timeout=10 ** 9)
    assert result["effective_timeout_s"] == interactive_timeout_s()
    assert result["effective_timeout_s"] < 10 ** 9


def test_a_real_timeout_is_enforced(reg, tmp_path):
    _wp(reg)
    result = reg.run_and_record(
        "A", "sleepy", [sys.executable, "-c", "import time; time.sleep(5)"],
        cwd=tmp_path, acceptance="never", origin="human", confirm=allow, timeout=0.2,
    )
    assert result["status"] == "TIMED_OUT"
    assert result["kernel"]["timed_out"] is True


def test_successful_effect_writes_one_journal_receipt_and_an_artifact(reg, tmp_path):
    _wp(reg)
    result = reg.run_and_record("A", "version", ["git", "--version"], cwd=tmp_path,
                                acceptance="exit 0", origin="human", confirm=allow)
    assert result["status"] == "PASSED"
    ok, count, error = reg.exec_journal.verify()
    assert (ok, count, error) == (True, 1, "")
    assert result["kernel"]["decision"] in ("ALLOW", "ASK_APPROVED")
    artifact = result["kernel"]["artifact_sha256"]
    assert isinstance(artifact, str) and len(artifact) == 64
    assert result["log_sha256"] and len(result["log_sha256"]) == 64


def test_an_expired_kernel_grant_turns_into_error(reg, tmp_path, monkeypatch):
    _wp(reg)
    from osiris_cli import exec_kernel

    real_mint = exec_kernel.mint_grant

    def expired(*args, **kwargs):
        grant = real_mint(*args, **kwargs)
        return exec_kernel.ExecutionGrant(grant_id=grant.grant_id, digest=grant.digest, expires_ms=0)

    monkeypatch.setattr(exec_kernel, "mint_grant", expired)
    result = reg.run_and_record("A", "version", ["git", "--version"], cwd=tmp_path,
                                acceptance="exit 0", origin="human", confirm=allow)
    assert result["status"] == "ERROR"
    assert any("grant" in reason for reason in result["kernel"]["reasons"])


def test_a_denied_operation_is_not_retryable(reg, tmp_path):
    _wp(reg)
    reg.run_and_record("A", "escape", [sys.executable, "-c", "print(1)"], cwd=tmp_path,
                       acceptance="never")
    with pytest.raises(wpm.WorkPackageError, match="nothing to resume"):
        reg.resume_operation("A", confirm=allow)
