"""S117 WP-02: canonical DNA-Lang -> TKET. One interpretation of DNA-Lang (dnalang-core's); the legacy minimal
call dialect fails closed and is kept only for what canonical DNA-Lang cannot express (reset, feed-forward)."""
from __future__ import annotations

import hashlib
import importlib.util
import math
import re
from pathlib import Path

import pytest

pytket = pytest.importorskip("pytket")
dnalang = pytest.importorskip("dnalang")
if not all(hasattr(dnalang, n) for n in ("parse", "check", "lower", "lcid_of")):
    pytest.skip("installed dnalang predates the canonical LCID API", allow_module_level=True)
pytest.importorskip("dnalang.conformance")

import numpy as np  # noqa: E402
from pytket.qasm import circuit_from_qasm_str  # noqa: E402

from osiris_cli.providers.dnalang_tket import (  # noqa: E402
    CanonicalDnaLangError,
    UnsupportedForTket,
    canonical_circuit,
    canonical_to_qasm2,
    compile_canonical,
)
from osiris_cli.providers.tket_wrapper import (  # noqa: E402
    compile_for_quantinuum,
    lower_qasm3_to_quantinuum_qasm2,
    source_dialect,
)

REPO = Path(__file__).resolve().parents[1]
NP = REPO / "experiments" / "np_pathway" / "circuits"

BELL = """organism Bell {
  gene bell_pair() on a, b {
    helix a;
    bond a, b;
    cleave a -> ca;
    cleave b -> cb;
  }
  genome {
    bell_pair() @ [0, 1];
  }
}
"""
GHZ_PHASE = """organism GHZ3 {
  gene prep() on q0, q1, q2 {
    helix q0;
    bond q0, q1;
    bond q1, q2;
  }
  gene readout(phi: angle) on q {
    twist(-phi) q;
    helix q;
    cleave q -> c;
  }
  genome {
    prep() @ [0, 1, 2];
    readout(pi()/4) @ [0];
    readout(pi()/4) @ [1];
    readout(pi()/4) @ [2];
  }
}
"""
DD = """organism DDProbe {
  gene xy(T: duration) on q {
    helix q;
    wait(T/2) q;  echo(X) q;
    wait(T/2) q;
    helix q;
    cleave q -> c;
  }
  genome {
    xy(2us) @ [0];
  }
}
"""
INTERSECTION_CANONICAL = """organism Inter {
  gene body() on a, b, c {
    helix a;
    bond a, b;
    twist(0.3) b;
    splice(-0.7) c;
    fold(1.1) a;
    bond b, c;
    twist(0.25) c;
    bond b, c;
  }
  gene readout() on q {
    cleave q -> m;
  }
  genome {
    body() @ [0, 1, 2];
    readout() @ [0];
    readout() @ [1];
    readout() @ [2];
  }
}
"""
INTERSECTION_LEGACY = """qubits 3
bits 3
HELIX(0)
BOND(0, 1)
RZ(0.3, 1)
RX(-0.7, 2)
RY(1.1, 0)
BOND(1, 2)
RZ(0.25, 2)
BOND(1, 2)
MEASURE(0, 0)
MEASURE(1, 1)
MEASURE(2, 2)
"""
SOURCES = {
    "bell": BELL,
    "ghz_phase": GHZ_PHASE,
    "np01_across_n2": (NP / "np01_across_n2.dna").read_text(encoding="utf-8"),
    "np02_control_t10": (NP / "np02_control_t10.dna").read_text(encoding="utf-8"),
}


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_canonical_receipt_binds_identity_and_verifies_the_compiled_circuit(name):
    src = SOURCES[name]
    res = compile_canonical(src, target="H2-1")
    r = res.receipt
    assert r["ok"] is True, r
    assert r["lcid"] == dnalang.lcid_of(dnalang.parse(src))[0]
    _, circ, _ = canonical_circuit(src)
    assert r["qasm3"]["sha256"] == hashlib.sha256(circ.to_qasm3().encode("utf-8")).hexdigest()
    assert r["source_sha256"] == hashlib.sha256(src.encode("utf-8")).hexdigest()
    assert r["tket"]["native_gate_check"] is True
    if importlib.util.find_spec("openqasm3") is not None and importlib.util.find_spec("dnalang.qasm3_roundtrip"):
        assert r["qasm3"]["roundtrip"] == "PASS"                            # exact OpenQASM 3 re-parses to the IR
    assert set(r["compiled"]["op_counts"]) <= {"Rz", "PhasedX", "ZZPhase", "Measure", "Barrier"}
    assert r["qubit_indexing"] == "IDENTITY" and r["measurement_map_preserved"] is True
    assert r["parity"]["status"] == "PASS" and r["parity"]["max_abs_deviation"] <= 1e-9
    assert r["pcid"]["status"] == "NOT_APPLICABLE" and "submission" in r["execution_tier"]
    assert r["compiled"]["qasm2_sha256"] == hashlib.sha256(res.qasm2.encode("utf-8")).hexdigest()
    assert compile_canonical(src, target="H2-1").receipt == r              # deterministic


def test_compiled_bell_distribution_matches_the_analytic_oracle():
    compiled = compile_canonical(BELL).compiled
    bare = pytket.Circuit(2)
    for cmd in compiled.get_commands():
        if cmd.op.type not in (pytket.OpType.Measure, pytket.OpType.Barrier):
            bare.add_gate(cmd.op, [q.index[0] for q in cmd.qubits])
    probs = np.abs(bare.get_statevector()) ** 2                           # |00>, |01>, |10>, |11>
    assert probs == pytest.approx([0.5, 0.0, 0.0, 0.5], abs=1e-12)


def test_pre_measurement_diagonal_freedom_is_named_not_hidden():
    parity = compile_canonical(SOURCES["np02_control_t10"]).receipt["parity"]
    assert parity["equivalence"] in ("EXACT_UP_TO_GLOBAL_PHASE", "UP_TO_DIAGONAL_PHASES_BEFORE_MEASUREMENT")
    assert parity["measured_qubits"] == list(range(8))


def test_delays_are_refused_not_approximated():
    with pytest.raises(UnsupportedForTket, match="delay"):
        compile_canonical(DD)
    _, circ, _ = canonical_circuit(DD)
    with pytest.raises(UnsupportedForTket, match="delay"):
        canonical_to_qasm2(circ)
    with pytest.raises(UnsupportedForTket):
        lower_qasm3_to_quantinuum_qasm2(DD)


def test_a_semantic_error_in_canonical_source_never_falls_back_to_legacy():
    bad = BELL.replace("bell_pair() @ [0, 1];", "bell_pair() @ [0];")
    dnalang.parse(bad)                                                     # it parses ...
    with pytest.raises(CanonicalDnaLangError, match="semantic check"):     # ... and the checker rejects it
        canonical_circuit(bad)
    with pytest.raises(CanonicalDnaLangError):
        lower_qasm3_to_quantinuum_qasm2(bad)


def _unitary_le(qasm2: str) -> np.ndarray:
    tk = circuit_from_qasm_str(qasm2)
    bare = pytket.Circuit(tk.n_qubits)
    for cmd in tk.get_commands():
        if cmd.op.type not in (pytket.OpType.Measure, pytket.OpType.Barrier):
            bare.add_gate(cmd.op, [q.index[0] for q in cmd.qubits])
    n = tk.n_qubits
    perm = list(reversed(range(n)))
    return np.asarray(bare.get_unitary()).reshape([2] * (2 * n)).transpose(perm + [n + p for p in perm]) \
        .reshape(2 ** n, 2 ** n)


def _measures(qasm2: str):
    return re.findall(r"measure q\[(\d+)\] -> c\[(\d+)\];", qasm2)


def test_legacy_and_canonical_agree_on_their_supported_intersection():
    canon = lower_qasm3_to_quantinuum_qasm2(INTERSECTION_CANONICAL)
    legacy = lower_qasm3_to_quantinuum_qasm2(INTERSECTION_LEGACY)
    u_c, u_l = _unitary_le(canon), _unitary_le(legacy)
    phase = np.vdot(u_l.reshape(-1), u_c.reshape(-1))
    assert abs(abs(phase) - 2 ** 3) < 1e-9
    assert np.max(np.abs(u_c - (phase / abs(phase)) * u_l)) < 1e-12
    assert sorted(_measures(canon)) == sorted(_measures(legacy)) == [("0", "0"), ("1", "1"), ("2", "2")]
    assert source_dialect(INTERSECTION_CANONICAL) == "dnalang-canonical"
    assert source_dialect(INTERSECTION_LEGACY) == "dnalang-legacy-minimal"


def test_canonical_angles_round_trip_exactly_through_qasm2():
    _, circ, _ = canonical_circuit(INTERSECTION_CANONICAL)
    text = canonical_to_qasm2(circ)
    emitted = [float(x) for x in re.findall(r"^r[xyz]{1,2}\(([^)]+)\)", text, flags=re.M)]
    assert emitted == [float(o.params[0]) for o in circ.ops if o.params]
    assert all(math.isfinite(x) for x in emitted)


@pytest.mark.parametrize("src, fragment", [
    ("qubits 2\nHELIX(0)\nhelix q1;\nMEASURE(0, 0)\n", "Unrecognized DNA-Lang statement"),
    ("qubits 1\nHELIX(0)\nthis is not a gate at all\nMEASURE(0, 0)\n", "Unrecognized DNA-Lang statement"),
    ("qubits 2\nbits 1\nMEASURE(0, 0)\nIF(c0 > 1; rm -rf) X(1)\n", "Unrecognized DNA-Lang statement"),
    ("qubits 2\nbits 1\nMEASURE(0, 0)\nIF(c0 != 1) X(1)\n", "Unsupported IF condition"),
    ("qubits 1\nRX(pi/2 + junk, 0)\n", "Invalid angle expression"),
    ("qubits 1\nRZ((pi/2, 0)\n", "angle"),
])
def test_legacy_dialect_fails_closed(src, fragment):
    with pytest.raises(ValueError, match=re.escape(fragment)):
        lower_qasm3_to_quantinuum_qasm2(src)


def test_compile_for_quantinuum_names_the_front_end():
    canon = compile_for_quantinuum(SOURCES["np01_across_n2"], target="H2-1SC")
    assert canon.ok and any("canonical compiler" in d for d in canon.diagnostics)
    legacy = compile_for_quantinuum(INTERSECTION_LEGACY, target="H2-1SC")
    assert legacy.ok and any(d.startswith("LEGACY minimal DNA-Lang") for d in legacy.diagnostics)
