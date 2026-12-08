"""Unit & adversarial tests for Multi-Agent Research Operations (`osiris_cli.research_ops`)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from osiris_cli.research_ops import (
    GateCard,
    IntentCard,
    ResearchOpsError,
    ResourceLeaseDeniedError,
    ResourceLeaseManager,
    TaskCoordinator,
    TaskInputDigestMismatchError,
    TaskPathConflictError,
    build_wp0_baseline_manifest,
    sha256_file_streaming,
)


def test_intent_card_and_gate_card_enforce_schema_and_formatting() -> None:
    ic = IntentCard(
        goal="Converge S115 governance and deploy quantumagentlab.com",
        lifecycle_stage="code+webapp",
        target_repos_and_paths=("quantum-osiris/osiris-cli", "quantum-osiris/quantum-ide"),
        gated_actions=("git push", "gh pr merge", "production deploy"),
        assumptions=("Claude Code owns WP6 checkout",),
    )
    rendered = ic.format_card()
    assert len(rendered.splitlines()) == 5
    assert "1. Goal:" in rendered and "5. Assumptions:" in rendered

    with pytest.raises(ValueError):
        IntentCard(
            goal="bad stage",
            lifecycle_stage="invented_stage",
            target_repos_and_paths=("repo",),
            gated_actions=(),
            assumptions=(),
        )

    gc = GateCard(
        gate_id="G1",
        category="PRODUCTION_DEPLOY",
        exact_command="vercel deploy --prod",
        what_it_changes="Promotes merge commit f23fb067bd to www.quantumagentlab.com",
        cost_or_reversibility="Instant rollback to dpl_8LGiumTVwJ1BLBA2DUes5BRqgZ5P",
        evidence_dependencies=("CI run 47936927361",),
    )
    assert gc.to_dict()["status"] == "WAITING_OPERATOR_APPROVAL"
    assert "WAITING FOR HUMAN APPROVAL" in gc.format_card()


def test_task_coordinator_enforces_single_owner_paths_input_hashes_auditor_and_bounded_refinement(
    tmp_path: Path, monkeypatch
) -> None:
    osiris_home = tmp_path / "osiris_home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))

    in_file = ws / "spec.md"
    in_file.write_text("# Pre-registration v1\nPass threshold: fidelity >= 0.90\n", encoding="utf-8")
    in_sha = sha256_file_streaming(in_file)

    coord = TaskCoordinator(osiris_home=osiris_home, workspace_root=ws)

    # Auditor role is strictly read-only
    with pytest.raises(ResearchOpsError):
        coord.create_task(task_id="bad-auditor", owner="auditor", allowed_write_paths=["out.py"])

    # Secret write paths are rejected immediately
    with pytest.raises(ResearchOpsError):
        coord.create_task(task_id="bad-secret", owner="repo_engineer", allowed_write_paths=[".env.local"])

    t1 = coord.create_task(
        task_id="wp1-ollama",
        owner="repo_engineer",
        allowed_write_paths=["mod_a.py"],
        inputs=[{"path": "spec.md", "sha256": in_sha}],
    )
    assert t1["status"] == "PENDING"

    t_conflict = coord.create_task(
        task_id="wp1-overlap",
        owner="web_engineer_agy",
        allowed_write_paths=["mod_a.py"],
    )
    assert t_conflict["status"] == "PENDING"

    coord.start_task("wp1-ollama")
    # Concurrent task claiming same file MUST fail with TaskPathConflictError
    with pytest.raises(TaskPathConflictError):
        coord.start_task("wp1-overlap")

    # Stub module fails independent Auditor SYS-025 check and bounces back to owner (IN_PROGRESS, round=1)
    mod_a = ws / "mod_a.py"
    mod_a.write_text("def compute():\n    pass\n", encoding="utf-8")
    coord.submit_for_audit("wp1-ollama", output_paths=["mod_a.py"])
    v_fail, after_fail = coord.audit_task("wp1-ollama")
    assert v_fail.passed is False
    assert any("SYS-025 payload_gate" in msg for msg in v_fail.violations)
    assert after_fail["status"] == "IN_PROGRESS"
    assert after_fail["refinement_round"] == 1

    # Repeating the identical failure a second time immediately transitions to BLOCKED (stop condition: 2x same error)
    coord.submit_for_audit("wp1-ollama", output_paths=["mod_a.py"])
    v_fail2, after_fail2 = coord.audit_task("wp1-ollama")
    assert v_fail2.passed is False
    assert after_fail2["status"] == "BLOCKED"

    # Dependent task cannot start until upstream task is VERIFIED; input mutation also triggers TaskInputDigestMismatchError
    t2 = coord.create_task(
        task_id="wp2-clean",
        owner="repo_engineer",
        allowed_write_paths=["mod_b.py"],
        inputs=[{"path": "spec.md", "sha256": in_sha}],
    )
    assert t2["status"] == "PENDING"
    in_file.write_text("# Mutated after handoff\n", encoding="utf-8")
    with pytest.raises(TaskInputDigestMismatchError):
        coord.start_task("wp2-clean")

    # Restore exact input, write clean zero-stub output, test SYS-024 refuted-constant rejection then clean pass
    in_file.write_text("# Pre-registration v1\nPass threshold: fidelity >= 0.90\n", encoding="utf-8")
    coord.start_task("wp2-clean")
    mod_b = ws / "mod_b.py"
    mod_b.write_text("def fidelity(p: float) -> float:\n    return 1.0 - 2.0 * p\n", encoding="utf-8")
    coord.submit_for_audit("wp2-clean", output_paths=["mod_b.py"])

    v_refuted, after_refuted = coord.audit_task(
        "wp2-clean",
        report_text="We set F_max = 0.97871 and citation `nonexistent_phantom.py`.",
    )
    assert v_refuted.passed is False
    assert any("SYS-024" in v for v in v_refuted.violations)
    assert after_refuted["status"] == "IN_PROGRESS"

    coord.submit_for_audit("wp2-clean", output_paths=["mod_b.py"])
    v_ok, after_ok = coord.audit_task(
        "wp2-clean",
        report_text="Historical F_max = 0.97871 remains refuted; verified `mod_b.py`.",
        retrieved_files=["mod_b.py"],
    )
    assert v_ok.passed is True
    assert after_ok["status"] == "VERIFIED"


def test_resource_lease_manager_prevents_concurrent_heavy_jobs_and_reaps_dead_pids(
    tmp_path: Path,
) -> None:
    telemetry = {
        "architecture": "x86_64",
        "gpu_name": "NVIDIA GeForce RTX 5070 Ti Laptop GPU",
        "mem_available_gib": 8.0,
        "mem_total_gib": 13.0,
        "substrate": "NODE_BETA_WORKSTATION",
        "vram_free_mib": 9086,
        "vram_total_mib": 12227,
    }
    mgr = ResourceLeaseManager(osiris_home=tmp_path, resource_probe_fn=lambda: dict(telemetry))

    with mgr.lease("pytest_full", holder="claude-code") as l1:
        assert l1.workload == "pytest_full"
        # Competing heavy_cpu workload (next_build or gpu_training) is refused while pytest_full is active
        with pytest.raises(ResourceLeaseDeniedError):
            mgr.acquire("next_build", holder="agy")
        # Non-conflicting ollama_pull (ollama_io group) is permitted concurrently
        l_pull = mgr.acquire("ollama_pull", holder="bootstrap")
        assert mgr.release(l_pull.lease_id) is True

    # After context exit, next_build succeeds
    l2 = mgr.acquire("next_build", holder="agy")
    assert mgr.release(l2.lease_id) is True

    # Dead PID lease is automatically reaped on next acquire
    mgr.acquire("pytest_full", holder="crashed-worker", pid=99999999)
    l3 = mgr.acquire("pytest_full", holder="live-worker", pid=os.getpid())
    assert mgr.release(l3.lease_id) is True

    # Low VRAM denies gpu_training deterministically
    low_vram_mgr = ResourceLeaseManager(
        osiris_home=tmp_path / "low",
        resource_probe_fn=lambda: dict(telemetry, vram_free_mib=2048),
    )
    with pytest.raises(ResourceLeaseDeniedError):
        low_vram_mgr.acquire("gpu_training", holder="trainer")


def test_wp0_baseline_manifest_captures_digests_and_canonical_hash(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    manifest = build_wp0_baseline_manifest(repo_root)
    assert manifest["schema"] == "osiris.s115.wp0.baseline.v1"
    assert len(manifest["manifest_sha256"]) == 64
    assert "osiris_cli/providers/qpu_contract.py" in manifest["source_digests"]
