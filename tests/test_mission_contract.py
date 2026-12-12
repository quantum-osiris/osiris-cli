"""ACT-07 web contract: stage-only actions, receipt binding, tenant isolation, offline states."""

import ast
import json
import os

import pytest

from osiris_cli.orchestration import mission_contract as mc

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VECTORS = os.path.join(BIN, "tests", "fixtures", "web_mission", "stage_only_vectors.json")


def load():
    with open(VECTORS, encoding="utf-8") as handle:
        return json.load(handle)


def test_the_fixture_matches_the_stage_only_contract():
    data = load()
    assert data["schema"] == "osiris.mission-action-vectors/v1"
    assert data["contract"] == mc.SCHEMA
    for action in data["actions"]:
        assert action["stage_only"] is True
        assert action["type"] in mc.ACTIONS


def test_a_project_creation_is_staged_offline():
    result = mc.validate_action({"type": "project.create"}, tenant_id="tenant-alpha", offline=True)
    assert result["decision"] == "STAGED" and result["executes"] is False


def test_a_receipt_bound_action_needs_a_known_receipt():
    result = mc.validate_action({"type": "research.verify"}, tenant_id="tenant-alpha")
    assert result["decision"] == "STAGE_ONLY_UNVERIFIED" and result["executes"] is False
    result = mc.validate_action({"type": "research.verify"}, tenant_id="tenant-alpha", receipt_known=True)
    assert result["decision"] == "OFFLINE_UNAVAILABLE"
    result = mc.validate_action({"type": "research.verify"}, tenant_id="tenant-alpha",
                                receipt_known=True, offline=False)
    assert result["decision"] == "STAGED"


def test_a_missing_tenant_is_refused():
    result = mc.validate_action({"type": "project.create"}, tenant_id="  ")
    assert result["decision"] == "TENANT_REQUIRED" and result["executes"] is False


def test_dispatch_is_operator_only_and_never_executes():
    result = mc.validate_action({"type": "dispatch.execute"}, tenant_id="tenant-alpha",
                                receipt_known=True, offline=False)
    assert result["decision"] == "OPERATOR_ONLY" and result["executes"] is False


def test_an_unknown_action_is_not_guessed():
    result = mc.validate_action({"type": "quantum.launch"}, tenant_id="tenant-alpha")
    assert result["decision"] == "UNKNOWN_ACTION" and result["executes"] is False


def test_a_non_stage_only_spec_is_refused_at_construction():
    with pytest.raises(mc.MissionContractError) as exc:
        mc.ActionSpec("project.create", stage_only=False, requires_receipt=False, allowed_offline=True)
    assert exc.value.code == "NOT_STAGE_ONLY"


def test_the_module_is_offline_only():
    path = os.path.join(BIN, "osiris_cli", "orchestration", "mission_contract.py")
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
