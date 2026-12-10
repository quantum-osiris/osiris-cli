# Calibration aging and echo ranking: design proposal (PROPOSED, gate G0 draft)

> **Superseded on 2026-12-09 by `PROTOCOL_CANDIDATE.md` (S117 WP-07).** The candidate recalculates this design
> from measured acquisition cost and development-data variance (`design_calc.py`). It replaces this file's §3–§5.
> **Correction:** §1 says the frozen snapshot was 6–9 days old in W1–W6. Measured from its capture time, it was
> 6.04–14.36 days old (`design_calc.json`). This file is otherwise left as written.

- **Status:** PROPOSED. This is a design, not a preregistration. It becomes one only when its endpoints, analysis
  code and placement sets are frozen and committed, and pushed to GitHub before any window is staged (see §8).
- **Hardware:** none requested. Every physical QPU job needs operator approval (gate G3).
- **Origin:** the post hoc observations in `experiments/echo_fez_confirmatory/ERRATA_PROPOSAL_v1.0.0.md` §
  "Exploratory". In ECHO-FEZ-CONFIRM W1–W6, calibration frozen on 2026-11-24 out-ranked the fresh per-window
  calibration in 5 of 6 windows. CZ errors alone out-ranked the composite score.

## 1. What the six existing windows can and cannot do

- **They generated the hypotheses below.** They are not evidence for them. No score, weight, threshold or hybrid
  rule shaped by W1–W6 may be validated on W1–W6.
- **They did not sample aging.** In W1–W6 the backend properties were 0.27–1.18 h old at submission. The frozen
  snapshot was 6–9 days old, but it was one snapshot. Nothing in those data separates the age of a snapshot from
  the identity of that snapshot.
- **They cover one processor.** All six windows ran on ibm_fez (Heron r2), with ten placements of one 5-qubit
  shape.

## 2. Questions

| id | question | status |
|---|---|---|
| H1 | On a second processor, does the 16-CZ echo probe rank placements better than fresh calibration and topology? Statistic: Δ = ρ_echo − max(ρ_fresh, ρ_topology), the ECHO-FEZ-CONFIRM primary, unchanged. | confirmatory (replication) |
| H2 | Does the ranking accuracy of a fixed calibration snapshot fall as the snapshot ages? Statistic: slope of ρ_snapshot against its age. | confirmatory |
| H3 | Does a frozen snapshot rank as well as the fresh one? Statistic: ρ_frozen − ρ_fresh, two-sided. This is the W1–W6 observation, tested on new windows. | confirmatory |
| H4 | Does the fresh two-qubit-error score alone rank better than the preregistered composite (16, 5, 20)? Statistic: ρ_CZ-only − ρ_composite, two-sided. It was suggested by W1–W6, has no free parameters, and is tested on new windows only. | confirmatory |
| X1 | Which placements are persistently mis-ranked, such as ibm_fez placement 7, qubits [49, 50, 51, 52, 58]? | exploratory, reported as such |

ρ is the Spearman correlation, over placements, between a score and held-out fidelity. Held-out fidelity is
defined exactly as in ECHO-FEZ-CONFIRM: the mean of Clifford-30CZ, Mirror-24CZ and the mean of the three
BT2T-72CZ variants.

## 3. Design

1. **Processors.**
   - **Primary:** ibm_kingston (Heron r2; the account has run on it: the QPE N = 15 pilot).
   - **Comparison:** ibm_fez.
   - **Placements:** each processor's placement set is chosen by the frozen stop-go rule from the topology alone,
     before any data. Use 12 to 16 placements (10 in ECHO-FEZ-CONFIRM) so that ρ has finer resolution.
2. **Snapshots.**
   - At study start, capture and hash one calibration snapshot per processor: S₀, the "frozen" arm.
   - At each window, capture the fresh snapshot seconds before submission, as in ECHO-FEZ-CONFIRM.
3. **Age schedule.**
   - **Bins.** The age of the backend properties at submission is stratified into four bins: [0, 2), [2, 8),
     [8, 16) and [16, 24) h.
   - **Submission times.** They are drawn in advance from a seeded schedule that fills the bins evenly. A window
     whose realised age falls outside its planned bin is kept and analysed by its realised age, and the deviation
     is reported.
   - **Snapshot age.** The age of S₀ increases across the study; it is recorded per window.
4. **Eligibility.** The gates are those of ECHO-FEZ-CONFIRM:
   - jobs DONE on the named backend;
   - at least 12 h between windows on the same processor;
   - a distinct calibration timestamp in each window;
   - the frozen bundle hash and the preregistration hash recorded in every window;
   - failed or resubmitted jobs listed, never silently replaced.
5. **Blinding.** The analysis code is frozen and hashed before window 1. Interim looks are limited to the
   eligibility gates, not to statistics.

## 4. Analysis

- **Unit and inference.** The unit is the window.
  - **H1, H3, H4:** an exact sign-flip permutation test on window-level differences, and a seeded bootstrap 95 %
    CI of the mean (10,000 resamples, seed fixed in the preregistration).
  - **H2:** the slope of ρ_S₀ against S₀ age, by ordinary least squares, with a window-level permutation test.
  - **Secondary H2 analysis:** ρ_fresh against properties age within the daily cycle.
- **Multiple comparisons.** Holm–Bonferroni over H1–H4 at family-wise α = 0.05. X1 is descriptive only.
- **Reported alongside every verdict:** exact sign test, Wilcoxon signed-rank (exact), a Student-t interval, and
  leave-one-out means, as in the ECHO-FEZ-CONFIRM paper.
- **Independent analysis.** A second, independent implementation, in the manner of
  `experiments/echo_fez_confirmatory/independent_reanalysis.py`, must reproduce every number before results are
  written up.
- **Verdict language.** SUPPORTED / REFUTED / INCONCLUSIVE are protocol-specific and per processor. A
  processor-independent claim needs H1 to be supported on both processors.

## 5. Sample size and budget (the binding constraint)

**Effect size for planning.** ECHO-FEZ-CONFIRM gave d_z ≈ 0.97 from six windows. That is likely an overestimate
(winner's curse), so plan for d_z = 0.6.

**Windows needed.** With a one-sided Holm first step at α = 0.0125, 80 % power needs about 28 windows per
processor: n ≈ ((2.24 + 0.84) / 0.6)² ≈ 26, plus a small-sample margin.

**QPU time.** At the ECHO-FEZ-CONFIRM rate (61,440 shots ≈ 19 s per window), 28 windows ≈ 530 s per processor.
With 12–16 placements a window costs proportionally more. The Open plan allows 600 s per rolling 28 days, so the
full design does not fit in one quota period.

**Options for the operator, all PROPOSED:**

| option | trade-off |
|---|---|
| (a) one processor per quota period, H1 first | needs at least two periods |
| (b) fewer shots per held-out circuit (128 instead of 256) | more binomial noise in held-out fidelity; re-run power with that noise before choosing |
| (c) keep 10 placements | coarser ρ |
| (d) another provider or plan | outside the current grant |

No option is chosen here.

## 6. What would count as failure of the design

- A realised age distribution that leaves any bin with fewer than 4 windows.
- Fewer than 20 eligible windows on a processor.
- Any change to the held-out definition, the comparator, or the placement set after window 1.

## 7. Stop rules

- Stop and report if the identity-control return falls below 0.75 in any window (the instrument gate).
- Stop and report if the quota check fails.
- Never top up windows after looking at statistics.

## 8. Provenance lesson from ECHO-FEZ-CONFIRM

The ECHO-FEZ-CONFIRM preregistration's only pre-W1 timestamp was a self-reported git commit time. It first
appeared on GitHub after W1 and W2 had run (erratum E1). For this study, the preregistration must be:

1. committed;
2. pushed to GitHub, with the push or pull-request creation time captured from the GitHub API;
3. optionally, deposited as a Zenodo draft with a reserved DOI;

all before window 1 is staged. The window records then cite that external timestamp.
