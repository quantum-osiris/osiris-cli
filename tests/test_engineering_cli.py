"""The engineering groups are parsed by the existing CLI and stay read-only by default."""


from osiris_cli import engineering_cli, models_cli
from osiris_cli.task_graph import TaskGraphEngine


def test_parser_accepts_the_engineering_groups():
    parser = models_cli._parser()
    assert parser.parse_args(["nodes", "list"]).action == "list"
    assert parser.parse_args(["tasks", "verify", "graph-0123456789ab"]).graph_id == "graph-0123456789ab"
    assert parser.parse_args(["memory", "diff", "--left", "a", "--right", "b", "--out", "c"]).action == "diff"
    assert parser.parse_args(["engineering", "plan", "fix it"]).objective == "fix it"
    run = parser.parse_args(["engineering", "run", "fix it", "--target", "a.py",
                             "--test", "python -m pytest -q t.py", "--authorize", "op-1"])
    assert run.action == "run" and run.authorize == "op-1"
    assert parser.parse_args(["engineering", "status", "eng-0123456789ab"]).run_id == "eng-0123456789ab"
    assert parser.parse_args(["engineering", "verify", "eng-0123456789ab"]).action == "verify"
    assert parser.parse_args(["engineering", "cancel", "eng-0123456789ab"]).action == "cancel"
    assert parser.parse_args(["models", "qualify", "--model", "llama3.2:3b"]).action == "qualify"


def test_nodes_report_is_empty_and_non_failing_without_a_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    code, payload, text = engineering_cli.nodes_report()
    assert code == 0 and payload["nodes"] == []
    assert "no verified advertisements" in text


def test_engineering_plan_produces_a_bounded_proposal_without_a_graph(tmp_path):
    code, payload, text = engineering_cli.engineering_plan(
        "Fix the weighted_mean denominator in stats_math.py without changing the tests",
        workdir=str(tmp_path),
    )
    assert code == 0
    epic = payload["epic"]
    assert epic["schema"] == "osiris.engineering-intake/1"
    assert epic["stories"] and epic["plan_digest"].startswith("sha256:")
    assert "epic" in text and "plan_digest" in text
    assert not list(tmp_path.glob("graph-*.json"))


def test_tasks_report_lists_a_real_graph_and_verifies_its_chain(tmp_path, monkeypatch):
    graphs = tmp_path / "graphs"
    receipts = tmp_path / "receipts.jsonl"
    monkeypatch.setenv("OSIRIS_TASK_GRAPHS_DIR", str(graphs))
    monkeypatch.setenv("OSIRIS_TASK_RECEIPTS", str(receipts))
    engine = TaskGraphEngine(graphs_dir=graphs, receipts_path=receipts,
                             exec_journal_path=tmp_path / "exec.jsonl",
                             artifacts_dir=tmp_path / "artifacts",
                             default_workdir=str(tmp_path))
    created = engine.create_graph(objective="read-only probe", origin="human",
                                  nodes=[{"node_id": "n1", "kind": "run_command",
                                          "argv": ["git", "--version"],
                                          "acceptance_criteria": ["exit_code_zero"]}])
    code, payload, text = engineering_cli.tasks_report("list")
    assert code == 0 and payload["chain_valid"] is True
    assert payload["graphs"][0]["graph_id"] == created["graph"]["graph_id"]
    assert "chain_valid=True" in text
    code, payload, _ = engineering_cli.tasks_report("verify", created["graph"]["graph_id"])
    assert code == 0 and payload["nodes"][0]["node_id"] == "n1"


def test_receipts_and_leases_are_empty_but_valid(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_TASK_RECEIPTS", str(tmp_path / "task_receipts.jsonl"))
    code, payload, _ = engineering_cli.receipts_report()
    assert code == 0 and payload["chain_valid"] is True
    code, payload, text = engineering_cli.leases_report()
    assert code == 0 and payload["leases"] == [] and "no leases" in text


def test_memory_status_reports_only_existing_ledgers(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    (tmp_path / "living").mkdir()
    (tmp_path / "living" / "exchanges.jsonl").write_text('{"i":1}\n', encoding="utf-8")
    code, payload, text = engineering_cli.memory_status()
    assert code == 0 and len(payload["manifest_sha256"]) == 64
    assert "living/exchanges.jsonl" in text


def test_narrow_terminal_text_lines_stay_under_100_columns(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path))
    for _, _, text in (engineering_cli.nodes_report(), engineering_cli.leases_report(),
                       engineering_cli.memory_status()):
        for line in text.splitlines():
            assert len(line) <= 100, line
