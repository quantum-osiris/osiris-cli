# OSIRIS Hardware Research Plan v2.1 — Null-Controlled r=6 QPE Precision–Cost Study & N=21 Resource Proof

**Date:** 2026-12-01  
**Author / Audit:** `@devin` · OSIRIS Hardware Verification Pipeline  
**Supersedes:** Research Plan v2 (2026-12-01) after Stage 1 hardware execution (`dc7c3hdhdvas73btsdm0`), Stage 2 $N=21$ synthesis gate, $N=15$ dyadic-degeneracy check, and related-work audit (`arXiv:2605.16074`).

---

## 1. Account & Rolling Budget Ledger

Checked read-only via `QiskitRuntimeService.usage()` (`open-instance`, `us-east`, rolling 28-day window; Job mode only):

| Item | Value | Operational Constraint |
|---|---|---|
| Plan | Open (`us-east`) | Job mode only; no sessions; no server-side dry-run cost estimate |
| Initial rolling quota | `600 s` (`10.00 RU`) | Rolling 28-day window (no calendar reset on Dec 1) |
| Used prior to Stage 1 | `38 s` (`0.61 RU`) | `ECHO-CONFIRM` W1 + W2 on `ibm_fez` |
| Stage 1 QPE pilot (`dc7c3hdhdvas73btsdm0`) | `~5 s` (`ibm_kingston`) | Passed all 4 preregistered gates (`G1`, `G2`, `H1`, `H2`) |
| Committed reserve: `ECHO-CONFIRM` W3–W6 | **`76 s` (hard floor)** | W3 watcher (`w3_watcher.sh` PID `458330`) gated at `2026-12-01T17:25:00Z` on `ibm_fez` |
| Available for QPE Stages 2–5 | **`≤ 405 s` (+ `76 s` QPE reserve)** | Rechecked programmatically at `--stage` and fail-closed at `--submit` |
| Operational Heron r2 Backends | `ibm_kingston`, `ibm_marrakesh`, `ibm_fez` | 156Q Heron r2; primary frozen by read-only mapped-subgraph $\hat{P}_{\text{succ}}$ |

> **November Provenance Note (`1e1e6bf7`):** November jobs (`HP-004`, `QEC-001`, early `ECHO`) ran under `apikey.json` with `key_file_sha256_prefix16 = 1e1e6bf779378a8b`, which is not present on this host (`Downloads/apikey*.json` hashes to `2675bd27c01a7b08`). Those runs remain citable from their committed `RESULT` / JSON ledgers but cannot be re-fetched via the Runtime API from this credential.

---

## 2. Methodological Rules & Null-Control Table (Exact $r=6$ Analytic Values)

1. **Primary Endpoint (`direct` rule):** A shot $y \in \{0, \dots, 2^m - 1\}$ recovers the order iff any continued-fraction convergent $p/q$ of $y / 2^m$ satisfies $p \ne 0$, $1 < q < N$, $a^q \equiv 1 \pmod N$, and $a^d \not\equiv 1 \pmod N$ for all proper divisors $d \mid q$ (**multiplier 1 only; no multiples of $q$**).
2. **Secondary Endpoint (`≤3q` rule):** Tests $\{q, 2q, 3q\} \cap (1, N)$ for minimal order. Reported descriptively only because uniform random bitstrings achieve **53.1%–57.6%** recovery under `≤3q` for $r=6$.
3. **Dual Null Control:** Every QPE width $m \in \{5, 6, 8\}$ is tested against **(a) the exact uniform-bitstring null** and **(b) a width-matched hardware no-multiplier control (`nomult_m{5,6,8}`)** executed in the same `SamplerV2` job on the exact same physical counting/work qubits.
4. **`m=9` Dropped:** Adds only $+0.5\text{ pp}$ ideal direct excess over $m=8$ while deepening both the oracle sequence and `IQFT`.

Exact analytic values for non-dyadic order **$r=6$** (holds identically for $N=21, a=2$ and $N=63, a=2$ because no convergent with $21 \le q < 63$ is a minimal order of $a=2$, as $r=6 < 21$):

| $m$ | Post-Processing Rule | Ideal Recovery | Uniform-Null Recovery | Ideal Excess (pp) |
|---:|---|---:|---:|---:|
| 5 | last convergent, direct | `0.0%` | `0.0%` | `+0.0` |
| 5 | all convergents, **direct (primary)** | `23.0%` (`22.95%`) | `6.3%` (`6.25%`) | **`+16.7`** |
| 5 | all convergents, `≤3q` (secondary) | `72.6%` (`72.57%`) | `53.1%` (`53.13%`) | `+19.4` |
| 6 | all convergents, **direct (primary)** | `28.6%` (`28.58%`) | `6.3%` (`6.25%`) | **`+22.3`** |
| 6 | all convergents, `≤3q` (secondary) | `78.5%` (`78.50%`) | `54.7%` (`54.69%`) | `+23.8` |
| 8 | all convergents, **direct (primary)** | `32.3%` (`32.29%`) | `7.8%` (`7.81%`) | **`+24.5`** |
| 8 | all convergents, `≤3q` (secondary) | `82.3%` (`82.31%`) | `57.4%` (`57.42%`) | `+24.9` |
| 9 | all convergents, direct *(dropped)* | `32.8%` (`32.84%`) | `7.8%` (`7.81%`) | `+25.0` |
| 9 | all convergents, `≤3q` *(dropped)* | `82.8%` (`82.84%`) | `57.6%` (`57.62%`) | `+25.2` |

---

## 3. Stage 1 Outcome & Why Stage 2 Pivots from N=21 (and N=15) to Mersenne N=63, a=2 (r=6)

### 3.1 Stage 1 Instrumentation Pilot — PASSED (`ibm_kingston`, job `dc7c3hdhdvas73btsdm0`)
*(Correction to Plan v2 table prose: Stage 1 preregistered and executed **$N=15, a=2$** ($r=4$), not $a=7$; see `experiments/qpe_n15_pilot/PRE_REGISTRATION.md`.)*
- `qpe_m4`: `132 CZ`, depth `381`, $\hat{P}_{\text{succ}} = 0.774$.
- **G1 (bit-order fixture `y=5`):** `97.0%` (`≥ 80%`) — **PASS**
- **G2 (`{0,4,8,12}` peak mass):** `91.3%` (`≥ 50%`) — **PASS**
- **H1 (excess over uniform null):** `44.3%` (`95% Wilson [42.2%, 46.5%]`) vs `12.5%` uniform null (`+31.8 pp`) — **PASS**
- **H2 (excess over hardware `nomult_m4`):** `44.3%` (`[42.2%, 46.5%]`) vs `5.6%` (`[4.7%, 6.6%]`) — **PASS**

### 3.2 Stage 2 Uncompiled $N=21, a=2$ Design Gate — INFEASIBLE ON CURRENT HARDWARE (`0 RU`)
Synthesizing the exact 32-state 5-qubit multipliers ($c\text{-}U_2, c\text{-}U_4, c\text{-}U_{16}$) without using $r=6$ (`experiments/qpe_n21_stage2/RESOURCE_ACCOUNTING_NOTE.md`) requires **7,647–12,325 scheduled CZs** on `ibm_kingston` ($\hat{P}_{\text{succ}} = 8.6 \times 10^{-6}$ at $m=5$ and $5.0 \times 10^{-9}$ at $m=8$), and **5,635–9,181 CZs** even on an ideal all-to-all graph with 4 clean V-chain ancillae. Submitting it would burn QPU quota to measure guaranteed depolarized noise.

### 3.3 Why Plan v2's Fallback (`N=15`, `m = 4..8`) Fails Methodologically — and Why `N=63, a=2` Solves It
Sweeping $m = 4 \to 8$ on $N=15$ ($a=2$ or $a=7$) has a fatal mathematical degeneracy because $r=4=2^2$ is **dyadic**:
1. **Zero added multipliers for $j \ge 2$:** $a^{2^j} \bmod 15 = 1$ for all $j \ge 2$ (`[2, 4, 1, 1, 1, 1, 1, 1]`), so counting qubits $c[2..m-1]$ never couple to the work register.
2. **Inverted ideal excess:** Ideal direct recovery is flat at `50.0%` for all $m \ge 2$, while the uniform null rises from `12.5%` ($m=4$) to `18.8%` ($m=5,6$), causing ideal excess to *shrink* (`+37.5 pp` $\to$ `+31.3 pp`).

Switching Revised Stage 2 to **composite Mersenne $N=63 = 2^6 - 1 = 7 \times 9$, $a=2$ ($r=6$, 6-qubit work register)** preserves every scientific requirement of the precision–cost study:
- **Exact 64-state basis unitary without orbit compression:** Multiplication by $2^s \bmod 63$ is an exact 6-wire cyclic rotation on all $2^6 = 64$ basis states ($0 \mapsto 0$, $63 \mapsto 63$), derived from the register width $2^6 - 1$ rather than factoring 63 or folding states.
- **Non-dyadic $r=6$ & active multipliers on every counting qubit:** $2^{2^j} \bmod 63 \in \{2, 4, 16, 4, 16, \dots\}$ never collapses to 1; every increment in $m \in \{5, 6, 8\}$ adds both a 4-`CSWAP` controlled barrel shift and larger `IQFT(m)` phase rotations.
- **Identical $r=6$ null/excess table at tractable Heron r2 depth:** Reproduces the exact $+16.7, +22.3, +24.5\text{ pp}$ ideal direct-excess curve at ~300–550 routed CZs (`167–287` all-to-all CZs), squarely spanning the high-signal-to-moderate-decay regime on `ibm_kingston`.
- **Honest Scope Caveat & Literature Alignment:** Following Yang & Markidis (May 2026, `arXiv:2605.16074`; see `docs/research/QPE_ORDER_FINDING_RELATED_WORK_2026.md`), Mersenne barrel-shift QPE is reported strictly as a **non-dyadic QPE precision–cost benchmark under hardware noise**, paired with the $N=21$ resource-accounting note to quantify the arithmetic compilation gap.

---

## 4. Revised Experiment Sequence & Budget Caps

| # | Stage | Circuits / Design | Backend | Cap (s) | Exit Criterion |
|---:|---|---|---|---:|---|
| 0 | `ECHO-CONFIRM` W3–W6 | Committed 4 remaining windows | `ibm_fez` | `76` | Preregistered ECHO decision rule (untouched reserve) |
| 1 | Instrumentation pilot *(DONE)* | $N=15, a=2, m \in \{2,4\}$ + null + fixtures (`dc7c3hdhdvas73btsdm0`) | `ibm_kingston` | `40` *(~5 used)* | **PASSED** (`G1`, `G2`, `H1`, `H2`) |
| 2a | $N=21$ Resource Proof *(DONE)* | 5Q truth-table MCT + 4Q clean-ancilla lower bound (`RESOURCE_ACCOUNTING_NOTE.md`) | Read-only targets | `0` | **COMPLETE** ($\hat{P}_{\text{succ}} \le 8.6 \times 10^{-6}$ proven offline) |
| 2b | **Primary Precision–Cost Study** | **$N=63, a=2$ ($r=6$, 6Q work), $m \in \{5, 6, 8\}$ + matched `nomult_m{5,6,8}` + `y=85`/`y=255` fixtures (8 PUBs, 2,048 shots each)** | Primary (frozen at `--stage`) | `150` *(est. ~11 s)* | Direct-rule excess over uniform & hardware nulls + excess/RU across $m \in \{5,6,8\}$ |
| 3 | Independent Repeat Block | Two best widths from Stage 2b + matched nulls | Primary, new calibration | `100` | Excess reproduces within 95% Wilson CI |
| 4 | Cross-Backend Replication | Best width + matched null + fixture | Secondary Heron r2 | `80` | Same sign and overlapping magnitude |
| 5 | Dynamical Decoupling A/B | Best width, `XY4`/staggered DD on vs off | Primary | `40` | Preregistered effect size on idle counting wires |
| — | Reserve | Reruns / queue drift | — | `76` | — |

---

## 5. Resolved Open Questions (Audit Record)

1. **`1e1e6bf7` key recovery:** Confirmed absent on both WSL2 and Windows (`Downloads/apikey*.json` has `sha256_prefix16 = 2675bd27c01a7b08`). November jobs remain anchored by their committed `RESULT` artifacts.
2. **DNALang lowering (`CMulMod`):** Confirmed that neither `dnalang-core` (`dnalang/lower.py`) nor `osiris/compiler` lowers `CMulMod` or `IQFT` today; circuits are synthesized and exhaustively verified in Python (`qpe_pilot.py`, `oracle_synth.py`, `qpe_stage2.py`) and frozen as QPY ISA bundles.
3. **Related-work review:** Completed in `docs/research/QPE_ORDER_FINDING_RELATED_WORK_2026.md`, explicitly citing Yang & Markidis (`arXiv:2605.16074`, 680 IBM distributions) and Smolin et al. (*Nature* 2013).
4. **Primary backend freeze timing:** Frozen now via read-only mapped-subgraph scoring across `{ibm_kingston, ibm_marrakesh, ibm_fez}` while hard-reserving `76 s` for `ibm_fez` `ECHO-CONFIRM` W3–W6.

---

## 6. Mandatory 7-Point Pre-Submission Gate Checklist (Per Job)

- [ ] Exhaustive basis-state test of each controlled multiplier (`64 × 2` for $N=63$; `32 × 2` for $N=21$)
- [ ] Statevector of full QPE circuits ($m \in \{5, 6, 8\}$) matches analytic $P(y)$ to `< 1e-12`
- [ ] Post-processor frozen and hashed; ideal and null rates reproduce Section 2's table
- [ ] Preregistration committed (`PRE_REGISTRATION.md`): hypotheses, endpoints, shots, stopping rules, exclusions
- [ ] ISA circuits (`bundle_isa.qpy`), backend target snapshot (`target_snapshot.json`), and dependency lock (`dependency_lock.json`) hashed into `approval_string`
- [ ] Submission-intent receipt (`results/intent.json`) written and flushed before the network call
- [ ] Live quota rechecked; job fits remaining cap without touching `ECHO-CONFIRM`'s `76 s` reserve; explicit Tier-3 operator approval required
