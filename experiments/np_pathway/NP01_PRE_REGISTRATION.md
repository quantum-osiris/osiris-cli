# Write-Ahead Preregistration — `OSIRIS-NP01-DQPT` (DRAFT)

- **Status:** DRAFT, gate G0 (design and frozen simulator predictions). It takes
  effect only when committed before any job is staged; its SHA-256 then goes into
  the approval string. Hardware is not requested by this file.
- **Pathway:** rung 1 of `docs/research/DNALANG_PHYSICS_PATHWAY.md`.
- **Program document (dialect E):** `experiments/np_pathway/np01_program.dna`.
- **Circuits (dialect B):** `experiments/np_pathway/circuits/np01_*.dna`, written by
  `experiments/np_pathway/np_pathway.py`; each circuit's LCID is in `predictions.json`.
- **Frozen predictions:** `experiments/np_pathway/predictions.json`
  (CLASSICAL_SIMULATOR; byte-canonical, `sha256sum` = its DNA-IR content ID, cited
  by the program document).

## 1. Question

Does a superconducting processor, driven by DNA-Lang circuits, reproduce the
Loschmidt-rate peak that marks a dynamical quantum phase transition when a
transverse-field Ising chain is quenched across its critical point, and does a
quench that stays within the ordered phase show no such peak?

This is known physics (Heyl, Polkovnikov and Kehrein, PRL 110, 135704 (2013);
first observed with trapped ions, Jurcevic et al., PRL 119, 080501 (2017)). A pass
establishes that the pipeline detects a nonanalytic many-body signature under
real noise. It is not a claim of new physics.

## 2. Model and circuits

`H = -J Σ Z_i Z_{i+1} - h Σ X_i` on an open chain, `L = 6`, `J = 1`, initial state
`|000000>`. First-order Trotter steps of `dt = 0.1`: `RZZ(-2 J dt)` on even bonds,
then odd bonds (each written `bond; twist(-0.2000); bond`), then `RX(-2 h dt)` on
every site. Circuit `np01_<quench>_n<n>` applies `n = 0 … 8` steps (`t = n dt`).

| quench | h | role |
|---|---|---|
| `across` | 2.0 | crosses the critical point `h_c = J` |
| `within` | 0.5 | stays in the ordered phase (control) |

18 circuits; the `n = 8` circuits carry 80 CX. In the thermodynamic limit and
continuous time the first critical time is `t*_0 = π / (2 ε_k*) = 0.453`, with
`ε_k = 2 sqrt(J² + h² - 2 J h cos k)` and `cos k* = J / h`.

## 3. Observable

For each circuit, `P_ret = (n_000000 + n_111111) / shots` and
`λ(t) = -ln(P_ret) / 6`. Bit `i` of the classical register is qubit `i` (the
readout genes are instantiated in qubit order). `P_ret = 0` gives `λ = +∞`.

## 4. Endpoints (all must pass)

Let `t_p` be the time of the largest `λ_across` among the interior steps `n = 1 … 7`.

| id | statement | ideal | model | stress |
|---|---|---|---|---|
| G-R | instrument gate: `λ(0) ≤ 0.048` for both quenches (`P_ret(0) ≥ 0.75`) | 0 | 0.015 | 0.030 |
| E1 | `0.3 ≤ t_p ≤ 0.6` | 0.4 | 0.4 | 0.4 |
| E2 | prominence `λ_across(t_p) − max(λ_across(t_p − 0.2), λ_across(t_p + 0.2)) ≥ 0.15` (clipped to `t = 0` and `t = 0.8`) | 0.268 | 0.247 | 0.209 |
| E3 | contrast `λ_across(t_p) − λ_within(t_p) ≥ 0.25` | 0.448 | 0.429 | 0.395 |
| E4 | control: `λ_within` never falls by more than 0.03 from one step to the next | +0.003 | +0.006 | +0.015 |

The same thresholds, in micro-units, as `np_pathway.py` applies them:

```json
{"peak_window_milli": [300, 600], "min_prominence_micro": 150000, "min_contrast_micro": 250000, "within_tolerance_micro": -30000, "t0_rate_max_micro": 48000}
```

`model` and `stress` are exact density-matrix results under assumed noise
(depolarizing 3e-4 per 1q gate and 3e-3 per CX with 1.5% readout flips; and three
times worse in every channel). They size the effect; they are not calibrations.
At 2,000 shots per circuit, 2,000 of 2,000 simulated runs pass every endpoint
under each model.

If G-R fails, the run is void (readout or bit-order fault), not a negative result.
Each endpoint is reported with a 95% bootstrap interval (10,000 multinomial
resamples per circuit, seed 20261207); the intervals are descriptive and do not
change the pass rule.

## 5. Budget and execution

- 18 circuits × 2,000 shots = 36,000 shots in one SamplerV2 job, default options.
  At the rate of the ECHO windows (`docs/research/OSIRIS_QPE_RESEARCH_PLAN_V2_1.md`
  §1 records 38 s for ECHO-CONFIRM W1 + W2, 2 × 61,440 shots), about 11 s of QPU
  time. Estimate only; G2 measures it.
- It does not run while the ECHO-CONFIRM W6 reserve or the QPE stage caps (same
  plan, §4) need the window.
- No optional stopping, no reruns that replace data. A job that returns fewer
  than 2,000 shots for any circuit is void.

## 6. Gates before hardware

- **G0** (this file): circuits, frozen predictions, thresholds. Done offline.
- **G1:** independent review — a clean-room re-derivation of the ideal curves
  (free-fermion or exact diagonalization of the Trotter circuits) agrees with
  `predictions.json` to `1e-6`.
- **G2:** staging tool (not written yet) — line layout from the live calibration,
  transpilation that keeps every barrier, ISA bundle, target snapshot and
  dependency lock hashed; the analysis repeated under a noise model built from
  that calibration must keep power ≥ 0.8. It follows the seven-point checklist in
  `OSIRIS_QPE_RESEARCH_PLAN_V2_1.md` §6.
- **G3:** operator approval and a live quota check. Only the operator submits.

Results from a real job are labeled PHYSICAL_QPU; nothing produced offline is.
