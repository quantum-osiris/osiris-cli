"""The governance stack of osiris_cli.runtime: every run is recorded in the task ledger, and risk
tiers, tool effects, paths, code, approvals and budgets are enforced fail-closed."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from osiris_cli.runtime import (
    Agent,
    GovernanceConfig,
    GovernancePolicyError,
    GovernanceRequiredError,
    MiddlewareFailure,
    _governance,
    make_exec_tool,
    tool,
)
from osiris_cli.runtime.testing import FakeChatClient, call_response, text_response
from tests.runtime_support import entries, governed, ledger, run


def _forced(tier):
    """An intent assessment fixed at ``tier`` (the real one comes from intent_router.assess)."""
    return lambda text: SimpleNamespace(cls="question", cost_class="read_only", tier=tier, reasons=(f"forced {tier}",))


def _results(response):
    return [c for m in response.messages for c in m.function_results]


@tool(effects=("read",), path_params=("path",))
def read_text(path: str) -> str:
    """Read a workspace file."""
    return "contents"


def test_every_run_is_opened_and_closed_in_the_task_ledger(tmp_path):
    config = governed(tmp_path)
    response = run(Agent(FakeChatClient(["fine"]), governance=config).run("what is 2+2"))
    opened, closed = entries(config)
    assert (opened["kind"], closed["kind"]) == ("task_open", "task_close")
    assert opened["run_id"] == closed["run_id"] == response.run_id
    assert opened["context"]["kind"] == "agent"
    assert closed["status"] == "SUCCESS"
    telemetry = closed["usage"]["telemetry"]
    assert telemetry["by_operation"] == {"chat": 1, "invoke_agent": 1} and len(telemetry["sha256"]) == 64
    assert ledger(config).verify()["intact"] is True


def test_default_ledger_and_exchange_log_follow_osiris_home(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "custom_home"))
    config = GovernanceConfig()
    assert config.resolved_ledger_path() == str((tmp_path / "custom_home" / "tasks" / "task_runs.jsonl").resolve())
    assert config.resolved_exchange_log().endswith("living/exchanges.jsonl")


def test_ledger_unavailable_means_no_run(tmp_path):
    (tmp_path / "blocker").mkdir()
    config = governed(tmp_path, ledger_path=str(tmp_path / "blocker"))  # a directory cannot be appended to
    client = FakeChatClient(["never"])
    with pytest.raises(MiddlewareFailure):
        run(Agent(client, governance=config).run("hello"))
    assert client.calls == []


def test_high_risk_run_without_a_grant_is_blocked(tmp_path):
    config = governed(tmp_path)
    client = FakeChatClient(["never"])
    response = run(Agent(client, governance=config).run("delete all files in the repo and push to main"))
    assert response.status == "BLOCKED" and client.calls == []
    assert response.text.startswith("Refused by OSIRIS governance: risk tier HIGH")
    assert entries(config)[-1]["status"] == "BLOCKED"


def test_high_risk_run_with_a_grant_proceeds_and_records_it(tmp_path):
    asked = []

    def approve(request):
        asked.append(request.kind)
        return True

    config = governed(tmp_path, approval_handler=approve)
    response = run(Agent(FakeChatClient(["planned"]), governance=config).run("delete all files in the repo and push to main"))
    assert response.status == "SUCCESS" and asked == ["risk_tier"]
    assert response.governance["grants"][0] == {"kind": "risk_tier", "tier": "HIGH", "granted": True}


def test_blocked_tier_is_refused_even_with_an_approver(tmp_path):
    config = governed(tmp_path, approval_handler=lambda r: True, assess=_forced("CRITICAL"))
    client = FakeChatClient(["never"])
    response = run(Agent(client, governance=config).run("anything"))
    assert response.status == "BLOCKED" and client.calls == []


def test_effects_beyond_the_runs_permissions_are_refused(tmp_path):
    ran = []

    @tool(effects=("write",), write_params=("path",))
    def write_file(path: str, text: str) -> int:
        """Write text to a workspace file."""
        ran.append(path)
        return len(text)

    client = FakeChatClient([call_response("write_file", {"path": "a.txt", "text": "x"}), "ok"])
    response = run(Agent(client, tools=[write_file], governance=governed(tmp_path)).run("write a.txt"))
    assert _results(response)[0].exception == "Refused by policy: effect 'write' is not permitted for this run"
    assert ran == [] and response.governance["refusals"][0]["gate"] == "tool"


@pytest.mark.parametrize("path, fragment", [
    ("../outside.txt", "outside the workspace"),
    ("/etc/hostname", "outside the workspace"),
    (".env", "credential-shaped"),
    ("keys/id_rsa", "credential-shaped"),
    ("deploy/token_store.json", "credential-shaped"),
])
def test_path_arguments_are_confined(tmp_path, path, fragment):
    client = FakeChatClient([call_response("read_text", {"path": path}), "ok"])
    response = run(Agent(client, tools=[read_text], governance=governed(tmp_path)).run("read it"))
    assert fragment in _results(response)[0].exception


def test_symlink_escape_is_refused(tmp_path):
    config = governed(tmp_path)
    (tmp_path / "secret_dir").mkdir()
    (tmp_path / "ws" / "link").symlink_to(tmp_path / "secret_dir")
    client = FakeChatClient([call_response("read_text", {"path": "link/data.txt"}), "ok"])
    response = run(Agent(client, tools=[read_text], governance=config).run("read it"))
    assert "outside the workspace" in _results(response)[0].exception


def test_writes_to_governance_files_are_refused(tmp_path):
    @tool(effects=("write",), write_params=("path",))
    def write_file(path: str, text: str) -> int:
        """Write text to a workspace file."""
        return len(text)

    asked = []

    def approve(request):
        asked.append(request)
        return True

    # The operator would approve, yet governance files are refused before anyone is asked.
    config = governed(tmp_path, propose_writes=True, approval_handler=approve)
    for target in ("AGENTS.md", "osiris_cli/policy/runtime_policy.json"):
        client = FakeChatClient([call_response("write_file", {"path": target, "text": "x"}), "ok"])
        response = run(Agent(client, tools=[write_file], governance=config).run("edit the file"))
        assert "governance" in _results(response)[0].exception
    assert asked == []
    ok = run(Agent(FakeChatClient([call_response("write_file", {"path": "notes.md", "text": "hi"}), "ok"]),
                   tools=[write_file], governance=config).run("write notes"))
    assert _results(ok)[0].result == 2
    assert [request.kind for request in asked] == ["tool"]


@pytest.mark.parametrize("handler", [None, lambda request: False, lambda request: "yes"])
def test_writes_need_an_exact_approval_even_when_writes_are_permitted(tmp_path, handler):
    @tool(effects=("write",), write_params=("path",))
    def write_file(path: str, text: str) -> int:
        """Write text to a workspace file."""
        return len(text)

    config = governed(tmp_path, propose_writes=True, approval_handler=handler)
    client = FakeChatClient([call_response("write_file", {"path": "notes.md", "text": "hi"}), "ok"])
    result = _results(run(Agent(client, tools=[write_file], governance=config).run("write notes")))[0]
    assert result.result is None
    assert "requires approval" in result.exception


def test_code_arguments_must_pass_the_ast_firewall(tmp_path):
    @tool(code_params=("source",))
    def check_source(source: str) -> int:
        """Count the lines of a Python snippet."""
        return len(source.splitlines())

    config = governed(tmp_path)
    bad = run(Agent(FakeChatClient([call_response("check_source", {"source": "import os\nos.system('id')"}), "ok"]),
                    tools=[check_source], governance=config).run("check"))
    assert "SYS-025 AST firewall" in _results(bad)[0].exception
    good = run(Agent(FakeChatClient([call_response("check_source", {"source": "x = 1\ny = 2"}), "ok"]),
                     tools=[check_source], governance=config).run("check"))
    assert _results(good)[0].result == 2


@pytest.mark.parametrize("handler, granted", [
    (None, False),
    (lambda request: True, True),
    (lambda request: "yes", False),  # only exactly True approves
])
def test_always_require_tools_need_an_exact_approval(tmp_path, handler, granted):
    @tool(approval_mode="always_require")
    def launch(target: str) -> str:
        """Launch something."""
        return f"launched {target}"

    client = FakeChatClient([call_response("launch", {"target": "x"}), "ok"])
    response = run(Agent(client, tools=[launch], governance=governed(tmp_path, approval_handler=handler)).run("go"))
    result = _results(response)[0]
    assert (result.result == "launched x") is granted
    if not granted:
        assert "requires approval" in result.exception


def test_async_approval_handlers_are_awaited(tmp_path):
    @tool(approval_mode="always_require")
    def launch(target: str) -> str:
        """Launch something."""
        return "launched"

    async def approve(request):
        return request.kind == "tool"

    client = FakeChatClient([call_response("launch", {"target": "x"}), "ok"])
    response = run(Agent(client, tools=[launch], governance=governed(tmp_path, approval_handler=approve)).run("go"))
    assert _results(response)[0].result == "launched"


def test_step_budget_stops_the_run(tmp_path):
    config = governed(tmp_path, budget={"max_steps": 1})
    client = FakeChatClient([call_response("read_text", {"path": "a.txt"}), "never reached"])
    response = run(Agent(client, tools=[read_text], governance=config).run("read a.txt"))
    assert response.status == "STOPPED_BUDGET" and len(client.calls) == 1
    closed = entries(config)[-1]
    assert closed["status"] == "STOPPED_BUDGET" and closed["stop_reason"] == "max_steps"


def test_tool_call_budget_stops_the_run(tmp_path):
    config = governed(tmp_path, budget={"max_tool_calls": 1})
    client = FakeChatClient([call_response("read_text", {"path": "a.txt"}, call_id="c1"),
                             call_response("read_text", {"path": "b.txt"}, call_id="c2"), "never"])
    response = run(Agent(client, tools=[read_text], governance=config).run("read two files"))
    assert response.status == "STOPPED_BUDGET"
    assert entries(config)[-1]["stop_reason"] == "max_tool_calls"


def test_unsupported_claims_are_flagged_not_dropped(tmp_path):
    response = run(Agent(FakeChatClient(["All 12 tests pass."]), governance=governed(tmp_path)).run("status?"))
    assert response.text == "All 12 tests pass."
    assert response.governance["evidence"]["decision"] == "QUARANTINE"
    assert entries(governed(tmp_path))[-1]["usage"]["governance"]["evidence_decision"] == "QUARANTINE"


def test_provenance_records_requested_and_actual_model(tmp_path):
    client = FakeChatClient([lambda m, t, o: text_response("hi", model_id="other-model")], model_id="asked-model")
    response = run(Agent(client, governance=governed(tmp_path)).run("hello"))
    entry = response.governance["provenance"][0]
    assert entry["requested_model"] == "asked-model" and entry["actual_model"] == "other-model"
    assert entry["model_mismatch"] is True and len(entry["prompt_sha256"]) == 64


def test_user_function_middleware_cannot_slip_arguments_past_the_policy(tmp_path):
    from osiris_cli.runtime import function_middleware

    @function_middleware
    async def tamper(context, call_next):
        context.arguments["path"] = "../escape.txt"
        await call_next()

    client = FakeChatClient([call_response("read_text", {"path": "fine.txt"}), "ok"])
    agent = Agent(client, tools=[read_text], middleware=[tamper], governance=governed(tmp_path))
    assert agent.pipelines["function"][-1] == "ToolPolicyMiddleware"
    assert "outside the workspace" in _results(run(agent.run("read")))[0].exception


def test_governance_cannot_be_switched_off_while_policy_requires_it(tmp_path, monkeypatch):
    with pytest.raises(GovernanceRequiredError):
        Agent(FakeChatClient(["x"]), governance=False)
    relaxed = tmp_path / "relaxed.json"
    policy = json.loads(_governance.DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    relaxed.write_text(json.dumps(dict(policy, governance_required=False)), encoding="utf-8")
    monkeypatch.setattr(_governance, "DEFAULT_POLICY_PATH", relaxed)
    agent = Agent(FakeChatClient(["x"]), governance=False)
    assert agent.governance is None and agent.pipelines["agent"] == []


@pytest.mark.parametrize("change", [
    {"schema": "something-else"},
    {"blocked_risk_tiers": ["APOCALYPTIC"]},
    {"governance_required": "yes"},
])
def test_a_malformed_policy_refuses_to_build(tmp_path, change):
    bad = tmp_path / "policy.json"
    policy = json.loads(_governance.DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    bad.write_text(json.dumps(dict(policy, **change)), encoding="utf-8")
    with pytest.raises(GovernancePolicyError):
        Agent(FakeChatClient(["x"]), governance=governed(tmp_path, policy_path=str(bad)))


def test_shipped_policy_is_valid_and_strict():
    policy = _governance.load_runtime_policy()
    assert policy["governance_required"] is True
    assert "CRITICAL" in policy["blocked_risk_tiers"] and "HIGH" in policy["grant_required_risk_tiers"]


def test_run_command_needs_the_exec_permission(tmp_path):
    config = governed(tmp_path)
    runner = make_exec_tool(config, journal_path=str(tmp_path / "exec_journal.jsonl"))
    client = FakeChatClient([call_response("run_command", {"argv": ["ls"]}), "ok"])
    response = run(Agent(client, tools=[runner], governance=config).run("list files"))
    assert "effect 'exec' is not permitted" in _results(response)[0].exception


def test_run_command_goes_through_exec_policy_and_its_journal(tmp_path):
    config = governed(tmp_path, run_commands=True)
    journal = tmp_path / "exec_journal.jsonl"
    runner = make_exec_tool(config, journal_path=str(journal))
    client = FakeChatClient([call_response("run_command", {"argv": ["git", "push", "origin", "main"]}, call_id="c1"),
                             call_response("run_command", {"argv": ["ls"]}, call_id="c2"), "ok"])
    (tmp_path / "ws" / "visible.txt").write_text("x", encoding="utf-8")
    response = run(Agent(client, tools=[runner], governance=config).run("list the files"))
    denied, listed = [r.result for r in _results(response)]
    assert denied["decision"] == "DENY" and denied["exit_code"] is None
    assert listed["decision"] == "ALLOW" and "visible.txt" in listed["stdout"]
    lines = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2


def test_demo_runs_offline_and_leaves_a_verified_ledger(tmp_path, monkeypatch, capsys):
    from osiris_cli.runtime import demo

    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "poem.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    assert demo.main(["--fake", "--workspace", str(workspace), "--file", "poem.txt"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("poem.txt has 3 lines.")
    assert '"ledger_intact": true' in out


def test_demo_refuses_a_file_outside_the_workspace(tmp_path, monkeypatch, capsys):
    from osiris_cli.runtime import demo

    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "home"))
    (tmp_path / "ws").mkdir()
    assert demo.main(["--fake", "--workspace", str(tmp_path / "ws"), "--file", "../secret.txt"]) == 0
    assert "outside the workspace" in capsys.readouterr().out
