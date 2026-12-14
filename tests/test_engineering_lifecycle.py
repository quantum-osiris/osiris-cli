"""Engineering run: baseline failure, model proposal IR, leased apply, test, evidence, verify."""

import hashlib
import json
import pathlib
import sys

import pytest

from osiris_cli import engineering_lifecycle as el


def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "bug.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (ws / "test_bug.py").write_text("from bug import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
                                    encoding="utf-8")
    return ws


def make_proposal(target: pathlib.Path, workspace: pathlib.Path, objective: str) -> str:
    ws = workspace.resolve()
    relative = target.relative_to(ws).as_posix()
    preimage = hashlib.sha256(target.read_bytes()).hexdigest()
    ir = {
        "schema": "osiris.engineering.proposal/v1",
        "objective": objective,
        "workspace": str(ws),
        "edits": [{"operation": "replace_exact", "path": relative,
                   "preimage_sha256": preimage,
                   "anchor": "    return a - b",
                   "replacement": "    return a + b"}],
        "verification": {"profile": "pytest-targeted"},
    }
    return json.dumps(ir)


@pytest.fixture
def fake_model(monkeypatch):
    monkeypatch.setattr(el, "_discover_model", lambda root=None, requested=None: {
        "model": "fake-model", "digest": "a" * 64,
        "qualification_evidence_sha256": "b" * 64, "node": "node-beta", "candidates": []})

    def fake_generate(model, objective, target, workspace, failure, timeout=300.0, focus=None):
        return {"content": make_proposal(target, pathlib.Path(workspace), objective),
                "prompt_sha256": "c" * 64, "admission": {}, "audit": {}}

    monkeypatch.setattr(el, "_generate_proposal", fake_generate)


def test_test_command_uses_the_running_interpreter():
    assert el._test_argv(["python3", "-m", "pytest", "-q"])[0] == sys.executable
    with pytest.raises(el.EngineeringRunError):
        el._test_argv(["python3", "-c", "print(1)", "&&", "rm", "-rf", "/"])


def test_run_applies_model_diff_and_records_evidence(tmp_path, monkeypatch, fake_model):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "home"))
    ws = workspace(tmp_path)
    result = el.run("fix add", workspace=str(ws), target="bug.py",
                    test=[sys.executable, "-m", "pytest", "-q", "test_bug.py"],
                    authorize="operator-test-001", timeout=60)
    assert result["state"] == "VERIFIED"
    assert result["attempts"][0]["result"] == "VERIFIED"
    assert result["test"]["baseline"]["exit_code"] != 0
    assert result["test"]["post"]["exit_code"] == 0
    assert (ws / "bug.py").read_text() == "def add(a, b):\n    return a + b\n"
    evidence = tmp_path / "home" / "engineering" / result["run_id"] / "evidence.json"
    assert evidence.is_file()
    status = el.status(result["run_id"])
    assert status["state"] == "VERIFIED"
    verified = el.verify(result["run_id"], timeout=60)
    assert verified["verified"] is True


def test_run_requires_authorization_and_confines_the_target(tmp_path, fake_model):
    ws = workspace(tmp_path)
    with pytest.raises(el.EngineeringRunError) as exc:
        el.run("fix", workspace=str(ws), target="bug.py",
               test=[sys.executable, "-m", "pytest", "-q", "test_bug.py"], authorize="")
    assert exc.value.code == "AUTHORIZATION_REQUIRED"
    with pytest.raises(el.EngineeringRunError) as exc:
        el.run("fix", workspace=str(ws), target="../escape.py",
               test=[sys.executable, "-m", "pytest", "-q", "test_bug.py"], authorize="x")
    assert exc.value.code in ("TARGET_ESCAPE", "BAD_TARGET")


def test_a_passing_baseline_is_refused(tmp_path, monkeypatch, fake_model):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws2"
    ws.mkdir()
    (ws / "ok.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (ws / "test_ok.py").write_text("from ok import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
                                    encoding="utf-8")
    result = el.run("no defect", workspace=str(ws), target="ok.py",
                    test=[sys.executable, "-m", "pytest", "-q", "test_ok.py"],
                    authorize="operator-test-002", timeout=60)
    assert result["state"] == "REFUSED"
    assert "already passes" in result["reason"]


def test_cancel_marks_the_run(tmp_path, monkeypatch, fake_model):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "home"))
    ws = workspace(tmp_path)
    result = el.run("fix add", workspace=str(ws), target="bug.py",
                    test=[sys.executable, "-m", "pytest", "-q", "test_bug.py"],
                    authorize="operator-test-003", timeout=60)
    cancelled = el.cancel(result["run_id"], reason="test")
    assert cancelled["state"] == "CANCELLED"
