import pytest

from adv2 import solver as S

# --- pure logic (runs without qiskit) ---------------------------------------------------------------------

def test_bit_orders():
    assert S.qiskit_order("110") == "011"
    assert S.clbit_order("110", [0, 1, 2], 3) == "011"
    assert S.clbit_order("10", [1, 0], 2) == "10"  # q0 -> c1, q1 -> c0
    assert S.clbit_order("11", [None, 0], 3) == "001"  # unwritten clbits print as 0
    assert S.clbit_order("11", [None, None], 0) is None


def test_decode_marginals_flags_missing_and_ambiguous():
    assert S.decode_marginals([0.9, -0.8, 0.05]) == ("010", [2])
    assert S.decode_marginals([0.9, None]) == (None, [])


def test_classify_exact_wins_and_reports_agreement():
    v = S.classify({"exact": {"status": "OK", "peak_q0_first": "01", "p_peak": 0.7, "tie": False},
                    "mps": {"status": "OK", "peak_q0_first": "11", "clear_mode": True}})
    assert v["classification"] == "EXACT_PEAK" and v["peak_q0_first"] == "01"
    assert v["agrees_with_exact"] == {"mps": False}


def test_classify_tie_is_not_exact():
    v = S.classify({"exact": {"status": "OK", "peak_q0_first": "01", "p_peak": 0.5, "tie": True}})
    assert v["classification"] == "UNRESOLVED"


def test_classify_agreement_single_conflict_unresolved():
    lc = {"status": "OK", "z": [0.9, -0.9]}
    mps = {"status": "OK", "peak_q0_first": "01", "clear_mode": True}
    v = S.classify({"exact": {"status": "SKIPPED"}, "light_cone": lc, "mps": mps})
    assert v["classification"] == "AGREED_CANDIDATE" and v["supported_by"] == ["light_cone", "mps"]
    assert any("P(peak) > 1/2" in c for c in v["caveats"])

    v = S.classify({"light_cone": {"status": "SKIPPED"}, "mps": mps})
    assert v["classification"] == "SINGLE_METHOD_CANDIDATE"

    v = S.classify({"light_cone": lc, "mps": dict(mps, peak_q0_first="11")})
    assert v["classification"] == "CONFLICT" and v["peak_q0_first"] is None and v["differing_bits"] == [0]

    v = S.classify({"pauli": {"status": "OK", "z": [0.9, 0.01]},
                    "mps": dict(mps, clear_mode=False)})
    assert v["classification"] == "UNRESOLVED"


def test_classify_flags_dependent_marginal_methods():
    z = {"status": "OK", "z": [0.9, -0.9]}
    v = S.classify({"light_cone": z, "pauli": z})
    assert v["classification"] == "AGREED_CANDIDATE"
    assert any("not independent" in c for c in v["caveats"])


@pytest.mark.parametrize("line", ['include "/etc/hostname";', "include '../x.inc';", 'include"qelib1.inc.txt";',
                                  '// include "secrets"', "include"])
def test_only_standard_includes(line):
    with pytest.raises(S.UnsupportedCircuit, match="includes"):
        S.check_includes("OPENQASM 2.0;\n" + line + "\n")
    with pytest.raises(S.UnsupportedCircuit, match="includes"):
        S.load("OPENQASM 2.0;\n" + line + "\n")  # the loader must check before it opens anything
    S.check_includes('OPENQASM 2.0;\ninclude "qelib1.inc";\nqreg q[1];\n')
    S.check_includes('OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit q;\n')
