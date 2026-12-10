"""S117 WP-06: frozen, two-stage G1 review packages for NP-01 and NP-02.

The "responses" built here exercise the validator only. They are derived from the frozen predictions themselves,
so they are not reviews, and a valid one can never move G1 past REVIEW_RECEIVED_AWAITING_OPERATOR_CONFIRMATION.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
NP = REPO / "experiments" / "np_pathway"
SPEC = importlib.util.spec_from_file_location("g1_review_packages", NP / "review" / "g1_review_packages.py")
G1 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(G1)
PREDICTIONS = json.loads((NP / "predictions.json").read_text(encoding="utf-8"))
RUNGS = sorted(G1.EXPERIMENTS)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _package(rung):
    return json.loads(G1.package_path(rung).read_text(encoding="utf-8"))


def _response(rung, **override):
    pkg = _package(rung)
    resp = {
        "schema": G1.RESPONSE_SCHEMA,
        "package_frozen_sha256": pkg["frozen_sha256"],
        "reviewer": {"kind": "human", "identifier": "Reviewer X"},
        "externally_observable_record": "signed commit abc in the reviewer's repository",
        "attestations": {a: True for a in pkg["frozen"]["required_attestations"]},
        "ideal_curves": {k: [v / 1e6 for v in vals] for k, vals in PREDICTIONS["rungs"][rung]["ideal"]["curves"].items()},
    }
    resp.update(override)
    return pkg, resp


def _withheld_numbers(rung):
    """Every expected value the reviewer must not see in stage 1, as literal strings."""
    spec = G1.EXPERIMENTS[rung]
    prereg = (NP / spec["preregistration"]).read_text(encoding="utf-8")
    numbers = set()
    rows = prereg.split(G1._RESULT_TABLE_HEADER, 1)[1].split("\n\n", 1)[0].splitlines()[2:]
    for row in rows:
        for cell in [c.strip() for c in row.strip().strip("|").split("|")][2:]:
            numbers.update(re.findall(r"[+−-]?\d+\.\d+", cell))
    program = (NP / spec["program"]).read_text(encoding="utf-8")
    for statement in re.findall(r'evidence frozen_prediction \{.*?statement "([^"]*)"', program, flags=re.S):
        numbers.update(n for n in re.findall(r"-?\d+\.\d+", statement) if n not in ("0.453",))  # analytic, in brief
    for curve in PREDICTIONS["rungs"][rung]["ideal"]["curves"].values():
        numbers.update(f"{v / 1e6:.6f}" for v in curve if v not in (0, 1_000_000))
        numbers.update(str(v) for v in curve if v > 9999)
    return {n.replace("−", "-") for n in numbers}


def _contains_number(text, n):
    return re.search(r"(?<![\d.])" + re.escape(n) + r"(?![\d])", text.replace("−", "-")) is not None


@pytest.mark.parametrize("rung", RUNGS)
def test_packages_freeze_the_current_files_and_block_g1(rung):
    ok, problems = G1.check()
    assert ok, problems
    doc = _package(rung)
    assert doc == G1.package_document(rung)
    state = doc["g1_state_at_freeze"]
    assert (state["state"], state["reason"]) == ("BLOCKED", "INDEPENDENT_REVIEW_UNAVAILABLE")
    assert state["numerical_self_check"]["independent"] is False
    frozen = doc["frozen"]
    prereg = (NP / G1.EXPERIMENTS[rung]["preregistration"]).read_text(encoding="utf-8")
    assert _norm(frozen["criterion"]) in _norm(prereg), "criterion must quote the preregistration"
    stage1 = frozen["stage1_derivation"]
    assert sum(e["role"] == "circuit" for e in stage1) == {"NP-01": 18, "NP-02": 22}[rung]
    assert sum(e["role"] == "circuit" for e in stage1) == sum(c["rung"] == rung for c in PREDICTIONS["circuits"])
    withheld = {e["path"] for e in frozen["stage2_withheld_until_derivation_recorded"]}
    assert "experiments/np_pathway/predictions.json" in withheld
    assert {e["path"] for e in stage1}.isdisjoint(withheld)


@pytest.mark.parametrize("rung", RUNGS)
def test_stage1_withholds_every_expected_result(rung):
    stage1_text = "\n".join((REPO / e["path"]).read_text(encoding="utf-8")
                            for e in _package(rung)["frozen"]["stage1_derivation"])
    numbers = _withheld_numbers(rung)
    assert len(numbers) > 20, numbers                               # the probe itself must find the results
    leaked = sorted(n for n in numbers if _contains_number(stage1_text, n))
    assert leaked == [], leaked
    assert "frozen_prediction" not in stage1_text and "PASS" not in stage1_text
    brief = G1.brief_path(rung).read_text(encoding="utf-8")
    for keep in ("## 1. Question", "## 2. Model and circuits", "## 3. Observable", "## 4. Endpoints",
                 "## 5. Budget and execution", "bootstrap interval", "If G-R fails"):
        assert keep in brief, keep
    prereg = (NP / G1.EXPERIMENTS[rung]["preregistration"]).read_text(encoding="utf-8")
    thresholds = re.search(r"```json\n(.*?)\n```", prereg, flags=re.S).group(1)
    assert thresholds in brief, "falsification thresholds stay in the brief"


def test_redaction_fails_loudly_when_the_preregistration_changes(tmp_path, monkeypatch):
    root = tmp_path / "repo" / "experiments" / "np_pathway"
    shutil.copytree(NP, root)
    monkeypatch.setattr(G1, "NP", root)
    prereg = root / "NP01_PRE_REGISTRATION.md"
    prereg.write_text(prereg.read_text(encoding="utf-8").replace(G1._RESULT_TABLE_HEADER, "| id | statement | ideal |"),
                      encoding="utf-8")
    with pytest.raises(ValueError, match="redaction rules applied"):
        G1.derivation_brief("NP-01")


def test_the_author_self_check_record_is_unchanged():
    rec = json.loads((NP / "g1_clean_room.json").read_text(encoding="utf-8"))
    assert rec["g1_gate"] == "PENDING_INDEPENDENT_REVIEW" and rec["numerical_check"] == "PASS"


def test_an_edited_input_breaks_the_freeze(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    shutil.copytree(NP, root / "experiments" / "np_pathway")
    monkeypatch.setattr(G1, "REPO", root)
    monkeypatch.setattr(G1, "NP", root / "experiments" / "np_pathway")
    monkeypatch.setattr(G1, "HERE", root / "experiments" / "np_pathway" / "review")
    assert G1.check() == (True, [])
    circuit = root / "experiments" / "np_pathway" / "circuits" / "np02_control_t3.dna"
    circuit.write_text(circuit.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert G1.check() == (False, ["NP02_G1_REVIEW_PACKAGE.json: does not match the files it freezes"])
    predictions = root / "experiments" / "np_pathway" / "predictions.json"
    predictions.write_text(predictions.read_text(encoding="utf-8") + " ", encoding="utf-8")
    assert len(G1.check()[1]) == 2                                   # a stage-2 edit breaks both packages


@pytest.mark.parametrize("rung", RUNGS)
def test_stage1_export_contains_only_stage1(rung, tmp_path):
    dest = tmp_path / "bundle"
    manifest = G1.export_stage1(rung, dest)
    pkg = _package(rung)
    assert manifest["package_frozen_sha256"] == pkg["frozen_sha256"]
    written = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
    assert written == sorted([f["path"] for f in manifest["files"]] + ["STAGE1_MANIFEST.json"])
    assert not any(name.endswith(("predictions.json", "_PRE_REGISTRATION.md", "_program.dna", "np_pathway.py",
                                  "g1_clean_room.py", "g1_clean_room.json", "_REVIEW_PACKAGE.json"))
                   for name in written)
    with pytest.raises(ValueError, match="not empty"):
        G1.export_stage1(rung, dest)
    with pytest.raises(ValueError, match="outside the repository"):
        G1.export_stage1(rung, REPO / "experiments" / "np_pathway" / "review" / "_bundle")


@pytest.mark.parametrize("rung", RUNGS)
def test_a_valid_response_never_passes_g1(rung):
    pkg, resp = _response(rung)
    assert G1.validate_response(pkg, resp) == []
    assert G1.g1_state(pkg, resp)["state"] == "REVIEW_RECEIVED_AWAITING_OPERATOR_CONFIRMATION"
    near = copy.deepcopy(resp)
    name = sorted(near["ideal_curves"])[0]
    near["ideal_curves"][name][3] += 0.9e-6                  # inside the preregistered 1e-6
    assert G1.validate_response(pkg, near) == []
    agent = dict(resp, reviewer={"kind": "independent_agent", "identifier": "Antigravity, separate context"},
                 executable_artifacts=[{"kind": "code", "path": "derive.py", "sha256": "a" * 64},
                                       {"kind": "output", "path": "curves.json", "sha256": "b" * 64}])
    assert G1.g1_state(pkg, agent)["state"] == "REVIEW_RECEIVED_AWAITING_OPERATOR_CONFIRMATION"


def _mutations(rung):
    pkg, base = _response(rung)
    name = sorted(base["ideal_curves"])[0]
    attestation = pkg["frozen"]["required_attestations"][-1]

    def curve_off(r):
        r["ideal_curves"][name][3] += 2e-6

    def narrative_agent(r):
        r["reviewer"] = {"kind": "independent_agent", "identifier": "another model"}

    def output_only_agent(r):
        narrative_agent(r)
        r["executable_artifacts"] = [{"kind": "output", "path": "curves.json", "sha256": "b" * 64}]

    return [
        ("persona of the same model", lambda r: r.__setitem__("reviewer", {"kind": "model", "identifier": "Claude"}),
         "REVIEWER_NOT_INDEPENDENT"),
        ("anonymous reviewer", lambda r: r.__setitem__("reviewer", {"kind": "human", "identifier": " "}),
         "REVIEWER_NOT_INDEPENDENT"),
        ("agent with a narrative only", narrative_agent, "NO_EXECUTABLE_ARTIFACTS"),
        ("agent without its code", output_only_agent, "NO_EXECUTABLE_ARTIFACTS"),
        ("stale package digest", lambda r: r.__setitem__("package_frozen_sha256", "0" * 64), "PACKAGE_MISMATCH"),
        ("no external record", lambda r: r.pop("externally_observable_record"), "NO_EXTERNAL_RECORD"),
        ("attestation false", lambda r: r["attestations"].__setitem__(attestation, False),
         f"ATTESTATION_MISSING:{attestation}"),
        ("attestation as a string", lambda r: r["attestations"].__setitem__(attestation, "yes"),
         f"ATTESTATION_MISSING:{attestation}"),
        ("curve off by 2 micro", curve_off, f"DISAGREES:{name}"),
        ("curve missing", lambda r: r["ideal_curves"].pop(name), "CURVES_MISSING"),
        ("curve too short", lambda r: r["ideal_curves"][name].pop(), f"CURVE_MALFORMED:{name}"),
        ("bool in curve", lambda r: r["ideal_curves"][name].__setitem__(0, False), f"CURVE_MALFORMED:{name}"),
        ("wrong schema", lambda r: r.__setitem__("schema", "osiris.np_pathway.g1_review_response/0"),
         "RESPONSE_SCHEMA"),
    ]


@pytest.mark.parametrize("rung", RUNGS)
def test_invalid_responses_keep_g1_blocked(rung):
    pkg, base = _response(rung)
    for label, mutate, code in _mutations(rung):
        resp = copy.deepcopy(base)
        mutate(resp)
        reasons = G1.validate_response(pkg, resp)
        assert any(r.startswith(code) for r in reasons), (label, reasons)
        state = G1.g1_state(pkg, resp)
        assert (state["state"], state["reason"]) == ("BLOCKED", "REVIEW_RESPONSE_REJECTED"), label
    for junk in ([], "PASS", {"schema": G1.RESPONSE_SCHEMA}):
        assert G1.g1_state(pkg, junk)["state"] == "BLOCKED"


def test_the_template_is_not_a_valid_response():
    template = json.loads((NP / "review" / "G1_REVIEW_RESPONSE_TEMPLATE.json").read_text(encoding="utf-8"))
    for rung in RUNGS:
        assert G1.g1_state(_package(rung), template)["state"] == "BLOCKED"


def test_no_state_named_passed_exists():
    source = (NP / "review" / "g1_review_packages.py").read_text(encoding="utf-8")
    assert '"PASSED"' not in source and "'PASSED'" not in source
