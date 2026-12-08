"""Pillar 2: 7-field seam contracts (osiris_cli/architecture/seam_contracts.py). Offline, static."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from osiris_cli.architecture import seam_contracts as sc
from osiris_cli.architecture._shared import NODE_SPEC_KEYS, is_hex64, sha256_canonical

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_RUNTIME = ("FunctionMiddleware", "AgentMiddleware", "ChatMiddleware", "WorkflowBuilder", "ChatClient",
                    "ProviderChatClient", "FunctionTool", "GovernanceStack", "make_exec_tool")


def _contract(**override):
    values = {name: f"{name} text" for name in sc.SEAM_FIELDS}
    values.update(override)
    return sc.SeamContract7Field(**values)


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_seam_fields_are_exactly_the_dataclass_fields():
    assert sc.SEAM_FIELDS == ("input_schema", "output_schema", "authorization_context", "evidence_emitted",
                              "failure_behavior", "resource_budget", "trust_boundary_crossed")
    assert tuple(f.name for f in dataclasses.fields(sc.SeamContract7Field)) == sc.SEAM_FIELDS


def test_all_nine_runtime_symbols_are_covered_from_their_defining_module():
    assert sc.RUNTIME_SYMBOLS == EXPECTED_RUNTIME
    runtime = {s.symbol: s for s in sc.SEAMS if s.source_path.startswith("osiris_cli/runtime/")}
    assert set(EXPECTED_RUNTIME) <= set(runtime)
    for symbol in EXPECTED_RUNTIME:
        assert runtime[symbol].source_path != "osiris_cli/runtime/__init__.py"


def test_exec_kernel_spawn_seam_is_present_and_requires_shell_false():
    by_id = {s.seam_id: s for s in sc.SEAMS}
    run = by_id["exec_kernel.run"]
    assert run.kind == "exec" and run.symbol == "run" and run.shell_false_required is True
    assert by_id["runtime.make_exec_tool"].shell_false_required is True


def test_every_seam_has_seven_non_empty_fields_and_a_valid_kind():
    assert len({s.seam_id for s in sc.SEAMS}) == len(sc.SEAMS)
    for seam in sc.SEAMS:
        contract = seam.contract.to_dict()
        assert tuple(contract) == sc.SEAM_FIELDS, seam.seam_id
        assert all(isinstance(v, str) and v.strip() for v in contract.values()), seam.seam_id
        assert seam.kind in sc.SEAM_KINDS


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_empty_contract_field_is_rejected(bad):
    for name in sc.SEAM_FIELDS:
        with pytest.raises(ValueError):
            _contract(**{name: bad})


def test_seam_rejects_unknown_kind_and_absolute_paths():
    with pytest.raises(ValueError):
        sc.Seam("x", "L5", "bogus", "a.py", "f", "tests/t.py", _contract(), False)
    with pytest.raises(ValueError):
        sc.Seam("x", "L5", "exec", "/abs/a.py", "f", "tests/t.py", _contract(), False)
    with pytest.raises(dataclasses.FrozenInstanceError):
        sc.SEAMS[0].contract.input_schema = "changed"  # type: ignore[misc]


def test_contract_sha256_is_hex64_stable_and_content_bound():
    contract = sc.SEAMS[0].contract
    digest = contract.contract_sha256()
    assert is_hex64(digest)
    assert digest == contract.contract_sha256() == sha256_canonical(contract.to_dict())
    assert _contract().contract_sha256() == _contract().contract_sha256()
    assert _contract().contract_sha256() != _contract(resource_budget="other").contract_sha256()
    assert len({s.contract.contract_sha256() for s in sc.SEAMS}) == len(sc.SEAMS)


def test_every_source_and_test_path_exists_in_the_repo():
    for seam in sc.SEAMS:
        assert (REPO_ROOT / seam.source_path).is_file(), seam.source_path
        assert (REPO_ROOT / seam.test_path).is_file(), seam.test_path


def test_audit_of_the_real_repo_is_clean():
    assert sc.audit_seams(REPO_ROOT) == []


def test_real_exec_kernel_spawns_only_with_explicit_shell_false():
    sites = sc.exec_call_sites(REPO_ROOT)
    assert sites, "exec_kernel.py should contain the Popen call in run()"
    assert all(site["shell"] == "False" for site in sites)
    assert any(site["func"] == "subprocess.Popen" for site in sites)


def test_audit_detects_shell_true_in_a_synthetic_exec_kernel(tmp_path):
    _write(tmp_path, sc.EXEC_KERNEL_PATH,
           "import subprocess\n"
           "import os as o\n"
           "from subprocess import run as go\n"
           "def ok(argv):\n"
           "    return subprocess.Popen(argv, shell=False)\n"
           "def bad(cmd):\n"
           "    return subprocess.run(cmd, shell=True)\n"
           "def dyn(cmd, flag, **kw):\n"
           "    go(cmd, shell=flag)\n"
           "    subprocess.call(cmd, **kw)\n"
           "    o.system(cmd)\n"
           "    subprocess.check_output(cmd)\n")
    sites = sc.exec_call_sites(tmp_path)
    assert [(s["line"], s["func"], s["shell"]) for s in sites] == [
        (5, "subprocess.Popen", "False"),
        (7, "subprocess.run", "True"),
        (9, "subprocess.run", "dynamic"),
        (10, "subprocess.call", "dynamic"),
        (11, "os.system", "True"),
        (12, "subprocess.check_output", "default(False)"),
    ]
    problems = sc.audit_seams(tmp_path, seams=[])
    assert f"{sc.EXEC_KERNEL_PATH}:7: subprocess.run runs with shell=True" in problems
    assert any(p.startswith(f"{sc.EXEC_KERNEL_PATH}:9:") for p in problems)
    assert any(p.startswith(f"{sc.EXEC_KERNEL_PATH}:10:") for p in problems)
    assert any(p.startswith(f"{sc.EXEC_KERNEL_PATH}:11:") for p in problems)
    assert not any(p.startswith(f"{sc.EXEC_KERNEL_PATH}:5:") or p.startswith(f"{sc.EXEC_KERNEL_PATH}:12:")
                   for p in problems)


def test_audit_detects_missing_symbol_and_missing_test(tmp_path):
    _write(tmp_path, sc.EXEC_KERNEL_PATH,
           "import subprocess\n"
           "class ExecJournal:\n"
           "    def append(self, body):\n"
           "        return len(body)\n"
           "def run(argv):\n"
           "    return subprocess.Popen(argv, shell=False)\n")
    _write(tmp_path, "tests/test_k.py", "def test_x():\n    assert True\n")
    good = sc.Seam("k.run", "L5", "exec", sc.EXEC_KERNEL_PATH, "run", "tests/test_k.py", _contract(), True)
    dotted = sc.Seam("k.append", "L8", "exec", sc.EXEC_KERNEL_PATH, "ExecJournal.append", "tests/test_k.py",
                     _contract(), False)
    missing = sc.Seam("k.gone", "L5", "exec", sc.EXEC_KERNEL_PATH, "ExecJournal.gone", "tests/test_nope.py",
                      _contract(), False)
    assert sc.audit_seams(tmp_path, seams=[good, dotted]) == []
    problems = sc.audit_seams(tmp_path, seams=[good, missing])
    assert "k.gone: symbol 'ExecJournal.gone' is not defined in osiris_cli/exec_kernel.py" in problems
    assert "k.gone: test tests/test_nope.py does not exist" in problems


def test_seam_nodes_are_node_specs_with_contract_extras():
    nodes = sc.seam_nodes()
    assert len(nodes) == len(sc.SEAMS)
    assert len({n["node_id"] for n in nodes}) == len(nodes)
    for node, seam in zip(nodes, sc.SEAMS):
        assert all(key in node for key in NODE_SPEC_KEYS)
        assert node["node_id"] == "seam." + seam.seam_id
        assert node["layer"] == seam.layer and node["title"]
        assert node["source_path"] == seam.source_path and node["test_path"] == seam.test_path
        assert node["kind"] == seam.kind
        assert node["contract"] == seam.contract.to_dict()
        assert node["contract_sha256"] == seam.contract.contract_sha256()
        assert node["shell_false_required"] is seam.shell_false_required
    assert any(n["node_id"] == "seam.exec_kernel.run" for n in nodes)
