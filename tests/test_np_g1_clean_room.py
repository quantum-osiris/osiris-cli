"""G1 numerical check for NP-01/NP-02: clean-room ideal curves agree with the frozen predictions (offline)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("numpy")

SCRIPT = Path(__file__).resolve().parents[1] / "experiments" / "np_pathway" / "g1_clean_room.py"


def _load():
    spec = importlib.util.spec_from_file_location("_np_g1_clean_room", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


g1 = _load()


def test_clean_room_matches_frozen_predictions() -> None:
    out = g1.run()
    assert out["issues"] == [] and out["numerical_check"] == "PASS"
    assert out["g1_gate"] == "PENDING_INDEPENDENT_REVIEW"
    np01, np02 = out["results"]["NP-01"], out["results"]["NP-02"]
    assert max(np01["max_abs_diff_micro_files"].values()) <= 1
    assert max(np01["max_abs_diff_micro_hamiltonian"].values()) <= 1
    assert max(np02["max_abs_diff_micro"].values()) <= 1
    assert np02["disorder"]["within_preregistered_ranges"] is True


def test_reader_fails_closed_on_unknown_statements() -> None:
    src = "organism t { gene g() on a { teleport a; } genome { g() @ [0]; } }"
    with pytest.raises(SystemExit):
        g1.parse_circuit(src.replace("{ teleport a; }", "{\n teleport a;\n }"))


def test_simulator_basics() -> None:
    n, ops = g1.parse_circuit("organism t {\n gene g() on a, b {\n helix a;\n bond a, b;\n }\n"
                              " genome {\n g() @ [0, 1];\n }\n}")
    probs = g1.simulate(n, ops)
    assert probs[0] == pytest.approx(0.5) and probs[3] == pytest.approx(0.5)
