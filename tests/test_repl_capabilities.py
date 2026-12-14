"""S118 P1: REPL commands over capabilities OSIRIS already has (osiris_cli/repl_capabilities.py).

Each test works in a temporary OSIRIS home and checks two things: the command reads the existing store
rather than a new one, and it refuses what the store or the canonical compiler refuses.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from osiris_cli import osiris_repl
from osiris_cli import repl_capabilities as caps
from osiris_cli.research_ops import ResourceLeaseManager, TaskCoordinator
from osiris_cli.work_packages import WorkPackageError, WorkPackageRegistry

REPO = Path(__file__).resolve().parents[1]
GHZ = REPO / "tests" / "fixtures" / "ghz3_ideal.dna"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".osiris").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("OSIRIS_HOME", str(h / ".osiris"))

    def refuse(*_a, **_k):
        raise OSError("network disabled in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    return h / ".osiris"


@pytest.fixture
def reg(home):
    return WorkPackageRegistry(TaskCoordinator(osiris_home=home))


def _wp(reg, tid, status="IN_PROGRESS", **scalars):
    reg.ensure(tid, wp_id=tid, owner_role="repo_engineer", description=f"{tid} work",
               allowed_write_paths=["osiris_cli/"], repository="osiris-cli")
    return reg.update(tid, status=status, **scalars)


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _dispatch(line: str) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        osiris_repl.safe_dispatch(osiris_repl.OsirisReplState(), line)
    return ANSI.sub("", buf.getvalue())


# ------------------------------------------------------------------ /tasks


def test_tasks_lists_active_packages_from_the_registry_and_hides_finished_ones(reg, home):
    _wp(reg, "T-ACTIVE", next_step="merge after CI", pr="https://github.com/o/r/pull/7")
    _wp(reg, "T-DONE", status="INTEGRATED")
    out = caps.tasks(osiris_home=str(home))
    assert "1 active, 1 finished" in out and "T-ACTIVE" in out and "#7" in out
    assert "next: merge after CI" in out and "T-DONE" not in out
    assert "T-DONE" in caps.tasks("all", osiris_home=str(home))
    assert "Task runs" in out and "none recorded" in out


def test_task_card_shows_blockers_authorization_and_operations(reg, home, tmp_path):
    _wp(reg, "T-1", next_step="wait for operator")
    reg.update("T-1", append={"blockers": ["Node Alpha unavailable"],
                              "authorization_required": ["Zenodo publication"]})
    reg.run_and_record("T-1", "unit", [sys.executable, "-c", "print('== 2 passed in 0.1s ==')"],
                       cwd=tmp_path, acceptance="exit 0", origin="human", confirm=lambda *_a, **_k: True)
    card = caps.tasks("T-1", osiris_home=str(home))
    assert "blocker: Node Alpha unavailable" in card
    assert "needs authorization: Zenodo publication" in card
    assert "unit: PASSED exit 0 (2 passed)" in card
    assert "No task envelope 'NOPE'" in caps.tasks("NOPE", osiris_home=str(home))


def test_a_tampered_envelope_is_reported_and_hides_nothing_else(reg, home):
    _wp(reg, "T-GOOD")
    _wp(reg, "T-BAD")
    path = reg.coord.tasks_dir / "T-BAD.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["description"] = "edited after sealing"
    path.write_text(json.dumps(doc), encoding="utf-8")
    out = caps.tasks(osiris_home=str(home))
    assert "T-GOOD" in out and "UNVERIFIABLE envelope: T-BAD" in out


def test_relative_worktree_paths_are_refused(reg):
    _wp(reg, "T-1")
    with pytest.raises(WorkPackageError, match="absolute"):
        reg.update("T-1", worktree="osiris-cli-p0bench")


# ------------------------------------------------------------------ /resume and /reconcile


def _with_dead_operation(reg, tid, tmp_path):
    marker = tmp_path / "it-ran"
    argv = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]

    def add(t, wp):
        wp["operations"] = [{"name": "suite", "argv": argv, "cwd": str(tmp_path), "acceptance": "exit 0",
                             "status": "STARTED", "started_utc": "2026-12-10T00:00:00Z", "pid": _dead_pid()}]
    reg._mutate(tid, add)
    return marker


def test_resume_lists_dead_operations_and_reruns_nothing(reg, home, tmp_path):
    _wp(reg, "T-1", next_step="rerun the suite")
    marker = _with_dead_operation(reg, "T-1", tmp_path)
    listing = caps.resume(osiris_home=str(home))
    assert "T-1" in listing and "is gone" in listing
    assert reg.get("T-1")["work_package"]["operations"][0]["status"] == "STARTED"   # listing writes nothing

    card = caps.resume("T-1", osiris_home=str(home))
    assert reg.get("T-1")["work_package"]["operations"][0]["status"] == "INTERRUPTED"
    assert "argv" in card and "Nothing was re-run." in card
    assert "python -m osiris_cli.work_packages resume T-1 --op suite" in card
    assert not marker.exists()


def test_reconcile_reads_git_in_the_recorded_worktree(reg, home, tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    wt = tmp_path / "wt"
    wt.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", *args], cwd=wt, check=True, env=env)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True,
                          check=True).stdout.strip()
    _wp(reg, "T-1", worktree=str(wt))
    _wp(reg, "T-2", status="INTEGRATED", worktree=str(wt))
    out = caps.reconcile(osiris_home=str(home))
    assert f"head {head[:10]}" in out and "T-2" not in out          # finished packages are left alone
    assert reg.get("T-1")["work_package"]["head_sha"] == head
    assert "no such task envelope" in caps.reconcile("NOPE", osiris_home=str(home))


# ------------------------------------------------------------------ /research show | verify


def test_research_show_and_verify_use_the_research_lifecycle(home):
    from osiris_cli.research_lifecycle import Authority, ResearchLifecycle
    ResearchLifecycle(osiris_home=str(home)).create_item(
        "R1", title="r", execution_target="simulator", authority=Authority("operator", "op", "ctx-1"))
    listing = caps.research("show", osiris_home=str(home))
    assert "Research lifecycle items: 1" in listing and "R1" in listing
    assert "R1: state" in caps.research("show R1", osiris_home=str(home))
    verified = caps.research("verify R1", osiris_home=str(home))
    assert verified.startswith("R1: VERIFIED") and "integrity" in verified
    assert caps.research("verify", osiris_home=str(home)).startswith("Usage")
    assert "FAILED" in caps.research("verify R2", osiris_home=str(home))


def test_research_subcommands_stay_local_and_topics_still_reach_the_console(home, monkeypatch):
    seen = []
    if osiris_repl.otc is not None:
        monkeypatch.setattr(osiris_repl.otc, "run_command", lambda line: seen.append(line) or True)
    assert "Research lifecycle items" in _dispatch("/research show")
    assert seen == []
    _dispatch("/research surface codes")
    if osiris_repl.otc is not None:
        assert seen == ["/research surface codes"]


# ------------------------------------------------------------------ /compile


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "circuits").mkdir(parents=True)
    shutil.copy(GHZ, root / "circuits" / "ghz.dna")
    return root


@pytest.mark.parametrize("raw, why", [
    ("../outside.dna", "'..'"),
    ("/etc/hostname", "not repository-relative"),
    ("secrets/x.dna", "credential or secret"),
    ("circuits/missing.dna", "does not exist"),
    ("circuits/notes.txt", "not a .dna file"),
])
def test_compile_refuses_paths_outside_the_confined_workspace(ws, raw, why):
    (ws / "circuits" / "notes.txt").write_text("x", encoding="utf-8")
    out = caps.compile_command(raw, root=str(ws))
    assert out.startswith("Refused") and why in out


def test_compile_refuses_a_symlink_that_escapes_the_workspace(ws, tmp_path):
    outside = tmp_path / "outside.dna"
    outside.write_text(GHZ.read_text(encoding="utf-8"), encoding="utf-8")
    (ws / "circuits" / "link.dna").symlink_to(outside)
    out = caps.compile_command("circuits/link.dna", root=str(ws))
    assert out.startswith("Refused") and "outside the working directory" in out


def test_bare_compile_reports_the_toolchain_and_usage():
    out = caps.compile_command("")
    assert "dnalang (canonical compiler)" in out and "nothing is submitted" in out
    assert caps.compile_command("tket").startswith("Usage")


def test_compile_lcid_matches_the_canonical_compiler(ws):
    dnalang = pytest.importorskip("dnalang")
    if not hasattr(dnalang, "compute_and_verify_lcid"):
        pytest.skip("installed dnalang predates SYS-021 LCID")
    expected = dnalang.lcid_of(dnalang.parse(GHZ.read_text(encoding="utf-8")))[0]
    canon = caps.compile_command("circuits/ghz.dna", root=str(ws))
    assert canon.startswith("Canonical DNA-Lang OK") and f"LCID {expected}" in canon
    assert f"lcid {expected}" in caps.compile_command("lcid circuits/ghz.dna", root=str(ws))
    mismatch = caps.compile_command(f"lcid circuits/ghz.dna {'0' * 64}", root=str(ws))
    assert mismatch.startswith("LCID NOT VERIFIED: LCID_MISMATCH")


def test_compile_pcid_is_simulated_by_default_and_refuses_hardware_without_calibration(ws):
    dnalang = pytest.importorskip("dnalang")
    if not hasattr(dnalang, "lower_and_verify_pcid"):
        pytest.skip("installed dnalang predates SYS-021 PCID")
    sim = caps.compile_command("pcid circuits/ghz.dna", root=str(ws))
    assert sim.startswith("PCID VERIFIED") and "provenance SIMULATED" in sim and "no job was submitted" in sim
    hw = caps.compile_command("pcid circuits/ghz.dna ibm_kingston", root=str(ws))
    assert hw.startswith("Refused") and "CALIBRATION_REQUIRED" in hw


def test_compile_tket_is_a_local_compilation_receipt(ws):
    pytest.importorskip("pytket")
    pytest.importorskip("dnalang")
    out = caps.compile_command("tket circuits/ghz.dna", root=str(ws))
    assert "LOCAL_COMPILATION (no submission)" in out and "native gate check True" in out


def test_compile_refuses_what_the_canonical_compiler_rejects(ws):
    pytest.importorskip("dnalang")
    (ws / "circuits" / "bad.dna").write_text("organism {", encoding="utf-8")
    assert caps.compile_command("circuits/bad.dna", root=str(ws)).startswith("Refused")


# ------------------------------------------------------------------ /nexus verify


def test_nexus_verify_reads_the_existing_chains_and_reports_tampering(home):
    assert caps.nexus("verify", osiris_home=str(home)).startswith("Nexus ledgers: VALID")
    q = home / "quantum"
    q.mkdir()
    (q / "nexus_dispositions.jsonl").write_text('{"not": "a chained entry"}\n', encoding="utf-8")
    assert caps.nexus("", osiris_home=str(home)).startswith("Nexus ledgers: INVALID")
    assert caps.nexus("submit", osiris_home=str(home)).startswith("Unknown /nexus subcommand")


# ------------------------------------------------------------------ /agents


def test_agents_separates_roles_from_owners_and_live_leases(reg, home):
    _wp(reg, "T-1")
    reg.update("T-1", agent="claude")
    mgr = ResourceLeaseManager(osiris_home=home, resource_probe_fn=lambda: {"mem_available_gib": 64.0})
    with mgr.lease("pytest_full", holder="T-1:suite", ttl_seconds=60):
        out = caps.agents(osiris_home=str(home))
    assert "not running workers" in out
    assert "Proposed only" in out and "claude (1):" in out and "T-1 (IN_PROGRESS)" in out
    assert "pytest_full: T-1:suite" in out
    reg.claim("T-1", "claude")
    out = caps.agents(osiris_home=str(home))
    assert out.index("Accepted by a live worker") < out.index("T-1 (IN_PROGRESS, pid") < out.index("Proposed only")


# ------------------------------------------------------------------ /doctor


def test_doctor_stays_on_this_machine(home, tmp_path, monkeypatch):
    from osiris_cli import env_check
    from osiris_cli.providers import policy_router

    def no_env_file(*_a, **_k):
        raise AssertionError("/doctor must not read a credential file")

    def no_cloud(*_a, **_k):
        raise AssertionError("/doctor must not contact a cloud provider")

    monkeypatch.setattr(env_check, "parse_env_file", no_env_file)
    monkeypatch.setattr(policy_router, "OpenAICompatProvider", no_cloud)
    for spec in policy_router.KNOWN_ENDPOINTS.values():
        monkeypatch.setenv(spec["key_env"], "configured-for-this-test")
    out = caps.doctor(osiris_home=str(home), workspace=str(tmp_path),
                      gate=lambda: (False, "gate closed: 5.68 bits/byte on 17/30 held-out"))
    assert "Ollama" in out and "unavailable" in out
    assert "speaking gate (SYS-026): gate closed" in out
    assert "Node Alpha: UNAVAILABLE" in out
    assert "not checked here" in out
    assert re.search(r"^Doctor: \d+ problems", out, re.M)


# ------------------------------------------------------------------ dispatch


@pytest.mark.parametrize("line, expect", [
    ("/tasks", "Work packages"),
    ("/resume", "What can be picked up"),
    ("/reconcile", "No active work packages"),
    ("/agents", "Council roles"),
    ("/nexus verify", "Nexus ledgers"),
    ("/compile tket", "Usage"),
    ("/research verify", "Usage"),
])
def test_each_p1_command_reaches_its_adapter(home, line, expect):
    out = _dispatch(line)
    assert expect in out and "Unknown command" not in out
