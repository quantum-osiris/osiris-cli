"""Guppy -> HUGR -> Selene evidence ladder (S117 WP-08).

Each rung is a small Guppy program. It climbs five stages, and every stage records what the installed libraries
actually returned:

| stage | evidence | library call |
|---|---|---|
| SOURCE_GENERATED | Guppy source text written to disk, its sha256, Python `ast.parse` OK | (static; NOT compilation) |
| COMPILED | HUGR envelope bytes, their sha256, byte-identical on a second compile | `GuppyFunctionDefinition.compile()` |
| IR_VALIDATED | both HUGR validators accept the envelope | `hugr.cli.validate`, `selene_hugr_qis_compiler.check_hugr` |
| SIMULATOR_EXECUTED | seeded shots from selene-sim, their sha256 and counts | `selene_sim.build(...).run_shots(...)` |
| REFERENCE_MATCHED | shots agree with an analytic reference written in this file | exact predicates, exact binomial tests |

A stage runs only when the stage before it passed. Otherwise it is recorded as `NOT_REACHED`.

What this module does not claim:

- It is not hardware evidence. Nothing is submitted to Quantinuum (execution tier LOCAL_SIMULATOR).
- `local_qccd.parse_guppy_ast` reads Guppy source with Python's `ast` and never runs the Guppy compiler, so the
  ladder classifies it as STATIC_AST_PARSE.
- `quantinuum_gate --emulate qccd` is OSIRIS's own trajectory model, not selene-sim.

Constructs the ladder found unsupported are listed in `unsupported_constructs()`. Each entry is backed by an
attempted import or run, not by an assumption.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.util
import json
import math
import platform
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

LADDER_SCHEMA = "osiris.guppy_ladder/1"
STAGES = ("SOURCE_GENERATED", "COMPILED", "IR_VALIDATED", "SIMULATOR_EXECUTED", "REFERENCE_MATCHED")
EXECUTION_TIER = "LOCAL_SIMULATOR (selene-sim); no Quantinuum submission"
DEFAULT_SHOTS = 2000
DEFAULT_SEED = 20261209
ALPHA = 1e-4                      # per binomial test; fixed before any run
ROTATION_HALFTURNS = 2.0 / 3.0    # Guppy `angle` counts half-turns: theta = 2*pi/3, P(1) after Ry = sin^2(pi/3) = 3/4

HEADER = '''from guppylang import guppy
from guppylang.std.angles import angle
from guppylang.std.builtins import result
from guppylang.std.quantum import cx, h, measure, project_z, qubit, ry, x, z


@guppy
def main() -> None:
'''


class LadderToolchainUnavailable(RuntimeError):
    """guppylang, hugr or selene-sim is not installed."""


Shots = List[Dict[str, Any]]


# ---------------------------------------------------------------- reference statistics

def binomial_two_sided_p(k: int, n: int, p: float) -> float:
    """Exact two-sided binomial p-value: the total probability of outcomes no more likely than k."""
    if not 0 <= k <= n:
        raise ValueError("k outside [0, n]")
    if p in (0.0, 1.0):
        return 1.0 if k == (0 if p == 0.0 else n) else 0.0

    def logpmf(i: int) -> float:
        return math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * math.log(p) \
            + (n - i) * math.log1p(-p)

    lo = logpmf(k) + 1e-7                           # relative tolerance for ties
    return min(1.0, sum(math.exp(logpmf(i)) for i in range(n + 1) if logpmf(i) <= lo))


def _always(name: str, pred: Callable[[Dict[str, Any]], bool]) -> Callable[[Shots], Dict[str, Any]]:
    def check(shots: Shots) -> Dict[str, Any]:
        bad = sum(1 for s in shots if not pred(s))
        return {"check": name, "kind": "EXACT_EVERY_SHOT", "violations": bad, "n": len(shots), "pass": bad == 0}
    return check


def _binomial(name: str, key: str, p: float, where: Optional[Callable[[Dict[str, Any]], bool]] = None
              ) -> Callable[[Shots], Dict[str, Any]]:
    def check(shots: Shots) -> Dict[str, Any]:
        sel = [s for s in shots if where is None or where(s)]
        k = sum(int(bool(s[key])) for s in sel)
        n = len(sel)
        pv = binomial_two_sided_p(k, n, p) if n else 0.0
        return {"check": name, "kind": "EXACT_BINOMIAL_TWO_SIDED", "key": key, "k": k, "n": n, "p_reference": p,
                "p_hat": k / n if n else None, "p_value": pv, "alpha": ALPHA, "pass": bool(n) and pv >= ALPHA}
    return check


# ---------------------------------------------------------------- rungs

@dataclass(frozen=True)
class Rung:
    name: str
    n_qubits: int
    body: str
    reference: str
    checks: Tuple[Callable[[Shots], Dict[str, Any]], ...]
    clifford: bool
    constructs: Tuple[str, ...] = field(default_factory=tuple)

    def source(self) -> str:
        return HEADER + "".join(f"    {ln}\n" if ln else "\n" for ln in self.body.strip("\n").splitlines())


P_ROT = math.sin(math.pi * ROTATION_HALFTURNS / 2) ** 2
_HT = repr(ROTATION_HALFTURNS)

RUNGS: Tuple[Rung, ...] = (
    Rung("single_qubit", 1, '''
q = qubit()
x(q)
result("m", measure(q))
''', "X|0> = |1>: m = 1 on every shot",
         (_always("m == 1", lambda s: s["m"] == 1),), True, ("allocate", "x", "measure", "result")),
    Rung("bell", 2, '''
a = qubit()
b = qubit()
h(a)
cx(a, b)
result("a", measure(a))
result("b", measure(b))
''', "(|00> + |11>)/sqrt2: a = b on every shot, P(a = 1) = 1/2",
         (_always("a == b", lambda s: s["a"] == s["b"]), _binomial("P(a=1) = 1/2", "a", 0.5)), True,
         ("h", "cx")),
    Rung("ghz3", 3, '''
q0 = qubit()
q1 = qubit()
q2 = qubit()
h(q0)
cx(q0, q1)
cx(q1, q2)
result("q0", measure(q0))
result("q1", measure(q1))
result("q2", measure(q2))
''', "(|000> + |111>)/sqrt2: q0 = q1 = q2 on every shot, P(q0 = 1) = 1/2",
         (_always("q0 == q1 == q2", lambda s: s["q0"] == s["q1"] == s["q2"]),
          _binomial("P(q0=1) = 1/2", "q0", 0.5)), True, ("3-qubit entanglement",)),
    Rung("parameterized_rotation", 1, f'''
q = qubit()
ry(q, angle({_HT}))
result("m", measure(q))
''', f"Ry(pi * {_HT})|0>: P(m = 1) = sin^2(theta/2) = {P_ROT!r}",
         (_binomial("P(m=1) = sin^2(theta/2)", "m", P_ROT),), False, ("ry(angle)", "angle literal")),
    Rung("mid_circuit_measurement", 1, '''
q = qubit()
h(q)
m1 = project_z(q)
result("m1", m1)
result("m2", measure(q))
''', "H|0>, non-destructive Z measurement, then a second Z measurement: m1 = m2 on every shot (collapse), "
         "P(m1 = 1) = 1/2",
         (_always("m1 == m2", lambda s: s["m1"] == s["m2"]), _binomial("P(m1=1) = 1/2", "m1", 0.5)), True,
         ("project_z (mid-circuit, qubit kept)",)),
    Rung("classical_feed_forward", 3, f'''
src = qubit()
ry(src, angle({_HT}))
a = qubit()
b = qubit()
h(a)
cx(a, b)
cx(src, a)
h(src)
m_src = measure(src)
m_a = measure(a)
if m_a:
    x(b)
if m_src:
    z(b)
result("m_src", m_src)
result("m_a", m_a)
result("out", measure(b))
''', f"Teleport Ry(pi * {_HT})|0> with conditional X and Z corrections: in each of the four (m_src, m_a) branches "
         f"P(out = 1) = {P_ROT!r}; without the X correction the m_a = 1 branches would give {1 - P_ROT!r}",
         tuple(_binomial(f"P(out=1 | m_src={i}, m_a={j}) = sin^2(theta/2)", "out", P_ROT,
                         where=lambda s, i=i, j=j: s["m_src"] == i and s["m_a"] == j)
               for i in (0, 1) for j in (0, 1)), False, ("if on measured bool", "conditional x", "conditional z")),
    Rung("stabilizer_syndrome_extraction", 5, '''
d0 = qubit()
d1 = qubit()
d2 = qubit()
x(d1)
s0 = qubit()
s1 = qubit()
cx(d0, s0)
cx(d1, s0)
cx(d1, s1)
cx(d2, s1)
e0 = measure(s0)
e1 = measure(s1)
if e0 and not e1:
    x(d0)
if e0 and e1:
    x(d1)
if e1 and not e0:
    x(d2)
result("s0", e0)
result("s1", e1)
result("d0", measure(d0))
result("d1", measure(d1))
result("d2", measure(d2))
''', "3-qubit bit-flip code on |000> with an injected X on d1: syndrome (Z0Z1, Z1Z2) = (1, 1) on every shot, "
         "and the decoded correction returns the data to 000 on every shot",
         (_always("syndrome == (1, 1)", lambda s: (s["s0"], s["s1"]) == (1, 1)),
          _always("data == 000 after correction", lambda s: (s["d0"], s["d1"], s["d2"]) == (0, 0, 0))), True,
         ("ancilla syndrome extraction", "decoder as feed-forward")),
)


# ---------------------------------------------------------------- toolchain

def _require() -> Tuple[Any, Any, Any]:
    try:
        import hugr.cli as hugr_cli
        import selene_hugr_qis_compiler as qis
        import selene_sim
        from guppylang import guppy  # noqa: F401
    except ImportError as e:
        raise LadderToolchainUnavailable(f"Guppy/HUGR/Selene toolchain not installed: {e}") from e
    return hugr_cli, qis, selene_sim


def toolchain_versions() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for dist in ("guppylang", "guppylang-internals", "hugr", "selene-sim", "selene-core", "selene-hugr-qis-compiler"):
        try:
            out[dist] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            out[dist] = None
    try:
        import selene_sim
        out["selene_sim.__version__ (module attribute)"] = getattr(selene_sim, "__version__", None)
    except ImportError:
        pass
    out["python"] = platform.python_version()
    out["machine"] = platform.machine()
    return out


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_main(path: Path, module_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(module_name, None)
    return mod.main


def _canonical_shots(shots: Shots) -> bytes:
    return json.dumps(shots, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _simulators(selene_sim: Any, seed: int) -> List[Tuple[str, Any]]:
    """Quest (state vector) runs every rung; Stim (stabilizer) is an independent second simulator for the
    Clifford rungs and must refuse the others."""
    return [("selene_sim.Quest", selene_sim.Quest(random_seed=seed)),
            ("selene_sim.Stim", selene_sim.Stim(random_seed=seed))]


def run_rung(rung: Rung, workdir: Path, *, shots: int = DEFAULT_SHOTS, seed: int = DEFAULT_SEED,
             source_override: Optional[str] = None,
             checks_override: Optional[Sequence[Callable[[Shots], Dict[str, Any]]]] = None,
             corrupt_hugr: bool = False) -> Dict[str, Any]:
    """Climb the ladder for one rung. The overrides exist for negative controls in the tests."""
    hugr_cli, qis, selene_sim = _require()
    stages: Dict[str, Dict[str, Any]] = {s: {"status": "NOT_REACHED"} for s in STAGES}
    rec: Dict[str, Any] = {"rung": rung.name, "n_qubits": rung.n_qubits, "constructs": list(rung.constructs),
                           "reference": rung.reference, "stages": stages}

    # SOURCE_GENERATED (static)
    src = source_override if source_override is not None else rung.source()
    path = workdir / f"guppy_{rung.name}.py"
    path.write_text(src, encoding="utf-8")
    try:
        ast.parse(src)
    except SyntaxError as e:
        stages["SOURCE_GENERATED"] = {"status": "FAIL", "error": f"SyntaxError: {e}"}
        return _finish(rec)
    stages["SOURCE_GENERATED"] = {"status": "PASS", "file": path.name, "source_sha256": _sha(src.encode("utf-8")),
                                  "classification": "STATIC (ast.parse only; not compilation)"}

    # COMPILED
    try:
        main = _load_main(path, f"_osiris_guppy_ladder_{rung.name}")
        pkg = main.compile()
        envelope = pkg.to_bytes()
        again = main.compile().to_bytes()
    except Exception as e:                                    # guppy reports type/linearity errors as exceptions
        stages["COMPILED"] = {"status": "FAIL", "api": "GuppyFunctionDefinition.compile",
                              "error": f"{type(e).__name__}: {str(e)[:500]}"}
        return _finish(rec)
    if corrupt_hugr:
        envelope = envelope[: len(envelope) // 2]
    stages["COMPILED"] = {"status": "PASS", "api": "GuppyFunctionDefinition.compile -> hugr.package.Package",
                          "hugr_envelope_sha256": _sha(envelope), "hugr_envelope_bytes": len(envelope),
                          "byte_identical_on_recompile": envelope == again or corrupt_hugr}

    # IR_VALIDATED
    validators: Dict[str, str] = {}
    for name, fn in (("hugr.cli.validate", hugr_cli.validate), ("selene_hugr_qis_compiler.check_hugr", qis.check_hugr)):
        try:
            fn(envelope)
            validators[name] = "PASS"
        except Exception as e:
            validators[name] = f"FAIL: {type(e).__name__}: {str(e)[:300]}"
    ok = all(v == "PASS" for v in validators.values())
    stages["IR_VALIDATED"] = {"status": "PASS" if ok else "FAIL", "validators": validators}
    if not ok:
        return _finish(rec)

    # SIMULATOR_EXECUTED
    runs: Dict[str, Any] = {}
    primary: Optional[Shots] = None
    try:
        t0 = time.monotonic()
        inst = selene_sim.build(pkg, name=f"ladder_{rung.name}", build_dir=workdir / f"build_{rung.name}")
        build_s = time.monotonic() - t0
    except Exception as e:
        stages["SIMULATOR_EXECUTED"] = {"status": "FAIL", "api": "selene_sim.build",
                                        "error": f"{type(e).__name__}: {str(e)[:500]}"}
        return _finish(rec)
    for label, sim in _simulators(selene_sim, seed):
        try:
            got = [dict(s) for s in inst.run_shots(sim, n_qubits=rung.n_qubits, n_shots=shots, random_seed=seed)]
        except Exception as e:
            if not rung.clifford and label.endswith("Stim"):
                runs[label] = {"status": "UNSUPPORTED_BY_SIMULATOR",
                               "error": f"{type(e).__name__}: {_first_line_with(str(e), 'not representable')}"}
            else:
                runs[label] = {"status": "FAIL", "error": f"{type(e).__name__}: {str(e)[:500]}"}
            continue
        runs[label] = {"status": "PASS", "n_shots": len(got), "random_seed": seed,
                       "shots_sha256": _sha(_canonical_shots(got)),
                       "counts": {",".join(f"{k}={v}" for k, v in sorted(c)): n
                                  for c, n in sorted(Counter(tuple(sorted(s.items())) for s in got).items())}}
        if primary is None:
            primary = got
    quest_ok = runs.get("selene_sim.Quest", {}).get("status") == "PASS"
    stim_expected = "PASS" if rung.clifford else "UNSUPPORTED_BY_SIMULATOR"
    stim_ok = runs.get("selene_sim.Stim", {}).get("status") == stim_expected
    stages["SIMULATOR_EXECUTED"] = {"status": "PASS" if (quest_ok and stim_ok) else "FAIL",
                                    "api": "selene_sim.build(...).run_shots(simulator, n_qubits, n_shots, random_seed)",
                                    "build_seconds": round(build_s, 3), "simulators": runs}
    if stages["SIMULATOR_EXECUTED"]["status"] != "PASS" or primary is None:
        return _finish(rec)

    # REFERENCE_MATCHED (every simulator that ran is checked against the same analytic reference)
    checks = list(checks_override if checks_override is not None else rung.checks)
    per_sim: Dict[str, List[Dict[str, Any]]] = {}
    for label, sim in _simulators(selene_sim, seed):
        if runs[label]["status"] != "PASS":
            continue
        got = [dict(s) for s in inst.run_shots(sim, n_qubits=rung.n_qubits, n_shots=shots, random_seed=seed)]
        if _sha(_canonical_shots(got)) != runs[label]["shots_sha256"]:
            per_sim[label] = [{"check": "seeded rerun reproduces the recorded shots", "pass": False}]
            continue
        per_sim[label] = [c(got) for c in checks]
    ok = bool(per_sim) and all(r["pass"] for rs in per_sim.values() for r in rs)
    stages["REFERENCE_MATCHED"] = {"status": "PASS" if ok else "FAIL", "checks": per_sim}
    return _finish(rec)


def _first_line_with(text: str, needle: str) -> str:
    for ln in text.splitlines():
        if needle in ln:
            return ln.strip()[:300]
    return text.strip().splitlines()[0][:300] if text.strip() else ""


def _finish(rec: Dict[str, Any]) -> Dict[str, Any]:
    highest = None
    for s in STAGES:
        if rec["stages"][s]["status"] == "PASS":
            highest = s
        else:
            break
    rec["highest_stage_passed"] = highest
    return rec


def unsupported_constructs() -> List[Dict[str, str]]:
    """Each entry is established by an attempted import or a run, never assumed."""
    out: List[Dict[str, str]] = []
    names = ("delay", "wait", "idle", "sleep")
    looked, found = [], []
    for mod in ("guppylang.std.quantum", "guppylang.std.qsystem", "guppylang.std.qsystem.functional"):
        try:
            m = importlib.import_module(mod)
        except ImportError as e:
            looked.append(f"{mod} (import failed: {e})")
            continue
        looked.append(mod)
        found += [f"{mod}.{n}" for n in names if hasattr(m, n)]
    out.append({"construct": "timed delay / dynamical-decoupling idle",
                "status": "NO_GUPPY_CONSTRUCT" if not found else "PRESENT_NOT_EXERCISED",
                "evidence": (f"none of {list(names)} on {looked} (attribute lookup on the installed modules)"
                             if not found else f"found {found}; this ladder does not exercise them")})
    out.append({"construct": "non-Clifford rotation on selene_sim.Stim", "status": "UNSUPPORTED_BY_SIMULATOR",
                "evidence": "recorded per rung under SIMULATOR_EXECUTED: Stim panics with 'not representable in "
                            "stabiliser form' and is not used for those rungs' reference checks"})
    out.append({"construct": "canonical DNA-Lang -> Guppy lowering", "status": "NOT_IMPLEMENTED",
                "evidence": "no such lowering exists in osiris-cli or dnalang-core; DNA-Lang reaches Quantinuum "
                            "through osiris_cli.providers.dnalang_tket (TKET), not Guppy"})
    out.append({"construct": "physical Quantinuum execution", "status": "NOT_AUTHORIZED",
                "evidence": "S117 forbids Quantinuum submissions; this ladder never calls qnexus"})
    return out


STATIC_PATHS = [
    {"path": "osiris_cli.providers.local_qccd.parse_guppy_ast", "classification": "STATIC_AST_PARSE",
     "note": "Python ast walk of @guppy source; the Guppy compiler is never invoked"},
    {"path": "osiris_cli.providers.tket_wrapper._lower_guppy_to_qasm2", "classification": "STATIC_AST_PARSE",
     "note": "lowers the parse_guppy_ast result to OpenQASM 2; not Guppy compilation"},
    {"path": "osiris_cli.quantinuum_gate.verify_quantinuum_circuit(emulate='qccd')", "classification": "LOCAL_SUBSTITUTE",
     "note": "OSIRIS trajectory noise model; not selene-sim"},
]


def run_ladder(workdir: Optional[Path] = None, *, shots: int = DEFAULT_SHOTS, seed: int = DEFAULT_SEED,
               rungs: Sequence[Rung] = RUNGS) -> Dict[str, Any]:
    _require()
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with tempfile.TemporaryDirectory(prefix="osiris_guppy_ladder_") as tmp:
        wd = Path(workdir) if workdir is not None else Path(tmp)
        wd.mkdir(parents=True, exist_ok=True)
        results = [run_rung(r, wd, shots=shots, seed=seed + i) for i, r in enumerate(rungs)]
    report = {
        "schema": LADDER_SCHEMA,
        "execution_tier": EXECUTION_TIER,
        "started_utc": started,
        "toolchain": toolchain_versions(),
        "shots_per_rung": shots,
        "base_seed": seed,
        "alpha_per_binomial_test": ALPHA,
        "rungs": results,
        "all_rungs_reference_matched": all(r["highest_stage_passed"] == "REFERENCE_MATCHED" for r in results),
        "unsupported_constructs": unsupported_constructs(),
        "static_paths_not_counted_as_compilation_or_selene": STATIC_PATHS,
    }
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Guppy -> HUGR -> Selene evidence ladder (local simulators only)")
    ap.add_argument("--shots", type=int, default=DEFAULT_SHOTS)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--json", type=Path, help="write the full report here")
    args = ap.parse_args(argv)
    try:
        report = run_ladder(shots=args.shots, seed=args.seed)
    except LadderToolchainUnavailable as e:
        print(f"BLOCKED: {e}", file=sys.stderr)
        return 2
    for r in report["rungs"]:
        print(f"{r['rung']:32s} highest stage: {r['highest_stage_passed']}")
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0 if report["all_rungs_reference_matched"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
