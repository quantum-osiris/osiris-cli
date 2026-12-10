#!/usr/bin/env python3
"""Frozen G1 review packages for NP-01 and NP-02 (S117 WP-06).

The G1 gate in both preregistrations is an *independent* review. The existing numerical check
(`g1_clean_room.py`, PASS, CLASSICAL_REFERENCE) was written by the same agent that wrote G0, so it does not satisfy
the gate. This module does three things:

- **Freeze what a reviewer needs, in two stages.**
  - **Stage 1 (derivation)** is what the reviewer starts from: a derivation brief and the circuit files. The brief
    is the preregistration with the expected numerical results deterministically removed (`derivation_brief`):
    hypotheses, Hamiltonian, circuits, controls, falsification thresholds, resources and statistical method
    remain. The pinned gate-semantics reference is included.
  - **Stage 2** is withheld until the reviewer's derivation is recorded: the full preregistration, the program
    documents (their `frozen_prediction` statements), `predictions.json` and the author's own code and checks.
  - `frozen_sha256` is the RFC 8785 digest of both lists. A reviewer cites it, and any later edit changes it.
  - `export_stage1` writes only the stage-1 files to a directory outside the repository, because a reviewer given
    the repository could read the withheld predictions.
- **Report the gate state.** It is `BLOCKED` with reason `INDEPENDENT_REVIEW_UNAVAILABLE` until a review response
  exists.
- **Validate a review response's structure and numbers.** A valid response moves the state only to
  `REVIEW_RECEIVED_AWAITING_OPERATOR_CONFIRMATION`. No code path here marks G1 passed. That decision belongs to the
  operator, who must confirm the reviewer's identity and independence from an externally observable record.

Who may not review: the G0 author and co-author (commit d8dcfb7d), the author of the clean-room check (4fbafef5),
and any model instance acting for them under any role or persona, including in the same execution context. A
reviewer is a human, an organization, or an independent agent in a separate execution context (Antigravity is
the preferred one). An independent agent must hand in executable artifacts by hash, and a narrative alone is not
confirmation. Assigning the review to an agent remains a *proposal* until that agent is instantiated by the
operator and accepts the work.

Usage: `python g1_review_packages.py` writes the packages and derivation briefs. `--check` exits 1 on drift.
`--export-stage1 RUNG DEST` writes the stage-1 bundle for a reviewer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import rfc8785

HERE = Path(__file__).resolve().parent
NP = HERE.parent
REPO = NP.parents[1]
PACKAGE_SCHEMA = "osiris.np_pathway.g1_review_package/1"
RESPONSE_SCHEMA = "osiris.np_pathway.g1_review_response/1"
TOLERANCE_MICRO = 1          # the preregistered 1e-6, in the micro units of predictions.json
G0_COMMIT = "d8dcfb7da8825d9d904698cd1501f278ef08dc5f"
CLEAN_ROOM_COMMIT = "4fbafef52635c0bf6c5e402768b2df48e12a37dc"
# Gate meanings (bond=cx, twist=rz, splice=rx, fold=ry, helix=h) come from dnalang-core; pinned, not re-read here.
LANGUAGE_REFERENCE = {"repository": "quantum-osiris/dnalang-core", "commit": "27498aae8cca1f9f823d4efef0f0c7cbb93093a2",
                      "path": "docs/LANGUAGE.md",
                      "sha256": "ccabdaf966051c87806431bdf1d626998d73c80ef073d8dc52b9e966b5d91e6c",
                      "role": "gate semantics of the circuit dialect"}
EXPERIMENTS = {
    "NP-01": {
        "experiment": "OSIRIS-NP01-DQPT",
        "preregistration": "NP01_PRE_REGISTRATION.md",
        "program": "np01_program.dna",
        "circuit_prefix": "np01_",
        "criterion": ("independent review — a clean-room re-derivation of the ideal curves (free-fermion or exact "
                      "diagonalization of the Trotter circuits) agrees with `predictions.json` to `1e-6`."),
        "attestations": [],
    },
    "NP-02": {
        "experiment": "OSIRIS-NP02-DTC",
        "preregistration": "NP02_PRE_REGISTRATION.md",
        "program": "np02_program.dna",
        "circuit_prefix": "np02_",
        "criterion": ("independent review — a clean-room statevector of the 22 circuits agrees with "
                      "`predictions.json` to `1e-6`, and the control circuits are confirmed to be identities on the "
                      "ZZ bonds."),
        "attestations": ["controls_identity_on_zz_bonds"],
    },
}
EXCLUDED_REVIEWERS = [
    f"the author and co-author of the G0 commit {G0_COMMIT[:12]}",
    f"the author of the clean-room numerical check (commit {CLEAN_ROOM_COMMIT[:12]})",
    "any model instance acting for them, in any role or persona, in the same or another execution context",
]
INDEPENDENCE_ATTESTATIONS = ("not_g0_or_clean_room_author", "no_code_shared_with_np_pathway_or_clean_room",
                             "derivation_recorded_before_stage2_release")
REVIEWER_KINDS = ("human", "organization", "independent_agent")
WITHHELD = "[Withheld until the reviewer's derivation is recorded (stage 2): {what}.]"
_RESULT_TABLE_HEADER = "| id | statement | ideal | model | stress |"
_SIMULATED_PARAGRAPH = "`model` and `stress` are exact density-matrix results"
_PREDICTIONS_BULLET = "- **Frozen predictions:**"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _entry(path: Path, role: str, **extra: str) -> Dict[str, Any]:
    return {"path": path.relative_to(REPO).as_posix(), "sha256": _sha(path), "bytes": path.stat().st_size,
            "role": role, **extra}


def derivation_brief(rung: str) -> str:
    """The preregistration with its expected numerical results removed. Every rule must apply exactly once, so an
    edited preregistration fails loudly instead of leaking a result."""
    spec = EXPERIMENTS[rung]
    lines = (NP / spec["preregistration"]).read_text(encoding="utf-8").split("\n")
    out: List[str] = [f"<!-- Generated by review/g1_review_packages.py from {spec['preregistration']}; do not edit. -->",
                      f"<!-- Stage 1 of the G1 review package for {spec['experiment']}. -->", ""]
    applied = {"table": 0, "paragraph": 0, "bullet": 0}
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith(_PREDICTIONS_BULLET):
            out.append("- **Frozen predictions:** " + WITHHELD.format(what="the frozen simulator predictions"))
            i += 1
            while i < len(lines) and lines[i].startswith("  "):
                i += 1
            applied["bullet"] += 1
            continue
        if ln.strip() == _RESULT_TABLE_HEADER:
            out += ["| id | statement |", "|---|---|"]
            i += 2                                           # header and separator
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                out.append(f"| {cells[0]} | {cells[1]} |")
                i += 1
            out += ["", WITHHELD.format(what="the ideal, model and stress values of each endpoint")]
            applied["table"] += 1
            continue
        if ln.startswith(_SIMULATED_PARAGRAPH):
            while i < len(lines) and lines[i].strip():
                i += 1
            out.append(WITHHELD.format(what="the simulated values under the assumed noise models and their pass "
                                            "rates"))
            applied["paragraph"] += 1
            continue
        out.append(ln)
        i += 1
    if applied != {"table": 1, "paragraph": 1, "bullet": 1}:
        raise ValueError(f"{spec['preregistration']}: redaction rules applied {applied}, expected each once")
    return "\n".join(out)


def brief_path(rung: str) -> Path:
    return HERE / f"{rung.replace('-', '')}_DERIVATION_BRIEF.md"


def _text_entry(path: Path, text: str, role: str) -> Dict[str, Any]:
    data = text.encode("utf-8")
    return {"path": path.relative_to(REPO).as_posix(), "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data), "role": role}


def build_package(rung: str) -> Dict[str, Any]:
    spec = EXPERIMENTS[rung]
    circuits = sorted((NP / "circuits").glob(spec["circuit_prefix"] + "*.dna"))
    stage1 = ([_text_entry(brief_path(rung), derivation_brief(rung), "derivation brief (redacted preregistration)"),
               _entry(HERE / "REVIEWER_BRIEF.md", "reviewer instructions"),
               _entry(HERE / "G1_REVIEW_RESPONSE_TEMPLATE.json", "response template")]
              + [_entry(p, "circuit") for p in circuits])
    stage2 = [_entry(NP / spec["preregistration"], "preregistration (with expected results)"),
              _entry(NP / spec["program"], "program document (with frozen_prediction statements)"),
              _entry(NP / "predictions.json", "frozen predictions"),
              _entry(NP / "np_pathway.py", "author's generator"),
              _entry(NP / "g1_clean_room.py", "author's numerical check"),
              _entry(NP / "g1_clean_room.json", "author's numerical check result")]
    frozen = {
        "rung": rung,
        "experiment": spec["experiment"],
        "gate": "G1",
        "criterion": spec["criterion"],
        "tolerance_micro": TOLERANCE_MICRO,
        "stage1_derivation": stage1,
        "stage2_withheld_until_derivation_recorded": stage2,
        "external_references": [LANGUAGE_REFERENCE],
        "g0_commit": G0_COMMIT,
        "excluded_reviewers": EXCLUDED_REVIEWERS,
        "reviewer_kinds": list(REVIEWER_KINDS),
        "required_attestations": list(INDEPENDENCE_ATTESTATIONS) + spec["attestations"],
    }
    return {"schema": PACKAGE_SCHEMA, "frozen": frozen,
            "frozen_sha256": hashlib.sha256(rfc8785.dumps(frozen)).hexdigest()}


def export_stage1(rung: str, dest: Path) -> Dict[str, Any]:
    """Copy the stage-1 files, verified against the package, into an empty directory outside the repository."""
    dest = Path(dest).resolve()
    if dest == REPO or REPO in dest.parents:
        raise ValueError("export the stage-1 bundle outside the repository: the repository holds stage 2")
    if dest.exists() and any(dest.iterdir()):
        raise ValueError(f"{dest} is not empty")
    pkg = json.loads(package_path(rung).read_text(encoding="utf-8"))
    if pkg != package_document(rung):
        raise ValueError(f"{package_path(rung).name} does not match the files it freezes; run --check")
    files = []
    for e in pkg["frozen"]["stage1_derivation"]:
        src = REPO / e["path"]
        if _sha(src) != e["sha256"]:
            raise ValueError(f"{e['path']}: sha256 differs from the package")
        target = dest / Path(e["path"]).relative_to("experiments/np_pathway")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(src.read_bytes())
        files.append({"path": target.relative_to(dest).as_posix(), "sha256": e["sha256"]})
    manifest = {"schema": "osiris.np_pathway.g1_stage1_bundle/1", "rung": rung,
                "package_frozen_sha256": pkg["frozen_sha256"], "files": files,
                "external_references": pkg["frozen"]["external_references"],
                "required_attestations": pkg["frozen"]["required_attestations"]}
    (dest / "STAGE1_MANIFEST.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def package_document(rung: str) -> Dict[str, Any]:
    """The package as written: the frozen part, its digest, and the G1 state the evidence supported when frozen."""
    pkg = build_package(rung)
    return {**pkg, "g1_state_at_freeze": g1_state(pkg)}


def package_path(rung: str) -> Path:
    return HERE / f"{rung.replace('-', '')}_G1_REVIEW_PACKAGE.json"


def _ideal_curves(rung: str) -> Dict[str, List[int]]:
    predictions = json.loads((NP / "predictions.json").read_text(encoding="utf-8"))
    return predictions["rungs"][rung]["ideal"]["curves"]


def validate_response(package: Mapping[str, Any], response: Any) -> List[str]:
    """Reasons a review response cannot count toward G1; an empty list means it is structurally valid and agrees."""
    if not isinstance(response, Mapping) or response.get("schema") != RESPONSE_SCHEMA:
        return [f"RESPONSE_SCHEMA: expected {RESPONSE_SCHEMA}"]
    frozen = package["frozen"]
    out: List[str] = []
    if response.get("package_frozen_sha256") != package["frozen_sha256"]:
        out.append("PACKAGE_MISMATCH: the response does not cite this package's frozen_sha256")
    reviewer = response.get("reviewer")
    if not isinstance(reviewer, Mapping) or reviewer.get("kind") not in REVIEWER_KINDS \
            or not isinstance(reviewer.get("identifier"), str) or not reviewer["identifier"].strip():
        out.append("REVIEWER_NOT_INDEPENDENT: a review comes from an identified human, organization or independent "
                   "agent in a separate execution context; a role or persona change is not a reviewer")
    elif reviewer["kind"] == "independent_agent":
        arts = response.get("executable_artifacts")
        if not isinstance(arts, list) or not arts or not all(
                isinstance(a, Mapping) and isinstance(a.get("sha256"), str) and len(a["sha256"]) == 64
                and a.get("kind") in ("code", "output") for a in arts) \
                or {a["kind"] for a in arts} != {"code", "output"}:
            out.append("NO_EXECUTABLE_ARTIFACTS: an agent reviewer must hand in its code and outputs by sha256; a "
                       "narrative alone is not confirmation")
    if not isinstance(response.get("externally_observable_record"), str) \
            or not response["externally_observable_record"].strip():
        out.append("NO_EXTERNAL_RECORD: name a record outside this repository's agents (a signed commit, a PR "
                   "review, a dated letter) that the operator can check")
    att = response.get("attestations")
    att = att if isinstance(att, Mapping) else {}
    out += [f"ATTESTATION_MISSING:{a}" for a in frozen["required_attestations"] if att.get(a) is not True]
    curves = response.get("ideal_curves")
    expected = _ideal_curves(frozen["rung"])
    if not isinstance(curves, Mapping) or set(curves) != set(expected):
        out.append(f"CURVES_MISSING: expected curves {sorted(expected)}")
    else:
        for name, frozen_micro in sorted(expected.items()):
            got = curves[name]
            if not isinstance(got, list) or len(got) != len(frozen_micro) or not all(
                    isinstance(v, (int, float)) and not isinstance(v, bool) for v in got):
                out.append(f"CURVE_MALFORMED:{name}")
                continue
            worst = max(abs(v * 1_000_000 - f) for v, f in zip(got, frozen_micro))
            if worst > TOLERANCE_MICRO:
                out.append(f"DISAGREES:{name}: max |value*1e6 - frozen| = {worst:.3f} micro > {TOLERANCE_MICRO}")
    return out


def g1_state(package: Mapping[str, Any], response: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The G1 state this evidence supports. Never PASSED: the operator confirms an independent reviewer."""
    if response is None:
        return {"gate": "G1", "state": "BLOCKED", "reason": "INDEPENDENT_REVIEW_UNAVAILABLE",
                "numerical_self_check": {"result": "PASS", "classification": "CLASSICAL_REFERENCE",
                                         "record": "experiments/np_pathway/g1_clean_room.json",
                                         "independent": False}}
    reasons = validate_response(package, response)
    if reasons:
        return {"gate": "G1", "state": "BLOCKED", "reason": "REVIEW_RESPONSE_REJECTED", "details": reasons}
    return {"gate": "G1", "state": "REVIEW_RECEIVED_AWAITING_OPERATOR_CONFIRMATION",
            "reason": "the operator must confirm the reviewer's identity and independence from the external record"}


def check() -> Tuple[bool, List[str]]:
    problems = []
    for rung in EXPERIMENTS:
        brief = brief_path(rung)
        if not brief.exists() or brief.read_text(encoding="utf-8") != derivation_brief(rung):
            problems.append(f"{brief.name}: missing or not the redaction of the current preregistration")
        path = package_path(rung)
        if not path.exists():
            problems.append(f"{path.name}: missing")
            continue
        if json.loads(path.read_text(encoding="utf-8")) != package_document(rung):
            problems.append(f"{path.name}: does not match the files it freezes")
    return not problems, problems


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if a package no longer matches its files")
    ap.add_argument("--export-stage1", nargs=2, metavar=("RUNG", "DEST"),
                    help="write the stage-1 bundle for RUNG (NP-01 or NP-02) into the empty directory DEST")
    args = ap.parse_args(argv)
    if args.export_stage1:
        rung, dest = args.export_stage1
        manifest = export_stage1(rung, Path(dest))
        print(f"stage 1 of {rung}: {len(manifest['files'])} files in {dest}; cite {manifest['package_frozen_sha256']}")
        return 0
    if args.check:
        ok, problems = check()
        for p in problems:
            print(p, file=sys.stderr)
        return 0 if ok else 1
    for rung in EXPERIMENTS:
        brief_path(rung).write_text(derivation_brief(rung), encoding="utf-8")
    for rung in EXPERIMENTS:
        doc = package_document(rung)
        package_path(rung).write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"{package_path(rung).name}: frozen_sha256 {doc['frozen_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
