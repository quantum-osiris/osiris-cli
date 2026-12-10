"""Canonical DNA-Lang -> TKET (S117 WP-02).

One interpretation of DNA-Lang: dnalang-core's. The pipeline is

    DNA-Lang source
      -> dnalang.parse              (canonical parser)
      -> dnalang.check              (semantic validation; any error refuses)
      -> dnalang.lower              (canonical IR, validated)
      -> Circuit.to_qasm3()         (exact OpenQASM 3; timing policy "exact")
      -> ir_to_tket                 (TKET adapter; refuses what it cannot represent)
      -> TKET passes + rebase       (Quantinuum native gate set, no routing, no implicit swaps)
      -> compilation receipt

The receipt binds:

- the source hash;
- the LCID (dnalang.lcid_of);
- the exact OpenQASM 3 hash and its round-trip status;
- the pytket version and passes;
- the native-gate check;
- qubit indexing;
- the measurement map;
- a unitary parity check of the compiled circuit against dnalang-core's reference simulator, which is
  independent of TKET.

What the adapter refuses rather than approximates:

- **Delays.** A `wait` becomes an IR `delay`, and TKET has no timed delay. Compiling it would drop the
  dynamical-decoupling timing, so `UnsupportedForTket` is raised.
- **Unknown ops.** Any op it does not know also raises `UnsupportedForTket`.

Canonical DNA-Lang has no classical feed-forward, so there is none to carry. The legacy minimal dialect in
`tket_wrapper` keeps its reset and `IF` support until its consumers migrate.

Execution tier: LOCAL_COMPILATION. Nothing here submits a job.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

RECEIPT_SCHEMA = "osiris.dnalang_tket_receipt/1"
PARITY_ATOL = 1e-9
PARITY_MAX_QUBITS = 10
_FIXED_1Q = {"h": "H", "x": "X", "y": "Y", "z": "Z", "s": "S", "t": "T", "sx": "SX"}
_ROT_1Q = {"rx": "Rx", "ry": "Ry", "rz": "Rz"}
_FIXED_2Q = {"cx": "CX", "cz": "CZ", "swap": "SWAP"}


class CanonicalToolchainUnavailable(RuntimeError):
    """dnalang (the canonical compiler) or pytket is not installed."""


class UnsupportedForTket(ValueError):
    """The canonical IR holds something TKET cannot represent without approximation."""


class CanonicalDnaLangError(ValueError):
    """The canonical compiler rejected the source (parse or semantic error)."""


@dataclass
class CanonicalTketResult:
    receipt: Dict[str, Any]
    compiled: Any                      # pytket.Circuit
    qasm2: str


def _require_dnalang() -> Any:
    try:
        import dnalang
    except ImportError as e:
        raise CanonicalToolchainUnavailable("the canonical DNA-Lang compiler (dnalang) is not installed") from e
    for name in ("parse", "check", "lower", "lcid_of"):
        if not hasattr(dnalang, name):
            raise CanonicalToolchainUnavailable(f"installed dnalang {getattr(dnalang, '__version__', '?')} lacks "
                                                f"{name}; install the pinned dnalang-core")
    return dnalang


def _require() -> Tuple[Any, Any]:
    dnalang = _require_dnalang()
    try:
        import pytket
    except ImportError as e:
        raise CanonicalToolchainUnavailable("pytket is not installed (pip install 'osiris-cli[quantinuum]')") from e
    return dnalang, pytket


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_circuit(source: str) -> Tuple[Any, Any, str]:
    """Parse, check and lower `source` with dnalang-core. Returns (organism, IR circuit, LCID)."""
    dnalang = _require_dnalang()
    try:
        org = dnalang.parse(source)
    except Exception as e:
        raise CanonicalDnaLangError(f"parse: {type(e).__name__}: {e}") from e
    diags = dnalang.check(org)
    if not diags.ok():
        raise CanonicalDnaLangError("semantic check: " + "; ".join(diags.errors))
    circ = dnalang.lower(org)
    circ.validate()
    return org, circ, dnalang.lcid_of(org)[0]


def ir_to_tket(circ: Any) -> Any:
    """Build a pytket Circuit from the canonical IR, op for op. Angles: IR radians -> TKET half-turns."""
    from pytket import Circuit as TkCircuit

    tk = TkCircuit(circ.n_qubits, circ.n_cbits, name=getattr(circ, "name", "circuit"))
    for i, o in enumerate(circ.ops):
        q = list(o.qubits)
        if o.name in _FIXED_1Q:
            getattr(tk, _FIXED_1Q[o.name])(q[0])
        elif o.name in _ROT_1Q:
            getattr(tk, _ROT_1Q[o.name])(float(o.params[0]) / math.pi, q[0])
        elif o.name in _FIXED_2Q:
            getattr(tk, _FIXED_2Q[o.name])(q[0], q[1])
        elif o.name == "rzz":                       # RZZ(t) = exp(-i t ZZ / 2) = ZZPhase(t / pi)
            tk.ZZPhase(float(o.params[0]) / math.pi, q[0], q[1])
        elif o.name == "measure":
            tk.Measure(q[0], int(o.cbit))
        elif o.name == "barrier":
            tk.add_barrier(q)
        elif o.name == "delay":
            raise UnsupportedForTket(
                f"op #{i}: delay of {o.duration_exact_s} s on q{q[0]}. TKET circuits have no timed delay, so "
                "dynamical-decoupling timing cannot be preserved; it is refused, not approximated")
        else:
            raise UnsupportedForTket(f"op #{i}: {o.name!r} has no TKET mapping in this adapter")
    return tk


def canonical_to_qasm2(circ: Any) -> str:
    """Deterministic OpenQASM 2.0 (qelib1) from the canonical IR, for the existing Quantinuum path.
    Angles are written with repr(), which round-trips the IR's IEEE-754 value exactly."""
    lines = ["OPENQASM 2.0;", 'include "qelib1.inc";', f"qreg q[{circ.n_qubits}];"]
    if circ.n_cbits:
        lines.append(f"creg c[{circ.n_cbits}];")
    for i, o in enumerate(circ.ops):
        qs = ", ".join(f"q[{x}]" for x in o.qubits)
        if o.name in _FIXED_1Q or o.name in _FIXED_2Q:
            lines.append(f"{o.name} {qs};")
        elif o.name in _ROT_1Q or o.name == "rzz":
            lines.append(f"{o.name}({float(o.params[0])!r}) {qs};")
        elif o.name == "measure":
            lines.append(f"measure q[{o.qubits[0]}] -> c[{int(o.cbit)}];")
        elif o.name == "barrier":
            lines.append(f"barrier {qs};")
        elif o.name == "delay":
            raise UnsupportedForTket(f"op #{i}: delay has no OpenQASM 2.0 form on this path; refused, not dropped")
        else:
            raise UnsupportedForTket(f"op #{i}: {o.name!r} has no OpenQASM 2.0 mapping")
    return "\n".join(lines) + "\n"


def _native_gate_set() -> set:
    from pytket import OpType

    return {OpType.Rz, OpType.PhasedX, OpType.ZZPhase}


def _passes(optimisation_level: int) -> List[Any]:
    from pytket.passes import AutoRebase, DecomposeBoxes, FullPeepholeOptimise, RemoveRedundancies

    seq: List[Any] = [DecomposeBoxes()]
    if optimisation_level >= 2:
        seq.append(FullPeepholeOptimise(allow_swaps=False))
    elif optimisation_level == 1:
        seq.append(RemoveRedundancies())
    seq.append(AutoRebase(_native_gate_set()))
    if optimisation_level >= 1:
        seq.append(RemoveRedundancies())
    return seq


def _measure_map(tk: Any) -> List[Tuple[int, int]]:
    from pytket import OpType

    return [(c.qubits[0].index[0], c.bits[0].index[0]) for c in tk.get_commands() if c.op.type == OpType.Measure]


def _per_cbit_order(pairs: Sequence[Tuple[int, int]]) -> Dict[int, List[int]]:
    out: Dict[int, List[int]] = {}
    for q, c in pairs:
        out.setdefault(c, []).append(q)
    return out


def _unitary_parity(circ: Any, compiled: Any) -> Dict[str, Any]:
    """Compare the compiled circuit's unitary (terminal measurements removed) with dnalang-core's reference
    simulator of the IR. Up to global phase. Both little-endian."""
    from pytket import Circuit as TkCircuit
    from pytket import OpType

    if circ.n_qubits > PARITY_MAX_QUBITS:
        return {"status": "NOT_EVALUATED", "reason": f"{circ.n_qubits} qubits > {PARITY_MAX_QUBITS}"}
    try:
        import numpy as np
        from dnalang.conformance import reference_unitary
        from dnalang.qc_ir import Circuit as IRCircuit
    except ImportError as e:
        return {"status": "NOT_EVALUATED", "reason": f"reference simulator unavailable: {e}"}
    measured: set = set()
    bare = TkCircuit(compiled.n_qubits)
    for cmd in compiled.get_commands():
        if cmd.op.type == OpType.Measure:
            measured.add(cmd.qubits[0])
            continue
        if cmd.op.type == OpType.Barrier:
            continue
        if any(q in measured for q in cmd.qubits):
            return {"status": "NOT_EVALUATED", "reason": "a gate follows a measurement (mid-circuit measurement)"}
        bare.add_gate(cmd.op, [q.index[0] for q in cmd.qubits])
    ir_bare = IRCircuit(circ.n_qubits, circ.n_cbits, [o for o in circ.ops if o.name != "measure"], circ.name)
    ref = reference_unitary(ir_bare)
    n = circ.n_qubits
    u_be = np.asarray(bare.get_unitary())                         # pytket: qubit 0 is the most significant bit
    perm = list(reversed(range(n)))
    u = u_be.reshape([2] * (2 * n)).transpose(perm + [n + p for p in perm]).reshape(2 ** n, 2 ** n)
    # TKET may drop Z-diagonal gates directly before a measurement: outcomes are unchanged, the unitary is not.
    # So the check is U_compiled = (D_M x I) U_reference, with D_M diagonal on the measured qubits M and the
    # identity (up to one global phase) on the rest. M empty reduces this to equality up to global phase.
    v = u @ ref.conj().T
    diag = np.diag(v)
    off = float(np.max(np.abs(v - np.diag(diag))))
    mq = sorted(q.index[0] for q in measured)
    groups: Dict[Tuple[int, ...], List[complex]] = {}
    for i, d in enumerate(diag):
        groups.setdefault(tuple((i >> q) & 1 for q in mq), []).append(d)
    within = max(float(np.max(np.abs(np.array(g) - g[0]))) for g in groups.values())
    unit = float(np.max(np.abs(np.abs(diag) - 1.0)))
    overlap = np.vdot(ref.reshape(-1), u.reshape(-1))
    phase = overlap / abs(overlap) if abs(overlap) > 0 else 1.0
    strict = float(np.max(np.abs(ref - phase * u)))
    dev = max(off, within, unit)
    return {"status": "PASS" if dev <= PARITY_ATOL else "FAIL", "max_abs_deviation": dev, "atol": PARITY_ATOL,
            "equivalence": ("EXACT_UP_TO_GLOBAL_PHASE" if strict <= PARITY_ATOL
                            else "UP_TO_DIAGONAL_PHASES_BEFORE_MEASUREMENT"),
            "strict_max_abs_deviation": strict, "measured_qubits": mq,
            "reference": "dnalang.conformance.reference_unitary (independent of TKET)"}


def _roundtrip_status(text: str, circ: Any) -> str:
    try:
        from dnalang.qasm3_roundtrip import compare_text
    except ImportError as e:
        return f"NOT_EVALUATED: {e}"
    try:
        problems = compare_text(text, circ)
    except ImportError as e:                          # openqasm3 extra missing
        return f"NOT_EVALUATED: {e}"
    return "PASS" if not problems else "FAIL: " + "; ".join(problems)


def compile_canonical(source: str, target: str = "H2-1", optimisation_level: int = 2) -> CanonicalTketResult:
    """Compile canonical DNA-Lang for a Quantinuum target through TKET and return the receipt."""
    dnalang, pytket = _require()
    from pytket import OpType
    from pytket.passes import SequencePass
    from pytket.predicates import GateSetPredicate
    from pytket.qasm import circuit_to_qasm_str

    org, circ, lcid = canonical_circuit(source)
    qasm3 = circ.to_qasm3()
    tk = ir_to_tket(circ)                                       # refuses delays before any pass runs
    compiled = tk.copy()
    passes = _passes(optimisation_level)
    SequencePass(passes).apply(compiled)
    allowed = _native_gate_set() | {OpType.Measure, OpType.Barrier}
    native_ok = GateSetPredicate(allowed).verify(compiled)
    perm = compiled.implicit_qubit_permutation()
    identity = all(a == b for a, b in perm.items()) and list(compiled.qubits) == list(tk.qubits)
    ir_meas = [(o.qubits[0], int(o.cbit)) for o in circ.ops if o.name == "measure"]
    meas_ok = _per_cbit_order(ir_meas) == _per_cbit_order(_measure_map(compiled))
    parity = _unitary_parity(circ, compiled)
    qasm2 = circuit_to_qasm_str(compiled, header="hqslib1")
    counts: Dict[str, int] = {}
    for cmd in compiled.get_commands():
        counts[cmd.op.type.name] = counts.get(cmd.op.type.name, 0) + 1
    ir_counts: Dict[str, int] = {}
    for o in circ.ops:
        ir_counts[o.name] = ir_counts.get(o.name, 0) + 1
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "execution_tier": "LOCAL_COMPILATION (no submission)",
        "target": target,
        "source_sha256": _sha(source),
        "lcid": lcid,
        "dnalang_version": getattr(dnalang, "__version__", None),
        "ir": {"n_qubits": circ.n_qubits, "n_cbits": circ.n_cbits, "op_counts": dict(sorted(ir_counts.items())),
               "measurements": ir_meas,
               "parameters": [[i, o.name, [float(p).hex() for p in o.params]] for i, o in enumerate(circ.ops)
                              if o.params]},
        "qasm3": {"sha256": _sha(qasm3), "timing_policy": "exact", "roundtrip": _roundtrip_status(qasm3, circ)},
        "tket": {"pytket_version": pytket.__version__, "optimisation_level": optimisation_level,
                 "passes": [p.to_dict()["StandardPass"]["name"] if "StandardPass" in p.to_dict() else str(p)
                            for p in passes],
                 "native_gate_set": sorted(t.name for t in _native_gate_set()),
                 "native_gate_check": bool(native_ok)},
        "compiled": {"qasm2_sha256": _sha(qasm2), "header": "hqslib1", "op_counts": dict(sorted(counts.items())),
                     "two_qubit_gates": compiled.n_2qb_gates()},
        "qubit_indexing": "IDENTITY" if identity else "CHANGED",
        "measurement_map_preserved": bool(meas_ok),
        "parity": parity,
        "parameter_representation": "IR keeps the IEEE-754 value parsed from the source (listed as float.hex); "
                                    "TKET receives theta/pi half-turns as IEEE-754 doubles",
        "physical_layout": "Quantinuum QCCD targets are all-to-all: no placement or routing was performed and no "
                           "implicit swaps were allowed, so logical qubit i is qubit i of the submitted circuit",
        "pcid": {"status": "NOT_APPLICABLE",
                 "reason": "PCID binds an IBM placement decision; this target has no placement step"},
    }
    receipt["ok"] = bool(native_ok and identity and meas_ok and parity["status"] in ("PASS", "NOT_EVALUATED")
                         and not receipt["qasm3"]["roundtrip"].startswith("FAIL"))
    return CanonicalTketResult(receipt=receipt, compiled=compiled, qasm2=qasm2)


def is_canonical_dnalang(source: str) -> Optional[bool]:
    """True if dnalang-core parses `source`, False if it does not, None if dnalang is not installed."""
    try:
        import dnalang
    except ImportError:
        return None
    try:
        dnalang.parse(source)
    except Exception:
        return False
    return True
