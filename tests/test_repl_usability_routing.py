"""REPL usability and evidence-separated routing (S118 follow-up to the 2026-12-10 session).

The session this covers, on Node Beta:

- the draft model switched from qwen2.5-coder:7b to qwen3:8b after qwen2.5-coder scored 0/3, and
  /protege named an overall leader at 2/18 vs 1/21. Bench evidence now moves a model only when the
  95% Wilson intervals separate ("Do not promote a model from insufficient samples");
- ``protege.wilson_lower`` was called but did not exist, so the console ranking silently returned
  nothing whenever any model had a verified pass;
- ``/check git`` / ``/check evidence`` reported "(no repos found)" / "(no results directory)" when
  the REPL was started from ~, and ``/pr list`` failed outside a git checkout;
- a degenerate calibration (nothing passed, nothing claimed) printed Brier=0 as if well calibrated;
- next-best-action text said "minutes on a phone" on the workstation and suggested gemma3:1b
  before the models actually drafting code had enough samples;
- a pasted SKILL.md got only "you didn't say what to do with it";
- the voice said "my core still speaks on its own" while SYS-026 was closed.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import osiris_termux_console as otc
import protege
from osiris_cli import calibration, evidence_router, github_bridge, living, operation_states, osiris_repl
from osiris_cli import probes as probes_mod
from osiris_cli import tui_inline


# ---------------------------------------------------------------- fixtures


def _store(art_dir: Path, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    (art_dir / f"{digest}.txt").write_text(text, encoding="utf-8")
    return digest


def write_bench(bench_dir: Path, runs, *, artifacts: bool = True) -> Path:
    """runs: [(model, [(task, own_ok, hidden_ok), ...])] as a hash-chained ledger on the current
    suite and runner, with every hash the rows name stored as an artifact (no integrity exclusions).
    artifacts=False writes no-output attempts instead (scored as fails, no artifact lookup), for
    callers that read artifacts from the default bench directory."""
    art = bench_dir / "artifacts"
    art.mkdir(parents=True, exist_ok=True)
    p_sha = _store(art, "prompt") if artifacts else None
    m_sha = _store(art, "def ok():\n    return 1\n") if artifacts else None
    t_sha = _store(art, "def test_ok():\n    assert True\n") if artifacts else None
    suite, runner = protege.current_suite(), protege.current_runner()
    bodies = []
    for idx, (model, rows) in enumerate(runs):
        run_id = f"r{idx}"
        bodies.append({"kind": "bench_run_start", "run_id": run_id, "backend": "ollama", "model": model,
                       "suite_sha256": suite, "runner_sha256": runner})
        by_task = {}
        for task, own, hidden in rows:
            by_task.setdefault(task, []).append((own, hidden))
        for task, outcomes in by_task.items():  # one bench_task per (run, task), k attempts in it
            bodies.append({"kind": "bench_task", "run_id": run_id, "task": task, "result": {"attempts": [
                {"n": j + 1, "own_ok": own, "hidden_ok": hidden, "prompt_sha256": p_sha,
                 "module_sha256": m_sha, "test_sha256": t_sha} for j, (own, hidden) in enumerate(outcomes)]}})
    prev, lines = protege.GENESIS, []
    for body in bodies:
        h = hashlib.sha256((prev + protege._canon(body)).encode("utf-8")).hexdigest()
        lines.append(json.dumps({**body, "prev": prev, "hash": h}))
        prev = h
    (bench_dir / "results.ledger.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bench_dir


def rows(task: str, verified: int, n: int, own: bool = True):
    return [(task, own, i < verified) for i in range(n)]


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """No real ~/.osiris (calibration, latency stats) and no model pins leak into routing."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OSIRIS_HOME", str(home / ".osiris"))
    monkeypatch.delenv("OSIRIS_CHAT_MODEL", raising=False)
    monkeypatch.delenv("OSIRIS_CODE_MODEL", raising=False)
    # A workstation, whatever runs the test: a CI runner with little free RAM would otherwise get
    # the edge low-RAM guard (-0.35 for 7B+) and different role defaults.
    monkeypatch.setattr(probes_mod, "probe_substrate",
                        lambda *a, **k: SimpleNamespace(is_termux=False, free_ram_mb=16384))
    saved = (otc.CHAT_MODEL, otc.CODE_MODEL, dict(otc.MODEL_ROUTING))
    yield home
    otc.CHAT_MODEL, otc.CODE_MODEL = saved[0], saved[1]
    otc.MODEL_ROUTING.clear()
    otc.MODEL_ROUTING.update(saved[2])


# The 2026-12-10 Node Beta scorecard: qwen3:8b 2/18, gemma3:4b 1/21, qwen2.5-coder:7b 0/3.
SESSION_RUNS = [
    ("qwen3:8b", rows("backlog", 2, 18)),
    ("gemma3:4b", rows("claims", 1, 21)),
    ("qwen2.5-coder:7b", rows("gaps", 0, 3)),
]
INSTALLED = ["gemma3:4b", "qwen2.5-coder:7b", "qwen3:8b"]


# ---------------------------------------------------------------- separation rule


def test_wilson_bounds_exist_and_match_the_interval():
    assert protege.wilson_lower(2, 18) == pytest.approx(protege.wilson(2, 18)[0])
    assert protege.wilson_upper(2, 18) == pytest.approx(protege.wilson(2, 18)[1])
    assert protege.wilson_lower(0, 0) == 0.0 and protege.wilson_upper(0, 0) == 1.0


def test_overlapping_intervals_name_no_leader_and_demote_nothing():
    sep = protege.separate({"a": (2, 18), "b": (1, 21), "c": (0, 3)}, 9)
    assert sep["leader"] is None and sep["laggards"] == set()
    assert sep["standing"] == ["a", "b"]  # 0/3 has no standing at all
    assert "does not separate a 2/18" in sep["reason"]


def test_a_lone_model_with_standing_has_nothing_to_be_separated_from():
    sep = protege.separate({"a": (9, 9), "b": (0, 3)}, 9)
    assert sep["leader"] is None
    assert "at least two models (1 model qualifies)" in sep["reason"]


def test_non_overlapping_intervals_separate_leader_and_laggard():
    sep = protege.separate({"a": (15, 18), "b": (1, 21), "c": (2, 4)}, 9)
    assert sep["leader"] == "a" and sep["laggards"] == {"b"}
    # 3/3 vs 0/3 still overlaps (0.44-1.00 vs 0.00-0.56): small samples never separate
    assert protege.separate({"a": (3, 3), "b": (0, 3)}, 3)["leader"] is None


def test_route_and_format_route_report_separation_honestly(tmp_path):
    bench = write_bench(tmp_path / "bench", SESSION_RUNS)
    entries, problem = protege.load_ledger(str(bench))
    assert problem is None
    card = protege.scorecard(protege.candidates(entries, protege.current_suite(), protege.current_runner(),
                                                bench_dir=str(bench))[0])
    picks, overall = protege.route(card)
    assert overall is None  # the session's "Overall: ollama/qwen3:8b" at 2/18 vs 1/21
    # the only model measured on backlog leads it, but has nothing to be separated from
    assert picks["backlog"][0] == "ollama/qwen3:8b" and picks["backlog"][4] is False
    text = protege.format_route(card)
    assert "not separated from the others" in text
    assert "gaps             -- no verified pass yet (best measured: ollama/qwen2.5-coder:7b 0/3)" in text
    assert "Overall: no leader -- evidence does not separate" in text
    assert "advisory only -- no backend routing has been changed" not in text
    assert "only to a separated overall leader" in text


# ---------------------------------------------------------------- console routing


def test_session_scorecard_does_not_switch_the_draft_model(tmp_path, isolated_home):
    bench = write_bench(tmp_path / "bench", SESSION_RUNS)
    assert otc._protege_mentor_ranking(INSTALLED, bench_dir=str(bench)) == ([], set())
    otc._resolve_active_models(installed=INSTALLED, bench_dir=str(bench))
    assert otc.CODE_MODEL == "qwen2.5-coder:7b"  # the role default, not qwen3:8b
    assert otc.MODEL_ROUTING["code"] == ("qwen2.5-coder:7b", "evidence router")
    ranked = evidence_router.rank_models("code", installed=INSTALLED, is_edge_low_ram=False,
                                         bench_dir=str(bench), living_home=isolated_home / "none")
    assert not any(c.demoted for c in ranked)
    assert all(c.bench_bonus == 0 for c in ranked)


def test_separated_leader_becomes_the_default_and_says_why(tmp_path, isolated_home):
    bench = write_bench(tmp_path / "bench", [
        ("qwen3:8b", rows("backlog", 15, 18)),
        ("gemma3:4b", rows("backlog", 1, 21)),
    ])
    ranked, demoted = otc._protege_mentor_ranking(INSTALLED, bench_dir=str(bench))
    assert ranked == ["qwen3:8b"] and demoted == {"gemma3:4b"}
    otc._resolve_active_models(installed=INSTALLED, bench_dir=str(bench))
    assert otc.CODE_MODEL == "qwen3:8b"
    assert otc.MODEL_ROUTING["code"] == ("qwen3:8b", "separated bench leader")
    code = evidence_router.rank_models("code", installed=INSTALLED, task_text="fix the duplicate backlog story",
                                       is_edge_low_ram=False, bench_dir=str(bench),
                                       living_home=isolated_home / "none")
    assert code[0].model == "qwen3:8b" and code[-1].model == "gemma3:4b" and code[-1].demoted
    # the per-task bonus reads the scorecard's `tasks` (it read a key that never existed before)
    assert "task[backlog] separated leader (+0.12)" in code[0].reasons


def test_pinned_models_are_reported_as_pinned(tmp_path, isolated_home, monkeypatch):
    monkeypatch.setenv("OSIRIS_CODE_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setattr(otc, "CODE_MODEL", "qwen2.5-coder:7b")
    bench = write_bench(tmp_path / "bench", [("qwen3:8b", rows("backlog", 15, 18)),
                                             ("gemma3:4b", rows("backlog", 1, 21))])
    otc._resolve_active_models(installed=INSTALLED, bench_dir=str(bench))
    assert otc.MODEL_ROUTING["code"] == ("qwen2.5-coder:7b", "pinned by OSIRIS_CODE_MODEL")
    assert otc.MODEL_ROUTING["chat"] == ("qwen3:8b", "separated bench leader")


def test_models_view_shows_what_is_in_use_and_the_bench_verdict(tmp_path, isolated_home, monkeypatch):
    bench = write_bench(tmp_path / "bench", SESSION_RUNS)
    monkeypatch.setitem(otc.MODEL_ROUTING, "code", ("qwen2.5-coder:7b", "evidence router"))
    text = evidence_router.format_routing_overview(installed=INSTALLED, bench_dir=str(bench),
                                                   osiris_home=isolated_home / ".osiris")
    assert "in use now: drafts/code  -> qwen2.5-coder:7b (evidence router)" in text
    assert "bench evidence: no leader -- evidence does not separate" in text
    assert "[DEMOTED]" not in text


def test_critic_is_never_the_proposer_however_strong_its_evidence(tmp_path, isolated_home):
    bench = write_bench(tmp_path / "bench", [("qwen3:8b", rows("backlog", 18, 18)),
                                             ("gemma3:4b", rows("backlog", 0, 18))])
    pick = evidence_router.select_for_role("critic", installed=INSTALLED, avoid_model="qwen3:8b",
                                           bench_dir=str(bench), osiris_home=isolated_home / ".osiris")
    assert pick is not None and pick.family != "qwen3"


# ---------------------------------------------------------------- calibration


def test_one_outcome_class_at_its_extreme_is_uninformative():
    nothing = calibration.compute_calibration([(0, 0)] * 5)
    assert calibration.is_uninformative(nothing)
    assert "no attempt passed and none claimed to" in calibration._uninformative_note(nothing)
    assert not calibration.is_uninformative(calibration.compute_calibration([(1, 0)] * 5))  # overconfident
    assert not calibration.is_uninformative(calibration.compute_calibration([(1, 1), (0, 0)]))  # discriminates
    assert calibration.is_uninformative(calibration.compute_calibration([]))


def test_uninformative_calibration_earns_no_routing_bonus(tmp_path, isolated_home, monkeypatch):
    monkeypatch.setattr(evidence_router, "_load_calibration_by_model",
                        lambda osiris_home=None: {"ollama/qwen3:8b": (12, 0.0, 0.0, False)})
    ranked = evidence_router.rank_models("code", installed=["qwen3:8b"], is_edge_low_ram=False,
                                         bench_dir=str(tmp_path / "none"), living_home=tmp_path / "none")
    assert ranked[0].calibration_adj == 0
    assert "calibration uninformative (one outcome class, no adjustment)" in ranked[0].reasons


# ---------------------------------------------------------------- /check and /pr from anywhere


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    return path


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    pkg = _git_repo(ws / "osiris-cli-worktree")  # a checkout need not be named osiris-cli
    _git_repo(ws / "dnalang-core")
    results = ws / "organism_sim" / "results"
    results.mkdir(parents=True)
    (results / "m1_eval_seeds0-4.json").write_text(json.dumps({"verdict": {"outcome": "FAIL"}}),
                                                   encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "oh"))
    monkeypatch.setattr(probes_mod, "package_repo_root", lambda: pkg)
    return ws, pkg


def test_check_git_and_evidence_find_the_repos_from_any_directory(tmp_path, workspace):
    ws, pkg = workspace
    p = probes_mod.Probes(str(tmp_path / "living"), base=str(tmp_path / "home"))
    git_out = p.git()["out"]
    assert f"osiris-cli (" in git_out and f"at {pkg}" in git_out
    assert f"dnalang-core (" in git_out and "init" in git_out
    ev = p.evidence("")["out"]
    assert "organism_sim/results/m1_eval_seeds0-4.json" in ev and "verdict: FAIL" in ev
    assert probes_mod.resolve_sibling_repo("dnalang-core", workspace_root=tmp_path / "elsewhere",
                                           home=tmp_path / "home") == (ws / "dnalang-core").resolve()


def test_check_git_says_where_it_looked_when_nothing_is_there(tmp_path, monkeypatch):
    monkeypatch.setattr(probes_mod, "package_repo_root", lambda: None)
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "oh"))
    out = probes_mod.Probes(str(tmp_path / "living"), base=str(tmp_path / "home")).git()["out"]
    assert out.startswith("(no repos found under ") and "$OSIRIS_HOME/src" in out


class FakeBridge:
    made = []

    def __init__(self, gh_binary=None, *, cwd=None, repo=None):
        FakeBridge.made.append({"cwd": cwd, "repo": repo})

    def list_prs(self, limit=10):
        return {"status": "SUCCESS", "prs": [{"number": 7, "title": "t", "headRefName": "b"}]}


def test_pr_list_outside_a_checkout_uses_the_osiris_cli_checkout_and_says_so(workspace, monkeypatch, capsys):
    _ws, pkg = workspace
    FakeBridge.made.clear()
    monkeypatch.setattr(github_bridge, "GitHubBridge", FakeBridge)
    osiris_repl.execute_pr(["list"])
    out = capsys.readouterr().out
    assert FakeBridge.made == [{"cwd": str(pkg), "repo": None}]
    assert f"not inside a git checkout -- showing the osiris-cli checkout at {pkg}" in out
    assert "#7" in out
    osiris_repl.execute_pr(["list", "-R", "quantum-osiris/dnalang-core"])
    assert FakeBridge.made[-1] == {"cwd": None, "repo": "quantum-osiris/dnalang-core"}


def test_bridge_passes_cwd_and_repo_to_gh_and_rejects_flag_shaped_repos(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, cwd=kw.get("cwd"))
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    monkeypatch.setattr(github_bridge.subprocess, "run", fake_run)
    bridge = github_bridge.GitHubBridge(gh_binary="gh", cwd="/some/checkout", repo="owner/name")
    assert bridge.list_prs()["status"] == "SUCCESS"
    assert seen["cwd"] == "/some/checkout" and seen["argv"][1:5] == ["pr", "list", "-R", "owner/name"]
    for bad in ("--web", "owner", "a/b/c", "../x"):
        with pytest.raises(ValueError):
            github_bridge.GitHubBridge(gh_binary="gh", repo=bad)


# ---------------------------------------------------------------- next best action wording


def test_workstation_is_not_called_a_phone_and_measures_models_in_use_first(monkeypatch):
    monkeypatch.setattr(otc, "_on_phone", lambda: False)
    monkeypatch.setattr(otc, "CODE_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setattr(otc, "CHAT_MODEL", "qwen3:8b")
    order = otc._mentor_round_order()
    assert order[:2] == ("qwen2.5-coder:7b", "qwen3:8b")
    assert order[-3:] == ("gemma3:1b", "gemma-3-270m", "llama3.2:1b")
    assert otc._where() == "on this machine"
    monkeypatch.setattr(otc, "_on_phone", lambda: True)
    assert otc._mentor_round_order() == otc.BENCH_LOCAL_MENTORS and otc._where() == "on a phone"
    assert otc.estimate_param_b("gemma-3-270m") == pytest.approx(0.27)


def test_next_round_finishes_the_drafting_model_before_gemma3_1b(tmp_path, monkeypatch):
    bench = write_bench(tmp_path / "bench", [("qwen2.5-coder:7b", rows("gaps", 0, 3))], artifacts=False)
    real_load = protege.load_ledger
    monkeypatch.setattr(protege, "load_ledger", lambda bench_dir=None: real_load(str(bench)))
    monkeypatch.setattr(otc, "_ollama_models", lambda: {"qwen2.5-coder:7b", "gemma3:1b"})
    monkeypatch.setattr(otc.genome_ledger, "ledger_src_problem", lambda: None)
    monkeypatch.setattr(otc, "_on_phone", lambda: False)
    monkeypatch.setattr(otc, "CODE_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setattr(otc, "CHAT_MODEL", "qwen2.5-coder:7b")
    nb = otc._next_mentor_round(protege)
    assert nb["label"] == "Benchmark qwen2.5-coder:7b on all 9 tasks"
    assert "on this machine" in nb["will"] and "phone" not in nb["will"]


# ---------------------------------------------------------------- pasted skills and the voice


def test_pasted_skill_md_gets_the_governed_install_path():
    hint = living.pasted_skill_hint("---\nname: osiris-tactical-retrofit\ndescription: Use when x.\n"
                                    "allowed-tools: Bash\n---\n# Body\n")
    assert "SKILL.md for 'osiris-tactical-retrofit'. Pasting does not install it." in hint
    assert "python -m osiris_cli.skill_normalizer <dir>/osiris-tactical-retrofit ./.agents/skills --dry-run" in hint
    assert "allowed-tools" in hint and "--carry-security-metadata" in hint
    assert living.pasted_skill_hint("# a plain document\n") == ""
    assert living.pasted_skill_hint("---\ntitle: notes\n---\nbody\n") == ""


def test_skills_audit_points_non_universal_skills_at_the_normalizer(tmp_path):
    skill = tmp_path / "ws" / ".agents" / "skills" / "vercel-thing"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: vercel-thing\ndescription: Use when deploying.\n"
                                    "license: MIT\n---\n# Body\n", encoding="utf-8")
    out = tui_inline.execute_skills_command("audit", workspace_root=tmp_path / "ws",
                                            home_dir=tmp_path / "home", width=200, out=lambda s: None)
    assert "NON_UNIVERSAL_KEYS" in out
    assert "python -m osiris_cli.skill_normalizer <skill-dir> ./.agents/skills --dry-run" in out


def test_core_still_speaks_is_a_gate_misstatement_while_the_gate_is_closed():
    gate = {"open": False, "core_bpb": 3.4, "n": 13}
    said = operation_states.gate_misstatements("However, my core still speaks on its own at <= 2", gate)
    assert said and said[0].startswith("SYS-026 is CLOSED")
    for fine in ("The core answers only after earning it", "my core is not speaking on its own yet"):
        assert operation_states.gate_misstatements(fine, gate) == []
    assert operation_states.gate_misstatements("my core still speaks", {"open": True}) == []
