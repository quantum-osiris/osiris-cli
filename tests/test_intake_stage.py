"""ACT-06: the Core renderer is stage-only. It never dispatches or writes."""

import ast
import os

import pytest

from osiris_cli.engineering_intake import compile_request
from osiris_cli.orchestration import intake_stage as stage

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQUEST = "Retrofit the osiris-cli runtime with typed engineering epics.\n"


def make_stage(tmp_path, **kw):
    epic = compile_request(REQUEST, workdir=str(tmp_path))
    return epic, stage.stage_epic(epic, **kw)


def test_the_stage_is_display_only(tmp_path):
    epic, record = make_stage(tmp_path)
    assert record["schema"] == stage.SCHEMA
    assert record["executes"] is False and record["execution"] == "NONE"
    assert record["dispatch"] == "none" and record["kernel_calls"] == 0
    assert record["cloud_allowed"] is False
    assert record["epic_id"] == epic.epic_id and record["plan_digest"] == epic.plan_digest
    assert record["stories"]


def test_authorization_is_a_display_state_not_an_authority(tmp_path):
    with pytest.raises(stage.StageError) as exc:
        make_stage(tmp_path, authorization="APPROVED")
    assert exc.value.code == "BAD_AUTHORIZATION"
    _, record = make_stage(tmp_path, authorization="GRANTED")
    assert record["authorization"] == "GRANTED" and record["executes"] is False


def test_the_next_action_is_a_fixed_proposal(tmp_path):
    _, record = make_stage(tmp_path)
    assert record["next_action"].startswith("AUTHORIZE story-02")
    assert "!" not in record["next_action"]
    assert "subprocess" not in record["next_action"]


def test_render_is_ascii_and_fits(tmp_path):
    _, record = make_stage(tmp_path)
    text = stage.render_stage(record, width=78)
    assert text.isascii()
    assert all(len(line) <= 78 for line in text.splitlines())
    assert "executes=no" in text and "dispatch=none" in text
    assert "AUTHORIZE" in text


def test_handle_repl_epic_does_not_write_or_execute(tmp_path):
    before = sorted(str(path) for path in tmp_path.rglob("*"))
    text = stage.handle_repl_epic(REQUEST, workdir=str(tmp_path))
    after = sorted(str(path) for path in tmp_path.rglob("*"))
    assert before == after
    assert "executes=no" in text and "STAGE" in text


def test_stage_digest_is_deterministic(tmp_path):
    _, first = make_stage(tmp_path)
    _, second = make_stage(tmp_path)
    assert first["stage_digest"] == second["stage_digest"]
    assert first["stage_digest"].startswith("sha256:")


def test_cli_renders_and_refuses_empty_input(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert stage.main(["--request", REQUEST]) == 0
    assert "executes=no" in capsys.readouterr().out
    assert stage.main(["--request", "  "]) == 2
    assert "REFUSED" in capsys.readouterr().err


def test_the_module_is_pure():
    path = os.path.join(BIN, "osiris_cli", "orchestration", "intake_stage.py")
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    banned = {"socket", "urllib", "http", "requests", "subprocess", "multiprocessing"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "eval", "exec"}
