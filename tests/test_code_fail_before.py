"""Fail before, pass after: the --accept command must fail on the base tree and pass after the change.

The model is always scripted; nothing reaches Ollama. Acceptance commands are real subprocesses
(sys.executable) run in a temporary git repository.
"""

import json
import subprocess
import sys

import pytest

from osiris_cli import code_agent
from osiris_cli.code_runs import RunStore
from osiris_cli.code_task import NO_FAIL_BEFORE, main as task_main, resume, run_task
from osiris_cli.trio_authz import Receipts

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TEST = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
ACCEPT = f"{sys.executable} -m pytest -q -p no:cacheprovider test_calc.py"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "calc.py").write_text(BUGGY)
    (root / "test_calc.py").write_text(TEST)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    monkeypatch.delenv("OSIRIS_TEXT_TOOL_CALLS", raising=False)
    from osiris_cli.pqc_enclave import setup_local_keys
    setup_local_keys(str(tmp_path / "runs" / "_enclave"), confirm=lambda prompt: True)
    return root


@pytest.fixture
def store(repo):
    return RunStore(str(repo.parent / "runs"))


def call(name, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


class Chat:
    """A scripted model that counts how often it was asked."""

    def __init__(self, *steps):
        self.script = list(steps) + [{"content": "done"}]
        self.calls = 0

    def __call__(self, messages, tools, model):
        self.calls += 1
        return self.script.pop(0) if self.script else {"content": "done"}


def go(repo, store, chat, **kw):
    kw.setdefault("accept", ACCEPT)
    kw.setdefault("receipts", str(repo.parent / "receipts.jsonl"))
    kw.setdefault("confirm", lambda prompt: False)
    return run_task("fix add", root=str(repo), chat=chat, out=lambda s: None, store=store, **kw)


def receipts(repo):
    p = repo.parent / "receipts.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def events(summary):
    return [h.get("event") or h.get("state") for h in summary["history"]]


# ── the happy path records both results ──────────────────────────────────────────

def test_fails_before_and_passes_after_and_both_are_recorded(repo, store):
    s = go(repo, store, Chat(call("write_file", path="calc.py", content=FIXED)), approve_writes=True)
    assert s["disposition"] == "VERIFIED", s["verification"]

    b = s["baseline"]
    assert b["decision"] == "FAILED" and b["exit_code"] not in (0, None) and b["reasons"] == []
    assert b["command"] == ACCEPT and "assert -1 == 5" in b["output_tail"]
    v = s["verification"]
    assert v["exit_code"] == 0
    assert v["fail_before"] == {
        "command": ACCEPT, "decision": "FAILED", "exit_code": b["exit_code"],
        "output_sha256": b["output_sha256"], "receipt_hash": b["receipt_hash"],
    }
    # The baseline ran after the source snapshot and before the model.
    ev = events(s)
    assert ev.index("CONTEXT_READY") < ev.index("FAIL_BEFORE") < ev.index("RUNNING")

    rows = receipts(repo)
    assert [r["kind"] for r in rows] == ["code.agent.fail_before", "code.agent.run",
                                         "code.agent.apply_write", "code.agent.verify"]
    assert rows[0]["hash"] == b["receipt_hash"] and rows[0]["payload"]["decision"] == "FAILED"
    assert "output_tail" not in rows[0]["payload"]
    assert rows[-1]["payload"]["fail_before"]["receipt_hash"] == b["receipt_hash"]
    assert Receipts.verify(str(repo.parent / "receipts.jsonl"))

    # The signed approval grant binds the fail-before result.
    run = store.load(s["run_id"])
    assert run["approval_grant"]["operation_schema"]["fail_before"] == v["fail_before"]
    assert run["options"]["require_fail_before"] is True


# ── a baseline that does not fail stops the run before the model is called ──────

def test_acceptance_that_already_passes_blocks_before_the_model(repo, store):
    (repo / "calc.py").write_text(FIXED)
    chat = Chat(call("write_file", path="calc.py", content=FIXED))
    s = go(repo, store, chat, approve_writes=True)
    assert s["state"] == "BLOCKED" and s["disposition"] == "BLOCKED"
    assert chat.calls == 0
    assert s["baseline"]["decision"] == "PASSED" and s["baseline"]["exit_code"] == 0
    assert "already passes on the base tree" in s["verification"]["reasons"][0]
    assert "RUNNING" not in events(s) and s["applied"] == []
    assert [r["kind"] for r in receipts(repo)] == ["code.agent.fail_before"]


def test_baseline_timeout_is_inconclusive_and_blocks(repo, store):
    (repo / "slow.py").write_text("import time\ntime.sleep(30)\n")
    chat = Chat(call("write_file", path="calc.py", content=FIXED))
    s = go(repo, store, chat, approve_writes=True, accept=f"{sys.executable} slow.py", accept_timeout=1.0)
    assert s["state"] == "BLOCKED" and chat.calls == 0
    assert s["baseline"]["decision"] == "BLOCKED" and s["baseline"]["timed_out"] is True
    assert "timed out on the base tree" in s["verification"]["reasons"][0]
    assert (repo / "calc.py").read_text() == BUGGY


def test_refused_acceptance_command_blocks_at_baseline(repo, store):
    chat = Chat(call("write_file", path="calc.py", content=FIXED))
    s = go(repo, store, chat, approve_writes=True, accept="rm -rf .")
    assert s["state"] == "BLOCKED" and chat.calls == 0
    assert s["baseline"]["decision"] == "BLOCKED"
    assert any("refused" in r for r in s["verification"]["reasons"])
    assert (repo / "calc.py").exists()


# ── no --accept stays UNVERIFIED (exit 3) and runs no baseline ───────────────────

def test_no_accept_is_still_unverified_and_runs_no_baseline(repo, store):
    s = go(repo, store, Chat(call("write_file", path="calc.py", content=FIXED)), approve_writes=True, accept=None)
    assert s["disposition"] == "UNVERIFIED"
    assert s["baseline"] is None and "FAIL_BEFORE" not in events(s)
    assert "code.agent.fail_before" not in [r["kind"] for r in receipts(repo)]


def test_cli_exit_codes(repo, monkeypatch, capsys):
    asked = []
    monkeypatch.setattr(code_agent.CodeAgent, "_preflight_live_model",
                        lambda self: asked.append(1) or ("UNAVAILABLE", "DAEMON_UNAVAILABLE: x"))
    base = ["fix", "--root", str(repo), "--receipts", str(repo.parent / "c.jsonl"),
            "--runs-dir", str(repo.parent / "runs")]
    (repo / "calc.py").write_text(FIXED)
    assert task_main(base + ["--accept", ACCEPT]) == 1  # passes on base: BLOCKED
    assert json.loads(capsys.readouterr().out)["baseline"]["decision"] == "PASSED"
    assert asked == []  # the model was never asked for
    assert task_main(base) == 2  # no --accept: no baseline, the model step runs (and is unavailable)
    assert json.loads(capsys.readouterr().out)["baseline"] is None


# ── the recorded baseline cannot be forged or dropped on disk ────────────────────

def _signed_unapplied(repo, store, accept=ACCEPT):
    """A run paused at AWAITING_APPROVAL whose writes the operator has signed but not yet applied."""
    from osiris_cli import code_task
    from osiris_cli.pqc_enclave import PQCEnclaveGate
    s = go(repo, store, Chat(call("write_file", path="calc.py", content=FIXED)), approve_writes=True,
           accept=accept, stop_after="AWAITING_APPROVAL")
    assert s["state"] == "AWAITING_APPROVAL" and s["baseline"]["decision"] == "FAILED"
    run = store.load(s["run_id"])
    payload_sha, scope, schema, text = code_task.proposals_grant_spec(
        run["root"], run["proposals"], accept=run["accept"],
        fail_before=code_task.fail_before_binding(run["baseline"]))
    signer = PQCEnclaveGate.load_or_init_local(ENCLAVE(repo))
    run["approval_grant"] = signer.request_approved_grant(
        action="code.apply_writes", scope=scope, summary=text, payload_sha256=payload_sha,
        operation_schema=schema, confirm=lambda p: True, out=lambda m: None)
    store.save(run)
    return run


def ENCLAVE(repo):
    return str(repo.parent / "runs" / "_enclave")


def test_forged_baseline_after_signing_blocks_the_writes(repo, store):
    from osiris_cli import code_task
    from osiris_cli.pqc_enclave import GrantVerificationError
    run = _signed_unapplied(repo, store)
    run["baseline"]["exit_code"] = 7
    with pytest.raises(GrantVerificationError):
        code_task.apply_idempotent(run, store, enclave_dir=ENCLAVE(repo))
    assert (repo / "calc.py").read_text() == BUGGY


def test_forged_baseline_after_apply_blocks_before_acceptance_runs(repo, store):
    from osiris_cli import code_task
    marker = repo.parent / "ACCEPT_RAN"
    (repo / "check.py").write_text(
        f"import sys\nfrom calc import add\nopen({str(marker)!r}, 'a').write('x')\n"
        "sys.exit(0 if add(2, 3) == 5 else 1)\n"
    )
    run = _signed_unapplied(repo, store, accept=f"{sys.executable} check.py")
    assert marker.read_text() == "x"  # the baseline ran once
    code_task.apply_idempotent(run, store, enclave_dir=ENCLAVE(repo))
    store.transition(run, "VERIFYING", "applied")
    run = store.load(run["run_id"])
    run["baseline"]["output_sha256"] = "0" * 64
    store.save(run)
    r = resume(run["run_id"], store=store, out=lambda x: None)
    assert r["state"] == "BLOCKED"
    assert "acceptance grant verification failed" in r["verification"]["reasons"][0]
    assert marker.read_text() == "x"  # the acceptance command did not run again


def test_grant_without_fail_before_binding_is_refused_at_verification(repo, store):
    from osiris_cli import code_task
    from osiris_cli.pqc_enclave import PQCEnclaveGate
    s = go(repo, store, Chat(call("write_file", path="calc.py", content=FIXED)), approve_writes=True,
           stop_after="AWAITING_APPROVAL")
    run = store.load(s["run_id"])
    payload_sha, scope, schema, text = code_task.proposals_grant_spec(
        run["root"], run["proposals"], accept=run["accept"])  # an old-style grant: no fail_before
    signer = PQCEnclaveGate.load_or_init_local(ENCLAVE(repo))
    run["approval_grant"] = signer.request_approved_grant(
        action="code.apply_writes", scope=scope, summary=text, payload_sha256=payload_sha,
        operation_schema=schema, confirm=lambda p: True, out=lambda m: None)
    store.save(run)
    code_task.apply_idempotent(run, store, enclave_dir=ENCLAVE(repo))
    store.transition(run, "VERIFYING", "applied")
    r = resume(run["run_id"], store=store, out=lambda x: None)
    assert r["state"] == "BLOCKED"
    assert "does not bind the fail-before result" in r["verification"]["reasons"][0]


def test_dropped_baseline_blocks_verification(repo, store):
    s = go(repo, store, Chat(), require_change=False, stop_after="VERIFYING")
    assert s["state"] == "VERIFYING" and s["baseline"]["decision"] == "FAILED"
    run = store.load(s["run_id"])
    del run["baseline"]
    store.save(run)
    r = resume(s["run_id"], store=store, out=lambda x: None)
    assert r["state"] == "BLOCKED" and r["verification"]["reasons"] == [NO_FAIL_BEFORE]


def test_no_change_cannot_pass_after_a_failing_baseline(repo, store):
    s = go(repo, store, Chat(), require_change=False)
    assert s["baseline"]["decision"] == "FAILED"
    assert s["disposition"] == "FAILED" and any("exited" in r for r in s["verification"]["reasons"])


# ── the baseline leaves no bytecode behind that could stand in for the fix ───────

def test_baseline_bytecode_is_removed_but_existing_bytecode_is_kept(repo, store):
    cache = repo / "__pycache__"
    cache.mkdir()
    keep = cache / "keep.cpython-0.pyc"
    keep.write_bytes(b"x")
    s = go(repo, store, Chat(), require_change=False, stop_after="VERIFYING")
    assert s["baseline"]["decision"] == "FAILED" and s["baseline"]["bytecode_removed"] >= 1
    assert sorted(p.name for p in cache.iterdir()) == ["keep.cpython-0.pyc"]


def test_same_size_fix_in_the_same_second_still_verifies(repo, store):
    # BUGGY and FIXED have the same size; a stale .pyc from the baseline would make this FAIL.
    assert len(BUGGY) == len(FIXED)
    s = go(repo, store, Chat(call("write_file", path="calc.py", content=FIXED)), approve_writes=True)
    assert s["disposition"] == "VERIFIED", s["verification"]
