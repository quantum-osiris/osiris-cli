"""NP physics pathway, rungs NP-01 (DQPT) and NP-02 (DTC): offline checks.

The rungs are at gate G0: circuits and predictions are frozen and nothing has
run on hardware. These tests check that the frozen artifacts are what the
generator produces, that the program documents (dialect E) cite the
predictions by content ID, that the preregistrations state the thresholds the
script applies, and that nothing offline is labeled as hardware. Tests that
need dnalang-core or qiskit-aer skip without them (Python 3.9 CI).
"""

import importlib.util
import json
import re
from pathlib import Path

import pytest

import dna_lang

REPO = Path(__file__).resolve().parents[1]
NP = REPO / "experiments" / "np_pathway"
PREDICTIONS = NP / "predictions.json"


def _generator():
    spec = importlib.util.spec_from_file_location("np_pathway", NP / "np_pathway.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GEN = _generator()


def _frozen():
    return json.loads(PREDICTIONS.read_bytes())


def test_predictions_are_canonical_and_simulator_only():
    data = _frozen()
    assert PREDICTIONS.read_bytes() == dna_lang.canonical_bytes(data)
    assert data["execution_class"] == "CLASSICAL_SIMULATOR"
    text = PREDICTIONS.read_text(encoding="utf-8").lower()
    for word in ("physical_qpu", "hardware_attested", "ibm_", "job_id"):
        assert word not in text


@pytest.mark.parametrize("rung", ["np01", "np02"])
def test_program_document_compiles_and_cites_the_frozen_predictions(rung):
    path = NP / f"{rung}_program.dna"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("// dialect: E ")
    ir = dna_lang.compile_source(text)
    refs = {r for ev in ir["evidence"].values() for r in ev["refs"]}
    assert dna_lang.content_id(_frozen()) in refs
    assert all(ev["kind"] != "verified_observation" for ev in ir["evidence"].values())
    assert ir["metamorphoses"] == {}


def test_circuit_files_are_exactly_what_the_generator_writes():
    specs = GEN.circuit_specs()
    on_disk = sorted(p.name for p in (NP / "circuits").glob("*.dna"))
    assert on_disk == sorted(s["name"] + ".dna" for s in specs)
    for s in specs:
        text = (NP / "circuits" / (s["name"] + ".dna")).read_text(encoding="utf-8")
        assert text == s["source"] and text.startswith("// dialect: B ")
    assert [c["name"] for c in _frozen()["circuits"]] == [s["name"] for s in specs]


def test_noise_matched_control_has_the_same_cx_count():
    by_name = {c["name"]: c for c in _frozen()["circuits"]}
    for t in GEN.DTC["periods"]:
        inter, ctrl = by_name[f"np02_interacting_t{t}"], by_name[f"np02_control_t{t}"]
        assert inter["cx"] == ctrl["cx"] == 14 * t


def _threshold_block(name):
    text = (NP / name).read_text(encoding="utf-8")
    (block,) = re.findall(r"```json\n(.*?)\n```", text, re.S)
    return json.loads(block)


def test_preregistrations_state_the_thresholds_the_script_applies():
    assert _threshold_block("NP01_PRE_REGISTRATION.md") == GEN.DQPT_PASS
    assert _threshold_block("NP02_PRE_REGISTRATION.md") == GEN.DTC_PASS


def test_frozen_predictions_pass_their_own_endpoints():
    rungs = _frozen()["rungs"]
    for model in ("ideal", "model", "stress"):
        assert GEN.dqpt_pass(rungs["NP-01"][model]["endpoints"]), model
        assert GEN.dtc_pass(rungs["NP-02"][model]["endpoints"]), model


def test_endpoints_reject_the_controls_and_a_flat_curve():
    rungs = _frozen()["rungs"]
    curves = rungs["NP-01"]["ideal"]["curves"]
    swapped = GEN._dqpt_endpoints({"across": curves["within"], "within": curves["across"]})
    assert not GEN.dqpt_pass(swapped)
    dtc = rungs["NP-02"]["ideal"]["curves"]
    assert not GEN.dtc_pass(GEN._dtc_endpoints({"interacting": dtc["control"], "control": dtc["control"]}))
    locked = [GEN.MICRO] * len(GEN.DTC["periods"])  # a flip error toward pi: both arms locked
    assert not GEN.dtc_pass(GEN._dtc_endpoints({"interacting": locked, "control": locked}))


def test_circuits_lower_to_the_recorded_lcids():
    dnalang = pytest.importorskip("dnalang")
    for c in _frozen()["circuits"]:
        org = dnalang.parse((NP / c["file"]).read_text(encoding="utf-8"))
        assert dnalang.lcid_of(org)[0] == c["lcid"], c["name"]
        assert dnalang.lower(org).to_qiskit().num_qubits == c["n_qubits"]


def test_fresh_simulation_matches_the_frozen_predictions():
    pytest.importorskip("dnalang")
    pytest.importorskip("qiskit_aer")
    assert GEN.check(GEN.circuit_specs()) == []
