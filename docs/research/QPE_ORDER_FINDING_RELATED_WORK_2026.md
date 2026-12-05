# Related-Work Review: Noisy Quantum Order Finding & Shor QPE Benchmarks on IBM Hardware (Through 2026)

**Date:** 2026-12-01  
**Scope:** Mandatory literature review prior to any novelty positioning for OSIRIS Hardware Research Plan v2.1.

---

## 1. Executive Summary

Executing Shor's order-finding subroutine or sweeping QPE counting-register precision on IBM superconducting processors is **not novel in itself**. Furthermore, recent large-scale empirical work in 2026 has already mapped noisy order-finding recoverability across hundreds of distributions on IBM Heron processors (including `ibm_kingston`).

Consequently, OSIRIS claims **zero novelty** for "running Shor/QPE on IBM Heron" or "sweeping Mersenne order-finding widths." Instead, our contribution is strictly methodological and metrological:
1. **Direct-rule shot-level recovery excess over both analytic uniform and width-matched hardware no-multiplier controls**, isolating genuine phase-kickback interference from permissive continued-fraction post-processing (`≤3q` inflation) and hardware readout/`IQFT` bias;
2. **Excess-per-Runtime-Unit ($\Delta_{\text{hw}} / \text{RU}$) precision–cost accounting** under an explicit open-instance QPU budget;
3. **Zero-QPU pre-submission resource-accounting gate** proving why uncompiled 5-qubit $N=21, a=2$ QPE (`7,647–12,325` routed CZs; `5,635–9,181` clean-ancilla all-to-all CZs) lies below the Heron r2 noise floor without orbit-folding shortcuts; and
4. **Cryptographic Stage-0 execution provenance** binding the ISA QPY circuits, live backend target snapshot, dependency lock, frozen post-processor, and preregistration SHA-256 into a pre-network submission-intent receipt.

---

## 2. Primary Literature Matrix

| Study | Hardware / Scale | Circuit Family | Post-Processing / Endpoint | Gap Addressed by OSIRIS v2.1 |
|---|---|---|---|---|
| **Smolin, Smith & Vargo (2013)**, *"Oversimplifying quantum factoring"*, *Nature* **499**, 163–165 | Critique of photonic / NMR / trap demos | Compiled / orbit-compressed Shor | Exposes circularity of reducing work registers using known order $r$ | Enforces full $\lceil \log_2 N \rceil$ basis-verified multipliers without feeding $r$ to circuit synthesis; disqualifies 2- and 3-qubit $N=21$ circuits as compiler demos. |
| **Beauregard (2003)**, *"Circuit for Shor's algorithm using 2n+3 qubits"*, *Quant. Inf. Comp.* **3**(2), 175–192 | Theoretical synthesis | Exact Draper QFT modular adders ($2n+3$ qubits, $O(n^3)$ gates) | Asymptotic gate/qubit count | Explains why general non-Mersenne $n=5$ ($N=21$) multipliers require multi-thousand 2Q gate counts prior to error correction. |
| **Monz et al. (2016)**, *"Realization of a scalable Shor algorithm"*, *Science* **351**, 1068–1070 | Ion-trap (5 qubits, $N=15$) | Semiclassical iterative QPE (qubit recycling) | Distribution fidelity; classical feed-forward | Iterative QPE trades width for mid-circuit measurement + reset latency; our study isolates standard coherent QPE width ($m \in \{5,6,8\}$) vs `IQFT` + multiplier depth on Heron r2. |
| **Amico, Saleem & Kumph (2019)**, *"Experimental study of Shor's factoring algorithm using the IBM Q Experience"*, *Phys. Rev. A* **100**, 012305 | IBM 16Q (`ibmq_16_melbourne`), $N \in \{15, 21, 35\}$ | Orbit-compressed / compiled controlled operations ($N=21$ on reduced work space) | Peak distribution comparison & KL divergence | Relied on reduced state-space compilation rather than full 32-state 5-qubit permutation unitaries; no matched hardware no-multiplier null. |
| **Skosana & Tame (2021)**, *"Demonstration of Shor's factoring algorithm for N=21 on IBM quantum processors"*, *Sci. Rep.* **11**, 16599 | IBM 5Q/7Q Falcon, $N=21, a=4$ ($r=3$) | 2-qutrit / 2-work-qubit compiled $r=3$ circuit ($m=3$ counting) | Continued fractions on compiled $r=3$ subspace | Uses $a=4$ ($r=3$, odd order, compiled onto 2 work qubits); presupposes subspace structure and omits null-excess accounting. |
| **Yang & Markidis (May 2026)**, *"When Noisy Quantum Order Finding Remains Recoverable for Shor's Algorithm"*, **arXiv:2605.16074** | **680 precision-register distributions** on IBM (`ibm_boston`, `ibm_kingston`, `ibm_miami`, `ibm_pittsburgh`, `ibm_torino`) | Structured Mersenne order-finding circuits, $N \in \{3, 7, 15, 31, 63, 127\}$, $a \in \{2, 4, 8, 16\}$, varied AQFT truncation | Distribution-level recoverability features (*dominant verified mass fraction*, *verified margin fraction*, *autocorrelation peak strength*, *normalized entropy*); AUROC & random-forest feature importance | **Closest prior art.** Uses the same Mersenne barrel-shift family (including $N=15$ and $N=63$ on `ibm_kingston`). Does **not** evaluate shot-level direct-rule excess over a width-matched hardware no-multiplier null, penalize `≤3q` noise inflation (`53–58%` uniform pass rate), report excess-per-RU cost efficiency, or bind runs in hash-chained pre-submission receipts. |

---

## 3. Methodological Positioning Against Yang & Markidis (2026, arXiv:2605.16074)

Because Yang & Markidis (`arXiv:2605.16074`) already collected 680 precision-register distributions across Mersenne moduli $N \in \{3, 7, 15, 31, 63, 127\}$ on `ibm_kingston` and sibling IBM backends, OSIRIS v2.1 adopts three explicit rules for any technical report or manuscript:

1. **Explicit Citation & Credit:** Cite Yang & Markidis (`arXiv:2605.16074`) directly when introducing the Mersenne $N=63 = 2^6 - 1, a=2$ ($r=6$) barrel-shift oracle as a structured NISQ order-finding testbed.
2. **Distinguish Post-Processing Regimes:** Show quantitatively why permissive bounded-multiple continued-fraction rules (`≤3q`) allow uniform noise to succeed $53.1\%–57.6\%$ of the time for $r=6$, and why **direct minimal-order convergent recovery** (`q < N`, no multiples) paired with a **width-matched hardware no-multiplier null** (`nomult_m{5,6,8}`) is required to prevent false-positive recoverability claims under readout bias.
3. **Separate Structured Mersenne Benchmarks from General Factoring:** Never describe Mersenne barrel-shift QPE ($N=2^n - 1, a=2$, where $2^s x \bmod (2^n-1)$ is an exact $n$-wire cyclic rotation and $r=n$) as scalable non-Mersenne factoring. Pair the positive $N=63, a=2$ ($r=6$) precision–cost curve with the zero-QPU $N=21, a=2$ ($r=6$) infeasibility proof (`experiments/qpe_n21_stage2/RESOURCE_ACCOUNTING_NOTE.md`) so readers see the exact gap between structured wire-permutation oracles (`~300–550` routed CZs) and arbitrary modular arithmetic (`7,647–12,325` routed CZs) on Heron r2.
