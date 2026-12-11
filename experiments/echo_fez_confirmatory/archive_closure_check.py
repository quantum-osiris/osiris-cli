"""Dependency-closure check for the ECHO-FEZ-CONFIRM v1.0.0 archive (Zenodo 10.5281/zenodo.24988612).

It answers one question: can the published numbers and paper be rebuilt from the archived files alone?

1. Rebuild the repository layout in an empty directory from exactly the files the receipt lists as uploaded.
   Each file is verified against its receipt sha256. A flattened Zenodo name (`W3_raw_counts.json.gz`) is mapped
   back to its repository path through the archived `SHA256SUMS.txt`.
2. Run the archived `compute_echo_confirm_numbers.py` there with `python -I`. Imports of `osiris_cli` and
   `dnalang` are blocked, except for one: `osiris_cli.ibm_credentials` is replaced by a stub that raises if
   called. That is the archive's known gap, a module-level import used only for job submission. The check
   records every file the run opens.
3. Compare the regenerated `echo_confirm_numbers.json` with the archived copy. With `--paper`, it also reruns
   the archived generator and compares the PDF, TeX and figures with their receipt hashes.

Sources: `--source repo` (the default) takes files from this checkout, and only if they still match the
receipt; `--source DIR` takes a directory of files downloaded from the record. Read-only on the source. It
writes only to `--workdir`, a temporary directory by default, and to `--out`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PAPER_REL = "papers/echo_fez_confirm_six_window"
RECEIPT = REPO / PAPER_REL / "zenodo_receipt.json"
SUMS = REPO / PAPER_REL / "SHA256SUMS.txt"
RENDERER_REL = "papers/_pdf_preprint_renderer.py"
FLAT_ALIASES = {
    "echo_confirm_PRE_REGISTRATION.md": "experiments/echo_fez_confirmatory/PRE_REGISTRATION.md",
    "echo_fez_parent_PRE_REGISTRATION.md": "experiments/echo_fez_staged/PRE_REGISTRATION.md",
    "pilot_P1_physical_echo_fez_results.json": "experiments/echo_fez_staged/physical_echo_fez_results.json",
}
REGENERATED_PAPER_FILES = ("echo_fez_confirm_six_window.pdf", "echo_fez_confirm_six_window.tex",
                           "fig1_echo_confirm_rank_correlations.pdf", "fig1_echo_confirm_rank_correlations.svg",
                           "fig2_echo_confirm_per_placement.pdf", "fig2_echo_confirm_per_placement.svg")
ARCHIVE_DOI = "10.5281/zenodo.24988612"

HARNESS = r'''
import os, sys, types, runpy, json
ROOT = os.path.realpath(os.getcwd())
opened = set()
def _audit(event, args):
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        p = os.path.realpath(os.fsdecode(args[0]))
        if p.startswith(ROOT + os.sep) and os.path.isfile(p):
            opened.add(os.path.relpath(p, ROOT))
sys.addaudithook(_audit)
class _Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("osiris_cli", "dnalang"):
            raise ImportError("blocked: not in the archive: " + name)
        return None
sys.meta_path.insert(0, _Block())
def _never(*a, **k):
    raise RuntimeError("osiris_cli.ibm_credentials stub: the submission path must not run during analysis")
pkg = types.ModuleType("osiris_cli"); pkg.__path__ = []
cred = types.ModuleType("osiris_cli.ibm_credentials")
cred.connect_ibm_runtime_service = _never; cred.redact_ibm_job_metadata = _never
sys.modules["osiris_cli"] = pkg; sys.modules["osiris_cli.ibm_credentials"] = cred
report, script = sys.argv[1], sys.argv[2]
sys.argv = sys.argv[2:]
try:
    runpy.run_path(script, run_name="__main__")
finally:
    with open(report, "w", encoding="utf-8") as f:
        json.dump(sorted(p for p in opened if "__pycache__" not in p), f)
'''


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def archive_layout() -> Dict[str, str]:
    """Map each uploaded file name to its repository path, using only archived metadata plus three aliases."""
    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    by_base: Dict[str, str] = {}
    for line in filter(None, SUMS.read_text(encoding="utf-8").split("\n")):
        rel = line.split("  ", 1)[1]
        parts = rel.split("/")
        flat = f"{parts[-2]}_{parts[-1]}" if parts[-2].startswith("W") and parts[-3] == "windows" else parts[-1]
        by_base[flat] = rel
    layout: Dict[str, str] = {}
    for name in receipt["files"]:
        if name == "SHA256SUMS.txt":
            layout[name] = f"{PAPER_REL}/SHA256SUMS.txt"
        elif name == "_pdf_preprint_renderer.py":
            layout[name] = RENDERER_REL
        elif name in FLAT_ALIASES:
            layout[name] = FLAT_ALIASES[name]
        elif name in by_base:
            layout[name] = by_base[name]
        else:
            raise SystemExit(f"cannot place uploaded file {name}: not in SHA256SUMS.txt")
    return layout


def _versions() -> Dict[str, Optional[str]]:
    out: Dict[str, Optional[str]] = {"python": platform.python_version()}
    for dist in ("numpy", "scipy", "qiskit"):
        try:
            out[dist] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            out[dist] = None
    return out


def _run(root: Path, script: str, args: List[str], timeout: int) -> Dict[str, Any]:
    harness = root.parent / "_closure_harness.py"
    harness.write_text(HARNESS, encoding="utf-8")
    report = root.parent / f"_opened_{Path(script).stem}.json"
    proc = subprocess.run([sys.executable, "-I", str(harness), str(report), str(root / script), *args],
                          cwd=root, capture_output=True, text=True, timeout=timeout)
    opened = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else []
    return {"script": script, "exit_code": proc.returncode, "files_opened": opened,
            "stderr_tail": proc.stderr.strip().splitlines()[-5:]}


def check(source: str, workdir: Path, paper: bool, substitutions: Optional[Dict[str, Path]] = None,
          expected_numbers: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Rebuild and rerun. `substitutions` maps repository paths to replacement files (for example sanitized public
    copies); `expected_numbers` is then the numbers file the rerun must reproduce instead of the archived one."""
    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    substitutions = dict(substitutions or {})
    layout = archive_layout()
    root = workdir / "archive_root"
    if root.exists():
        raise SystemExit(f"{root} already exists; pass an empty --workdir")
    problems: List[str] = []
    unknown = sorted(set(substitutions) - set(layout.values()))
    if unknown:
        raise SystemExit(f"substitutions for paths not in the record: {unknown}")
    for name, rel in sorted(layout.items()):
        if rel in substitutions:
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(Path(substitutions[rel]).read_bytes())
            continue
        src = (REPO / rel) if source == "repo" else (Path(source) / name)
        if not src.is_file():
            problems.append(f"{name}: missing from source")
            continue
        if _sha256(src) != receipt["files"][name]:
            problems.append(f"{name}: sha256 differs from receipt")
            continue
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
    result: Dict[str, Any] = {
        "schema": "osiris.echo_fez_confirm.archive_closure/1",
        "archive_doi": ARCHIVE_DOI,
        "source": "repo" if source == "repo" else "directory",
        "files_in_record": len(layout),
        "placement_problems": problems,
        "substituted_paths": sorted(substitutions),
        "environment": _versions(),
        "sha256sums_entries_not_uploaded": sorted(
            line.split("  ", 1)[1] for line in filter(None, SUMS.read_text(encoding="utf-8").split("\n"))
            if line.split("  ", 1)[1] not in layout.values()),
        "uploaded_files_not_in_sha256sums": sorted(n for n, rel in layout.items()
                                                    if rel in (RENDERER_REL, f"{PAPER_REL}/SHA256SUMS.txt")),
    }
    if problems:
        result["verdict"] = "NOT_RUN"
        return result
    numbers = root / PAPER_REL / "echo_confirm_numbers.json"
    archived_numbers = (expected_numbers if expected_numbers is not None
                        else json.loads(numbers.read_text(encoding="utf-8")))
    run = _run(root, f"{PAPER_REL}/compute_echo_confirm_numbers.py", [], 1800)
    run["numbers_identical_to_archive"] = (run["exit_code"] == 0 and
                                           json.loads(numbers.read_text(encoding="utf-8")) == archived_numbers)
    result["compute"] = run
    if paper:
        gen = _run(root, f"{PAPER_REL}/generate_echo_confirm_paper.py", ["--doi", ARCHIVE_DOI], 900)
        gen["byte_identical"] = {n: (gen["exit_code"] == 0 and _sha256(root / PAPER_REL / n) == receipt["files"][n])
                                 for n in REGENERATED_PAPER_FILES}
        result["paper"] = gen
    ok = run["numbers_identical_to_archive"] and (not paper or all(result["paper"]["byte_identical"].values()))
    result["verdict"] = "REPRODUCED_WITH_STUBBED_CREDENTIAL_IMPORT" if ok else "NOT_REPRODUCED"
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", default="repo", help="'repo' or a directory of files downloaded from the record")
    ap.add_argument("--workdir", type=Path, help="empty directory to rebuild the archive in (default: a temp dir)")
    ap.add_argument("--paper", action="store_true", help="also regenerate the PDF/TeX/figures and compare bytes")
    ap.add_argument("--out", type=Path, help="write the JSON result here")
    args = ap.parse_args()
    if args.workdir:
        res = check(args.source, args.workdir, args.paper)
    else:
        with tempfile.TemporaryDirectory(prefix="echo_closure_") as d:
            res = check(args.source, Path(d), args.paper)
    text = json.dumps(res, indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8", newline="\n")
    sys.stdout.write(text)
    if res["verdict"] != "REPRODUCED_WITH_STUBBED_CREDENTIAL_IMPORT":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
