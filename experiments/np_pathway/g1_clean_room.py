#!/usr/bin/env python3
"""G1 numerical check for NP-01 and NP-02: clean-room ideal curves against the frozen predictions.

The G1 gate in both preregistrations asks for a clean-room re-derivation of the ideal curves that agrees with
`predictions.json` to 1e-6. This script shares no code with `np_pathway.py`, dnalang or qiskit. It uses numpy and
the standard library only.

- **Circuit files.** It parses the 40 circuit files with its own reader for the subset of dialect B they use.
  Gate meanings come from dnalang-core `docs/LANGUAGE.md`: `bond`=cx, `twist`=rz, `splice`=rx, `fold`=ry,
  `helix`=h. The reader fails closed on anything else.
- **Statevector.** It simulates each file with its own statevector code. RX/RY/RZ(θ) = exp(-iθσ/2).
- **NP-01 from the Hamiltonian.** It also computes NP-01 straight from the preregistered Hamiltonian, independent
  of the files: exact first-order Trotter steps, diagonal ZZ phases, product of RX. A continuous-time exact
  diagonalization is added as a classical reference for the size of the Trotter error.
- **NP-02 disorder.** It checks that every NP-02 file carries the same disorder within the preregistered ranges.

Each curve is compared with `predictions.json` (micro units, integers). The pass condition is the 1e-6 of the
preregistration: |value·1e6 − frozen| ≤ 1. It also recomputes every ideal endpoint from the preregistration text
and compares them at the same tolerance.

Scope of the result: CLASSICAL_REFERENCE. It is a numerical check only. The G1 gate still needs a review by
someone other than the author of G0, because this script was written by the same agent that wrote G0. It submits
nothing and needs no credentials. It writes `g1_clean_room.json` next to itself.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import numpy as np

HERE = Path(__file__).resolve().parent
OUT = HERE / "g1_clean_room.json"
MICRO = 1_000_000
TOL_MICRO = 1  # the preregistered 1e-6

_GENE_RE = re.compile(r"gene\s+(\w+)\s*\(\s*\)\s+on\s+([\w,\s]+?)\s*\{(.*?)\n\s*\}", re.S)
_GENOME_RE = re.compile(r"genome\s*\{(.*?)\}", re.S)
_INST_RE = re.compile(r"^(\w+)\(\s*\)\s*@\s*\[([\d,\s]+)\]\s*;$")
_STMT_RE = re.compile(r"^(\w+)(?:\(([-\d.]+)\))?\s+([\w,\s]+?)(?:\s*->\s*\w+)?\s*;$")


def _rot(axis: str, theta: float) -> np.ndarray:
    c, s = math.cos(theta / 2), math.sin(theta / 2)
    if axis == "x":
        return np.array([[c, -1j * s], [-1j * s, c]])
    if axis == "y":
        return np.array([[c, -s], [s, c]], dtype=complex)
    return np.array([[complex(c, -s), 0], [0, complex(c, s)]])


_FIXED = {"x": np.array([[0, 1], [1, 0]], dtype=complex),
          "h": np.array([[1, 1], [1, -1]], dtype=complex) / math.sqrt(2)}
_ALIASES = {"splice": "rx", "twist": "rz", "fold": "ry", "helix": "h", "bond": "cx"}


def parse_circuit(text: str) -> Tuple[int, List[Tuple[str, Tuple[int, ...], float]]]:
    """Flatten a dialect-B organism (parameterless genes only) into (gate, qubits, angle) ops."""
    genes: Dict[str, Tuple[List[str], List[str]]] = {}
    for name, params, body in _GENE_RE.findall(text):
        stmts = [ln.strip() for ln in body.strip().splitlines() if ln.strip() and not ln.strip().startswith("//")]
        genes[name] = ([p.strip() for p in params.split(",")], stmts)
    genome = _GENOME_RE.search(text)
    if not genome:
        raise SystemExit("no genome block")
    ops: List[Tuple[str, Tuple[int, ...], float]] = []
    n_qubits = 0
    for line in (ln.strip() for ln in genome.group(1).splitlines()):
        if not line:
            continue
        m = _INST_RE.match(line)
        if not m or m.group(1) not in genes:
            raise SystemExit(f"unsupported genome line: {line!r}")
        params, stmts = genes[m.group(1)]
        qubits = [int(q) for q in m.group(2).split(",")]
        if len(qubits) != len(params):
            raise SystemExit(f"arity mismatch in {line!r}")
        bind = dict(zip(params, qubits))
        n_qubits = max(n_qubits, max(qubits) + 1)
        for st in stmts:
            s = _STMT_RE.match(st)
            if not s:
                raise SystemExit(f"unsupported statement: {st!r}")
            op, angle, args = s.group(1), s.group(2), [bind[a.strip()] for a in s.group(3).split(",")]
            op = _ALIASES.get(op, op)
            if op in ("barrier", "cleave", "measure"):
                continue
            if op not in ("rx", "ry", "rz", "x", "h", "cx"):
                raise SystemExit(f"unsupported gate: {op!r}")
            ops.append((op, tuple(args), float(angle) if angle is not None else 0.0))
    return n_qubits, ops


def simulate(n: int, ops: Sequence[Tuple[str, Tuple[int, ...], float]]) -> np.ndarray:
    """Probabilities over basis index; bit i of the index is qubit i."""
    psi = np.zeros([2] * n, dtype=complex)
    psi[(0,) * n] = 1.0
    for op, qs, angle in ops:
        axis_of = lambda q: n - 1 - q  # noqa: E731  (tensor axis 0 is the most significant bit)
        if op == "cx":
            c, t = axis_of(qs[0]), axis_of(qs[1])
            idx = [slice(None)] * n
            idx[c] = 1
            sub = psi[tuple(idx)]
            t_ax = t if t < c else t - 1
            psi[tuple(idx)] = np.flip(sub, axis=t_ax)
            continue
        u = _FIXED[op] if op in _FIXED else _rot(op[1], angle)
        psi = np.moveaxis(np.tensordot(u, psi, axes=([1], [axis_of(qs[0])])), 0, axis_of(qs[0]))
    return (np.abs(psi) ** 2).reshape(-1)


def loschmidt(probs: np.ndarray, L: int) -> float:
    return -math.log(probs[0] + probs[-1]) / L


def autocorrelator(probs: np.ndarray, L: int, bits: Sequence[int], t: int) -> float:
    idx = np.arange(len(probs))
    z = [float(np.sum(probs * (1 - 2 * ((idx >> i) & 1)))) for i in range(L)]
    return (-1) ** t * sum((-1) ** bits[i] * z[i] for i in range(L)) / L


def np01_from_hamiltonian(h: float, steps: int, L: int = 6, J: float = 1.0, dt: float = 0.1) -> List[float]:
    """Exact first-order Trotter evolution of H = -J ΣZZ - h ΣX from |0…0>, without any circuit file."""
    idx = np.arange(2 ** L)
    z = 1 - 2 * ((idx[:, None] >> np.arange(L)) & 1)
    zz = np.sum(z[:, :-1] * z[:, 1:], axis=1)
    phase = np.exp(1j * J * dt * zz)  # RZZ(-2J dt) on every bond = exp(+i J dt Z Z)
    rx = np.array([[math.cos(h * dt), 1j * math.sin(h * dt)], [1j * math.sin(h * dt), math.cos(h * dt)]])
    psi = np.zeros(2 ** L, dtype=complex)
    psi[0] = 1.0
    out = [loschmidt(np.abs(psi) ** 2, L)]
    for _ in range(steps):
        psi = psi * phase
        t = psi.reshape([2] * L)
        for ax in range(L):
            t = np.moveaxis(np.tensordot(rx, t, axes=([1], [ax])), 0, ax)
        psi = t.reshape(-1)
        out.append(loschmidt(np.abs(psi) ** 2, L))
    return out


def np01_continuous(h: float, times: Sequence[float], L: int = 6, J: float = 1.0) -> List[float]:
    idx = np.arange(2 ** L)
    z = 1 - 2 * ((idx[:, None] >> np.arange(L)) & 1)
    H = np.diag(-J * np.sum(z[:, :-1] * z[:, 1:], axis=1)).astype(complex)
    for i in range(L):
        H[idx, idx ^ (1 << i)] += -h
    w, v = np.linalg.eigh(H)
    c0 = v.conj().T[:, 0]
    out = []
    for t in times:
        psi = v @ (np.exp(-1j * w * t) * c0)
        out.append(loschmidt(np.abs(psi) ** 2, L))
    return out


def np01_endpoints(across: Sequence[float], within: Sequence[float]) -> Dict[str, int]:
    """NP01_PRE_REGISTRATION.md §4, with t = n·0.1; t_p from interior steps n = 1 … 7."""
    peak = max(range(1, 8), key=lambda i: across[i])
    neighbours = [across[max(peak - 2, 0)], across[min(peak + 2, 8)]]
    return {"peak_t_milli": peak * 100,
            "peak_prominence_micro": round((across[peak] - max(neighbours)) * MICRO),
            "contrast_at_peak_micro": round((across[peak] - within[peak]) * MICRO),
            "within_min_step_change_micro": round(min(within[i + 1] - within[i] for i in range(8)) * MICRO),
            "t0_rate_max_micro": round(max(across[0], within[0]) * MICRO)}


def np02_endpoints(inter: Sequence[float], ctrl: Sequence[float]) -> Dict[str, int]:
    """NP02_PRE_REGISTRATION.md §4."""
    return {"t0_min_micro": round(min(inter[0], ctrl[0]) * MICRO),
            "interacting_min_micro": round(min(inter) * MICRO),
            "interacting_t10_micro": round(inter[10] * MICRO),
            "control_t10_micro": round(ctrl[10] * MICRO),
            "mean_late_gap_micro": round(sum(inter[t] - ctrl[t] for t in range(6, 11)) / 5 * MICRO)}


def _compare(name: str, mine: Sequence[float], frozen: Sequence[int], issues: List[str]) -> int:
    worst = max(abs(round(v * MICRO) - f) for v, f in zip(mine, frozen))
    if len(mine) != len(frozen) or worst > TOL_MICRO:
        issues.append(f"{name}: max |Δ| {worst} micro exceeds {TOL_MICRO}")
    return int(worst)


def _compare_endpoints(name: str, mine: Dict[str, int], frozen: Dict[str, int], issues: List[str]) -> int:
    """Endpoints within the same 1e-6; frozen endpoints were computed from the micro-rounded curves."""
    if set(mine) != set(frozen):
        issues.append(f"{name}: endpoint names differ from predictions.json")
        return -1
    worst = max(abs(mine[k] - frozen[k]) for k in mine)
    if worst > TOL_MICRO:
        issues.append(f"{name}: endpoint max |Δ| {worst} micro exceeds {TOL_MICRO}")
    return int(worst)


def run() -> Dict[str, object]:
    pred_path = HERE / "predictions.json"
    pred = json.loads(pred_path.read_text(encoding="utf-8"))
    issues: List[str] = []
    curves: Dict[str, List[float]] = {}
    disorder: Dict[str, List[float]] = {}
    for spec in pred["circuits"]:
        n, ops = parse_circuit((HERE / spec["file"]).read_text(encoding="utf-8"))
        if n != spec["n_qubits"] or sum(op == "cx" for op, _, _ in ops) != spec["cx"]:
            issues.append(f"{spec['name']}: qubit or CX count differs from predictions.json")
        probs = simulate(n, ops)
        name = spec["name"]
        if spec["rung"] == "NP-01":
            curves[name] = [loschmidt(probs, n)]
        else:
            init = [q for op, (q, *_), _ in ops[:3] if op == "x"]
            bits = [1 if q in init else 0 for q in range(n)]
            if bits != [0, 1, 1, 0, 0, 0, 0, 1]:
                issues.append(f"{name}: initial bitstring {bits} is not 01100001")
            t = int(name.rsplit("_t", 1)[1])
            curves[name] = [autocorrelator(probs, n, bits, t)]
            if t >= 1:
                per = [a for op, _, a in ops if op == "rz"]
                k = len(per) // t
                disorder[name] = per[:k]
    results: Dict[str, object] = {}
    np01 = pred["rungs"]["NP-01"]["ideal"]
    mine01 = {q: [curves[f"np01_{q}_n{n}"][0] for n in range(9)] for q in ("across", "within")}
    ham01 = {q: np01_from_hamiltonian(h, 8) for q, h in (("across", 2.0), ("within", 0.5))}
    results["NP-01"] = {
        "max_abs_diff_micro_files": {q: _compare(f"NP-01 {q} (files)", mine01[q], np01["curves"][q], issues) for q in mine01},
        "max_abs_diff_micro_hamiltonian": {q: _compare(f"NP-01 {q} (Hamiltonian)", ham01[q], np01["curves"][q], issues) for q in ham01},
        "endpoints_recomputed": np01_endpoints(mine01["across"], mine01["within"]),
        "continuous_time_reference": {q: [round(v, 6) for v in np01_continuous(h, [n / 10 for n in range(9)])]
                                      for q, h in (("across", 2.0), ("within", 0.5))},
    }
    results["NP-01"]["endpoints_max_abs_diff_micro"] = _compare_endpoints(
        "NP-01 endpoints", results["NP-01"]["endpoints_recomputed"], np01["endpoints"], issues)
    np02 = pred["rungs"]["NP-02"]["ideal"]
    mine02 = {c: [curves[f"np02_{c}_t{t}"][0] for t in range(11)] for c in ("interacting", "control")}
    results["NP-02"] = {
        "max_abs_diff_micro": {c: _compare(f"NP-02 {c}", mine02[c], np02["curves"][c], issues) for c in mine02},
        "endpoints_recomputed": np02_endpoints(mine02["interacting"], mine02["control"]),
    }
    results["NP-02"]["endpoints_max_abs_diff_micro"] = _compare_endpoints(
        "NP-02 endpoints", results["NP-02"]["endpoints_recomputed"], np02["endpoints"], issues)
    inter = [v for k, v in sorted(disorder.items()) if "interacting" in k]
    if any(v != inter[0] for v in inter):
        issues.append("NP-02 interacting circuits do not share one disorder realisation")
    theta, fields = inter[0][:7], inter[0][7:]
    in_range = (all(-0.75 * math.pi - 5e-5 <= a <= -0.25 * math.pi + 5e-5 for a in theta)
                and all(-math.pi - 5e-5 <= a <= math.pi + 5e-5 for a in fields) and len(fields) == 8)
    if not in_range:
        issues.append("NP-02 disorder angles fall outside the preregistered ranges")
    results["NP-02"]["disorder"] = {"theta": theta, "h": fields, "within_preregistered_ranges": in_range}
    return {
        "schema": "osiris.np_pathway.g1_clean_room/1",
        "classification": "CLASSICAL_REFERENCE",
        "predictions_sha256": hashlib.sha256(pred_path.read_bytes()).hexdigest(),
        "tolerance_micro": TOL_MICRO,
        "results": results,
        "numerical_check": "PASS" if not issues else "FAIL",
        "g1_gate": "PENDING_INDEPENDENT_REVIEW",
        "note": ("Clean-room code (no shared implementation) written by the same agent that wrote G0; a reviewer "
                 "other than the G0 author must sign off before G1 is marked complete. No hardware was used."),
        "issues": issues,
    }


def main() -> None:
    out = run()
    OUT.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {OUT.name}: numerical check {out['numerical_check']}, issues {len(out['issues'])}")
    for msg in out["issues"]:
        print("ISSUE:", msg)
    raise SystemExit(1 if out["issues"] else 0)


if __name__ == "__main__":
    main()
