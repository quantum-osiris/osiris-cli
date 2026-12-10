"""ADV-2: recover the peak bitstring of a published peaked-circuit challenge (for example BlueQubit's Peaked Portal).

Offline only. Nothing here calls a QPU, a cloud simulator or a submission endpoint. ``adv2.benchmark`` runs these
methods under a budget, checks the candidate independently (``adv2.check``) and writes the receipt.

A challenge circuit C is given as OpenQASM 2.0 or 3.0. Some bitstring s has a large probability |<s|C|0>|^2,
and the task is to find s. The solver lowers C to rz/sx/x/cz and tries four generic methods:

  exact        full statevector (n <= exact limit). The only method that can return EXACT_PEAK.
  light_cone   exact <Z_i> on each qubit's backward light cone (when every cone fits); marginal decoding.
  pauli        Heisenberg-picture Pauli propagation of every Z_i with truncation (adv0); marginal decoding.
  mps          matrix-product-state sampling with a bond-dimension cap; the modal sample is the proposal.

Marginal decoding sets bit i to 0 when <Z_i> > 0. It is guaranteed to give s only when P(s) > 1/2. Below that a
marginal can favour the wrong bit even though s is still the most likely string, so a marginal-only answer is a
candidate, not a proof.

Bit order. ``peak_q0_first`` has character k = qubit k. ``peak_qiskit`` is the same string reversed, which is how
Qiskit prints counts (qubit n-1 first). ``peak_clbits`` is what Qiskit would print for the circuit's own final
measurements, when it has them. Which order a challenge expects is a property of the challenge: check it before
submitting anything.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

NATIVE = ("rz", "sx", "x", "cz")
SKIPPED_OPS = {"barrier", "delay", "id"}
INCLUDES = {"qelib1.inc", "stdgates.inc"}
AMBIGUOUS_Z = 0.1  # a marginal with |<Z_i>| below this is too close to call

Gate = Tuple[str, Tuple[int, ...], float]

CLASSIFICATIONS = ("EXACT_PEAK", "AGREED_CANDIDATE", "SINGLE_METHOD_CANDIDATE", "CONFLICT", "UNRESOLVED")


class UnsupportedCircuit(ValueError):
    """The circuit uses something this solver will not approximate away."""


@dataclass
class Prepared:
    n: int
    gates: List[Gate]
    measured_clbit: List[Optional[int]]  # final-measurement clbit of each qubit, None if unmeasured
    num_clbits: int
    source_ops: Dict[str, int] = field(default_factory=dict)
    native_ops: Dict[str, int] = field(default_factory=dict)
    depth: int = 0


# ---------------------------------------------------------------------------------------------------------------
# bit orders and classification (pure Python, no qiskit needed)
# ---------------------------------------------------------------------------------------------------------------

def qiskit_order(q0_first: str) -> str:
    return q0_first[::-1]


def clbit_order(q0_first: str, measured_clbit: Sequence[Optional[int]], num_clbits: int) -> Optional[str]:
    """The key Qiskit would print for this outcome under the circuit's own final measurements.

    Clbits that no measurement writes print as 0, as Qiskit does. None when the circuit measures nothing.
    """
    if num_clbits == 0 or all(c is None for c in measured_clbit):
        return None
    bits = ["0"] * num_clbits
    for q, c in enumerate(measured_clbit):
        if c is not None:
            bits[c] = q0_first[q]
    return "".join(reversed(bits))


def decode_marginals(z: Sequence[Optional[float]]) -> Tuple[Optional[str], List[int]]:
    """Bit i = 0 when <Z_i> >= 0. Returns (string or None if any marginal is missing, ambiguous positions)."""
    if not z or any(v is None for v in z):
        return None, []
    s = "".join("0" if v >= 0 else "1" for v in z)
    return s, [i for i, v in enumerate(z) if abs(v) < AMBIGUOUS_Z]


def proposal(name: str, r: Dict) -> Optional[str]:
    """The complete, unambiguous string a method result proposes, or None."""
    if r.get("status") != "OK":
        return None
    if name == "exact":
        return None if r.get("tie") else r.get("peak_q0_first")
    if name == "mps":
        return r.get("peak_q0_first") if r.get("clear_mode") else None
    s, amb = decode_marginals(r.get("z") or [])
    return s if s is not None and not amb else None


def classify(methods: Dict[str, Dict]) -> Dict:
    props = {m: p for m, p in ((m, proposal(m, r)) for m, r in methods.items()) if p is not None}
    caveats: List[str] = []
    if "exact" in props:
        s = props["exact"]
        return {"classification": "EXACT_PEAK", "peak_q0_first": s, "supported_by": ["exact"],
                "agrees_with_exact": {m: p == s for m, p in props.items() if m != "exact"},
                "p_peak": methods["exact"].get("p_peak"), "caveats": caveats}
    if not props:
        return {"classification": "UNRESOLVED", "peak_q0_first": None, "supported_by": [], "caveats": caveats}
    distinct = sorted(set(props.values()))
    if len(distinct) > 1:
        a, b = distinct[0], distinct[1]
        return {"classification": "CONFLICT", "peak_q0_first": None, "supported_by": [],
                "proposals": props, "differing_bits": [i for i in range(len(a)) if a[i] != b[i]],
                "caveats": caveats}
    s = distinct[0]
    support = sorted(props)
    if any(m in ("light_cone", "pauli") for m in support):
        caveats.append("marginal decoding: guaranteed to equal the peak only when P(peak) > 1/2")
    if "mps" in support:
        caveats.append("mps: a truncated MPS can concentrate on a wrong string; the modal sample is evidence, "
                       "not proof")
    if set(support) == {"light_cone", "pauli"}:
        caveats.append("light_cone and pauli estimate the same marginals; they are not independent of each other")
    label = "AGREED_CANDIDATE" if len(support) >= 2 else "SINGLE_METHOD_CANDIDATE"
    return {"classification": label, "peak_q0_first": s, "supported_by": support, "caveats": caveats}


# ---------------------------------------------------------------------------------------------------------------
# loading and lowering
# ---------------------------------------------------------------------------------------------------------------

def check_includes(text: str) -> None:
    """Refuse any include but the standard gate libraries. Challenge files are untrusted, and Qiskit's loader
    would open a named local file and quote its contents in the parse error. Comments are not exempt."""
    for m in re.finditer(r"\binclude\b([^;\n]*)", text):
        if m.group(1).strip().strip("\"'") not in INCLUDES:
            raise UnsupportedCircuit("only the standard qelib1.inc and stdgates.inc includes are allowed")


def load(text: str):
    check_includes(text)
    if re.search(r"^\s*OPENQASM\s+3", text, re.M):
        from qiskit import qasm3
        return qasm3.loads(text)
    from qiskit import qasm2
    return qasm2.loads(text, include_path=(), custom_instructions=qasm2.LEGACY_CUSTOM_INSTRUCTIONS)


def prepare(qc) -> Prepared:
    """Strip final measurements and barriers, lower to rz/sx/x/cz, and keep the qubit order of the source."""
    from qiskit import QuantumCircuit, transpile

    n = qc.num_qubits
    measured: List[Optional[int]] = [None] * n
    body = QuantumCircuit(n)
    source_ops: Dict[str, int] = {}
    for inst in qc.data:
        op = inst.operation
        name = op.name
        source_ops[name] = source_ops.get(name, 0) + 1
        qs = [qc.find_bit(q).index for q in inst.qubits]
        if name in SKIPPED_OPS:
            continue
        if name == "measure":
            q, c = qs[0], qc.find_bit(inst.clbits[0]).index
            measured[q] = c
            continue
        if name == "reset" or inst.clbits or getattr(op, "blocks", None):
            raise UnsupportedCircuit(f"{name}: resets, classical control and mid-circuit measurement are not "
                                     "simulated by this solver")
        hit = [q for q in qs if measured[q] is not None]
        if hit:
            raise UnsupportedCircuit(f"{name} acts on qubit {hit[0]} after it was measured")
        body.append(op, qs)
    tqc = transpile(body, basis_gates=list(NATIVE), optimization_level=1, seed_transpiler=0)
    if tqc.num_qubits != n or (tqc.layout is not None and list(tqc.layout.final_index_layout()) != list(range(n))):
        raise UnsupportedCircuit("lowering changed the qubit order")
    gates: List[Gate] = []
    native_ops: Dict[str, int] = {}
    for inst in tqc.data:
        name = inst.operation.name
        if name not in NATIVE:
            raise UnsupportedCircuit(f"lowering left a non-native operation: {name}")
        qs = tuple(tqc.find_bit(q).index for q in inst.qubits)
        if name == "rz":
            try:
                th = float(inst.operation.params[0])
            except TypeError as e:
                raise UnsupportedCircuit("unbound parameter") from e
        else:
            th = 0.0
        gates.append((name, qs, th))
        native_ops[name] = native_ops.get(name, 0) + 1
    return Prepared(n=n, gates=gates, measured_clbit=measured, num_clbits=qc.num_clbits, source_ops=source_ops,
                    native_ops=native_ops, depth=tqc.depth())


def to_qiskit(n: int, gates: Sequence[Gate], measure: bool = False):
    from qiskit import QuantumCircuit
    qc = QuantumCircuit(n)
    for name, qs, th in gates:
        if name == "rz":
            qc.rz(th, qs[0])
        else:
            getattr(qc, name)(*qs)
    if measure:
        qc.measure_all()
    return qc


# ---------------------------------------------------------------------------------------------------------------
# methods
# ---------------------------------------------------------------------------------------------------------------

def exact_peak(p: Prepared, limit: int = 26) -> Dict:
    if p.n > limit:
        return {"status": "SKIPPED", "reason": f"n={p.n} exceeds the exact limit {limit}"}
    import numpy as np
    from qiskit_aer import AerSimulator
    t0 = time.time()
    qc = to_qiskit(p.n, p.gates)
    qc.save_statevector()
    sv = np.asarray(AerSimulator(method="statevector").run(qc).result().get_statevector())
    probs = np.abs(sv) ** 2
    del sv
    i = int(np.argmax(probs))
    top = float(probs[i])
    probs[i] = -1.0
    second = float(probs.max()) if probs.size > 1 else 0.0
    return {"status": "OK", "peak_q0_first": format(i, f"0{p.n}b")[::-1], "p_peak": top, "p_second": second,
            "tie": top - second < 1e-9, "seconds": round(time.time() - t0, 3)}


def light_cone_marginals(p: Prepared, limit: int = 24) -> Dict:
    from qiskit.quantum_info import Pauli
    from qiskit_aer import AerSimulator

    from adv0.attacks import light_cone
    t0 = time.time()
    cones = [light_cone(p.gates, q) for q in range(p.n)]
    sizes = [len(c) for c, _ in cones]
    if max(sizes, default=0) > limit:
        return {"status": "SKIPPED", "reason": f"largest light cone {max(sizes)} exceeds the limit {limit}",
                "max_cone": max(sizes), "cones_within_limit": sum(s <= limit for s in sizes)}
    sim = AerSimulator(method="statevector")
    z: List[Optional[float]] = []
    for q, (cone, gs) in enumerate(cones):
        pos = {v: i for i, v in enumerate(cone)}
        qc = to_qiskit(len(cone), [(nm, tuple(pos[x] for x in qs), th) for nm, qs, th in gs])
        qc.save_expectation_value(Pauli("Z"), [pos[q]])
        z.append(float(sim.run(qc).result().data()["expectation_value"].real))
    s, amb = decode_marginals(z)
    return {"status": "OK", "z": z, "decoded_q0_first": s, "ambiguous_bits": amb, "max_cone": max(sizes),
            "seconds": round(time.time() - t0, 3)}


def pauli_marginals(p: Prepared, eps: float = 1e-5, max_terms: int = 2 ** 15) -> Dict:
    from adv0.attacks import pp_expect_z
    t0 = time.time()
    z, dropped = [], []
    for q in range(p.n):
        r = pp_expect_z(p.gates, p.n, q, eps, max_terms)
        z.append(float(r["z"]))
        dropped.append(float(r["dropped"]))
    s, amb = decode_marginals(z)
    return {"status": "OK", "z": z, "decoded_q0_first": s, "ambiguous_bits": amb, "eps": eps,
            "max_terms": max_terms, "max_dropped_sq_weight": max(dropped, default=0.0),
            "seconds": round(time.time() - t0, 3)}


def mps_sample(p: Prepared, chi: int = 64, shots: int = 1000, seed: int = 7) -> Dict:
    from qiskit_aer import AerSimulator
    t0 = time.time()
    sim = AerSimulator(method="matrix_product_state", matrix_product_state_max_bond_dimension=chi,
                       matrix_product_state_truncation_threshold=1e-10, seed_simulator=seed)
    counts = sim.run(to_qiskit(p.n, p.gates, measure=True), shots=shots).result().get_counts()
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    top_key, top = ranked[0]
    runner = ranked[1][1] if len(ranked) > 1 else 0
    ones = [0] * p.n
    for key, c in counts.items():
        for q, ch in enumerate(reversed(key)):
            if ch == "1":
                ones[q] += c
    return {"status": "OK", "chi": chi, "shots": shots, "seed": seed, "peak_q0_first": top_key[::-1],
            "freq": top / shots, "runner_up_freq": runner / shots, "clear_mode": top >= 2 and top > runner,
            "distinct_outcomes": len(counts), "z": [1 - 2 * o / shots for o in ones],
            "seconds": round(time.time() - t0, 3)}
