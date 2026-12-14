"""Role qualification v2: multi-task roles, deterministic graders, role isolation."""

import ast
import json

import pytest

from osiris_cli.orchestration import role_qualification as rq


def test_code_check_accepts_only_safe_functions():
    add = rq._code_check("add", 2, ast.Add, (2, 3, 5))
    assert add("def add(a, b):\n    return a + b\n")[0] is True
    assert add("def add(a, b):\n    return a - b\n")[0] is False
    assert add("import os\ndef add(a, b):\n    return a + b\n")[0] is False
    assert add("def add(a, b=1):\n    return a + b\n")[0] is False
    assert add("def add(a):\n    return a\n")[0] is False
    assert add("def add(a, b):\n    return __import__('os').system('x')\n")[0] is False
    multiply = rq._code_check("multiply", 2, ast.Mult, (3, 4, 12))
    assert multiply("def multiply(a, b):\n    return a * b\n")[0] is True


def test_deterministic_graders_are_exact():
    assert rq._label_check("INSPECT")('{"label": "INSPECT"}')[0] is True
    assert rq._label_check("INSPECT")('{"label": "MODIFY"}')[0] is False
    assert rq._letter_check("B")("B")[0] is True
    assert rq._letter_check("B")("A or B")[0] is False
    assert rq._number_check(r"\b410\b")("410")[0] is True
    assert rq._number_check(r"\b410\b")("409")[0] is False
    assert rq._docs_check(("args", "returns", "width"))("Args: width. Returns: area.")[0] is True


def _answer(task):
    task_id = task["id"]
    labels = {"intent-inspect": "INSPECT", "intent-modify": "MODIFY", "intent-verify": "VERIFY"}
    if task_id in labels:
        return json.dumps({"label": labels[task_id]})
    if task_id == "repo-empty":
        return "ZeroDivisionError: division by zero"
    if task_id == "repo-last":
        return "It never inspects the last element because the range stops early."
    if task_id.startswith("arch-"):
        return "B"
    if task_id == "code-add":
        return "def add(a, b):\n    return a + b"
    if task_id == "code-multiply":
        return "def multiply(a, b):\n    return a * b"
    if task_id == "review-last":
        return "The loop skips the last element (off-by-one)."
    if task_id == "review-mutable":
        return "The mutable default list is shared across calls."
    if task_id == "math-order":
        return "410"
    if task_id == "math-arith":
        return "61"
    if task_id == "math-speed":
        return "80"
    if task_id == "sci-range":
        return "35.3"
    if task_id == "sci-energy":
        return "9"
    if task_id == "docs-area":
        return "Args: width, height. Returns: area."
    if task_id == "docs-clamp":
        return "Args: value, low, high. Returns: the clamped value."
    raise AssertionError(task_id)


def test_qualification_records_multi_task_roles_and_validity(monkeypatch):
    by_prompt = {task["prompt"]: task for tasks in rq.ROLE_TASKS.values() for task in tasks}

    def fake_generate(host, model, prompt, *, timeout, json_mode=False, num_predict=160, digest=""):
        task = by_prompt[prompt]
        return {"answer": _answer(task), "latency_ms": 7, "load_duration_ns": 0,
                "prompt_eval_count": 5, "eval_count": 10, "eval_duration_ns": 1,
                "tokens_per_s": 10}

    monkeypatch.setattr(rq, "_generate", fake_generate)
    monkeypatch.setattr(rq, "_memory", lambda host, model: {"size_bytes": 100, "size_vram_bytes": 0})
    result = rq.qualify("llama3.2:3b", node="node-beta", digest="a" * 64)
    assert result["schema"] == rq.SCHEMA
    assert result["qualified"] is True
    assert result["passed_roles"] == list(rq.ROLES)
    assert result["model_config"]["temperature"] == 0.0
    assert len(result["evaluation_manifest_sha256"]) == 64
    assert len(result["evidence_sha256"]) == 64
    for role in result["roles"]:
        assert role["total_tasks"] >= 2
        assert role["passed_tasks"] == role["total_tasks"]
        assert role["failure_rate"] == 0.0
        assert role["valid_until_epoch_s"] > result["observed_epoch_s"]

    # A failed math task must not invalidate documentation or the other passed roles.
    failed_math = dict(rq.ROLE_TASKS["math"][0], check=lambda a: (False, a))
    rq.ROLE_TASKS["math"][0] = failed_math
    by_prompt[failed_math["prompt"]] = failed_math
    result = rq.qualify("llama3.2:3b", roles=("math", "docs"), node="node-beta")
    assert result["passed_roles"] == ["docs"]
    assert result["failed_roles"] == ["math"]
    math = [row for row in result["roles"] if row["role"] == "math"][0]
    assert math["passed"] is False and math["passed_tasks"] == math["total_tasks"] - 1
    assert math["failure_rate"] > 0


def test_provider_failure_is_recorded_not_raised(monkeypatch):
    def fail(*_args, **_kwargs):
        raise rq.QualificationError("connection refused")

    monkeypatch.setattr(rq, "_generate", fail)
    monkeypatch.setattr(rq, "_memory", lambda host, model: {"size_bytes": 0, "size_vram_bytes": 0})
    result = rq.qualify("missing:1b", roles=("math",), node="node-alpha")
    assert result["qualified"] is False
    assert result["roles"][0]["passed"] is False
    assert result["roles"][0]["failure_rate"] == 1.0
    assert "connection refused" in result["roles"][0]["tasks"][0]["detail"]


def test_unknown_roles_are_refused():
    with pytest.raises(rq.QualificationError):
        rq.qualify("llama3.2:3b", roles=("not-a-role",))
