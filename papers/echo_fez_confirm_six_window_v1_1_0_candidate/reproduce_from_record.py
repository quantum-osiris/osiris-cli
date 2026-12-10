"""Reproduce ECHO-FEZ-CONFIRM v1.1.0 from the files of the record alone (standard library only).

Download every file of the record into one directory, then run

    python reproduce_from_record.py --record DIR [--python PATH] [--out result.json]

It does five things.

1. **Inventory.** Checks that `SHA256SUMS.txt` lists every other file in DIR exactly once and that each sha256
   matches. A missing, extra or modified file stops the run (verdict `NOT_RUN`).
2. **Layout.** Places each file where the analysis expects it. `CANDIDATE_MANIFEST.json`, which is listed in
   `SHA256SUMS.txt`, maps each upload name to a `layout_path`. Nothing else is read.
3. **Isolation.** Runs the archived analysis and the paper build with `python -I` under a harness:
   - The environment is empty apart from PATH, an empty HOME and fixed locale/hash seed. No token variable
     and no credential file can reach it.
   - Audit hooks refuse every socket connection, so no provider or QPU connection can be made.
   - The application packages `osiris_cli`, `dnalang`, `papers` and `experiments` resolve only to files inside
     the rebuilt record. A package that is installed elsewhere, or a source checkout, cannot be imported.
   - IBM provider clients (`qiskit_ibm_runtime`, `qiskit_ibm_provider`) cannot be imported.
   - No module is replaced by a stub. The harness records every file the run opens.
4. **Numbers.** `compute_echo_confirm_numbers.py` must regenerate `echo_confirm_numbers.public.json` byte for
   byte from the public records.
5. **Paper.** `generate_v1_1_0_candidate.py --paper-only` must regenerate the PDF, the TeX and the four figure
   files byte for byte.

The interpreter given with `--python` must provide the packages pinned in `requirements-reproduction.txt`.
`REPRODUCTION_ENVIRONMENT.json` says which of those versions were recorded at acquisition and which were
reconstructed afterwards. The script writes only into `--workdir` (a temporary directory by default) and `--out`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

SCHEMA = "osiris.echo_fez_confirm.reproduction/1"
SUMS = "SHA256SUMS.txt"
MANIFEST = "CANDIDATE_MANIFEST.json"
LOCK = "requirements-reproduction.txt"
NUMBERS_UPLOAD = "echo_confirm_numbers.public.json"
NUMBERS_LAYOUT = "papers/echo_fez_confirm_six_window/echo_confirm_numbers.json"
COMPUTE = "papers/echo_fez_confirm_six_window/compute_echo_confirm_numbers.py"
GENERATOR = "papers/echo_fez_confirm_six_window_v1_1_0_candidate/generate_v1_1_0_candidate.py"
PAPER_UPLOADS = ("echo_fez_confirm_six_window.pdf", "echo_fez_confirm_six_window.tex",
                 "fig1_echo_confirm_rank_correlations.pdf", "fig1_echo_confirm_rank_correlations.svg",
                 "fig2_echo_confirm_per_placement.pdf", "fig2_echo_confirm_per_placement.svg")
APP_PACKAGES = ("osiris_cli", "dnalang", "papers", "experiments")
PROVIDER_CLIENTS = ("qiskit_ibm_runtime", "qiskit_ibm_provider")
REPORTED_DISTS = ("numpy", "scipy", "qiskit", "rustworkx", "dill", "stevedore", "typing_extensions")

HARNESS = r'''
import importlib.machinery, json, os, platform, runpy, sys
from importlib import metadata
ROOT = os.path.realpath(os.getcwd())
APP = set(sys.argv[3].split(",")); PROVIDERS = set(sys.argv[4].split(","))
DISTS = sys.argv[5].split(",")
opened, outside, refused = set(), set(), []
PREFIXES = tuple(sorted({os.path.realpath(p) + os.sep for p in (sys.prefix, sys.base_prefix, sys.exec_prefix)}))

def _inside(p):
    return p == ROOT or p.startswith(ROOT + os.sep)

def _audit(event, args):
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        p = os.path.realpath(os.fsdecode(args[0]))
        if _inside(p):
            if os.path.isfile(p):
                opened.add(os.path.relpath(p, ROOT))
        elif not p.startswith(PREFIXES) and os.path.isfile(p):
            outside.add(p)
    elif event in ("socket.connect", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo"):
        refused.append(event)
        raise PermissionError("reproduction harness: network access refused (" + event + ")")
sys.addaudithook(_audit)

class _Confine:
    """Application packages resolve only inside the rebuilt record; provider clients never resolve."""
    def find_spec(self, name, path=None, target=None):
        top = name.split(".")[0]
        if top in PROVIDERS:
            refused.append("import " + name)
            raise ImportError("reproduction harness: provider client import refused: " + name)
        if top not in APP:
            return None
        search = [ROOT] if path is None else [p for p in path if _inside(os.path.realpath(p))]
        if not search:
            raise ImportError("reproduction harness: " + name + " is not inside the record")
        spec = importlib.machinery.PathFinder.find_spec(name, search)
        if spec is None:
            raise ImportError("reproduction harness: " + name + " is not in the record")
        locs = list(spec.submodule_search_locations or [])
        if (spec.origin and spec.has_location and not _inside(os.path.realpath(spec.origin))) or \
                not all(_inside(os.path.realpath(p)) for p in locs):
            raise ImportError("reproduction harness: " + name + " resolved outside the record")
        return spec
sys.meta_path.insert(0, _Confine())

report, script = sys.argv[1], sys.argv[2]
sys.argv = [script] + sys.argv[6:]
code = 0
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as e:
    code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
finally:
    versions = {"python": platform.python_version(), "implementation": platform.python_implementation(),
                "machine": platform.machine(), "system": platform.system()}
    for d in DISTS:
        try:
            versions[d] = metadata.version(d)
        except metadata.PackageNotFoundError:
            versions[d] = None
    snapshot = {"files_opened": sorted(p for p in opened if "__pycache__" not in p),
                "files_opened_outside_record_and_interpreter": sorted(outside),
                "refused": list(refused), "environment": versions}
    with open(report, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=1, sort_keys=True)
sys.exit(code)
'''


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sums(text: str) -> Tuple[Dict[str, str], List[str]]:
    sums: Dict[str, str] = {}
    problems: List[str] = []
    for i, line in enumerate(text.split("\n"), 1):
        if not line:
            continue
        digest, sep, name = line.partition("  ")
        if not sep or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or "/" in name:
            problems.append(f"{SUMS} line {i}: not '<sha256>  <flat file name>'")
        elif name in sums:
            problems.append(f"{SUMS} line {i}: {name} listed twice")
        elif name == SUMS:
            problems.append(f"{SUMS} lists itself")
        else:
            sums[name] = digest
    return sums, problems


def verify_inventory(record: Path) -> Tuple[Dict[str, str], List[str]]:
    """Every file in the record is listed once with the right sha256, and nothing listed is missing."""
    sums_path = record / SUMS
    if not sums_path.is_file():
        return {}, [f"{SUMS} missing"]
    sums, problems = parse_sums(sums_path.read_text(encoding="utf-8"))
    present = {p.name for p in record.iterdir()}
    for p in record.iterdir():
        if not p.is_file() or p.is_symlink():
            problems.append(f"{p.name}: not a regular file")
    problems += [f"{n}: in the record but not in {SUMS}" for n in sorted(present - set(sums) - {SUMS})]
    problems += [f"{n}: listed in {SUMS} but missing" for n in sorted(set(sums) - present)]
    problems += [f"{n}: sha256 differs from {SUMS}" for n in sorted(set(sums) & present)
                 if (record / n).is_file() and sha256_file(record / n) != sums[n]]
    return sums, problems


def layout_from_manifest(record: Path, sums: Dict[str, str]) -> Tuple[Dict[str, str], List[str]]:
    """upload name -> layout path, from the hashed manifest; every listed file must be placed exactly once."""
    problems: List[str] = []
    if MANIFEST not in sums:
        return {}, [f"{MANIFEST} is not listed in {SUMS}"]
    manifest = json.loads((record / MANIFEST).read_text(encoding="utf-8"))
    layout: Dict[str, str] = {}
    for entry in manifest.get("upload_plan", []):
        name, rel = entry.get("upload_name"), entry.get("layout_path")
        pp = PurePosixPath(str(rel))
        if not isinstance(name, str) or not isinstance(rel, str) or pp.is_absolute() or ".." in pp.parts or not rel:
            problems.append(f"{name!r}: unusable layout_path {rel!r}")
            continue
        if entry.get("sha256") != sums.get(name):
            problems.append(f"{name}: manifest sha256 differs from {SUMS}")
        layout[name] = rel
    expected = set(sums) - {MANIFEST}
    problems += [f"{n}: listed in {SUMS} but not placed by {MANIFEST}" for n in sorted(expected - set(layout))]
    problems += [f"{n}: placed by {MANIFEST} but not listed in {SUMS}" for n in sorted(set(layout) - expected)]
    targets = sorted(layout.values())
    problems += [f"layout path {t} used twice" for t in sorted({t for t in targets if targets.count(t) > 1})]
    return layout, problems


def rebuild(files: Dict[str, Path], root: Path) -> None:
    """Copy each source file to its layout path under an empty `root`."""
    if root.exists():
        raise SystemExit(f"{root} already exists; pass an empty --workdir")
    for rel, src in sorted(files.items()):
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def run_guarded(root: Path, script: str, args: List[str], python: str, timeout: int) -> Dict[str, Any]:
    """Run one archived script under the isolation harness; never inherits the caller's environment."""
    work = root.parent
    harness = work / "_reproduction_harness.py"
    harness.write_text(HARNESS, encoding="utf-8")
    report = work / f"_report_{PurePosixPath(script).stem}.json"
    home = work / "_empty_home"
    home.mkdir(exist_ok=True)
    env = {"PATH": os.defpath, "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "PYTHONHASHSEED": "0", "PYTHONDONTWRITEBYTECODE": "1", "MPLCONFIGDIR": str(home)}
    proc = subprocess.run([python, "-I", str(harness), str(report), str(root / script), ",".join(APP_PACKAGES),
                           ",".join(PROVIDER_CLIENTS), ",".join(REPORTED_DISTS), *args],
                          cwd=root, env=env, capture_output=True, text=True, timeout=timeout)
    rep = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else {}
    return {"script": script, "args": list(args), "exit_code": proc.returncode, **rep,
            "stderr_tail": proc.stderr.strip().splitlines()[-8:]}


def read_lock(text: str) -> Dict[str, str]:
    pins: Dict[str, str] = {}
    for line in text.split("\n"):
        line = line.split("#", 1)[0].strip().rstrip("\\").strip()
        if "==" in line and not line.startswith("-"):
            name, ver = line.split("==", 1)
            pins[name.strip().lower().replace("_", "-")] = ver.split()[0].split(";")[0]
    return pins


def lock_comparison(lock: Dict[str, str], env: Dict[str, Optional[str]]) -> Dict[str, Any]:
    seen = {k.lower().replace("_", "-"): v for k, v in env.items()}
    mism = {k: {"locked": v, "installed": seen.get(k)} for k, v in sorted(lock.items())
            if k in seen and seen.get(k) != v}
    return {"matches_lock": not mism, "differences": mism}


def reproduce(record: Path, workdir: Path, python: str = sys.executable, paper: bool = True,
              timeout: int = 1800) -> Dict[str, Any]:
    record = record.resolve()
    sums, problems = verify_inventory(record)
    layout: Dict[str, str] = {}
    if not problems:
        layout, problems = layout_from_manifest(record, sums)
    result: Dict[str, Any] = {"schema": SCHEMA, "files_in_record": len(sums) + (1 if sums else 0),
                              "inventory_problems": problems}
    if problems:
        result["verdict"] = "NOT_RUN"
        return result
    root = workdir.resolve() / "record_root"
    rebuild({rel: record / name for name, rel in layout.items()}, root)
    numbers_path = root / NUMBERS_LAYOUT
    numbers_path.unlink()  # the analysis must write it, not inherit it
    compute = run_guarded(root, COMPUTE, [], python, timeout)
    compute["numbers_byte_identical"] = (compute["exit_code"] == 0 and numbers_path.is_file()
                                         and sha256_file(numbers_path) == sums[NUMBERS_UPLOAD])
    result["compute"] = compute
    ok = compute["numbers_byte_identical"]
    if paper:
        out = root / "_paper_out"
        gen = run_guarded(root, GENERATOR, ["--paper-only", "--out-dir", str(out)], python, timeout)
        gen["byte_identical"] = {n: gen["exit_code"] == 0 and (out / n).is_file()
                                 and sha256_file(out / n) == sums[n] for n in PAPER_UPLOADS}
        result["paper"] = gen
        ok = ok and all(gen["byte_identical"].values())
    runs = [compute] + ([result["paper"]] if paper else [])
    isolation = {"stubbed_modules": [], "refused": sorted({r for x in runs for r in x.get("refused", [])}),
                 "files_opened_outside_record_and_interpreter": sorted(
                     {p for x in runs for p in x.get("files_opened_outside_record_and_interpreter", [])})}
    result["isolation"] = isolation
    result["environment"] = compute.get("environment", {})
    result["lock"] = lock_comparison(read_lock((record / LOCK).read_text(encoding="utf-8")) if LOCK in sums else {},
                                     result["environment"])
    result["verdict"] = "REPRODUCED" if ok and not isolation["refused"] else "NOT_REPRODUCED"
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--record", type=Path, required=True, help="directory holding every file of the record")
    ap.add_argument("--workdir", type=Path, help="empty directory to rebuild in (default: a temporary directory)")
    ap.add_argument("--python", default=sys.executable, help="interpreter with the locked dependencies")
    ap.add_argument("--no-paper", action="store_true", help="reproduce the numbers only")
    ap.add_argument("--out", type=Path, help="write the JSON result here")
    args = ap.parse_args()
    if args.workdir is not None:
        res = reproduce(args.record, args.workdir, args.python, not args.no_paper)
    else:
        with tempfile.TemporaryDirectory(prefix="echo_repro_") as d:
            res = reproduce(args.record, Path(d), args.python, not args.no_paper)
    text = json.dumps(res, indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text, end="")
    sys.exit(0 if res["verdict"] == "REPRODUCED" else 1)


if __name__ == "__main__":
    main()
