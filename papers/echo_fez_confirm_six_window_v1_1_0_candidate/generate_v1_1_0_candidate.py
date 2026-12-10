"""Build the ECHO-FEZ-CONFIRM v1.1.0 correction candidate locally (CANDIDATE: no Zenodo draft, nothing published).

The v1.0.0 files in `papers/echo_fez_confirm_six_window/` are never written. This script:

1. **Sanitizes** the eight archived JSON records that carry `key_file_sha256_prefix16` into `public_records/`,
   using `osiris_cli.public_export`, and writes `PUBLIC_EXPORT_MANIFEST.json` (v1.0.0 sha256 -> public sha256 and
   the changed JSON paths).
2. **Derives** `derived/stage_and_harvest_echo_fez.py` from the v1.0.0 script by moving its
   `osiris_cli.ibm_credentials` import into the two submission functions. Nothing else changes; the edits are
   exact-once substitutions recorded in `CANDIDATE_MANIFEST.json`.
3. **Reruns** the archived analysis on the record layout (public records, derived script) under the isolation
   harness of `reproduce_from_record.py`: no stub, no network, no credentials, no application module from outside
   the record. The output must equal the archived numbers with the one field redacted.
4. **Builds** the paper from those public numbers with the unchanged v1.0.0 generator module. Corrections E1-E4
   are exact-once substitutions on the built text, and a "Correction notice" section comes first.
5. **Writes** `zenodo_metadata.json`, `CANDIDATE_MANIFEST.json` (the upload plan, with each file's place in the
   analysis layout and its status against the v1.0.0 receipt), `SHA256SUMS.txt` (flat upload names, so that
   `sha256sum -c` works on a download) and `PUBLICATION_AUTHORIZATION_CARD.md`, which is not uploaded.

Hashes form a chain, not a cycle: content files <- `CANDIDATE_MANIFEST.json` <- `SHA256SUMS.txt` <- the card.

`--paper-only --out-dir DIR` runs step 4 alone, from the files already in place. `reproduce_from_record.py` uses
it inside a rebuilt record. Every run is deterministic (`tests/test_echo_confirm_v110_candidate.py`).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

V100_DIR = REPO / "papers" / "echo_fez_confirm_six_window"
CAND_REL = "papers/echo_fez_confirm_six_window_v1_1_0_candidate"
V100_DOI = "10.5281/zenodo.24988612"
VERSION = "1.1.0"
CANDIDATE_DATE_ISO = "2026-12-09"
CANDIDATE_DATE_LONG = "December 9, 2026"
PR95_OPENED_UTC = "2026-12-01 07:01 UTC"

SANITIZE_RELS = (
    [f"experiments/echo_fez_confirmatory/windows/W{w}/window_record.json" for w in range(1, 7)]
    + ["experiments/echo_fez_staged/echo_fez_staging_manifest.json",
       "experiments/echo_fez_staged/physical_echo_fez_results.json"]
)
NUMBERS_REL = "papers/echo_fez_confirm_six_window/echo_confirm_numbers.json"
COMPUTE_REL = "papers/echo_fez_confirm_six_window/compute_echo_confirm_numbers.py"
STAGING_REL = "experiments/echo_fez_staged/stage_and_harvest_echo_fez.py"
DERIVED_STAGING = "derived/stage_and_harvest_echo_fez.py"
NEW_SUPPORT_FILES = (  # repository files added to the v1.1.0 upload, placed at their repository path
    "experiments/echo_fez_confirmatory/independent_reanalysis.py",
    "experiments/echo_fez_confirmatory/independent_reanalysis.json",
    "experiments/echo_fez_confirmatory/ERRATA_PROPOSAL_v1.0.0.md",
    "osiris_cli/public_export.py",
)
CANDIDATE_SOURCES = (  # committed files of this directory that are uploaded
    "generate_v1_1_0_candidate.py",
    "reproduce_from_record.py",
    "requirements-reproduction.txt",
    "REPRODUCTION_ENVIRONMENT.json",
)
CARD = "PUBLICATION_AUTHORIZATION_CARD.md"

STAGING_EDITS = (
    ("from osiris_cli.ibm_credentials import connect_ibm_runtime_service, redact_ibm_job_metadata  # noqa: E402\n",
     "# v1.1.0: the osiris_cli.ibm_credentials import is made inside the two submission functions below, so that\n"
     "# the analysis can load this module from the archive alone. Nothing else in this file changed.\n"),
    ("    from qiskit_ibm_runtime.utils.validations import validate_isa_circuits\n",
     "    from qiskit_ibm_runtime.utils.validations import validate_isa_circuits\n\n"
     "    from osiris_cli.ibm_credentials import connect_ibm_runtime_service\n"),
    ("    from qiskit_ibm_runtime import SamplerV2\n",
     "    from qiskit_ibm_runtime import SamplerV2\n\n"
     "    from osiris_cli.ibm_credentials import connect_ibm_runtime_service, redact_ibm_job_metadata\n"),
)

TMAP_TITLE_FIXES = {
    "tmap02": ("optimisation-level effects on a 40-qubit circuit on ibm_marrakesh,'",
               "optimisation-level effects on a 40-qubit circuit on ibm_marrakesh (TESSERACT-MAP-02),'"),
    "tmap04": ("it on another: a preregistered three-device test,'",
               "it on another: a preregistered three-device test (TESSERACT-MAP-04),'"),
}
# E1, design section.
E1_OLD = ("was committed at 2026-11-30 14:48:44 UTC, before W1 was submitted at 14:48:57 UTC, and its hash is "
          "recorded in all six window records. The number of windows, the comparators, the score formula and the "
          "decision rule were not changed afterwards.")
E1_NEW = ("carries a git commit time of 2026-11-30 14:48:44 UTC, 13 s before W1 was submitted at 14:48:57 UTC. That "
          "time is recorded by git and is not independently attested: the earliest third-party timestamp for the "
          f"preregistration is the opening of GitHub pull request #95 at {PR95_OPENED_UTC}, after W1 and W2 had run "
          "and before W3 was submitted. Its hash is the same in all six window records, so the number of windows, "
          "the comparators, the score formula and the decision rule did not change between windows. For W1 and W2 "
          "this shows consistency with the committed text; it does not establish that the text was registered "
          "before they ran.")
# E1, abstract.
E1_ABSTRACT_OLD = "The support is fragile:"
E1_ABSTRACT_NEW = ("The preregistration's git commit precedes the first window, but its earliest independent "
                   "timestamp falls after the second. The support is also fragile:")
# E1, conclusion.
E1_CONCLUSION_OLD = "Six preregistered windows on ibm_fez met the preregistered criterion"
E1_CONCLUSION_NEW = ("Six windows on ibm_fez, analysed under a preregistered rule whose earliest independent "
                     "timestamp falls after the second window, met the preregistered criterion")
# E1, discussion: one bullet added after this one.
E1_BULLET_AFTER = "Not a robust margin."
E1_BULLET = ("Not independently timestamped for W1 and W2.",
             "The preregistration's git commit time is 13 s before W1, but a commit time is set by the committer's "
             "clock. The earliest third-party timestamp, the opening of pull request #95, falls after W2 and before "
             "W3. For W1 and W2 the record shows that the protocol did not change afterwards, not that it was "
             "registered before they ran.")
# E2, abstract and methods.
E2_OLD = "data, which is measured hours before a job runs and can miss faults"
E2_NEW = "data, which is measured before a job runs and can miss faults"
E2_METHODS_OLD = "The pilot windows ran under a different account."
# E4, data availability.
E4_OLD = "the same files are in the archive record. "
E4_NEW = ("the same files are in the archive record. In this version the window records, the staging manifest and "
          "the pilot results are published with one field replaced, a 64-bit prefix of the SHA-256 of the API key "
          "used for submission («tt:PUBLIC_EXPORT_MANIFEST.json» lists each change); v1.0.0 holds the original "
          "files. In v1.0.0 the staging script imported «tt:osiris_cli.ibm_credentials», a module that is not in "
          "the record, when it was loaded, although the analysis never calls it. This version makes that import "
          "inside the two submission functions and changes nothing else in the script. "
          "«tt:reproduce_from_record.py» checks every file against «tt:SHA256SUMS.txt», rebuilds the layout and "
          "reruns the analysis and this paper with the package versions in «tt:requirements-reproduction.txt», "
          "with network access, credentials and modules from outside the record unavailable. ")
E4_GEN_OLD = ("«tt:generate_echo_confirm_paper.py» produces this PDF, its LaTeX source and the figures.")
E4_GEN_NEW = ("«tt:generate_echo_confirm_paper.py» produced v1.0.0; «tt:generate_v1_1_0_candidate.py» produces "
              "this version, its LaTeX source and the figures with that module unchanged.")


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _sha256(p: Path) -> str:
    return _sha256_bytes(p.read_bytes())


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def _walk_strings(obj: Any, fn: Any) -> Any:
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [_walk_strings(x, fn) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_walk_strings(x, fn) for x in obj)
    if isinstance(obj, dict):
        return {k: _walk_strings(v, fn) for k, v in obj.items()}
    return obj


def apply_once(meta: Dict[str, Any], blocks: List[Dict[str, Any]], old: str, new: str,
               label: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Replace `old` by `new` across the built paper; fail unless it occurs exactly once."""
    hits = [0]

    def sub(s: str) -> str:
        hits[0] += s.count(old)
        return s.replace(old, new)

    meta2 = _walk_strings(meta, sub)
    blocks2 = _walk_strings(blocks, sub)
    if hits[0] != 1:
        raise SystemExit(f"{label}: expected exactly one occurrence of the v1.0.0 text, found {hits[0]}")
    return meta2, blocks2


def insert_bullet_after(blocks: List[Dict[str, Any]], lead: str, item: Tuple[str, str],
                        label: str) -> List[Dict[str, Any]]:
    """Insert `item` after the one bullet whose lead is `lead`; fail unless exactly one bullet has that lead."""
    hits = [(bi, ii) for bi, b in enumerate(blocks) if b.get("kind") == "bullets"
            for ii, it in enumerate(b["items"]) if isinstance(it, tuple) and it[0] == lead]
    if len(hits) != 1:
        raise SystemExit(f"{label}: expected exactly one bullet led by {lead!r}, found {len(hits)}")
    bi, ii = hits[0]
    out = list(blocks)
    items = list(out[bi]["items"])
    items.insert(ii + 1, item)
    out[bi] = {**out[bi], "items": items}
    return out


def calibration_ages_hours(windows: Sequence[Dict[str, Any]]) -> List[float]:
    """Age of the backend properties timestamp at submission, per window, from the window rows."""
    ages = []
    for r in windows:
        cal = dt.datetime.fromisoformat(r["calibration_last_update"])
        sub = dt.datetime.fromisoformat(r["submitted_utc"])
        ages.append((sub - cal).total_seconds() / 3600.0)
    if any(a < 0 for a in ages):
        raise SystemExit("a calibration timestamp is later than its submission")
    return ages


# --- 1. sanitize -----------------------------------------------------------------------------------------------

def public_name(rel: str) -> str:
    parts = Path(rel).parts
    stem = f"{parts[-2]}_window_record" if parts[-2].startswith("W") else Path(rel).stem
    return f"{stem}.public.json"


def sanitize_records(out_dir: Path) -> Tuple[Dict[str, Any], Dict[str, Path]]:
    from osiris_cli.public_export import (  # repository mode only
        build_manifest,
        export_json,
        verify_manifest,
    )

    pub = out_dir / "public_records"
    entries, subs = [], {}
    for rel in SANITIZE_RELS:
        dst = pub / public_name(rel)
        entries.append(export_json(REPO / rel, dst, source_label=rel))
        subs[rel] = dst
    manifest = build_manifest(entries)
    _write_json(pub / "PUBLIC_EXPORT_MANIFEST.json", manifest)
    problems = verify_manifest(manifest, pub)
    if problems:
        raise SystemExit(f"public export manifest does not verify: {problems}")
    return manifest, subs


# --- 2. derive the staging script ------------------------------------------------------------------------------

def derive_staging_script(out_dir: Path) -> Dict[str, Any]:
    src = (REPO / STAGING_REL).read_bytes()
    text = src.decode("utf-8")
    for old, new in STAGING_EDITS:
        if text.count(old) != 1:
            raise SystemExit(f"staging script: expected exactly one {old.strip()!r}")
        text = text.replace(old, new)
    dst = out_dir / DERIVED_STAGING
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(text.encode("utf-8"))
    return {"v1_0_0_path": STAGING_REL, "v1_0_0_sha256": _sha256_bytes(src),
            "edit": "the module-level 'from osiris_cli.ibm_credentials import ...' moved into stage_experiment() "
                    "and submit_frozen_and_harvest(); no other change",
            "substitutions": [{"old": o, "new": n} for o, n in STAGING_EDITS]}


# --- 3. rerun the analysis without a stub ----------------------------------------------------------------------

def v100_layout() -> Dict[str, str]:
    """v1.0.0 upload name -> repository path, from the v1.0.0 receipt and SHA256SUMS.txt."""
    receipt = json.loads((V100_DIR / "zenodo_receipt.json").read_text(encoding="utf-8"))["files"]
    sums = [line.split("  ", 1)[1] for line in (V100_DIR / "SHA256SUMS.txt").read_text(encoding="utf-8").split("\n")
            if line]
    flat = {f"{Path(r).parts[-2]}_{Path(r).name}" if "/windows/W" in r else Path(r).name: r for r in sums}
    flat.update({"echo_confirm_PRE_REGISTRATION.md": "experiments/echo_fez_confirmatory/PRE_REGISTRATION.md",
                 "echo_fez_parent_PRE_REGISTRATION.md": "experiments/echo_fez_staged/PRE_REGISTRATION.md",
                 "pilot_P1_physical_echo_fez_results.json": "experiments/echo_fez_staged/physical_echo_fez_results.json",
                 "_pdf_preprint_renderer.py": "papers/_pdf_preprint_renderer.py",
                 "SHA256SUMS.txt": "papers/echo_fez_confirm_six_window/SHA256SUMS.txt"})
    missing = sorted(set(receipt) - set(flat))
    if missing:
        raise SystemExit(f"cannot place v1.0.0 uploads: {missing}")
    return {name: flat[name] for name in receipt}


def rerun_analysis(out_dir: Path, subs: Dict[str, Path], derived: Path) -> Dict[str, Any]:
    repro = _load("_echo_v110_reproduce", HERE / "reproduce_from_record.py")
    receipt = json.loads((V100_DIR / "zenodo_receipt.json").read_text(encoding="utf-8"))["files"]
    files: Dict[str, Path] = {}
    for name, rel in v100_layout().items():
        src = REPO / rel
        if rel in subs or rel in (NUMBERS_REL, STAGING_REL) or name == "SHA256SUMS.txt":
            continue
        if _sha256(src) != receipt[name]:
            raise SystemExit(f"{name}: repository copy no longer matches the v1.0.0 receipt")
        files[rel] = src
    files.update(subs)
    files[STAGING_REL] = derived
    archived = json.loads((REPO / NUMBERS_REL).read_text(encoding="utf-8"))
    from osiris_cli.public_export import sanitize  # repository mode only

    expected, _ = sanitize(archived)
    with tempfile.TemporaryDirectory(prefix="echo_v110_") as d:
        root = Path(d) / "record_root"
        repro.rebuild(files, root)
        run = repro.run_guarded(root, COMPUTE_REL, [], sys.executable, 1800)
        produced = root / NUMBERS_REL
        if run["exit_code"] != 0 or not produced.is_file():
            raise SystemExit(f"stub-free rerun failed: {run['stderr_tail']}")
        if json.loads(produced.read_text(encoding="utf-8")) != expected:
            raise SystemExit("stub-free rerun on the public records did not reproduce the redacted numbers")
        if run["refused"]:
            raise SystemExit(f"rerun attempted refused operations: {run['refused']}")
        data = produced.read_bytes()
    (out_dir / "echo_confirm_numbers.public.json").write_bytes(data)
    return {"verdict": "REPRODUCED_WITHOUT_STUBS", "harness": "reproduce_from_record.run_guarded",
            "stubbed_modules": [], "numbers_equal_archived_with_redaction": True,
            "numbers_public_sha256": _sha256_bytes(data)}


# --- 4. the paper ----------------------------------------------------------------------------------------------

def build_paper(out_dir: Path, numbers: Path, manifest_path: Path) -> Dict[str, Any]:
    g = _load("_echo_confirm_generator_v100", V100_DIR / "generate_echo_confirm_paper.py")
    for key, (old, new) in TMAP_TITLE_FIXES.items():
        if g.REFS[key].count(old) != 1:
            raise SystemExit(f"E3 {key}: v1.0.0 reference text not found exactly once")
        g.REFS[key] = g.REFS[key].replace(old, new)
    g.DATE_LONG, g.DATE_ISO = CANDIDATE_DATE_LONG, CANDIDATE_DATE_ISO
    nums = json.loads(numbers.read_text(encoding="utf-8"))
    if nums.get("schema") != "osiris.echo_fez_confirm.paper_numbers/1":
        raise SystemExit("unexpected numbers schema")
    if nums["preregistration_md_sha256"] != _sha256(g.CONF / "PRE_REGISTRATION.md"):
        raise SystemExit("numbers file is stale: preregistration hash differs")
    if nums["aggregate"]["confirmatory_results_sha256"] != _sha256(g.CONF / "confirmatory_results.json"):
        raise SystemExit("numbers file is stale: confirmatory_results.json differs")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ages = calibration_ages_hours(nums["windows"])
    age_range = f"{min(ages):.2f}-{max(ages):.2f} h"

    meta, blocks = g.build_content(nums, manifest, None)
    meta, blocks = apply_once(meta, blocks, E2_OLD, E2_NEW, "E2 abstract")
    meta, blocks = apply_once(meta, blocks, E2_METHODS_OLD,
                              E2_METHODS_OLD + " At submission the backend's properties timestamp was "
                              f"{age_range} old (Table 1).", "E2 methods")
    meta, blocks = apply_once(meta, blocks, E1_OLD, E1_NEW, "E1 design")
    meta, blocks = apply_once(meta, blocks, E1_ABSTRACT_OLD, E1_ABSTRACT_NEW, "E1 abstract")
    meta, blocks = apply_once(meta, blocks, E1_CONCLUSION_OLD, E1_CONCLUSION_NEW, "E1 conclusion")
    blocks = insert_bullet_after(blocks, E1_BULLET_AFTER, E1_BULLET, "E1 discussion")
    meta, blocks = apply_once(meta, blocks, E4_OLD, E4_NEW, "E4 data availability")
    meta, blocks = apply_once(meta, blocks, E4_GEN_OLD, E4_GEN_NEW, "E4 generator")
    meta["metadata_rows"] = list(meta["metadata_rows"]) + [
        ("Version", f"{VERSION}: corrects v1.0.0 (doi:{V100_DOI}); numbers unchanged")]
    notice: List[Dict[str, Any]] = [
        {"kind": "section", "title": "Correction notice", "numbered": False},
        {"kind": "para", "lead": None, "text": (
            f"Version {VERSION} corrects four statements in v1.0.0 (doi:{V100_DOI}) and makes the record "
            "self-contained. No number in the paper changes: an independent re-implementation reproduced every "
            "number from the raw counts, and the archived scripts regenerate the numbers and this paper from the "
            "files of this record alone.")},
        {"kind": "bullets", "items": [
            ("Preregistration timing (abstract, design, discussion, conclusion).", "The commit time of the "
             "preregistration is recorded by git and is not independently attested; its first third-party "
             f"timestamp (GitHub pull request #95, {PR95_OPENED_UTC}) is after W1 and W2. v1.0.0 stated the "
             "commit time without this qualification."),
            ("Calibration age (abstract, methods).", "\"measured hours before a job runs\" is now \"measured "
             f"before a job runs\": the backend's properties timestamp was {age_range} old at submission in this "
             "study."),
            ("References.", "The TMAP-02 and TMAP-04 titles now end with their series labels, as in their DataCite "
             "records."),
            ("Data availability.", "Secret-derived key fingerprints are replaced in the public records. The staging "
             "script no longer imports a module from outside the record when it is loaded, and the record now has a "
             "dependency lock, a complete checksum list and a script that reproduces the numbers and this paper "
             "from the record alone."),
        ]},
    ]
    blocks = notice + blocks

    order: List[str] = []
    g.collect_cites([meta["abstract"], blocks], order)
    cites = g.Cites(order)
    agg = nums["aggregate"]
    out_dir.mkdir(parents=True, exist_ok=True)
    figs = {"fig1": g.build_fig1(nums["windows"], agg["primary_vs_fresh_calibration"],
                                 agg["secondary_vs_frozen_calibration"]),
            "fig2": g.build_fig2(nums["windows"])}
    figs["fig1"].save(out_dir / g.FIG1)
    figs["fig2"].save(out_dir / g.FIG2)
    (out_dir / f"{g.STEM}.pdf").write_bytes(g.emit_pdf(meta, blocks, cites, figs))
    (out_dir / f"{g.STEM}.tex").write_text(g.emit_tex(meta, blocks, cites), encoding="utf-8", newline="\n")

    zen = g.zenodo_metadata(meta, nums, None)
    zen["version"] = VERSION
    zen["description"] = (
        f"<p><strong>Version {VERSION}</strong> corrects four statements in v1.0.0 (preregistration timing, the "
        "age of the calibration data, two reference titles, data availability) and makes the record "
        "self-contained (dependency lock, complete checksums, a reproduction script); no number changes. See the "
        "Correction notice in the PDF and <code>CANDIDATE_MANIFEST.json</code>.</p>" + zen["description"])
    zen["related_identifiers"] = list(zen["related_identifiers"]) + [
        {"identifier": V100_DOI, "relation": "isNewVersionOf", "scheme": "doi"}]
    return {"stem": g.STEM, "figs": [g.FIG1, g.FIG2], "zenodo": zen,
            "calibration_age_hours": [round(a, 3) for a in ages]}


# --- 5. upload plan, manifest, checksums, card -----------------------------------------------------------------

def upload_plan(out_dir: Path, stem: str, figs: Sequence[str], derivation: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every file a v1.1.0 upload would contain: where it comes from, where the analysis expects it, and its
    status against the v1.0.0 receipt."""
    receipt = json.loads((V100_DIR / "zenodo_receipt.json").read_text(encoding="utf-8"))["files"]
    v100 = v100_layout()
    plan: List[Dict[str, Any]] = []

    def local(rel: str) -> Path:
        return out_dir / rel[len(CAND_REL) + 1:] if rel.startswith(CAND_REL + "/") else REPO / rel

    def add(upload: str, rel: str, layout: str, replaces: Optional[str] = None, src: Optional[Path] = None,
            **extra: Any) -> None:
        sha = _sha256(src or local(rel))
        prev = receipt.get(replaces or upload)
        status = "new" if prev is None else ("unchanged" if prev == sha and not replaces else "replaced")
        if status == "replaced" and not replaces:
            replaces = upload
        plan.append({"upload_name": upload, "repository_path": rel, "layout_path": layout, "sha256": sha,
                     "status": status, **({"replaces": replaces, "replaced_sha256": prev} if replaces else {}),
                     **extra})

    for name in [f"{stem}.pdf", f"{stem}.tex"] + [f"{f}.{ext}" for f in figs for ext in ("pdf", "svg")]:
        add(name, f"{CAND_REL}/{name}", f"{CAND_REL}/{name}")
    for rel in SANITIZE_RELS:
        v100_name = next(n for n, r in v100.items() if r == rel)
        add(public_name(rel), f"{CAND_REL}/public_records/{public_name(rel)}", rel, replaces=v100_name)
    add("echo_confirm_numbers.public.json", f"{CAND_REL}/echo_confirm_numbers.public.json", NUMBERS_REL,
        replaces="echo_confirm_numbers.json")
    add("PUBLIC_EXPORT_MANIFEST.json", f"{CAND_REL}/public_records/PUBLIC_EXPORT_MANIFEST.json",
        f"{CAND_REL}/public_records/PUBLIC_EXPORT_MANIFEST.json")
    add("stage_and_harvest_echo_fez.py", f"{CAND_REL}/{DERIVED_STAGING}", STAGING_REL,
        replaces="stage_and_harvest_echo_fez.py", derived_from=derivation)
    for name in CANDIDATE_SOURCES:
        add(name, f"{CAND_REL}/{name}", f"{CAND_REL}/{name}", src=HERE / name)
    for rel in NEW_SUPPORT_FILES:
        add(Path(rel).name, rel, rel)
    taken = {p["upload_name"] for p in plan} | {p["replaces"] for p in plan if "replaces" in p} | {"SHA256SUMS.txt"}
    for name in sorted(set(receipt) - taken):
        rel = v100[name]
        if _sha256(REPO / rel) != receipt[name]:
            raise SystemExit(f"{name}: repository copy no longer matches the v1.0.0 receipt")
        add(name, rel, rel)
    names = [p["upload_name"] for p in plan]
    if len(names) != len(set(names)) or "SHA256SUMS.txt" in names or "CANDIDATE_MANIFEST.json" in names:
        raise SystemExit("upload plan names are not unique")
    return sorted(plan, key=lambda e: e["upload_name"])


def authorization_card(candidate: Dict[str, Any], sums_sha: str, manifest_sha: str, zen_sha: str) -> str:
    plan = candidate["upload_plan"]
    counts = {s: sum(1 for p in plan if p["status"] == s) for s in ("unchanged", "replaced", "new")}
    removed = candidate["removed_from_v1_0_0"]
    lines = [
        "# Publication authorization card: ECHO-FEZ-CONFIRM v1.1.0",
        "",
        "Category `ZENODO_DOI_PUBLISH` (schema `osiris.research.gate.v1`). **Status: WAITING_OPERATOR_APPROVAL.**",
        "Nothing below has been done. No Zenodo draft exists. This card is not part of the upload.",
        "",
        "## What would be published",
        "",
        f"- A new version of doi:{V100_DOI} (Zenodo `actions/newversion` on deposition 24988612), version "
        f"{candidate['version']}.",
        f"- Uploads: the {len(plan)} files in `CANDIDATE_MANIFEST.json` plus `CANDIDATE_MANIFEST.json` and "
        f"`SHA256SUMS.txt` ({len(plan) + 2} files). Against v1.0.0: {counts['unchanged']} unchanged, "
        f"{counts['replaced']} replaced, {counts['new']} new.",
        f"- A Zenodo new version starts with copies of all v1.0.0 files. These {len(removed) + 1} must be deleted "
        "from the draft before publishing, or the fingerprints and the stale checksums stay in v1.1.0:",
        "",
        *[f"  - `{n}`" for n in sorted(removed + ["SHA256SUMS.txt"])],
        "",
        "- Metadata: `zenodo_metadata.json` (it adds `isNewVersionOf` " + V100_DOI + ").",
        "",
        "## Hashes to approve",
        "",
        "| file | sha256 |",
        "|---|---|",
        f"| `SHA256SUMS.txt` | `{sums_sha}` |",
        f"| `CANDIDATE_MANIFEST.json` | `{manifest_sha}` |",
        f"| `zenodo_metadata.json` | `{zen_sha}` |",
        "",
        "`SHA256SUMS.txt` lists every other uploaded file with its sha256, including `CANDIDATE_MANIFEST.json`.",
        "After download, `sha256sum -c SHA256SUMS.txt` and `python reproduce_from_record.py --record .` check it.",
        "",
        "## Irreversibility",
        "",
        "Publishing mints a DOI and makes the files permanent. v1.0.0 stays public and keeps the original records,",
        "including the 64-bit key fingerprints; v1.1.0 cannot withdraw them.",
        "",
        "## Operator decisions this card does not make",
        "",
        "1. Authorize creating the Zenodo draft, uploading, deleting the carried-over files above and publishing.",
        "   Each is a separate external action. The Zenodo token is read from the `ZENODO_TOKEN` line of",
        "   `.env.local` only after that authorization. No v1.1.0 publisher script exists yet; one must print",
        "   only the variable name, never token length or hash.",
        "2. Whether the title (\"... a preregistered six-window test ...\") should change. The abstract,",
        "   design, discussion and conclusion now state that the earliest independent timestamp is after W2.",
        "3. Whether to rotate the IBM API keys whose fingerprints v1.0.0 published (`SECRET_ACCESS_OR_ROTATION`,",
        "   separate authorization).",
        "",
        "## Evidence",
        "",
        "- `tests/test_echo_confirm_v110_candidate.py`: v1.0.0 files unchanged, byte-identical regeneration, E1-E4,",
        "  standalone reproduction from a flat copy of the planned record, tamper and isolation checks.",
        "- `REPRODUCTION_RECEIPT.json` (not uploaded): the reproduction run in a separate interpreter environment",
        "  that has only the locked packages.",
        "",
    ]
    return "\n".join(lines)


def generate(out_dir: Path = HERE) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    _, subs = sanitize_records(out_dir)
    derivation = derive_staging_script(out_dir)
    rerun = rerun_analysis(out_dir, subs, out_dir / DERIVED_STAGING)
    paper = build_paper(out_dir, out_dir / "echo_confirm_numbers.public.json",
                        subs["experiments/echo_fez_staged/echo_fez_staging_manifest.json"])
    _write_json(out_dir / "zenodo_metadata.json", paper["zenodo"])
    plan = upload_plan(out_dir, paper["stem"], paper["figs"], derivation)
    candidate = {
        "schema": "osiris.echo_fez_confirm.correction_candidate/2",
        "status": "CANDIDATE: generated locally; no Zenodo draft exists; publication needs explicit operator "
                  "authorization",
        "version": VERSION,
        "corrects": V100_DOI,
        "corrections": ["E1 preregistration timing (abstract, design, discussion, conclusion)",
                        "E2 calibration age (abstract, methods)", "E3 TMAP-02/04 titles",
                        "E4 data availability: public records, import closure, lock, reproduction script"],
        "numbers_changed": False,
        "calibration_age_hours": paper["calibration_age_hours"],
        "rerun_on_public_records": rerun,
        "hash_chain": "content files <- CANDIDATE_MANIFEST.json <- SHA256SUMS.txt; neither lists itself",
        "upload_plan": plan,
        "removed_from_v1_0_0": sorted(p["replaces"] for p in plan if "replaces" in p),
        "not_in_upload_by_design": [
            "papers/echo_fez_confirm_six_window/publish_echo_confirm_to_zenodo.py (v1.0.0 SHA256SUMS listed it "
            "but it was never uploaded; it logs token metadata)",
            "experiments/echo_fez_confirmatory/archive_closure_check.py (audits v1.0.0 with a credential-module "
            "stub; superseded for v1.1.0 by reproduce_from_record.py)"],
    }
    _write_json(out_dir / "CANDIDATE_MANIFEST.json", candidate)
    sums = [f"{e['sha256']}  {e['upload_name']}" for e in plan]
    sums.append(f"{_sha256(out_dir / 'CANDIDATE_MANIFEST.json')}  CANDIDATE_MANIFEST.json")
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(sorted(sums, key=lambda s: s.split('  ', 1)[1])) + "\n",
                                            encoding="utf-8", newline="\n")
    (out_dir / CARD).write_text(
        authorization_card(candidate, _sha256(out_dir / "SHA256SUMS.txt"), _sha256(out_dir / "CANDIDATE_MANIFEST.json"),
                           _sha256(out_dir / "zenodo_metadata.json")), encoding="utf-8", newline="\n")
    return candidate


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out-dir", type=Path, default=HERE)
    ap.add_argument("--paper-only", action="store_true",
                    help="build only the PDF, TeX and figures from the numbers and manifest already in place")
    args = ap.parse_args()
    if args.paper_only:
        res = build_paper(args.out_dir.resolve(), REPO / NUMBERS_REL,
                          REPO / "experiments/echo_fez_staged/echo_fez_staging_manifest.json")
        print(f"paper: {res['stem']} + {len(res['figs'])} figures -> {args.out_dir}")
        return
    res = generate(args.out_dir.resolve())
    print(f"{res['status']}\nuploads: {len(res['upload_plan'])} | replaced: {len(res['removed_from_v1_0_0'])} | "
          f"rerun: {res['rerun_on_public_records']['verdict']}")


if __name__ == "__main__":
    main()
