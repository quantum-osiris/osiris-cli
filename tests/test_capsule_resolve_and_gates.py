"""Capsule CLI: path/digest resolution, friendly errors, and the IDE's swap/rzz/ccx gates."""
from __future__ import annotations

import json

import pytest

from osiris_cli.execution_capsule import (
    dispatch_capsule_cli,
    parse_openqasm3_subset,
    resolve_capsule_path,
    simulate_openqasm3_mulberry32,
)
from osiris_cli.osiris_repl import capsule_command_argv

DIGEST = "4aebd24e132b" + "0" * 52


def _write(d, name, sha=DIGEST):
    p = d / name
    p.write_text(json.dumps({"capsule_sha256": sha}), encoding="utf-8")
    return p


def test_existing_path_is_returned(tmp_path):
    p = _write(tmp_path, "c.json")
    assert resolve_capsule_path(str(p), search_dirs=[]) == p


def test_digest_resolves_ide_filename(tmp_path):
    p = _write(tmp_path, "osiris-capsule-4aebd24e132b.json")
    assert resolve_capsule_path(DIGEST, search_dirs=[tmp_path]) == p
    assert resolve_capsule_path(DIGEST[:12], search_dirs=[tmp_path]) == p


def test_digest_must_match_file_field(tmp_path):
    _write(tmp_path, "osiris-capsule-4aebd24e132b.json", sha="f" * 64)
    with pytest.raises(FileNotFoundError, match="digest"):
        resolve_capsule_path(DIGEST, search_dirs=[tmp_path])


def test_bare_name_and_browser_copy(tmp_path):
    p = _write(tmp_path, "osiris-capsule-abc (1).json")
    assert resolve_capsule_path("./osiris-capsule-abc.json", search_dirs=[tmp_path]) == p


def test_missing_file_is_a_message_not_a_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("osiris_cli.execution_capsule._capsule_search_dirs", lambda: [tmp_path])
    assert dispatch_capsule_cli(["run", "--capsule", "nope.json"]) == 2
    err = capsys.readouterr().err
    assert "could not find 'nope.json'" in err and "Traceback" not in err


def test_ccx_swap_rzz_parse_and_simulate():
    qasm = "OPENQASM 3.0;\nqubit[3] q;\nbit[3] c;\nx q[0];\nx q[1];\nccx q[0], q[1], q[2];\nswap q[0], q[2];\nrzz(0.5) q[0], q[1];\n"
    n, gates = parse_openqasm3_subset(qasm)
    assert n == 3 and len(gates) == 5
    _, counts = simulate_openqasm3_mulberry32(qasm, 64, 7)
    assert counts == {"111": 64}                    # rzz only adds a phase


def test_ccx_needs_distinct_qubits():
    with pytest.raises(ValueError, match="distinct"):
        parse_openqasm3_subset("OPENQASM 3.0;\nqubit[3] q;\nccx q[0], q[0], q[2];\n")


def test_toffoli_only_fires_on_both_controls():
    qasm = "OPENQASM 3.0;\nqubit[3] q;\nx q[0];\nccx q[0], q[1], q[2];\n"
    assert simulate_openqasm3_mulberry32(qasm, 16, 1)[1] == {"001": 16}


@pytest.mark.parametrize("line,expected", [
    ("osiris run --capsule ./x.json", ["run", "--capsule", "./x.json"]),
    ("run --capsule x.json", ["run", "--capsule", "x.json"]),
    ("osiris verify-receipt r.json", ["verify-receipt", "r.json"]),
    ("run the tests", None),
    ("what is a capsule?", None),
])
def test_console_routes_capsule_commands(line, expected):
    assert capsule_command_argv(line) == expected
