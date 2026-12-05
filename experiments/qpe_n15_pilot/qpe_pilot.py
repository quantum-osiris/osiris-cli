#!/usr/bin/env python3
"""OSIRIS-QPE-N15-PILOT: instrumentation pilot for the N=21 precision-cost study.

Modes (see PRE_REGISTRATION.md):
  --verify                      exhaustive oracle + statevector + endianness checks (local, 0 s QPU)
  --stage                       read-only: fetch backend targets, choose + freeze backend/layout,
                                write ISA bundle (qpy) + manifest, print approval string. No submission.
  --submit --approve S          submit the frozen bundle once (S = QPE-PILOT:<bundle16>)
  --analyze                     apply the preregistered rules to the harvested counts
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

HERE = Path(__file__).resolve().parent
PROTOCOL_ID = "OSIRIS-QPE-N15-PILOT"
N_MOD, BASE_A, N_WORK = 15, 2, 4
SHOTS = 2048
SEED_TRANSPILER = 20261201
BACKENDS = ("ibm_fez", "ibm_marrakesh", "ibm_kingston")
ECHO_RESERVE_S = 76.0          # committed to ECHO-CONFIRM W3-W6; never spent here
QPU_CAP_S = 40.0               # stage-1 cap from Research Plan v2
FIXTURE_Y = 5                  # bit-order fixture: X on counting qubits 0 and 2
FIXTURE_MIN_FRACTION = 0.80
BUNDLE_QPY = HERE / "bundle_isa.qpy"
MANIFEST = HERE / "manifest.json"
PREREG = HERE / "PRE_REGISTRATION.md"
RESULTS_DIR = HERE / "results"


# --------------------------------------------------------------------------- math
def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def mul_mod(x: int, k: int) -> int:
    """Reference operator U_k|x> = |k x mod N> for x < N, identity on x >= N."""
    return (k * x) % N_MOD if x < N_MOD else x


def convergents(y: int, m: int, n_mod: int) -> List[Tuple[int, int]]:
    num, den = y, 1 << m
    p2, p1, q2, q1 = 0, 1, 1, 0
    out = []
    while den:
        a, rem = divmod(num, den)
        num, den = den, rem
        p, q = a * p1 + p2, a * q1 + q2
        if q >= n_mod:
            break
        out.append((p, q))
        p2, p1, q2, q1 = p1, p, q1, q
    return out


def is_order(a: int, q: int, n_mod: int) -> bool:
    return 1 < q < n_mod and pow(a, q, n_mod) == 1 and all(
        pow(a, d, n_mod) != 1 for d in range(1, q) if q % d == 0)


def recovers_direct(y: int, m: int, n_mod: int = N_MOD, a: int = BASE_A) -> bool:
    """Frozen primary rule: any convergent p/q with p != 0, q < N, a^q = 1 minimal. No multiples."""
    return any(p != 0 and is_order(a, q, n_mod) for p, q in convergents(y, m, n_mod))


def ideal_distribution(m: int, r: int) -> List[float]:
    M = 1 << m
    probs = []
    for y in range(M):
        tot = 0.0
        for s in range(r):
            d = Fraction(s, r) - Fraction(y, M)
            if d.denominator == 1:
                tot += M * M
            else:
                x = float(d)
                tot += (math.sin(math.pi * x * M) / math.sin(math.pi * x)) ** 2
        probs.append(tot / (r * M * M))
    return probs


def multiplicative_order(a: int, n_mod: int) -> int:
    k, v = 1, a % n_mod
    while v != 1:
        v, k = (v * a) % n_mod, k + 1
    return k


# --------------------------------------------------------------------------- circuits
def _controlled_rotl(qc, ctrl, work, shift: int) -> None:
    """Controlled cyclic left-rotation of the 4 work bits by `shift`.

    For N = 2^4 - 1, x -> 2^shift * x mod 15 is exactly a cyclic bit rotation on all 16
    basis states (0 and 15 are fixed points), so this is the full identity-extended operator.
    The rotation is derived from the register width, not from the order of a.
    """
    for _ in range(shift % N_WORK):
        # rotate-left by one: b3<-b2<-b1<-b0<-b3
        qc.cswap(ctrl, work[2], work[3])
        qc.cswap(ctrl, work[1], work[2])
        qc.cswap(ctrl, work[0], work[1])


def build_qpe(m: int, with_oracle: bool = True, measure: bool = True):
    from qiskit import ClassicalRegister, QuantumCircuit, QuantumRegister
    from qiskit.circuit.library import QFTGate

    c, w = QuantumRegister(m, "c"), QuantumRegister(N_WORK, "w")
    cr = ClassicalRegister(m, "meas")
    qc = QuantumCircuit(c, w, cr, name=f"qpe_m{m}" + ("" if with_oracle else "_nomult"))
    qc.x(w[0])                          # |1>
    qc.h(c)
    if with_oracle:
        for j in range(m):              # controlled U^(2^j), U = x2 mod 15 (repeated squaring)
            power = pow(BASE_A, 1 << j, N_MOD)
            shift = int(math.log2(power))   # 2^shift = 2^(2^j) mod 15
            _controlled_rotl(qc, c[j], w, shift)
    qc.append(QFTGate(m).inverse(), c[:])
    if measure:
        qc.measure(c, cr)
    return qc


def build_basis_fixture(m: int, y: int, name: str):
    from qiskit import ClassicalRegister, QuantumCircuit, QuantumRegister

    c, w = QuantumRegister(m, "c"), QuantumRegister(N_WORK, "w")
    cr = ClassicalRegister(m, "meas")
    qc = QuantumCircuit(c, w, cr, name=name)
    for k in range(m):
        if (y >> k) & 1:
            qc.x(c[k])
    qc.measure(c, cr)
    return qc


def pilot_circuits():
    """Ordered PUB list. Index order is part of the preregistration."""
    return [
        ("qpe_m4", build_qpe(4)),
        ("qpe_m2", build_qpe(2)),
        ("nomult_m4", build_qpe(4, with_oracle=False)),
        ("fixture_y5_m4", build_basis_fixture(4, FIXTURE_Y, "fixture_y5_m4")),
        ("ones_y15_m4", build_basis_fixture(4, 15, "ones_y15_m4")),
    ]


def counts_to_y(counts: Dict[str, int]) -> Dict[int, int]:
    """Qiskit bitstrings are big-endian over the classical register: key '0101' -> y=5."""
    out: Dict[int, int] = {}
    for key, n in counts.items():
        y = int(key.replace(" ", ""), 2)
        out[y] = out.get(y, 0) + n
    return out


# --------------------------------------------------------------------------- verify
def verify() -> Dict[str, Any]:
    import numpy as np
    from qiskit import QuantumCircuit, QuantumRegister
    from qiskit.quantum_info import Operator, Statevector

    r = multiplicative_order(BASE_A, N_MOD)
    report: Dict[str, Any] = {"order_r_evaluator_only": r}

    # 1. exhaustive oracle check: controlled rotation == U_(2^shift) on all 16 inputs, ctrl=1 and 0
    for shift in (1, 2):
        c, w = QuantumRegister(1, "c"), QuantumRegister(N_WORK, "w")
        qc = QuantumCircuit(c, w)
        _controlled_rotl(qc, c[0], w, shift)
        U = Operator(qc).data
        k = 1 << shift
        for x in range(16):
            for ctrl in (0, 1):
                idx_in = ctrl | (x << 1)
                expect_x = mul_mod(x, k) if ctrl else x
                idx_out = ctrl | (expect_x << 1)
                if abs(U[idx_out, idx_in] - 1) > 1e-12:
                    raise AssertionError(f"oracle mismatch shift={shift} x={x} ctrl={ctrl}")
    report["oracle_exhaustive"] = "PASS (2 shifts x 16 inputs x ctrl in {0,1})"

    # 2. statevector marginals == exact analytic distribution
    for m in (2, 4):
        sv = Statevector(build_qpe(m, measure=False))
        p = sv.probabilities(qargs=list(range(m)))
        ideal = ideal_distribution(m, r)
        err = float(np.max(np.abs(np.array(p) - np.array(ideal))))
        if err > 1e-12:
            raise AssertionError(f"m={m} statevector vs analytic err={err}")
        report[f"statevector_m{m}_max_err"] = err
    sv0 = Statevector(build_qpe(4, with_oracle=False, measure=False)).probabilities(qargs=list(range(4)))
    if abs(sv0[0] - 1) > 1e-12:
        raise AssertionError("no-multiplier control must give y=0")
    report["nomult_control"] = "PASS (y=0 w.p. 1)"

    # 3. endianness: sampled fixture key -> y
    from qiskit.providers.basic_provider import BasicSimulator
    res = BasicSimulator().run(build_basis_fixture(4, FIXTURE_Y, "fx"), shots=64, seed_simulator=1).result()
    ys = counts_to_y(res.get_counts())
    if ys != {FIXTURE_Y: 64}:
        raise AssertionError(f"endianness fixture decoded {ys}")
    from qiskit import transpile
    sim = BasicSimulator()
    res = sim.run(transpile(build_qpe(4), sim, seed_transpiler=1), shots=4096, seed_simulator=7).result()
    support = set(counts_to_y(res.get_counts()))
    if not support <= {0, 4, 8, 12}:
        raise AssertionError(f"sampled QPE support {support}")
    report["endianness_fixture"] = "PASS (key decodes to y=5; sampled QPE support subset of {0,4,8,12})"

    # 4. preregistered rule values
    for m in (2, 4):
        ideal = ideal_distribution(m, r)
        M = 1 << m
        report[f"m{m}_ideal_direct_recovery"] = sum(pi for y, pi in enumerate(ideal) if recovers_direct(y, m))
        report[f"m{m}_uniform_null_recovery"] = sum(recovers_direct(y, m) for y in range(M)) / M
    return report


# --------------------------------------------------------------------------- stage (read-only)
def _service():
    from qiskit_ibm_runtime import QiskitRuntimeService
    tok = os.environ.get("IBM_QUANTUM_TOKEN")
    if not tok:
        raise SystemExit("IBM_QUANTUM_TOKEN not set (export it from ~/.env.local without printing)")
    return QiskitRuntimeService(channel="ibm_quantum_platform", token=tok, instance="open-instance")


def _est_success(isa, target) -> float:
    """Product of (1 - error) over every scheduled op incl. measurement, from the live target."""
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
            logp += math.log(max(1e-9, 1.0 - props.error))
    return math.exp(logp)


def stage() -> Dict[str, Any]:
    from qiskit import qpy
    from qiskit.transpiler import generate_preset_pass_manager

    svc = _service()
    named = pilot_circuits()
    candidates = []
    for bname in BACKENDS:
        be = svc.backend(bname)
        pm = generate_preset_pass_manager(optimization_level=3, backend=be, seed_transpiler=SEED_TRANSPILER)
        isa_m4 = pm.run(named[0][1])
        layout = isa_m4.layout.initial_index_layout(filter_ancillas=True)
        pm_fixed = generate_preset_pass_manager(optimization_level=3, backend=be,
                                                seed_transpiler=SEED_TRANSPILER, initial_layout=layout)
        isa = [isa_m4] + [pm_fixed.run(qc) if qc.num_qubits == 8 else pm.run(qc) for _, qc in named[1:]]
        score = _est_success(isa_m4, be.target)
        cz = int(isa_m4.count_ops().get("cz", 0))
        candidates.append({"backend": bname, "qpe_m4_est_success": score, "qpe_m4_cz": cz,
                           "qpe_m4_depth": isa_m4.depth(), "layout_m4": layout, "_isa": isa, "_be": be})
        print(f"[stage] {bname}: qpe_m4 cz={cz} depth={isa_m4.depth()} est_success={score:.4f}")

    best = max(candidates, key=lambda c: c["qpe_m4_est_success"])
    be, isa = best["_be"], best["_isa"]
    with BUNDLE_QPY.open("wb") as f:
        qpy.dump(isa, f)
    qpy_sha = sha256_bytes(BUNDLE_QPY.read_bytes())

    dur = []
    for circ in isa:
        try:
            dur.append(float(circ.estimate_duration(be.target, unit="s")))
        except Exception:  # noqa: BLE001 - estimate only
            dur.append(float("nan"))
    rep_delay = float(getattr(be.configuration(), "default_rep_delay", 250e-6) or 250e-6)
    est_qpu_s = sum(SHOTS * ((d if d == d else 0.0) + rep_delay) for d in dur) + 5.0

    usage = svc.usage()
    remaining = float(usage["usage_remaining_seconds"])
    params = {
        "protocol": PROTOCOL_ID, "backend": best["backend"], "shots_per_pub": SHOTS,
        "pub_names": [n for n, _ in named], "seed_transpiler": SEED_TRANSPILER,
        "optimization_level": 3, "layout_m4": best["layout_m4"], "qpy_sha256": qpy_sha,
        "prereg_sha256": sha256_bytes(PREREG.read_bytes()),
    }
    bundle_sha = sha256_bytes(canonical(params))
    manifest = {
        **params,
        "bundle_sha256": bundle_sha,
        "approval_string": f"QPE-PILOT:{bundle_sha[:16]}",
        "staged_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "backend_candidates": [{k: v for k, v in c.items() if not k.startswith("_")} for c in candidates],
        "isa_ops": [dict(c.count_ops()) for c in isa],
        "isa_depths": [c.depth() for c in isa],
        "est_circuit_durations_s": dur,
        "est_qpu_seconds_local": est_qpu_s,
        "quota_remaining_s_at_stage": remaining,
        "quota_gate_pass": remaining - ECHO_RESERVE_S >= min(est_qpu_s, QPU_CAP_S) and est_qpu_s <= QPU_CAP_S,
        "hardware": False,
        "status": "STAGED_NOT_SUBMITTED",
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


# --------------------------------------------------------------------------- submit (Tier 3)
def submit(approve: str) -> Dict[str, Any]:
    from qiskit import qpy
    from qiskit_ibm_runtime import SamplerV2

    man = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if sha256_bytes(BUNDLE_QPY.read_bytes()) != man["qpy_sha256"]:
        raise SystemExit("FAIL-CLOSED: qpy bundle hash differs from manifest")
    if sha256_bytes(PREREG.read_bytes()) != man["prereg_sha256"]:
        raise SystemExit("FAIL-CLOSED: preregistration changed after staging")
    if approve != man["approval_string"]:
        raise SystemExit("FAIL-CLOSED: approval string does not match frozen bundle")
    RESULTS_DIR.mkdir(exist_ok=True)
    if (RESULTS_DIR / "job.json").exists():
        raise SystemExit("FAIL-CLOSED: already submitted once (results/job.json exists)")
    svc = _service()
    remaining = float(svc.usage()["usage_remaining_seconds"])
    if remaining - ECHO_RESERVE_S < man["est_qpu_seconds_local"] or man["est_qpu_seconds_local"] > QPU_CAP_S:
        raise SystemExit(f"FAIL-CLOSED: quota gate (remaining={remaining}s, reserve={ECHO_RESERVE_S}s)")
    intent = {"bundle_sha256": man["bundle_sha256"], "backend": man["backend"],
              "intent_utc": dt.datetime.now(dt.timezone.utc).isoformat(), "status": "SUBMITTING"}
    (RESULTS_DIR / "intent.json").write_text(json.dumps(intent, indent=2) + "\n", encoding="utf-8")
    with BUNDLE_QPY.open("rb") as f:
        circuits = qpy.load(f)
    sampler = SamplerV2(mode=svc.backend(man["backend"]))
    sampler.options.default_shots = SHOTS
    job = sampler.run(circuits)
    rec = {**intent, "job_id": job.job_id(), "status": "SUBMITTED",
           "submitted_utc": dt.datetime.now(dt.timezone.utc).isoformat()}
    (RESULTS_DIR / "job.json").write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
    print(f"[submitted] job {job.job_id()} on {man['backend']}; waiting for result...")
    result = job.result()
    raw = {name: pub.data.meas.get_counts() for name, pub in zip(man["pub_names"], result)}
    (RESULTS_DIR / "counts_raw.json").write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        rec["usage_quantum_seconds"] = job.usage()
    except Exception:  # noqa: BLE001
        pass
    rec["status"] = "DONE"
    rec["counts_sha256"] = sha256_bytes((RESULTS_DIR / "counts_raw.json").read_bytes())
    (RESULTS_DIR / "job.json").write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
    return rec


# --------------------------------------------------------------------------- analyze
def wilson(k: int, n: int, z: float = 1.959964) -> Tuple[float, float]:
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return c - h, c + h


def analyze(counts_path: Path = RESULTS_DIR / "counts_raw.json") -> Dict[str, Any]:
    raw = json.loads(counts_path.read_text(encoding="utf-8"))
    r = multiplicative_order(BASE_A, N_MOD)
    out: Dict[str, Any] = {"protocol": PROTOCOL_ID}
    fx = counts_to_y(raw["fixture_y5_m4"])
    n = sum(fx.values())
    out["G1_fixture_fraction"] = fx.get(FIXTURE_Y, 0) / n
    out["G1_pass"] = out["G1_fixture_fraction"] >= FIXTURE_MIN_FRACTION
    for name, m in (("qpe_m4", 4), ("qpe_m2", 2), ("nomult_m4", 4)):
        ys = counts_to_y(raw[name])
        n = sum(ys.values())
        M = 1 << m
        # the no-multiplier control's ideal is y=0 with certainty, not the QPE distribution
        ideal = [1.0] + [0.0] * (M - 1) if name == "nomult_m4" else ideal_distribution(m, r)
        emp = [ys.get(y, 0) / n for y in range(M)]
        k = sum(c for y, c in ys.items() if recovers_direct(y, m))
        lo, hi = wilson(k, n)
        null = sum(recovers_direct(y, m) for y in range(M)) / M
        out[name] = {"shots": n, "direct_recovery": k / n, "wilson95": [lo, hi],
                     "uniform_null": null, "excess_over_uniform": k / n - null,
                     "tvd_to_ideal": 0.5 * sum(abs(a - b) for a, b in zip(emp, ideal)),
                     "peak_mass_0_4_8_12": sum(emp[y] for y in range(M) if (y * r) % M == 0) if m == 4 else None}
    q4, nm = out["qpe_m4"], out["nomult_m4"]
    out["H1_pass"] = q4["wilson95"][0] > q4["uniform_null"]
    out["H2_pass"] = q4["wilson95"][0] > nm["wilson95"][1]
    out["G2_peak_mass_pass"] = q4["peak_mass_0_4_8_12"] >= 0.50
    (counts_path.parent / "analysis.json").write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--verify", action="store_true")
    g.add_argument("--stage", action="store_true")
    g.add_argument("--submit", action="store_true")
    g.add_argument("--analyze", action="store_true")
    ap.add_argument("--approve", default="")
    a = ap.parse_args(argv)
    if a.verify:
        print(json.dumps(verify(), indent=2))
    elif a.stage:
        man = stage()
        print(json.dumps({k: man[k] for k in ("backend", "approval_string", "est_qpu_seconds_local",
                                               "quota_remaining_s_at_stage", "quota_gate_pass", "isa_depths")}, indent=2))
    elif a.submit:
        print(json.dumps(submit(a.approve), indent=2))
    else:
        print(json.dumps(analyze(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
