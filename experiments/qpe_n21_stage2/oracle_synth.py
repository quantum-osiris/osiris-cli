#!/usr/bin/env python3
"""Stage 2 design study: controlled x k mod 21 on a 5-qubit work register (local, 0 s QPU).

The oracle for counting bit j is U_k with k = 2^(2^j) mod 21 (repeated squaring, k in {2, 4, 16}).
U_k|x> = |k x mod 21> for x < 21 and |x> for 21 <= x < 32. The order r is never used to build circuits.

Synthesis: transformation-based reversible synthesis (Miller-Maslov-Dueck, bidirectional variant)
over the full 32-entry truth table, each MCT gate then given the counting qubit as an extra control.
Every oracle is checked exhaustively against the reference permutation before any cost is reported.

  --design                 synthesize + verify oracles, print gate counts (no network)
  --cost                   also transpile full QPE circuits against live backend targets (read-only)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from fractions import Fraction
from pathlib import Path
from typing import List, Sequence, Tuple

HERE = Path(__file__).resolve().parent
N_MOD, BASE_A, N_WORK = 21, 2, 5
SEED = 20261201
MCT = Tuple[Tuple[Tuple[int, int], ...], int]   # ((control_bit, polarity), ...), target_bit


def ref_perm(k: int) -> List[int]:
    return [(k * x) % N_MOD if x < N_MOD else x for x in range(1 << N_WORK)]


def _apply(g: MCT, v: int) -> int:
    ctrls, t = g
    if all(((v >> b) & 1) == pol for b, pol in ctrls):
        return v ^ (1 << t)
    return v


def _fix_row(i: int, out: int, n: int) -> List[MCT]:
    """Gates (applied on the output side) taking value `out` to `i` without touching rows < i."""
    gates: List[MCT] = []
    v = out
    for b in range(n):                       # set bits that i has and v lacks
        if (i >> b) & 1 and not (v >> b) & 1:
            ctrls = tuple((c, 1) for c in range(n) if c != b and (v >> c) & 1)
            gates.append((ctrls, b))
            v |= 1 << b
    for b in range(n):                       # clear bits v has and i lacks
        if (v >> b) & 1 and not (i >> b) & 1:
            ctrls = tuple((c, 1) for c in range(n) if c != b and (i >> c) & 1)
            gates.append((ctrls, b))
            v &= ~(1 << b)
    assert v == i
    return gates


def tbs_bidirectional(perm: Sequence[int], n: int) -> List[MCT]:
    """Return gate list G in circuit order such that G|x> = |perm[x]>.

    Invariant: post ∘ perm ∘ pre == f (current), with pre/post in circuit order.
    Each MCT gate fixes every value < i, so rows already fixed stay fixed.
    """
    f = list(perm)
    pre: List[MCT] = []
    post: List[MCT] = []
    for i in range(1 << n):
        if f[i] == i:
            continue
        inv = {v: x for x, v in enumerate(f)}
        g_out = _fix_row(i, f[i], n)          # g_out maps f[i] -> i
        g_in = _fix_row(i, inv[i], n)         # g_in maps inv[i] -> i; h = g_in^-1 maps i -> inv[i]
        if sum(len(c) for c, _ in g_out) <= sum(len(c) for c, _ in g_in):
            for g in g_out:
                f = [_apply(g, v) for v in f]
            post.extend(g_out)
        else:
            h = list(reversed(g_in))          # circuit order of g_in^-1
            def run_h(x: int) -> int:
                for g in h:
                    x = _apply(g, x)
                return x
            f = [f[run_h(x)] for x in range(1 << n)]
            pre = h + pre
        assert all(f[j] == j for j in range(i + 1))
    gates = list(reversed(pre)) + list(reversed(post))
    for x in range(1 << n):                    # exact integer check before any circuit is built
        v = x
        for g in gates:
            v = _apply(g, v)
        assert v == perm[x], (x, v, perm[x])
    return gates


def build_controlled_oracle(k: int, inverse_of: int | None = None):
    from qiskit import QuantumCircuit, QuantumRegister
    from qiskit.circuit.library import MCXGate

    gates = tbs_bidirectional(ref_perm(inverse_of if inverse_of else k), N_WORK)
    if inverse_of:
        gates = list(reversed(gates))          # U_k = U_{k^-1}^-1
    c, w = QuantumRegister(1, "c"), QuantumRegister(N_WORK, "w")
    qc = QuantumCircuit(c, w, name=f"c_mul{k}_mod{N_MOD}")
    for ctrls, t in gates:
        neg = [w[b] for b, pol in ctrls if pol == 0]
        for q in neg:
            qc.x(q)
        controls = [c[0]] + [w[b] for b, _ in ctrls]
        qc.append(MCXGate(len(controls)), controls + [w[t]])
        for q in neg:
            qc.x(q)
    return qc, gates


def verify_oracle(qc, k: int) -> None:
    from qiskit.quantum_info import Operator

    U = Operator(qc).data
    perm = ref_perm(k)
    for x in range(1 << N_WORK):
        for ctrl in (0, 1):
            i_in = ctrl | (x << 1)
            i_out = ctrl | ((perm[x] if ctrl else x) << 1)
            if abs(U[i_out, i_in] - 1) > 1e-9:
                raise AssertionError(f"x{k} oracle wrong at x={x} ctrl={ctrl}")


def oracles():
    q2, g2 = build_controlled_oracle(2)
    q4, g4 = build_controlled_oracle(4)
    q16, g16 = build_controlled_oracle(16, inverse_of=4)
    for qc, k in ((q2, 2), (q4, 4), (q16, 16)):
        verify_oracle(qc, k)
    return {2: (q2, g2), 4: (q4, g4), 16: (q16, g16)}


def build_qpe(m: int, orc, measure: bool = True):
    from qiskit import ClassicalRegister, QuantumCircuit, QuantumRegister
    from qiskit.circuit.library import QFTGate

    c, w = QuantumRegister(m, "c"), QuantumRegister(N_WORK, "w")
    cr = ClassicalRegister(m, "meas")
    qc = QuantumCircuit(c, w, cr, name=f"qpe21_m{m}")
    qc.x(w[0])
    qc.h(c)
    for j in range(m):
        k = pow(BASE_A, 1 << j, N_MOD)
        qc.compose(orc[k][0], [c[j]] + list(w), inplace=True)
    qc.append(QFTGate(m).inverse(), c[:])
    if measure:
        qc.measure(c, cr)
    return qc


def ideal_distribution(m: int, r: int) -> List[float]:
    M = 1 << m
    out = []
    for y in range(M):
        t = 0.0
        for s in range(r):
            d = Fraction(s, r) - Fraction(y, M)
            if d.denominator == 1:
                t += M * M
            else:
                x = float(d)
                t += (math.sin(math.pi * x * M) / math.sin(math.pi * x)) ** 2
        out.append(t / (r * M * M))
    return out


def build_vchain_oracle(gates: Sequence[MCT]):
    """Build controlled oracle with 4 clean ancillae using Barenco V-chain Toffoli ladders."""
    from qiskit import QuantumCircuit, QuantumRegister

    ctrl = QuantumRegister(1, "c")
    work = QuantumRegister(N_WORK, "w")
    anc = QuantumRegister(N_WORK - 1, "anc")
    qc = QuantumCircuit(ctrl, work, anc)
    for ctrls, target in gates:
        neg = [work[b] for b, pol in ctrls if pol == 0]
        for q in neg:
            qc.x(q)
        c_qubits = [ctrl[0]] + [work[b] for b, _ in ctrls]
        n_c = len(c_qubits)
        if n_c == 1:
            qc.cx(c_qubits[0], work[target])
        elif n_c == 2:
            qc.ccx(c_qubits[0], c_qubits[1], work[target])
        else:
            qc.ccx(c_qubits[0], c_qubits[1], anc[0])
            for idx in range(2, n_c):
                qc.ccx(c_qubits[idx], anc[idx - 2], anc[idx - 1])
            qc.cx(anc[n_c - 2], work[target])
            for idx in range(n_c - 1, 1, -1):
                qc.ccx(c_qubits[idx], anc[idx - 2], anc[idx - 1])
            qc.ccx(c_qubits[0], c_qubits[1], anc[0])
        for q in neg:
            qc.x(q)
    return qc


def verify_vchain_subspace(qc, k: int) -> None:
    """Verify V-chain oracle on all 32 work states x ctrl in {0,1} with anc=|0000>."""
    from qiskit import QuantumCircuit
    from qiskit.quantum_info import Statevector

    perm = ref_perm(k)
    for x in range(1 << N_WORK):
        for cval in (0, 1):
            init = QuantumCircuit(qc.num_qubits)
            if cval:
                init.x(0)
            for b in range(N_WORK):
                if (x >> b) & 1:
                    init.x(1 + b)
            sv = Statevector(init.compose(qc))
            exp_x = perm[x] if cval else x
            exp_idx = cval | (exp_x << 1)
            if abs(sv.data[exp_idx] - 1.0) > 1e-12:
                raise AssertionError(f"V-chain x{k} mismatch at x={x} ctrl={cval}")


def clean_ancilla_lower_bound(orc, widths=(5, 6, 8)) -> dict:
    """All-to-all CZ/depth lower bound when 4 clean ancilla qubits are granted."""
    from qiskit import QuantumCircuit, QuantumRegister, transpile
    from qiskit.circuit.library import QFTGate

    v_oracles = {}
    out: dict = {"oracles": {}, "qpe": {}}
    for k, (_, gates) in orc.items():
        vqc = build_vchain_oracle(gates)
        verify_vchain_subspace(vqc, k)
        v_oracles[k] = vqc
        tc = transpile(vqc, basis_gates=["cz", "sx", "rz", "x"], optimization_level=3, seed_transpiler=SEED)
        out["oracles"][f"x{k}"] = {
            "all_to_all_cz": int(tc.count_ops().get("cz", 0)),
            "all_to_all_depth": tc.depth(),
            "verified_exhaustive_32x2_anc0": True,
        }
    for m in widths:
        c_reg = QuantumRegister(m, "c")
        work = QuantumRegister(N_WORK, "w")
        anc = QuantumRegister(N_WORK - 1, "anc")
        qc = QuantumCircuit(c_reg, work, anc, name=f"qpe21_vchain_m{m}")
        qc.x(work[0])
        qc.h(c_reg)
        for j in range(m):
            k = pow(BASE_A, 1 << j, N_MOD)
            qc.compose(v_oracles[k], [c_reg[j]] + list(work) + list(anc), inplace=True)
        qc.append(QFTGate(m).inverse(), c_reg[:])
        tc = transpile(qc, basis_gates=["cz", "sx", "rz", "x"], optimization_level=3, seed_transpiler=SEED)
        out["qpe"][f"m{m}"] = {
            "all_to_all_cz": int(tc.count_ops().get("cz", 0)),
            "all_to_all_depth": tc.depth(),
            "total_qubits": m + 2 * N_WORK - 1,
        }
    return out


def design() -> dict:
    import numpy as np
    from qiskit.quantum_info import Statevector

    orc = oracles()
    rep = {"oracles": {}}
    for k, (qc, gates) in orc.items():
        hist = {}
        for ctrls, _ in gates:
            hist[len(ctrls) + 1] = hist.get(len(ctrls) + 1, 0) + 1
        rep["oracles"][f"x{k}"] = {"mct_gates": len(gates), "controls_histogram": dict(sorted(hist.items())),
                                   "verified_exhaustive_32x2": True}
    # end-to-end statevector check at m=5 (10 qubits) against the analytic distribution, r=6 evaluator-only
    sv = Statevector(build_qpe(5, orc, measure=False)).probabilities(qargs=list(range(5)))
    err = float(np.max(np.abs(np.array(sv) - np.array(ideal_distribution(5, 6)))))
    if err > 1e-9:
        raise AssertionError(f"m=5 QPE statevector vs analytic err {err}")
    rep["qpe_m5_statevector_max_err"] = err
    rep["clean_ancilla_vchain_lower_bound"] = clean_ancilla_lower_bound(orc)
    return rep


def _est_success(isa, target) -> float:
    logp = 0.0
    for inst in isa.data:
        name = inst.operation.name
        if name in ("barrier", "delay"):
            continue
        qargs = tuple(isa.find_bit(q).index for q in inst.qubits)
        try:
            props = target[name][qargs]
        except KeyError:
            continue
        if props is not None and props.error is not None:
            logp += math.log(max(1e-12, 1.0 - props.error))
    return math.exp(logp)


def cost(widths=(5, 6, 8)) -> dict:
    from qiskit_ibm_runtime import QiskitRuntimeService
    from qiskit.transpiler import generate_preset_pass_manager

    svc = QiskitRuntimeService(channel="ibm_quantum_platform", token=os.environ["IBM_QUANTUM_TOKEN"],
                               instance="open-instance")
    orc = oracles()
    out = {}
    for bname in ("ibm_kingston", "ibm_marrakesh", "ibm_fez"):
        be = svc.backend(bname)
        pm = generate_preset_pass_manager(optimization_level=3, backend=be, seed_transpiler=SEED)
        o1 = pm.run(build_qpe(1, orc))   # single x2 oracle + H + measure, for per-oracle scale
        out[bname] = {"single_x2_oracle_cz": int(o1.count_ops().get("cz", 0))}
        for m in widths:
            isa = pm.run(build_qpe(m, orc))
            out[bname][f"m{m}"] = {"cz": int(isa.count_ops().get("cz", 0)), "depth": isa.depth(),
                                   "est_success": _est_success(isa, be.target)}
        print(bname, json.dumps(out[bname]))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost", action="store_true")
    a = ap.parse_args(argv)
    rep = design()
    if a.cost:
        rep["cost"] = cost()
    elif (HERE / "design_report.json").exists():
        prev = json.loads((HERE / "design_report.json").read_text(encoding="utf-8"))
        if "cost" in prev:
            rep["cost"] = prev["cost"]
    print(json.dumps(rep, indent=2))
    (HERE / "design_report.json").write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
