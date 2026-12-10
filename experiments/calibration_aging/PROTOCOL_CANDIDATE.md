# Calibration aging and echo ranking: candidate protocol

- **Status:** CANDIDATE
- **What this is:** a protocol candidate prepared under S117 WP-07. It is not a preregistration and requests no
  hardware.
- **How it becomes one:** the operator makes the decisions in §10, sets the status to `FROZEN`, and obtains an
  externally observable timestamp (§9) before any window is staged.
- **Hardware:** none requested or authorized. Every physical job still needs operator approval (G3).
- **Supersedes:** the design in `DESIGN_PROPOSAL.md`. Every number below comes from `design_calc.json`, generated
  by `design_calc.py`; the tables are in `DESIGN_TABLES.md`.

## 1. Development data and confirmation data

- **Development data** are seven jobs on ibm_fez: the ECHO-FEZ pilot and ECHO-FEZ-CONFIRM W1–W6. Their IDs are
  in `design_calc.json` under `development_set`.
  - They generated H3 and H4.
  - They supply this protocol's planning numbers: cost, variance and expected effect.
  - They cannot confirm anything. `protocol_gate.confirmatory_window_problems` rejects their job IDs.
- **Confirmation data** are new windows submitted after the external timestamp (§9).
- **No fitted predictor.** This protocol contains no score, weight, threshold or hybrid rule fitted to W1–W6. A
  predictor fitted later must be fitted on development data only and frozen in a new protocol before its own
  confirmation windows.

## 2. Questions

The confirmatory questions are tested per processor, in a fixed sequence: H1, then H3, then H2.

- Each is a one-sided test at α = 0.025.
- Testing stops at the first non-rejection. Later questions are then reported descriptively as `NOT_TESTED`.
- Family-wise error stays at 0.025.

The original plan, Holm over three hypotheses, needs more than 128 windows per processor (`DESIGN_TABLES.md`).

| id | question and statistic | role |
|---|---|---|
| H1 | **Echo ranking, replicated.** On a new processor, does the 16-CZ echo probe rank placements better than fresh calibration and topology? Statistic: Δ_k = ρ_echo − max(ρ_fresh, ρ_topology), the ECHO-FEZ-CONFIRM primary, unchanged. | confirmatory, superiority |
| H3 | **Aged snapshot noninferior.** Does a calibration snapshot aged 0.5–14 days rank placements no worse than the fresh one, within a margin δ? Statistic: d_k = ρ(aged snapshot, F_k) − ρ(fresh snapshot, F_k). Test: mean d > −δ. | confirmatory, noninferiority |
| H2 | **Accuracy falls with age.** Does ranking accuracy fall as the snapshot ages? Statistic: the OLS slope of d_k on the snapshot's age. | confirmatory, slope < 0 |
| H4 | **CZ-only score.** Does the fresh CZ-only score rank better than the composite score? | **exploratory**: the lower 80 % bound of its development mean is below 0, so it cannot be powered from the data (`design_calc.json`, `simulation.H4`) |
| X1 | **Persistent mis-ranking.** Which placements are persistently mis-ranked? | exploratory |

Definitions:

- ρ is the Spearman correlation over placements.
- F_k is the held-out fidelity, defined exactly as in ECHO-FEZ-CONFIRM: the mean of three things, namely
  Clifford-30CZ, Mirror-24CZ, and the mean of the three BT2T-72CZ variants.
- A non-rejection of H1 or H2 is reported as `INCONCLUSIVE`, not as evidence of no effect. A nonsignificant
  difference does not establish equivalence; only H3's noninferiority test can establish "no worse than".

## 3. What a calibration timestamp means

- **`properties.last_update_date`.** This records when the backend's properties document last changed. It does
  not record when each parameter was measured. In W1–W6 it was 0.27–1.18 h older than submission, so it follows
  frequent document refreshes, not full recalibrations.
- **This protocol records, for every snapshot:**
  - the capture time (UTC, local clock checked against the API response `Date` header);
  - `last_update_date`;
  - the per-parameter `date` of every CZ, readout and SX value that enters a score.
- **Snapshot age** (H2's regressor) is the window's submission time minus the snapshot's capture time.
- **Parameter age** is the submission time minus the median per-parameter date of the scored parameters. It is
  reported for every window as a secondary description.
- **Correction to `DESIGN_PROPOSAL.md` §1.** The proposal says the frozen snapshot was "6–9 days old" in W1–W6.
  Measured from its capture (2026-11-24T13:46:12Z), it was 6.04–14.36 days old (`design_calc.json`,
  `development_windows[].frozen_snapshot_age_d`).

## 4. Design

1. **Processors.**
   - **Arm A:** ibm_kingston, which the account has run on (the QPE N = 15 pilot).
   - **Arm B:** ibm_fez, optional (§10).
   - Fez's W1–W6 remain development data. Arm B uses only new windows.
2. **Placements.**
   - 10 per processor, chosen by the ECHO-FEZ stop-go topology rule from the coupling map alone, before any data.
   - The circuits are those of ECHO-FEZ-CONFIRM: 8 per placement × 3 interleaved blocks = 240 PUBs.
3. **Shots.**
   - 64 per PUB, which is 15,360 shots and 9 s per window (§8).
   - Shot noise is a small part of the window-to-window variance. Its SD in Δ is 0.062 at 64 shots and 0.040 at
     256 shots, against a temporal SD of 0.208. So 64 shots costs little power and a third of the QPU time.
4. **Windows.**
   - 112 attempted per processor, at least 12 h apart, each with a distinct calibration timestamp.
   - The decision rules need at least 90 eligible windows. Fewer gives `INCOMPLETE (n = k)`.
5. **Dedicated aging snapshot.**
   - Before window k, a calibration snapshot is captured age_k days earlier. This is a properties read, with no
     QPU time.
   - Ages come from `protocol_gate.aging_schedule(seed, 112)`: four equal strata of [0.5, 14] days, filled evenly
     and visited in seeded random order.
   - The seed and the resulting schedule are frozen and hashed with the protocol. Because the order is random,
     age is not confounded with calendar drift.
   - A window whose snapshot is missing or late by more than 2 h is analysed at its realised age. The deviation
     is reported.
6. **Eligibility gates** are those of ECHO-FEZ-CONFIRM:
   - the job is DONE on the named backend;
   - the spacing is at least 12 h;
   - the calibration timestamp is distinct;
   - the bundle hash and protocol hash are recorded;
   - failed or resubmitted jobs are listed and never silently replaced.

   The identity-control return must also be ≥ 0.75. Otherwise the window is void as an instrument fault, not
   counted as a result.
7. **Blinding.** The analysis code is frozen and hashed with the protocol. Before a processor's last window, only
   the eligibility gates are computed. No statistic is.

## 5. Analysis

- **H1.**
  - Test: a one-sided t-test on the window values Δ_k. Its variance is multiplied by the fixed factor
    VIF = (1 + φ) / (1 − φ) = 1.857, with φ = 0.3.
  - Why the factor: windows on one processor drift together. Under AR(1) dependence with φ = 0.3, a per-window
    sign-flip test rejects a true null 6–7 % of the time at nominal 2.5 %. Block sign-flips with blocks of 2–4
    windows still reach 4–5 % at n = 64 (`DESIGN_TABLES.md`). The VIF t-test held 2.2–2.5 %.
  - The factor guarantees α only for φ ≤ 0.3, and gives 5.3–5.7 % at φ = 0.5. So the report includes the lag-1
    autocorrelation of each series and the test recomputed at VIF(φ̂).
- **H3.** The same VIF t-test on d_k + δ.
- **H2.** A one-sided OLS t-test on the slope of d_k against age_k. Ages are randomized in time, so the residual
  dependence does not bias the slope's variance. The simulated type I error was 2.2–2.7 % at φ = 0.3.
- **Descriptive, for every series:**
  - exact sign test;
  - exact Wilcoxon signed-rank test;
  - seeded bootstrap 95 % CI;
  - leave-one-out means;
  - missingness against time and age stratum.
- **Independent analysis.** A second implementation, written without this repository's analysis code, must
  reproduce every number before results are written up. The independent re-analysis of ECHO-FEZ-CONFIRM is the
  model.
- **Verdicts** are per processor:

  | question | outcomes |
  |---|---|
  | H1 | `SUPPORTED`, `REFUTED` (upper one-sided 97.5 % VIF-t bound < 0), or `INCONCLUSIVE` |
  | H3 | `NONINFERIOR` or `NONINFERIORITY_NOT_ESTABLISHED` |
  | H2 | `SUPPORTED` or `INCONCLUSIVE` |

  A processor-independent claim needs H1 `SUPPORTED` on both arms.

## 6. Power and sample size

The planning values come from development data, made conservative for a six-window sample:

- **H1 mean:** the lower 80 % one-sided bound of the development mean, 0.087. The point estimate is 0.141.
- **H1 SD:** the upper 80 % chi-square bound of the development SD, 0.217 at 64 shots.
- **Missing windows:** 10 %, missing completely at random.
- **Dependence:** AR(1) with φ = 0.3.

| question | planned windows | power | source |
|---|---|---|---|
| H1 | 112 per processor | 0.837 | `simulation.H1_power.shots64_alpha0.025_vif_t` |
| H3, δ = 0.10 | 112 | 1.000 (δ = 0.05: 0.934) | `simulation.H3_noninferiority_power_shots64_vif_t` |
| H2 | 112 | 0.904 at a slope of −0.0075 per day; 0.59 at −0.005 per day | `simulation.H2.power` |

- **H1 under the optimistic case.** With the uncorrected six-window point estimates (mean 0.141, SD 0.145), 20
  windows give 0.83. The protocol does not plan on them, because a six-window estimate selected for being
  promising overstates the effect.
- **H2 detectable slope.** The minimum detectable slope is about −0.007 per day, roughly −0.10 in ρ over 14
  days. The exploratory development slope was −0.0027 per day, from 21 overlapping snapshot–window pairs. If that
  is the true slope, H2 will probably end `INCONCLUSIVE`. That is stated before any data.

## 7. Missing windows and sequential processor campaigns

- **Replacement.** An ineligible window is replaced by the next scheduled slot. Eligibility does not look at any
  statistic.
- **No top-ups.** Once any statistic of a processor has been computed, no window is added, replaced or removed.
- **Order.** Arm A runs first. Arm B starts after arm A's last window.
- **Freezing.** Both arms are frozen in this one protocol before arm A's window 1. Arm A may be analysed when it
  is complete. Any amendment after that point demotes arm B to exploratory.

## 8. Quota and acquisition cost (measured)

- **Cost model.**
  - Fit: charged QPU seconds = 2.48 s + 267.7 µs per shot, ordinary least squares over 13 charged jobs on
    ibm_fez and ibm_marrakesh, from 36,864 to 393,216 shots. The largest residual is 1.9 s.
  - A window is costed at the fit plus that residual, rounded up: 9 s at 64 shots per PUB (21 s at 256).
  - Records without a shot total are listed and left out (`design_calc.json`, `cost.excluded`).
- **Allowance.**
  - 600 s per rolling 28 days on the Open plan.
  - A reserve of 90 s is kept for failed jobs and queue drift.
- **Per period.**
  - At 9 s, the 12 h spacing caps a processor at 56 windows per 28 days, which uses 504 s.
  - So each arm takes about two quota periods, and the whole allowance during them. Both arms take about four
    periods, roughly 16 weeks.
- **Collisions.** At 504 s the study would take nearly the whole allowance in each of those periods. It cannot
  run at the same time as the QPE stages (OSIRIS_QPE_RESEARCH_PLAN_V2_1 §4 caps) or NP-01 and NP-02. By the same
  cost model, NP-01 costs about 15 s and NP-02 about 11 s. Sequencing them is an operator decision.
- **Stop rules.**
  - A failed quota check pauses the study; it does not stop it.
  - An identity control below 0.75 voids that window.
  - Windows are never topped up after a statistic has been seen.

## 9. Externally observable timestamp (required before staging)

Before window 1 of arm A, the frozen protocol must have a provider-side timestamp. That timestamp must be
captured from the provider's API and bound to the protocol's SHA-256 at a named commit. Accepted sources:

- a GitHub pull request's `created_at`;
- a GitHub Actions run's `created_at`;
- a Zenodo deposition's `created`. Zenodo needs its own operator authorization.

`protocol_gate.external_timestamp_problems(evidence, staging_utc, repo)` decides. It refuses in these cases:

- the evidence is a git author, committer or file date, which is self-reported (ECHO-FEZ-CONFIRM erratum E1);
- the timestamp is not before staging;
- the capture is not between the server timestamp and staging;
- the commit's protocol does not hash to the cited SHA-256;
- the protocol's status at that commit is not `FROZEN`.

A window is confirmatory only if `confirmatory_window_problems` finds that it is not development data and that it
was submitted after that timestamp.

## 10. Decisions the operator must make before freezing

1. **Accept the size.** The candidate plans 112 windows per arm, about 1,008 s each, and takes about 8 weeks of
   the whole allowance per arm. The alternative is a smaller study, frozen and labelled underpowered in advance.
   At 24 windows, H1 power is 0.25 under the conservative plan and 0.91 under the optimistic one.
2. **The H3 margin δ.** 0.10 is proposed. It is close to the smallest H1 effect the study is powered for
   (0.087), so an aged snapshot inside the margin loses no more ranking accuracy than the echo probe is planned to
   gain. 0.05 gives power 0.934.
3. **Arm B or not.** Without arm B, no processor-independent claim is possible.
4. **Shots per PUB.** 64 is proposed. 128 needs 96 windows per arm, 1,248 s and three periods.
5. **Program order** with the QPE stages and NP-01 and NP-02.
6. **The independent analyst.** A human or an agent in a separate execution context, as for the NP G1 review.
7. **The aging-schedule seed.** 20261209 is proposed. The schedule it produces is frozen with the protocol.

```json
{
  "protocol": "OSIRIS-CALIBRATION-AGING",
  "arms": ["ibm_kingston", "ibm_fez (optional)"],
  "placements": 10,
  "pubs_per_placement": 24,
  "shots_per_pub": 64,
  "window_cost_s": 9,
  "planned_windows_per_arm": 112,
  "min_eligible_windows": 90,
  "min_spacing_h": 12,
  "aging_age_range_d": [0.5, 14.0],
  "aging_bins": 4,
  "aging_seed": 20261209,
  "sequence": ["H1", "H3", "H2"],
  "alpha_one_sided": 0.025,
  "vif_phi": 0.3,
  "h3_margin": 0.10,
  "design_calc_sha256": "38c44057e291b0da4aac848e3c24d4e59e500ef5747f2aa7215fe4f4291af7b9"
}
```
