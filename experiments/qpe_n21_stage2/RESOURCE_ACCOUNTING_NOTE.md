# Zero-QPU Resource-Accounting Note: Uncompiled N=21, a=2 QPE Infeasibility on Heron r2

**Date:** 2026-12-01  
**Protocol Context:** OSIRIS Hardware Research Plan v2.1 (Stage 2 Design Gate)  
**QPU Budget Spent:** `0.0 s` (`0.00 RU`) — offline truth-table synthesis, exhaustive basis verification, and read-only target compilation only.  
**Reproducibility Artifacts:** `oracle_synth.py`, `design_report.json`

---

## 1. Purpose and Methodological Rule

Prior demonstrations of Shor order finding for $N=21, a=2$ ($r=6$) on superconducting hardware routinely compress the 5-qubit work register ($\lceil \log_2 21 \rceil = 5$) onto a 2- or 3-qubit subspace spanning the known orbit $\{1, 2, 4, 8, 16, 11\} \bmod 21$ or fold controlled powers modulo $r=6$. As established by Smolin, Smith & Vargo (*Nature* **499**, 163–165, 2013), orbit compression presupposes the multiplicative order $r$ during circuit construction ("compiled Shor") and therefore cannot serve as evidence of hardware order recovery.

Under OSIRIS Hardware Research Plan v2/v2.1, any $N=21, a=2$ circuit must satisfy three non-negotiable synthesis rules:
1. **Full 5-qubit work register ($2^5 = 32$ states):** Controlled multipliers act on all 32 computational basis states, implementing $U_k |x\rangle = |(k x) \bmod 21\rangle$ for $0 \le x < 21$ and identity $|x\rangle \mapsto |x\rangle$ for $21 \le x < 32$.
2. **Repeated squaring without $r=6$:** Counting bit $j$ controls $k_j = 2^{2^j} \bmod 21 \in \{2, 4, 16, 4, 16, \dots\}$ computed purely by classical modular squaring $\bmod 21$, never reducing exponents modulo $r$.
3. **Exhaustive basis + statevector gate:** Every controlled multiplier is verified across all $32 \times 2 = 64$ `(work, control)` basis states, and the full $m=5$ QPE circuit (10 qubits) is checked against the exact analytic QPE marginal $P(y)$ (`max_err = 7.38e-14 < 1e-12`).

---

## 2. Reversible Synthesis & Multi-Controlled Toffoli (MCT) Inventory

Using bidirectional transformation-based reversible synthesis (Miller–Maslov–Dueck) over the 32-entry permutation truth tables (`oracle_synth.py`), with $U_{16} = U_4^{-1}$:

| Controlled Oracle | Total MCT Gates | 2-ctrl | 3-ctrl | 4-ctrl | 5-ctrl | 6-ctrl (incl. QPE control) | Exhaustive $32 \times 2$ Check |
|---|---:|---:|---:|---:|---:|---:|---|
| $c\text{-}U_2$ ($\times 2 \bmod 21$) | **33** | 10 | 5 | 11 | 7 | — *(hist keys = total controls)* | PASS |
| $c\text{-}U_4$ ($\times 4 \bmod 21$) | **40** | 10 | 8 | 14 | 8 | — | PASS |
| $c\text{-}U_{16}$ ($\times 16 \bmod 21$) | **40** | 10 | 8 | 14 | 8 | — | PASS |

*(Note: In `design_report.json`, `controls_histogram` counts total controls including the QPE counting qubit: 2, 3, 4, and 5 controls per gate on the 6-qubit `(c[j], w[0..4])` register.)*

---

## 3. Live Heron r2 Target Compilation (Ancilla-Free, 10–13 Qubits)

Transpiling (`optimization_level=3`, `seed_transpiler=20261201`) against live read-only targets for all three operational 156-qubit Heron r2 backends (`ibm_kingston`, `ibm_marrakesh`, `ibm_fez`) yields:

| Circuit | Backend | Total Qubits | Scheduled `CZ` | ISA Depth | Target Error-Product $\hat{P}_{\text{succ}}$ |
|---|---|---:|---:|---:|---:|
| Single $c\text{-}U_2$ probe (`m=1`) | `ibm_kingston` / `fez` / `marrakesh` | 6 | 1,616 | — | — |
| Full QPE `m=5` | `ibm_kingston` | 10 | **7,647** | 20,012 | **$8.62 \times 10^{-6}$** |
| Full QPE `m=6` | `ibm_kingston` | 11 | **9,247** | 24,084 | **$7.52 \times 10^{-7}$** |
| Full QPE `m=8` | `ibm_kingston` | 13 | **12,325** | 32,033 | **$4.96 \times 10^{-9}$** |
| Full QPE `m=5` | `ibm_marrakesh` | 10 | **7,647** | 19,952 | $7.62 \times 10^{-8}$ |
| Full QPE `m=6` | `ibm_marrakesh` | 11 | **9,247** | 23,991 | $2.28 \times 10^{-9}$ |
| Full QPE `m=8` | `ibm_marrakesh` | 13 | **12,325** | 31,991 | $1.29 \times 10^{-12}$ |
| Full QPE `m=5` | `ibm_fez` | 10 | **7,647** | 20,014 | $7.77 \times 10^{-9}$ |
| Full QPE `m=6` | `ibm_fez` | 11 | **9,247** | 24,063 | $7.88 \times 10^{-11}$ |
| Full QPE `m=8` | `ibm_fez` | 13 | **12,325** | 32,145 | $5.62 \times 10^{-14}$ |

Even on the cleanest backend (`ibm_kingston`), the $m=5$ circuit has $\hat{P}_{\text{succ}} \approx 8.6 \times 10^{-6}$. Over 2,048 shots, the output distribution is indistinguishable from depolarized / readout-biased noise, collapsing direct-rule recovery onto the $6.25\%$ null with zero statistical power.

---

## 4. Clean-Ancilla V-Chain All-to-All Lower Bound (Preempting Synthesis Objections)

To verify that infeasibility is not an artifact of ancilla-free multi-controlled `MCX` synthesis, `oracle_synth.py` also decomposes every $k$-control MCT using 4 clean zeroed ancillae (`anc[0..3]`) via Barenco V-chain Toffoli ladders ($2(k-1)-1$ `CCX`s + 1 `CX`, verified exhaustively across all $32 \times 2$ states on the `anc=|0000>` subspace to `1e-12`) and compiles to `{cz, sx, rz, x}` on an **ideal all-to-all connectivity graph** (zero heavy-hex SWAP routing overhead):

| Clean-Ancilla Circuit (All-to-All Lower Bound) | Total Qubits | Ideal All-to-All `CZ` | Ideal All-to-All Depth | Subspace Check |
|---|---:|---:|---:|---|
| Single $c\text{-}U_2$ (`anc=4`) | 10 | **935** | 3,281 | PASS ($32 \times 2$) |
| Single $c\text{-}U_4$ (`anc=4`) | 10 | **1,170** | 4,106 | PASS ($32 \times 2$) |
| Single $c\text{-}U_{16}$ (`anc=4`) | 10 | **1,170** | 4,107 | PASS ($32 \times 2$) |
| Full QPE `m=5` (`anc=4`) | 14 | **5,635** | 19,725 | — |
| Full QPE `m=6` (`anc=4`) | 15 | **6,815** | 23,837 | — |
| Full QPE `m=8` (`anc=4`) | 17 | **9,181** | 32,063 | — |

Even before adding degree-3 heavy-hex SWAP routing across 14–17 qubits, clean-ancilla V-chain synthesis requires **5,635–9,181 CZs** (depths 19,725–32,063). Likewise, general Cuccaro/Beauregard modular-adder constructions ($2n+3 = 13$ qubits) require $O(n^3)$ two-qubit gates across sequential controlled modular additions per multiplier, remaining in the multi-thousand-CZ regime without fault tolerance.

---

## 5. Disposition

Submitting uncompiled 5-qubit $N=21, a=2$ QPE to `ibm_kingston`, `ibm_marrakesh`, or `ibm_fez` is **blocked under the OSIRIS pre-submission signal gate**: spending QPU budget on a circuit with $\hat{P}_{\text{succ}} < 10^{-5}$ produces a guaranteed null result predictable entirely from target calibration telemetry. We record this exact resource-accounting proof at `0.00 RU` cost and pivot the hardware precision–cost sweep to the structured Mersenne non-dyadic $r=6$ benchmark ($N=63 = 2^6 - 1, a=2$, 6 work qubits, $m \in \{5, 6, 8\}$).
