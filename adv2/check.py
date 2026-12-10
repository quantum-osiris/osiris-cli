"""Independent check of a candidate peak bitstring.

The checker sees only the original QASM and the candidate (qubit 0 first). Up to ``statevector_limit`` qubits it
shares no code with the solver: pytket parses the source and supplies each gate's matrix, and NumPy applies them.
That gives every probability, so it can say whether the candidate is the global peak.

Above the limit it can only estimate the candidate's own probability with a truncated MPS. That is
CANDIDATE_CHECKED: it says nothing about whether some other string is more likely.
"""

from __future__ import annotations

import re
from typing import Dict, List, Sequence

from adv2 import solver

LEVELS = ("GLOBAL_PEAK_VERIFIED", "CANDIDATE_CHECKED", "CANDIDATE_REFUTED", "NOT_RUN")
TOL = 1e-9


def declared_qubits(text: str) -> List[tuple]:
    """(register, index) in source order. pytket sorts registers by name, so its order cannot be trusted."""
    code = re.sub(r"//[^\n]*", "", text)
    return [(name, i) for name, size in re.findall(r"\bqreg\s+([A-Za-z_]\w*)\s*\[\s*(\d+)\s*\]", code)
            for i in range(int(size))]


def probabilities(text: str):
    """Every outcome probability; index bits read qubit 0 first. Raises UnsupportedCircuit if pytket cannot."""
    import numpy as np
    from pytket.circuit import OpType
    from pytket.qasm import circuit_from_qasm_str

    solver.check_includes(text)
    try:
        c = circuit_from_qasm_str(text, maxwidth=4096)
    except Exception as e:
        raise solver.UnsupportedCircuit(f"pytket could not parse the circuit ({type(e).__name__})") from e
    pos = {q: i for i, q in enumerate(declared_qubits(text))}
    if len(pos) != c.n_qubits:
        raise solver.UnsupportedCircuit("could not establish the qubit order from the source")
    n = c.n_qubits
    psi = np.zeros((2,) * n, dtype=complex)
    psi[(0,) * n] = 1.0
    for cmd in c.get_commands():
        if cmd.op.type in (OpType.Measure, OpType.Barrier):
            continue
        qs = [pos[(q.reg_name, q.index[0])] for q in cmd.qubits]
        try:
            u = np.asarray(cmd.op.get_unitary())
        except Exception as e:
            raise solver.UnsupportedCircuit(f"{cmd.op.type.name} has no unitary") from e
        k = len(qs)
        psi = np.tensordot(u.reshape((2,) * (2 * k)), psi, axes=(list(range(k, 2 * k)), qs))
        psi = np.moveaxis(psi, list(range(k)), qs)
    p = np.abs(psi.reshape(-1)) ** 2
    if abs(float(p.sum()) - 1.0) > 1e-6:
        raise solver.UnsupportedCircuit("the state lost its norm")
    return p


def _mps_probability(text: str, candidate: str, chi: int) -> float:
    from qiskit_aer import AerSimulator
    p = solver.prepare(solver.load(text))
    # X on the candidate's 1s turns <candidate| into <0...0|, so the amplitude index stays 0 at any width
    flips = [("x", (q,), 0.0) for q, b in enumerate(candidate) if b == "1"]
    qc = solver.to_qiskit(p.n, list(p.gates) + flips)
    qc.save_amplitudes([0])
    sim = AerSimulator(method="matrix_product_state", matrix_product_state_max_bond_dimension=chi,
                       matrix_product_state_truncation_threshold=1e-10)
    return float(abs(sim.run(qc).result().data()["amplitudes"][0]) ** 2)


def check_candidate(text: str, candidate: str, statevector_limit: int = 22, mps_chi: int = 128,
                    solver_methods: Sequence[str] = ()) -> Dict:
    n = len(candidate)
    if n <= statevector_limit:
        try:
            p = probabilities(text)
        except solver.UnsupportedCircuit as e:
            return {"level": "NOT_RUN", "method": "pytket+numpy statevector", "reason": str(e)}
        if p.size != 1 << n:
            return {"level": "NOT_RUN", "method": "pytket+numpy statevector", "reason": "qubit count mismatch"}
        mine, best = float(p[int(candidate, 2)]), float(p.max())
        ties = int((p >= best - TOL).sum())
        if mine < best - TOL:
            level = "CANDIDATE_REFUTED"
        else:
            level = "GLOBAL_PEAK_VERIFIED" if ties == 1 else "CANDIDATE_CHECKED"
        return {"level": level, "method": "pytket+numpy statevector", "independent": True, "p_candidate": mine,
                "p_max": best, "ties": ties}
    try:
        mine = _mps_probability(text, candidate, mps_chi)
    except Exception as e:
        return {"level": "NOT_RUN", "method": f"aer mps amplitude chi={mps_chi}", "reason": type(e).__name__}
    return {"level": "CANDIDATE_CHECKED", "method": f"aer mps amplitude chi={mps_chi}",
            "independent": "mps" not in solver_methods, "p_candidate_estimate": mine}
