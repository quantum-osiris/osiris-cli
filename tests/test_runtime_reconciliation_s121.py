"""Offline verification suite for ACT-04 / GATE-RT-03 Runtime Namespace Reconciliation."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import osiris.runtime as legacy_rt
import osiris_cli.runtime as canonical_rt
from osiris.runtime.contracts import ActionClass, ExecutionMode, RuntimeCapability, TaskRequest
from osiris.runtime.isolation import IS_SANDBOX, RlimitSubprocessBackend
from osiris.runtime.persistence import SessionStore
from osiris.runtime.policy import RuntimePolicy
from osiris.runtime.worker import IsolationUnavailable, WorkerRequest


def test_import_resolution_and_non_pep420_explicit_packages() -> None:
    assert canonical_rt.__file__ is not None and canonical_rt.__file__.endswith("__init__.py")
    assert legacy_rt.__file__ is not None and legacy_rt.__file__.endswith("__init__.py")


_REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "probe_cwd",
    [
        "/tmp",
        str(_REPO_ROOT),
        str(_REPO_ROOT.parent / "quantum-ide"),
    ],
)
def test_fresh_interpreter_imports_from_multiple_cwds(probe_cwd: str) -> None:
    if not Path(probe_cwd).is_dir():
        pytest.skip(f"{probe_cwd} not present")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import osiris_cli, osiris_cli.runtime, osiris.runtime; "
            "assert hasattr(osiris_cli.runtime, 'Agent'); "
            "assert hasattr(osiris.runtime, 'SessionStore')",
        ],
        cwd=probe_cwd,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_session_store_uses_rfc8785_jsonl_hash_chain_not_sqlite(tmp_path: Path) -> None:
    ledger_path = tmp_path / "sessions.db"
    store = SessionStore(str(ledger_path))
    store.start_session("s-1", str(tmp_path))
    digest = store.put_artifact(b"dna::}{::lang", "text/plain")
    assert store.get_artifact(digest) == b"dna::}{::lang"
    store.record("r-1", "s-1", "audit", {"z": 1, "a": "ok"})
    store.checkpoint("c-1", "s-1", "5b20b122", "snap-0")
    store.close()

    jsonl_file = tmp_path / "sessions.jsonl"
    assert jsonl_file.is_file()
    assert not (tmp_path / "sessions.db").exists()
    lines = [ln for ln in jsonl_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 4
    assert '"a":"ok","z":1' in lines[2]


def test_structured_capability_policy_and_canonical_policy_binding(tmp_path: Path) -> None:
    bad_policy = tmp_path / "bad_policy.json"
    bad_policy.write_text('{"schema": "wrong"}', encoding="utf-8")
    with pytest.raises(canonical_rt.GovernancePolicyError):
        RuntimePolicy(policy_path=str(bad_policy))

    pol = RuntimePolicy()
    ext_req = TaskRequest(
        task_id="t-1",
        action=ActionClass.QUANTUM_SUBMIT,
        execution_mode=ExecutionMode.LOCAL_SANDBOX,
    )
    dec = pol.decide(ext_req)
    assert dec.decision == "deny" and dec.approval_required is True


def test_proot_unverified_isolation_refuses_untrusted_execution() -> None:
    assert IS_SANDBOX is False
    backend = RlimitSubprocessBackend(probe=lambda: False)
    assert backend.verified is False
    req = WorkerRequest(request_id="w-1", command="echo", arguments=("hi",))
    cap = RuntimeCapability(run_id="r-1", task_id="t-1", allowed_commands=("echo",), expires_at_utc=9999999999.0)
    with pytest.raises(IsolationUnavailable):
        backend(req, cap)


def test_runtime_and_acp_modules_contain_zero_shell_true_calls() -> None:
    roots = [
        Path(canonical_rt.__file__).resolve().parent,
        Path(canonical_rt.__file__).resolve().parent.parent / "acp",
        Path(legacy_rt.__file__).resolve().parent,
    ]
    offenders = []
    for root in roots:
        for py in root.rglob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            offenders.append(f"{py}:{node.lineno}")
    assert offenders == []
