"""ADV-2 benchmark runner: solver proposal -> bounded local run -> independent check -> private receipt.

  python -m adv2.benchmark run P1.qasm --problem-id P1 [--proposal proposal.json]
  python -m adv2.benchmark rows RECEIPT --out rows.private.json       # rows for the Workbench's private tables
  python -m adv2.benchmark summary RECEIPT --approval approval.json   # public summary, operator-approved only

A model (the Workbench Copilot) may propose which methods to run. The proposal is data: unknown fields, out-of-range
values and anything that looks like an answer are refused, and it cannot set the budget. Receipts hold the answer, so
they go to ``$OSIRIS_HOME/adv2/receipts`` with owner-only permissions and the answer is not printed. There is no
submission code: submitting to a challenge is a manual operator step.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import secrets
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from adv2 import solver

REPO_ROOT = Path(__file__).resolve().parent.parent
RECEIPT_SCHEMA = "osiris.adv2.peaked_benchmark.v1"
PROPOSAL_SCHEMA = "osiris.adv2.solver_proposal.v1"
SUMMARY_SCHEMA = "osiris.adv2.peaked_summary.v1"
EXECUTION_CLASS = "CLASSICAL_SIMULATOR"
MAX_QASM_BYTES = 16 * 2 ** 20
MAX_STEPS = 8
SOLVE_SHARE = 0.75  # of the wall budget; the rest is kept for the independent check
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_MARK = "ADV2\t"


class ProposalError(ValueError):
    """A solver proposal that is not exactly what the runner accepts."""


class NotApproved(ValueError):
    """A public summary was asked for without a matching operator approval."""


@dataclass(frozen=True)
class Budget:
    wall_s: float = 600.0
    memory_mb: int = 4096
    threads: int = 8


# --- proposals ------------------------------------------------------------------------------------------------

# method -> parameter -> (type, minimum, maximum, default)
STEP_FIELDS = {
    "exact": {"limit": (int, 1, 28, 26)},
    "light_cone": {"limit": (int, 1, 28, 24)},
    "pauli": {"eps": (float, 1e-12, 0.1, 1e-5), "max_terms": (int, 1, 2 ** 20, 2 ** 15)},
    "mps": {"chi": (int, 1, 1024, 64), "shots": (int, 1, 100_000, 1000), "seed": (int, 0, 2 ** 31 - 1, 7)},
}
DEFAULT_PROPOSAL = {
    "schema": PROPOSAL_SCHEMA, "proposed_by": "default-policy",
    "steps": [{"method": "exact"}, {"method": "mps", "chi": 64}, {"method": "light_cone"},
              {"method": "mps", "chi": 256}, {"method": "pauli"}],
}


def validate_proposal(obj: object) -> Dict:
    """The proposal with every default filled in, or ProposalError."""
    if not isinstance(obj, dict) or set(obj) != {"schema", "proposed_by", "steps"}:
        raise ProposalError("a proposal has exactly the fields schema, proposed_by and steps")
    if obj["schema"] != PROPOSAL_SCHEMA:
        raise ProposalError(f"schema must be {PROPOSAL_SCHEMA}")
    by, steps = obj["proposed_by"], obj["steps"]
    if not isinstance(by, str) or not re.fullmatch(r"[\w.:/@-]{1,80}", by):
        raise ProposalError("proposed_by must be a short identifier")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ProposalError(f"steps must list 1 to {MAX_STEPS} methods")
    out: List[Dict] = []
    for step in steps:
        method = step.get("method") if isinstance(step, dict) else None
        if not isinstance(method, str) or method not in STEP_FIELDS:
            raise ProposalError(f"unknown method; choose from {', '.join(sorted(STEP_FIELDS))}")
        fields = STEP_FIELDS[method]
        extra = set(step) - set(fields) - {"method"}
        if extra:
            raise ProposalError(f"{method}: unknown field {sorted(extra)[0]!r}")
        clean: Dict = {"method": method}
        for name, (kind, lo, hi, default) in fields.items():
            v = step.get(name, default)
            ok = isinstance(v, (int, float)) if kind is float else isinstance(v, int)
            if not ok or isinstance(v, bool) or not lo <= v <= hi:
                raise ProposalError(f"{method}.{name} must be {kind.__name__} in [{lo}, {hi}]")
            clean[name] = kind(v)
        if clean in out or (method != "mps" and any(s["method"] == method for s in out)):
            raise ProposalError(f"{method} is listed twice")
        out.append(clean)
    return {"schema": PROPOSAL_SCHEMA, "proposed_by": by, "steps": out}


# --- child process --------------------------------------------------------------------------------------------

def _emit(event: Dict) -> None:
    sys.stdout.write(_MARK + json.dumps(event) + "\n")
    sys.stdout.flush()


def _run_step(p: "solver.Prepared", step: Dict, memory_mb: int) -> Dict:
    kw = {k: v for k, v in step.items() if k != "method"}
    if step["method"] == "exact":
        # Aer's state, a copy and the probabilities: about 40 bytes per amplitude. Keep a third of the budget free.
        fits = 0
        while 40 * 2 ** (fits + 1) <= memory_mb * 2 ** 20 * 2 / 3:
            fits += 1
        return solver.exact_peak(p, min(kw["limit"], fits))
    fn = {"light_cone": solver.light_cone_marginals, "pauli": solver.pauli_marginals, "mps": solver.mps_sample}
    return fn[step["method"]](p, **kw)


def _child(mode: str) -> int:
    job = json.loads(sys.stdin.read())
    import resource
    cap = int(job["memory_mb"]) * 2 ** 20
    resource.setrlimit(resource.RLIMIT_DATA, (cap, cap))
    try:
        if mode == "check":
            from adv2 import check
            _emit({"event": "check", "result": check.check_candidate(
                job["qasm"], job["candidate"], solver_methods=job["solver_methods"])})
            return 0
        p = solver.prepare(solver.load(job["qasm"]))
        _emit({"event": "circuit", "n": p.n, "source_ops": p.source_ops, "native_ops": p.native_ops,
               "native_depth": p.depth, "measured_clbit": p.measured_clbit, "num_clbits": p.num_clbits})
        for step in job["steps"]:
            try:
                r = _run_step(p, step, int(job["memory_mb"]))
            except MemoryError:
                r = {"status": "OUT_OF_MEMORY"}
            except Exception as e:  # one method failing must not lose the others
                text = f"{type(e).__name__}: {e}"
                r = {"status": "OUT_OF_MEMORY" if "bad_alloc" in text or "nsufficient memory" in text else "ERROR",
                     "reason": text[:200]}
            _emit({"event": "step", "step": step, "result": r})
            if step["method"] == "exact" and solver.proposal("exact", r):
                break
        _emit({"event": "done", "peak_rss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss})
        return 0
    except MemoryError:
        _emit({"event": "out_of_memory"})
        return 3
    except Exception as e:
        # every parser and lowering failure is a property of the input file
        kind = "unsupported" if isinstance(e, solver.UnsupportedCircuit) or "QASM" in type(e).__name__ else "error"
        _emit({"event": kind, "reason": f"{type(e).__name__}: {str(e)[:200]}"})
        return 4


def _spawn(mode: str, job: Dict, wall_s: float, budget: Budget) -> Tuple[List[Dict], Optional[int], float]:
    """(events, exit code or None when the wall budget ran out, seconds)."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "VIRTUAL_ENV") if k in os.environ}
    env.update(OMP_NUM_THREADS=str(budget.threads), OPENBLAS_NUM_THREADS=str(budget.threads),
               QISKIT_PARALLEL="FALSE", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    t0 = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-m", "adv2.benchmark", "--child", mode], cwd=str(REPO_ROOT), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            start_new_session=True, encoding="utf-8")
    code: Optional[int]
    try:
        out, _ = proc.communicate(json.dumps(dict(job, memory_mb=budget.memory_mb)), timeout=max(wall_s, 0.01))
        code = proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        code = None
    events = []
    for line in out.split("\n")[:-1]:  # an unterminated last line was cut off by the kill
        if line.startswith(_MARK):
            events.append(json.loads(line[len(_MARK):]))
    return events, code, time.monotonic() - t0


# --- receipt --------------------------------------------------------------------------------------------------

def _jcs(obj: object) -> bytes:
    import rfc8785
    return bytes(rfc8785.dumps(obj))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(*args: str) -> Optional[str]:
    try:
        r = subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _source() -> Dict:
    files = sorted([*REPO_ROOT.glob("adv2/*.py"), REPO_ROOT / "adv0/attacks.py", REPO_ROOT / "adv0/peaked.py"])
    dirty = _git("status", "--porcelain", "--", "adv0", "adv2")
    return {"commit": _git("rev-parse", "HEAD"), "dirty": None if dirty is None else bool(dirty),
            "source_sha256": _sha(_jcs({f.relative_to(REPO_ROOT).as_posix(): _sha(f.read_bytes()) for f in files}))}


def _versions() -> Dict:
    from importlib.metadata import PackageNotFoundError, version
    out = {"python": platform.python_version(), "machine": platform.machine()}
    for pkg in ("qiskit", "qiskit-aer", "numpy", "pytket"):
        try:
            out[pkg] = version(pkg)
        except PackageNotFoundError:
            out[pkg] = "absent"
    return out


def decide(methods: Dict[str, Dict], check: Dict) -> Dict:
    """The candidate row: the solver's verdict, downgraded by the check where the check disagrees."""
    v = solver.classify(methods)
    s, level = v["peak_q0_first"], check["level"]
    refuted = level == "CANDIDATE_REFUTED"
    if s is None or refuted:
        kind = "unresolved"
    elif v["classification"] == "EXACT_PEAK" or level == "GLOBAL_PEAK_VERIFIED":
        kind = "exact"
    else:
        kind = "approximate"
    value, value_kind = None, None
    if kind != "unresolved":
        if "p_candidate" in check:
            value, value_kind = check["p_candidate"], "exact_probability"
        elif v.get("p_peak") is not None:
            value, value_kind = v["p_peak"], "exact_probability"
        elif "mps" in v["supported_by"]:
            value, value_kind = methods["mps"]["freq"], "sample_frequency"
    if value is not None:
        value = min(max(value, 0.0), 1.0)  # rounding can leave a probability a hair above 1
    caveats = list(v["caveats"])
    if refuted:
        caveats.append("the independent check found a more likely string than the solver's candidate")
    return {"bitstring": None if kind == "unresolved" else s, "bit_order": "q0_first", "result_kind": kind,
            "value": value, "value_kind": value_kind, "solver_verdict": v["classification"],
            "supported_by": v["supported_by"], "verification_method": check.get("method"),
            "verification_level": level, "caveats": caveats}


def run_benchmark(raw: bytes, problem_id: str, proposal: Optional[Dict] = None, budget: Budget = Budget()) -> Dict:
    """Run one circuit and return its private receipt (which contains the answer)."""
    if not _ID.fullmatch(problem_id):
        raise ValueError("problem id: letters, digits, dot, dash and underscore only")
    if len(raw) > MAX_QASM_BYTES:
        raise ValueError(f"circuit file exceeds {MAX_QASM_BYTES} bytes")
    prop = validate_proposal(DEFAULT_PROPOSAL if proposal is None else proposal)
    text = raw.decode("utf-8")
    started, t0 = _utc(), time.monotonic()
    events, code, _ = _spawn("solve", {"qasm": text, "steps": prop["steps"]}, budget.wall_s * SOLVE_SHARE, budget)
    by = {e["event"]: e for e in events}
    steps = [{"step": e["step"], "result": e["result"]} for e in events if e["event"] == "step"]
    reason = None
    if code is None:
        status, reason = "STOPPED_BUDGET", "max_wall_s"
    elif "unsupported" in by:
        status, reason = "UNSUPPORTED", by["unsupported"]["reason"]
    elif "out_of_memory" in by or any(s["result"]["status"] == "OUT_OF_MEMORY" for s in steps):
        status, reason = "STOPPED_BUDGET", "max_memory"
    elif "done" not in by:
        status, reason = "FAILED", by.get("error", {}).get("reason", f"solver process exited {code}")
    else:
        status = "SUCCEEDED"

    methods: Dict[str, Dict] = {}
    for s in steps:
        m, r = s["step"]["method"], s["result"]
        if r["status"] == "OK" and (m != "mps" or r["chi"] >= methods.get("mps", {}).get("chi", 0)):
            methods[m] = r  # the widest MPS that finished is the MPS proposal
    candidate = solver.classify(methods)["peak_q0_first"]
    check: Dict = {"level": "NOT_RUN", "reason": "no candidate to check"}
    if candidate is not None:
        left = budget.wall_s - (time.monotonic() - t0)
        ev, rc, _ = _spawn("check", {"qasm": text, "candidate": candidate, "solver_methods": sorted(methods)},
                           left, budget)
        done = [e["result"] for e in ev if e["event"] == "check"]
        check = done[0] if done else {"level": "NOT_RUN", "reason": "max_wall_s" if rc is None else f"exit {rc}"}
    runtime = time.monotonic() - t0

    peak = decide(methods, check)
    circuit = by.get("circuit", {})
    s = peak["bitstring"]
    peak["bitstring_qiskit"] = solver.qiskit_order(s) if s else None
    peak["bitstring_clbits"] = solver.clbit_order(s, circuit["measured_clbit"], circuit["num_clbits"]) if s else None
    versions = _versions()
    instance = {"portal_problem_id": problem_id, "qasm_sha256": _sha(raw), "qasm_bytes": len(raw),
                "qubit_count": circuit.get("n"), "parser": "qiskit", "parser_version": versions["qiskit"],
                "bit_order": "q0_first"}
    run = {"source": _source(), "proposal": prop, "backend": "qiskit-aer", "versions": versions,
           "execution_class": EXECUTION_CLASS, "limits": asdict(budget), "status": status, "status_reason": reason}
    # What a rerun must reproduce: no clocks, memory readings or salt. Floats are kept to 12 significant digits,
    # because the last bits of a probability may differ between machines.
    core = {"schema": RECEIPT_SCHEMA, "circuit_instance": instance, "solver_run": run,
            "peak_candidate": dict(peak, value=None if peak["value"] is None else f"{peak['value']:.11e}")}
    salt = secrets.token_hex(32)
    receipt = {
        "schema": RECEIPT_SCHEMA, "private": True, "circuit_instance": instance,
        "circuit": {k: circuit.get(k) for k in ("source_ops", "native_ops", "native_depth")},
        "solver_run": dict(run, runtime_s=round(runtime, 3), peak_rss_kb=by.get("done", {}).get("peak_rss_kb"),
                           started_utc=started, finished_utc=_utc()),
        "steps": steps, "check": check, "peak_candidate": peak,
        "submission": {"submitted": False, "policy": "manual operator step"},
        "core_sha256": _sha(_jcs(core)), "salt": salt,
        # salted, because a bare hash of a short bitstring can be reversed by trying them all
        "answer_commitment": _sha(_jcs({"salt": salt, "qasm_sha256": instance["qasm_sha256"], "bitstring": s}))
        if s else None,
    }
    receipt["receipt_sha256"] = _sha(_jcs(receipt))
    return receipt


def verify_receipt(receipt: Dict) -> None:
    body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    if receipt.get("schema") != RECEIPT_SCHEMA or receipt.get("receipt_sha256") != _sha(_jcs(body)):
        raise ValueError("not an intact ADV-2 receipt")


def to_rows(receipt: Dict) -> Dict[str, Dict]:
    """Rows for the private Workbench tables in adv2/sql. Never includes a submission: that row is the operator's."""
    verify_receipt(receipt)
    c, r, p = receipt["circuit_instance"], receipt["solver_run"], receipt["peak_candidate"]
    mps = [s["step"] for s in receipt["steps"] if s["step"]["method"] == "mps"]
    last = mps[-1] if mps else {}
    return {
        "circuit_instances": {k: c[k] for k in ("portal_problem_id", "qasm_sha256", "qubit_count", "parser",
                                                "parser_version", "bit_order")},
        "solver_runs": {
            "qasm_sha256": c["qasm_sha256"], "receipt_sha256": receipt["receipt_sha256"],
            "core_sha256": receipt["core_sha256"], "solver_commit": r["source"]["commit"],
            "solver_dirty": r["source"]["dirty"], "solver_source_sha256": r["source"]["source_sha256"],
            "proposed_by": r["proposal"]["proposed_by"], "config": r["proposal"], "backend": r["backend"],
            "backend_version": r["versions"]["qiskit-aer"], "seed": last.get("seed"), "shots": last.get("shots"),
            "limits": r["limits"], "runtime_s": r["runtime_s"], "status": r["status"],
            "status_reason": r["status_reason"], "execution_class": r["execution_class"],
            "finished_at": r["finished_utc"]},
        "peak_candidates": {
            "receipt_sha256": receipt["receipt_sha256"], "bitstring": p["bitstring"], "value": p["value"],
            "value_kind": p["value_kind"], "result_kind": p["result_kind"],
            "verification_method": p["verification_method"], "verification_level": p["verification_level"]},
    }


def public_summary(receipt: Dict, approval: object) -> Dict:
    """A summary safe to publish. Built field by field, so a new receipt field stays private by default."""
    verify_receipt(receipt)
    if not isinstance(approval, dict) or set(approval) != {"approved_by", "approved_utc", "receipt_sha256"}:
        raise NotApproved("an approval has exactly approved_by, approved_utc and receipt_sha256")
    if approval["receipt_sha256"] != receipt["receipt_sha256"]:
        raise NotApproved("the approval is for a different receipt")
    if not str(approval["approved_by"]).strip() or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ",
                                                                   str(approval["approved_utc"])):
        raise NotApproved("the approval needs a name and a UTC time")
    c, r, p = receipt["circuit_instance"], receipt["solver_run"], receipt["peak_candidate"]
    return {
        "schema": SUMMARY_SCHEMA, "portal_problem_id": c["portal_problem_id"], "qubit_count": c["qubit_count"],
        "qasm_sha256": c["qasm_sha256"], "status": r["status"], "result_kind": p["result_kind"],
        "verification_level": p["verification_level"], "methods": sorted(p["supported_by"]),
        "execution_class": r["execution_class"], "limits": r["limits"], "runtime_s": r["runtime_s"],
        "solver_commit": r["source"]["commit"], "answer": "withheld",
        "answer_commitment": receipt["answer_commitment"], "approved_utc": approval["approved_utc"],
        "note": "Classical simulation. Not evidence for or against quantum advantage.",
    }


# --- CLI ------------------------------------------------------------------------------------------------------

def write_private(path: Path, obj: object) -> None:
    """New file, readable by the owner only. Never overwrites."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, indent=1, sort_keys=True) + "\n")


def receipt_dir() -> Path:
    return (Path(os.environ.get("OSIRIS_HOME") or Path.home() / ".osiris") / "adv2" / "receipts").resolve()


def _read_json(path: Path) -> Dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--child"]:
        return _child(argv[1])
    ap = argparse.ArgumentParser(prog="python -m adv2.benchmark")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("run", help="solve one circuit and write a private receipt")
    a.add_argument("qasm", type=Path)
    a.add_argument("--problem-id", required=True)
    a.add_argument("--proposal", type=Path, help="solver proposal JSON (default: the built-in policy)")
    a.add_argument("--wall-s", type=float, default=Budget.wall_s)
    a.add_argument("--memory-mb", type=int, default=Budget.memory_mb)
    a.add_argument("--threads", type=int, default=Budget.threads)
    a.add_argument("--out", type=Path, help="receipt directory (default: $OSIRIS_HOME/adv2/receipts)")
    a.add_argument("--show-answer", action="store_true", help="print the candidate bitstring")
    b = sub.add_parser("rows", help="write the private Workbench rows for a receipt")
    b.add_argument("receipt", type=Path)
    b.add_argument("--out", type=Path, required=True)
    c = sub.add_parser("summary", help="print the public summary of an operator-approved receipt")
    c.add_argument("receipt", type=Path)
    c.add_argument("--approval", type=Path, required=True)
    o = ap.parse_args(argv)
    try:
        if o.cmd == "rows":
            write_private(o.out, to_rows(_read_json(o.receipt)))
            print(f"rows -> {o.out}")
            return 0
        if o.cmd == "summary":
            print(json.dumps(public_summary(_read_json(o.receipt), _read_json(o.approval)), indent=1, sort_keys=True))
            return 0
        r = run_benchmark(o.qasm.read_bytes(), o.problem_id, _read_json(o.proposal) if o.proposal else None,
                          Budget(o.wall_s, o.memory_mb, o.threads))
    except (ValueError, OSError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    dest = (o.out or receipt_dir()) / f"{o.problem_id}.{r['receipt_sha256'][:12]}.private.json"
    write_private(dest, r)
    run, p = r["solver_run"], r["peak_candidate"]
    print(f"{o.problem_id}: {run['status']}{' (' + run['status_reason'] + ')' if run['status_reason'] else ''}  "
          f"n={r['circuit_instance']['qubit_count']}  result={p['result_kind']}  check={p['verification_level']}  "
          f"{run['runtime_s']}s")
    if o.show_answer and p["bitstring"]:
        print(f"answer: q0_first={p['bitstring']}  qiskit={p['bitstring_qiskit']}")
    elif p["bitstring"]:
        print("answer: withheld (in the private receipt; --show-answer prints it)")
    print(f"receipt: {dest}")
    return 0 if p["bitstring"] else 2


if __name__ == "__main__":
    sys.exit(main())
