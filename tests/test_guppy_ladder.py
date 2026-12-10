"""S117 WP-08: the Guppy -> HUGR -> Selene ladder runs the real libraries, and each gate can fail.

The negative controls matter as much as the passing rungs. Each one breaks exactly one stage: a linearity error
fails COMPILED, a truncated envelope fails IR_VALIDATED, and a missing correction or a wrong reference fails
REFERENCE_MATCHED. Every later stage must then be NOT_REACHED.
"""
from __future__ import annotations

import dataclasses
import json

import pytest

pytest.importorskip("guppylang")
pytest.importorskip("selene_sim")
pytest.importorskip("hugr.cli")
pytest.importorskip("selene_hugr_qis_compiler")

from osiris_cli.providers import guppy_ladder as GL  # noqa: E402

SHOTS = 2000
BY_NAME = {r.name: r for r in GL.RUNGS}


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    return GL.run_ladder(tmp_path_factory.mktemp("ladder"), shots=SHOTS)


def test_the_ladder_covers_the_seven_required_rungs():
    assert [r.name for r in GL.RUNGS] == ["single_qubit", "bell", "ghz3", "parameterized_rotation",
                                          "mid_circuit_measurement", "classical_feed_forward",
                                          "stabilizer_syndrome_extraction"]


def test_every_rung_reaches_reference_matched(report):
    assert report["schema"] == GL.LADDER_SCHEMA and "no Quantinuum submission" in report["execution_tier"]
    assert report["all_rungs_reference_matched"] is True
    assert [r["highest_stage_passed"] for r in report["rungs"]] == ["REFERENCE_MATCHED"] * 7


def test_stage_evidence_comes_from_the_library_calls(report):
    for r in report["rungs"]:
        st = r["stages"]
        assert st["SOURCE_GENERATED"]["classification"].startswith("STATIC")
        assert st["COMPILED"]["api"].startswith("GuppyFunctionDefinition.compile")
        assert st["COMPILED"]["hugr_envelope_bytes"] > 0 and st["COMPILED"]["byte_identical_on_recompile"]
        assert st["IR_VALIDATED"]["validators"] == {"hugr.cli.validate": "PASS",
                                                    "selene_hugr_qis_compiler.check_hugr": "PASS"}
        sims = st["SIMULATOR_EXECUTED"]["simulators"]
        assert sims["selene_sim.Quest"]["status"] == "PASS" and sims["selene_sim.Quest"]["n_shots"] == SHOTS
        if BY_NAME[r["rung"]].clifford:
            assert sims["selene_sim.Stim"]["status"] == "PASS"
            assert set(st["REFERENCE_MATCHED"]["checks"]) == {"selene_sim.Quest", "selene_sim.Stim"}
        else:                                              # refused, never approximated or counted
            assert sims["selene_sim.Stim"]["status"] == "UNSUPPORTED_BY_SIMULATOR"
            assert "stabiliser" in sims["selene_sim.Stim"]["error"]
            assert set(st["REFERENCE_MATCHED"]["checks"]) == {"selene_sim.Quest"}


def test_seeded_runs_are_reproducible(tmp_path):
    recs = []
    for sub in ("a", "b"):
        (tmp_path / sub).mkdir()
        recs.append(GL.run_rung(BY_NAME["bell"], tmp_path / sub, shots=500, seed=5))
    a, b = (r["stages"] for r in recs)
    assert a["COMPILED"]["hugr_envelope_sha256"] == b["COMPILED"]["hugr_envelope_sha256"]
    for sim in ("selene_sim.Quest", "selene_sim.Stim"):
        assert a["SIMULATOR_EXECUTED"]["simulators"][sim]["shots_sha256"] == \
            b["SIMULATOR_EXECUTED"]["simulators"][sim]["shots_sha256"]


def _not_reached_after(rec, stage):
    later = GL.STAGES[GL.STAGES.index(stage) + 1:]
    return all(rec["stages"][s]["status"] == "NOT_REACHED" for s in later)


def test_a_syntax_error_fails_source_generation(tmp_path):
    rec = GL.run_rung(BY_NAME["single_qubit"], tmp_path, shots=10, source_override="def main(:\n")
    assert rec["stages"]["SOURCE_GENERATED"]["status"] == "FAIL" and rec["highest_stage_passed"] is None
    assert _not_reached_after(rec, "SOURCE_GENERATED")


def test_a_linearity_violation_fails_compilation(tmp_path):
    bad = dataclasses.replace(BY_NAME["single_qubit"], body='q = qubit()\nresult("m", measure(q))\n'
                                                            'result("n", measure(q))\n')
    rec = GL.run_rung(bad, tmp_path, shots=10)
    assert rec["stages"]["SOURCE_GENERATED"]["status"] == "PASS"        # it parses as Python ...
    assert rec["stages"]["COMPILED"]["status"] == "FAIL"                 # ... and Guppy rejects it
    assert rec["highest_stage_passed"] == "SOURCE_GENERATED" and _not_reached_after(rec, "COMPILED")


def test_a_corrupted_envelope_fails_both_validators(tmp_path):
    rec = GL.run_rung(BY_NAME["bell"], tmp_path, shots=10, corrupt_hugr=True)
    v = rec["stages"]["IR_VALIDATED"]
    assert v["status"] == "FAIL" and all(x.startswith("FAIL") for x in v["validators"].values())
    assert rec["highest_stage_passed"] == "COMPILED" and _not_reached_after(rec, "IR_VALIDATED")


def test_feed_forward_without_the_x_correction_fails_the_reference(tmp_path):
    rung = BY_NAME["classical_feed_forward"]
    body = rung.body.replace("if m_a:\n    x(b)\n", "")
    assert body != rung.body
    rec = GL.run_rung(dataclasses.replace(rung, body=body), tmp_path, shots=SHOTS)
    assert rec["stages"]["SIMULATOR_EXECUTED"]["status"] == "PASS"
    checks = rec["stages"]["REFERENCE_MATCHED"]["checks"]["selene_sim.Quest"]
    assert rec["stages"]["REFERENCE_MATCHED"]["status"] == "FAIL"
    assert [c["pass"] for c in checks] == [True, False, True, False]   # exactly the m_a = 1 branches break


def test_a_wrong_reference_is_detected(tmp_path):
    rec = GL.run_rung(BY_NAME["bell"], tmp_path, shots=SHOTS,
                      checks_override=[GL._binomial("P(a=1) = 0.6 (wrong)", "a", 0.6)])
    assert rec["stages"]["REFERENCE_MATCHED"]["status"] == "FAIL"
    assert rec["highest_stage_passed"] == "SIMULATOR_EXECUTED"


def test_exact_binomial_p_value():
    assert GL.binomial_two_sided_p(5, 10, 0.5) == pytest.approx(1.0)
    assert GL.binomial_two_sided_p(0, 10, 0.5) == pytest.approx(2 / 1024)
    assert GL.binomial_two_sided_p(10, 10, 1.0) == 1.0 and GL.binomial_two_sided_p(9, 10, 1.0) == 0.0
    stats = pytest.importorskip("scipy.stats")
    for k, n, p in ((1450, 2000, 0.75), (1000, 2000, 0.5), (900, 2000, 0.5), (3, 40, 0.25)):
        assert GL.binomial_two_sided_p(k, n, p) == pytest.approx(stats.binomtest(k, n, p).pvalue, rel=1e-6)


def test_unsupported_constructs_and_static_paths_are_explicit(report):
    u = {x["construct"]: x["status"] for x in report["unsupported_constructs"]}
    assert u["timed delay / dynamical-decoupling idle"] in ("NO_GUPPY_CONSTRUCT", "PRESENT_NOT_EXERCISED")
    assert u["physical Quantinuum execution"] == "NOT_AUTHORIZED"
    assert u["canonical DNA-Lang -> Guppy lowering"] == "NOT_IMPLEMENTED"
    classes = {p["path"]: p["classification"] for p in report["static_paths_not_counted_as_compilation_or_selene"]}
    assert classes["osiris_cli.providers.local_qccd.parse_guppy_ast"] == "STATIC_AST_PARSE"
    assert "LOCAL_SUBSTITUTE" in classes.values()
    json.dumps(report)                                                     # serializable as evidence


def test_cli_writes_the_report(tmp_path):
    out = tmp_path / "ladder.json"
    assert GL.main(["--shots", "200", "--json", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["all_rungs_reference_matched"] is True
