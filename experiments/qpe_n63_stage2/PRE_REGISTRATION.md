# OSIRIS-QPE-N63-STAGE2 — Preregistration

**Protocol ID:** `OSIRIS-QPE-N63-STAGE2`  
**Plan Reference:** OSIRIS Hardware Research Plan v2.1 (2026-12-01), Revised Stage 2b  
**Hash Binding:** Written and SHA-256 hashed prior to staging; bound alongside `bundle_isa.qpy`, `target_snapshot.json`, `dependency_lock.json`, and `postprocessor_lock.json` into `approval_string`. Any post-stage edit causes `--submit` to fail closed.

---

## 1. Research Question

For non-dyadic multiplicative order $r = 6$ on IBM Heron r2 hardware, how does **direct-rule order recovery in excess of a width-matched hardware no-multiplier null** trade off against circuit depth and Runtime Unit (RU) cost across counting-register widths $m \in \{5, 6, 8\}$? Specifically, does $m = 6$ (`+22.3 pp` ideal excess over uniform) or $m = 8$ (`+24.5 pp` ideal excess, deeper `IQFT` + two extra controlled multipliers) retain higher **excess per RU**?

---

## 2. Circuit Family & Scope Boundary

We use composite Mersenne modulus **$N = 63 = 2^6 - 1 = 7 \times 9$**, base **$a = 2$** ($r = 6$, $\gcd(2^3 \mp 1, 63) = \{7, 9\}$), on a **6-qubit work register** (`w[0..5]`, $2^6 = 64$ basis states) initialized to $|1\rangle$:
- Counting bit $j \in \{0, \dots, m-1\}$ controls multiplication by $k_j = 2^{2^j} \bmod 63 \in \{2, 4, 16, 4, 16, \dots\}$, computed purely via classical modular squaring $\bmod 63$ without feeding $r = 6$ to the generator.
- Because $N = 2^6 - 1$, $x \mapsto (2^s x) \bmod 63$ is an exact 6-wire cyclic rotation on all 64 basis states ($0 \mapsto 0$ and $63 \mapsto 63$ are fixed points), decomposed into disjoint wire-swap cycles (`5 CSWAP`s for $\times 2$; `4 CSWAP`s each for $\times 4$ and $\times 16$).
- **Scope boundary (following Yang & Markidis, May 2026, `arXiv:2605.16074`):** This structured Mersenne barrel-shift oracle isolates non-dyadic $r = 6$ QPE phase-precision vs depth scaling under hardware noise; it is **not** a claim of general non-Mersenne modular arithmetic (whose $N = 21$ resource barrier is reported separately in `experiments/qpe_n21_stage2/RESOURCE_ACCOUNTING_NOTE.md`).

### Fixed PUB Order (8 PUBs, 2,048 shots per PUB = 16,384 shots)

| PUB # | Name | Qubits | Circuit Specification | Ideal Counting Distribution |
|---:|---|---:|---|---|
| 0 | `qpe_m8` | 14 (`8c + 6w`) | Full QPE, $N=63, a=2, m=8$, work $= |1\rangle$ | $r=6$ QPE distribution ($m=8$) |
| 1 | `qpe_m6` | 12 (`6c + 6w`) | Full QPE, $N=63, a=2, m=6$, work $= |1\rangle$ | $r=6$ QPE distribution ($m=6$) |
| 2 | `qpe_m5` | 11 (`5c + 6w`) | Full QPE, $N=63, a=2, m=5$, work $= |1\rangle$ | $r=6$ QPE distribution ($m=5$) |
| 3 | `nomult_m8` | 14 (`8c + 6w`) | `qpe_m8` with all controlled multipliers removed | $y = 0$ w.p. $1$ |
| 4 | `nomult_m6` | 12 (`6c + 6w`) | `qpe_m6` with all controlled multipliers removed | $y = 0$ w.p. $1$ |
| 5 | `nomult_m5` | 11 (`5c + 6w`) | `qpe_m5` with all controlled multipliers removed | $y = 0$ w.p. $1$ |
| 6 | `fixture_y77_m8` | 14 (`8c + 6w`) | `X` on `c[0], c[2], c[3], c[6]` (`0b01001101`), measure `c` | $y = 77$ w.p. $1$ *(asymmetric under bit-reversal, nibble-swap, and pair-swap)* |
| 7 | `ones_y255_m8` | 14 (`8c + 6w`) | `X` on `c[0..7]`, measure `c` | $y = 255$ w.p. $1$ |

---

## 3. Staging, Physical Layout Sharing & Quota Rules

- **Backend & Offline Seed Selection (Frozen at `--stage`):** Evaluate `{ibm_kingston, ibm_marrakesh, ibm_fez}` across deterministic transpiler seeds `20261201 + s` ($s \in \{0, \dots, 15\}$) at `optimization_level = 3`. For each `(backend, seed)`, `qpe_m8` defines the 14-qubit layout `layout_m8 = layout_c[0..7] + layout_w[0..5]`; all $m \in \{5, 6\}$ PUBs reuse `layout_c[:m] + layout_w`, and all $m = 8$ PUBs reuse `layout_m8`. Pick the `(backend, seed)` maximizing the geometric mean of target-error-product estimated success $(\hat{P}_{\text{succ}}(m=5)\hat{P}_{\text{succ}}(m=6)\hat{P}_{\text{succ}}(m=8))^{1/3}$.
- **Execution Options:** Single `SamplerV2` job, `2,048` shots per PUB, default primitive options (no dynamical decoupling — reserved for Stage 5 A/B; no Pauli twirling).
- **Budget & Stopping Rule:** Stage 2 cap `150.0 s`; hard untouched floor `76.0 s` reserved for `ECHO-CONFIRM` W3–W6. Submitted at most once; failed/cancelled jobs are recorded as `INCONCLUSIVE`, never silently rerun. No post-hoc shot or qubit exclusions.

---

## 4. Frozen Post-Processing Rules & Exact Analytic Rates

Parse each measured counting bitstring as big-endian integer $y \in \{0, \dots, 2^m - 1\}$ (verified on hardware by PUB 6 `fixture_y77_m8`). Expand $y / 2^m$ in continued-fraction convergents $p_i / q_i$ with $q_i < 63$:
- **Primary Endpoint (`direct` rule):** Shot $y$ recovers the order iff some convergent $(p_i, q_i)$ has $p_i \ne 0$, $1 < q_i < 63$, $2^{q_i} \equiv 1 \pmod{63}$, and $2^d \not\equiv 1 \pmod{63}$ for every proper divisor $d \mid q_i$. **No multiples of $q_i$ are tested.**
- **Secondary Endpoint (`≤3q` rule, descriptive only):** Tests candidate orders $t \in \{q_i, 2q_i, 3q_i\}$ with $1 < t < 63$ for minimal order.

Exact analytic rates for $N=63, a=2$ ($r=6$):
- **$m = 5$:** `direct` ideal `0.229492` (`23.0%`), uniform null `0.062500` (`6.3%`), excess **`+0.166992` (`+16.7 pp`)**; `≤3q` ideal `0.725667`, uniform `0.531250`.
- **$m = 6$:** `direct` ideal `0.285787` (`28.6%`), uniform null `0.062500` (`6.3%`), excess **`+0.223287` (`+22.3 pp`)**; `≤3q` ideal `0.785049`, uniform `0.546875`.
- **$m = 8$:** `direct` ideal `0.322892` (`32.3%`), uniform null `0.078125` (`7.8%`), excess **`+0.244767` (`+24.5 pp`)**; `≤3q` ideal `0.823073`, uniform `0.574219`.

For each width $m \in \{5, 6, 8\}$, define hardware-null excess $\Delta_{\text{hw}}(m) = \hat{p}_{\text{direct}}(\text{qpe\_m}) - \hat{p}_{\text{direct}}(\text{nomult\_m})$ with 95% Newcombe–Wilson confidence interval, and cost-normalized efficiency $\eta_{\text{RU}}(m) = \Delta_{\text{hw}}(m) / \text{RU}_{\text{qpe}}(m)$ (`1 RU = 60 s`, reported for both scheduled duration and billed job share).

---

## 5. Gates, Hypotheses & Decision Rule

- **G1 (Instrumentation / Endianness Gate):** Fraction of `fixture_y77_m8` shots at $y = 77$ is $\ge 0.80$. If `G1` fails, no scientific hypothesis is interpreted (`INVALID_INSTRUMENTATION`).
- **G2 (Peak-Neighborhood Comb Gate):** At least one QPE width $m \in \{5, 6, 8\}$ places $> 0.40$ probability mass within $\pm 1$ bin of the 6 nearest-integer peaks $\lfloor s \cdot 2^m / 6 + 1/2 \rfloor$ ($s \in \{0..5\}$).
- **H1 (`m ∈ {5, 6, 8}` vs Uniform Null):** 95% Wilson lower bound of $\hat{p}_{\text{direct}}(\text{qpe\_m})$ exceeds the exact uniform null (`0.0625` for $m \in \{5,6\}$; `0.078125` for $m=8$).
- **H2 (`m ∈ {5, 6, 8}` vs Matched Hardware Null — Primary Signal Test):** Lower bound of the 95% Newcombe–Wilson CI for $\Delta_{\text{hw}}(m) = \hat{p}_{\text{direct}}(\text{qpe\_m}) - \hat{p}_{\text{direct}}(\text{nomult\_m})$ is strictly $> 0$.
- **H3 (Precision–Cost Comparison across $m \in \{5, 6, 8\}$):** Rank widths by point estimate of $\eta_{\text{RU}}(m) = \Delta_{\text{hw}}(m) / \text{RU}_{\text{qpe}}(m)$ (and raw $\Delta_{\text{hw}}(m)$), selecting the top two widths with `H2` supported for Stage 3 independent-calibration replication.
