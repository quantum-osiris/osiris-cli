"""Build the ECHO-FEZ-CONFIRM v1.1.0 correction candidate locally (CANDIDATE: no Zenodo draft, nothing published).

The v1.0.0 files in `papers/echo_fez_confirm_six_window/` are never written. This script:

1. **Sanitizes** the nine archived JSON records that carry `key_file_sha256_prefix16` (or the copy of it in
   `echo_confirm_numbers.json`) into `public_records/`, using `osiris_cli.public_export`. It writes
   `PUBLIC_EXPORT_MANIFEST.json`, which maps each v1.0.0 sha256 to its sanitized sha256 and lists the changed JSON
   paths.
2. **Reruns** the archived analysis on the v1.0.0 record with those nine files substituted, via
   `archive_closure_check.check`. It must reproduce the archived numbers exactly, except for the redacted field.
3. **Regenerates** the paper with the unchanged v1.0.0 generator module. Corrections E1–E4 are applied to the built
   text as exact-once substitutions, and the script refuses to run if any old text is not found exactly once.
   A "Correction notice" section comes first.
4. **Writes** `zenodo_metadata.json` (version 1.1.0), `CANDIDATE_MANIFEST.json` (the upload plan, compared
   file by file with the v1.0.0 receipt) and a `SHA256SUMS.txt` that lists exactly the planned uploads.

The run is deterministic: running it twice gives identical bytes (`tests/test_echo_confirm_v110_candidate.py`).
"""

from __future__ import annotations

import argparse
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

from osiris_cli.public_export import build_manifest, export_json, sanitize, verify_manifest  # noqa: E402

V100_DIR = REPO / "papers" / "echo_fez_confirm_six_window"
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
NEW_SUPPORT_FILES = (  # repository paths added to the v1.1.0 upload
    "experiments/echo_fez_confirmatory/archive_closure_check.py",
    "experiments/echo_fez_confirmatory/independent_reanalysis.py",
    "experiments/echo_fez_confirmatory/independent_reanalysis.json",
    "experiments/echo_fez_confirmatory/ERRATA_PROPOSAL_v1.0.0.md",
    "osiris_cli/public_export.py",
)

TMAP_TITLE_FIXES = {
    "tmap02": ("optimisation-level effects on a 40-qubit circuit on ibm_marrakesh,'",
               "optimisation-level effects on a 40-qubit circuit on ibm_marrakesh (TESSERACT-MAP-02),'"),
    "tmap04": ("it on another: a preregistered three-device test,'",
               "it on another: a preregistered three-device test (TESSERACT-MAP-04),'"),
}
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
E2_OLD = "data, which is measured hours before a job runs and can miss faults"
E2_NEW = "data, which is measured before a job runs and can miss faults"
E4_OLD = "the same files are in the archive record. "
E4_NEW = ("the same files are in the archive record. In this version the window records, the staging manifest and "
          "the pilot results are published with one field replaced, a 64-bit prefix of the SHA-256 of the API key "
          "used for submission («tt:PUBLIC_EXPORT_MANIFEST.json» lists each change); v1.0.0 holds the original "
          "files. «tt:archive_closure_check.py» rebuilds the repository layout from the record alone and reruns both "
          "scripts; the archived scripts import «tt:osiris_cli.ibm_credentials» at module load for job submission, "
          "which the analysis never calls, and the check replaces it with a stub. ")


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


def sanitize_records(out_dir: Path) -> Tuple[Dict[str, Any], Dict[str, Path]]:
    pub = out_dir / "public_records"
    entries, subs = [], {}
    for rel in SANITIZE_RELS:
        parts = Path(rel).parts
        stem = f"{parts[-2]}_window_record" if parts[-2].startswith("W") else Path(rel).stem
        dst = pub / f"{stem}.public.json"
        entry = export_json(REPO / rel, dst, source_label=rel)
        entries.append(entry)
        subs[rel] = dst
    return build_manifest(entries), subs


def rerun_on_sanitized(subs: Dict[str, Path], out_dir: Path) -> Dict[str, Any]:
    closure = _load("_archive_closure_check", REPO / "experiments" / "echo_fez_confirmatory" / "archive_closure_check.py")
    archived = json.loads((REPO / NUMBERS_REL).read_text(encoding="utf-8"))
    expected, _ = sanitize(archived)
    with tempfile.TemporaryDirectory(prefix="echo_v110_") as d:
        res = closure.check("repo", Path(d), False, substitutions=subs, expected_numbers=expected)
        regenerated = Path(d) / "archive_root" / NUMBERS_REL
        if res["verdict"] != "REPRODUCED_WITH_STUBBED_CREDENTIAL_IMPORT":
            raise SystemExit(f"rerun on sanitized records did not reproduce the numbers: {res.get('compute')}")
        data = regenerated.read_bytes()
    (out_dir / "echo_confirm_numbers.public.json").write_bytes(data)
    return {"verdict": res["verdict"], "environment": res["environment"],
            "substituted_paths": res["substituted_paths"],
            "numbers_public_sha256": _sha256_bytes(data)}


def build_paper(out_dir: Path) -> Dict[str, Any]:
    g = _load("_echo_confirm_generator_v100", V100_DIR / "generate_echo_confirm_paper.py")
    for key, (old, new) in TMAP_TITLE_FIXES.items():
        if g.REFS[key].count(old) != 1:
            raise SystemExit(f"E3 {key}: v1.0.0 reference text not found exactly once")
        g.REFS[key] = g.REFS[key].replace(old, new)
    g.DATE_LONG, g.DATE_ISO = CANDIDATE_DATE_LONG, CANDIDATE_DATE_ISO
    nums = json.loads((g.NUMBERS).read_text(encoding="utf-8"))
    manifest = json.loads((g.PARENT / "echo_fez_staging_manifest.json").read_text(encoding="utf-8"))
    meta, blocks = g.build_content(nums, manifest, None)
    meta, blocks = apply_once(meta, blocks, E2_OLD, E2_NEW, "E2 abstract")
    meta, blocks = apply_once(meta, blocks, E1_OLD, E1_NEW, "E1 preregistration timing")
    meta, blocks = apply_once(meta, blocks, E4_OLD, E4_NEW, "E4 data availability")
    meta["metadata_rows"] = list(meta["metadata_rows"]) + [
        ("Version", f"{VERSION}: corrects v1.0.0 (doi:{V100_DOI}); numbers unchanged")]
    notice: List[Dict[str, Any]] = [
        {"kind": "section", "title": "Correction notice", "numbered": False},
        {"kind": "para", "lead": None, "text": (
            f"Version {VERSION} corrects four statements in v1.0.0 (doi:{V100_DOI}). No number in the paper changes: "
            "an independent re-implementation reproduced every number from the raw counts, and the archived scripts "
            "reproduce the archived numbers, PDF and figures byte for byte from the record alone.")},
        {"kind": "bullets", "items": [
            ("Preregistration timing (Design).", "The commit time of the preregistration is recorded by git and is "
             "not independently attested; its first third-party timestamp (GitHub pull request #95, "
             f"{PR95_OPENED_UTC}) is after W1 and W2. v1.0.0 stated the commit time without this qualification."),
            ("Abstract.", "\"measured hours before a job runs\" is now \"measured before a job runs\": the "
             "backend's properties timestamp was 0.27-1.18 h old at submission in this study."),
            ("References.", "The TMAP-02 and TMAP-04 titles now end with their series labels, as in their DataCite "
             "records."),
            ("Data availability.", "Secret-derived key fingerprints are replaced in the public records, and the "
             "record's dependency on a module outside the archive is documented, with a script that checks "
             "closure."),
        ]},
    ]
    blocks = notice + blocks

    order: List[str] = []
    g.collect_cites([meta["abstract"], blocks], order)
    cites = g.Cites(order)
    agg = nums["aggregate"]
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
        f"<p><strong>Version {VERSION}</strong> corrects four statements in v1.0.0 (preregistration timing, one "
        "abstract phrase, two reference titles, data availability); no number changes. See the Correction notice in "
        "the PDF and <code>CANDIDATE_MANIFEST.json</code>.</p>" + zen["description"])
    zen["related_identifiers"] = list(zen["related_identifiers"]) + [
        {"identifier": V100_DOI, "relation": "isNewVersionOf", "scheme": "doi"}]
    (out_dir / "zenodo_metadata.json").write_text(json.dumps(zen, indent=2, ensure_ascii=False) + "\n",
                                                  encoding="utf-8", newline="\n")
    return {"stem": g.STEM, "figs": [g.FIG1, g.FIG2]}


def upload_plan(out_dir: Path, stem: str, figs: Sequence[str]) -> List[Dict[str, Any]]:
    """Every file a v1.1.0 upload would contain, with its status against the v1.0.0 receipt."""
    receipt = json.loads((V100_DIR / "zenodo_receipt.json").read_text(encoding="utf-8"))["files"]
    cand_rel = HERE.relative_to(REPO).as_posix()  # canonical path, wherever this run writes
    plan: List[Dict[str, Any]] = []

    def local(rel: str) -> Path:
        return out_dir / rel[len(cand_rel) + 1:] if rel.startswith(cand_rel + "/") else REPO / rel

    def add(upload: str, rel: str, replaces: Optional[str] = None, src: Optional[Path] = None) -> None:
        sha = _sha256(src or local(rel))
        prev = receipt.get(replaces or upload)
        status = "new" if prev is None else ("unchanged" if prev == sha and not replaces else "replaced")
        plan.append({"upload_name": upload, "repository_path": rel, "sha256": sha, "status": status,
                     **({"replaces": replaces, "replaced_sha256": prev} if replaces else {})})

    for name in [f"{stem}.pdf", f"{stem}.tex"] + [f"{f}.{ext}" for f in figs for ext in ("pdf", "svg")]:
        add(name, f"{cand_rel}/{name}")
    for w in range(1, 7):
        add(f"W{w}_window_record.public.json", f"{cand_rel}/public_records/W{w}_window_record.public.json",
            replaces=f"W{w}_window_record.json")
    add("echo_fez_staging_manifest.public.json", f"{cand_rel}/public_records/echo_fez_staging_manifest.public.json",
        replaces="echo_fez_staging_manifest.json")
    add("pilot_P1_physical_echo_fez_results.public.json",
        f"{cand_rel}/public_records/physical_echo_fez_results.public.json",
        replaces="pilot_P1_physical_echo_fez_results.json")
    add("echo_confirm_numbers.public.json", f"{cand_rel}/echo_confirm_numbers.public.json",
        replaces="echo_confirm_numbers.json")
    add("PUBLIC_EXPORT_MANIFEST.json", f"{cand_rel}/public_records/PUBLIC_EXPORT_MANIFEST.json")
    add("generate_v1_1_0_candidate.py", f"{cand_rel}/generate_v1_1_0_candidate.py", src=Path(__file__).resolve())
    for rel in NEW_SUPPORT_FILES:
        add(Path(rel).name, rel)
    carried = {"SHA256SUMS.txt", f"{stem}.pdf", f"{stem}.tex"} | {f"{f}.{e}" for f in figs for e in ("pdf", "svg")}
    carried |= {p["replaces"] for p in plan if "replaces" in p}
    v100_sums = {line.split("  ", 1)[1]: line.split("  ", 1)[0]
                 for line in (V100_DIR / "SHA256SUMS.txt").read_text(encoding="utf-8").split("\n") if line}
    flat = {f"{Path(r).parts[-2]}_{Path(r).name}" if "/windows/W" in r else Path(r).name: r for r in v100_sums}
    flat.update({"echo_confirm_PRE_REGISTRATION.md": "experiments/echo_fez_confirmatory/PRE_REGISTRATION.md",
                 "echo_fez_parent_PRE_REGISTRATION.md": "experiments/echo_fez_staged/PRE_REGISTRATION.md",
                 "_pdf_preprint_renderer.py": "papers/_pdf_preprint_renderer.py"})
    for name in sorted(set(receipt) - carried):
        rel = flat[name]
        if _sha256(REPO / rel) != receipt[name]:
            raise SystemExit(f"{name}: repository copy no longer matches the v1.0.0 receipt")
        add(name, rel)
    return sorted(plan, key=lambda e: e["upload_name"])


def generate(out_dir: Path = HERE) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    export_manifest, subs = sanitize_records(out_dir)
    (out_dir / "public_records" / "PUBLIC_EXPORT_MANIFEST.json").write_text(
        json.dumps(export_manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    problems = verify_manifest(export_manifest, out_dir / "public_records")
    if problems:
        raise SystemExit(f"public export manifest does not verify: {problems}")
    rerun = rerun_on_sanitized(subs, out_dir)
    paper = build_paper(out_dir)
    plan = upload_plan(out_dir, paper["stem"], paper["figs"])
    candidate = {
        "schema": "osiris.echo_fez_confirm.correction_candidate/1",
        "status": "CANDIDATE: generated locally; no Zenodo draft exists; publication needs explicit operator "
                  "authorization",
        "version": VERSION,
        "corrects": V100_DOI,
        "corrections": ["E1 preregistration timing", "E2 abstract 'hours'", "E3 TMAP-02/04 titles",
                        "E4 data availability: sanitized records and closure note"],
        "numbers_changed": False,
        "rerun_on_sanitized_records": rerun,
        "upload_plan": plan,
        "removed_from_v1_0_0": sorted(p["replaces"] for p in plan if "replaces" in p),
        "not_in_upload_by_design": ["papers/echo_fez_confirm_six_window/publish_echo_confirm_to_zenodo.py "
                                    "(v1.0.0 SHA256SUMS listed it but it was never uploaded; it logs token metadata)"],
    }
    (out_dir / "CANDIDATE_MANIFEST.json").write_text(json.dumps(candidate, indent=2) + "\n", encoding="utf-8",
                                                     newline="\n")
    sums = [f"{e['sha256']}  {e['repository_path']}" for e in plan]
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8", newline="\n")
    return candidate


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out-dir", type=Path, default=HERE)
    args = ap.parse_args()
    res = generate(args.out_dir.resolve())
    print(f"{res['status']}\nuploads: {len(res['upload_plan'])} | replaced: {len(res['removed_from_v1_0_0'])} | "
          f"rerun: {res['rerun_on_sanitized_records']['verdict']}")


if __name__ == "__main__":
    main()
