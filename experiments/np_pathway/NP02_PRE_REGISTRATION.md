# Write-Ahead Preregistration — `OSIRIS-NP02-DTC` (DRAFT)

- **Status:** DRAFT, gate G0 (design and frozen simulator predictions). It takes
  effect only when committed before any job is staged; its SHA-256 then goes into
  the approval string. Hardware is not requested by this file.
- **Pathway:** rung 2 of `docs/research/DNALANG_PHYSICS_PATHWAY.md`.
- **Program document (dialect E):** `experiments/np_pathway/np02_program.dna`.
- **Circuits (dialect B):** `experiments/np_pathway/circuits/np02_*.dna`, written by
  `experiments/np_pathway/np_pathway.py`; each circuit's LCID is in `predictions.json`.
- **Frozen predictions:** `experiments/np_pathway/predictions.json`
  (CLASSICAL_SIMULATOR; byte-canonical, `sha256sum` = its DNA-IR content ID, cited
  by the program document).

## 1. Question

In a disordered kicked Ising chain driven by an imperfect spin flip, do the ZZ
interactions keep the response locked at twice the drive period on hardware,
while an otherwise identical chain without interactions, carrying the same gate
noise, drifts out of phase?

Period doubling of this kind is the signature of a discrete time crystal
(Else et al., PRL 117, 090402 (2016); Khemani et al., PRL 116, 250401 (2016);
on superconducting processors: Mi et al., Nature 601, 531 (2022), and Frey and
Rachel, Sci. Adv. 8, eabm7652 (2022)). Eight sites and ten periods cannot
establish a phase of matter; a pass establishes the controlled signature and
earns the scaling rung.

## 2. Model and circuits

Per period: `RX(0.9 π)` on every site (written `splice(2.8274)`), then
`RZZ(θ_i)` on even bonds and then odd bonds (`bond; twist(θ_i); bond`), then
`RZ(h_i)` on every site. Disorder from `random.Random(20261207)`:
`θ_i ∈ U[-0.75π, -0.25π]`, `h_i ∈ U[-π, π]`, rounded to 4 decimals and written
into the circuits; initial bitstring `b = 01100001` (sites 1, 2 and 7 flipped).

| condition | ZZ bonds | role |
|---|---|---|
| `interacting` | `bond; twist(θ_i); bond` | drive with interactions |
| `control` | `bond; barrier; bond` | the same two CX per bond, an identity; same noise, no interaction |

Circuit `np02_<condition>_t<t>` runs `t = 0 … 10` periods; 22 circuits. At
`t = 10` both arms carry 140 CX. The barrier keeps a transpiler from cancelling
the CX pair; G2 checks that the ISA circuits still contain it.

## 3. Observable

`A(t) = (-1)^t · (1/8) Σ_i (-1)^{b_i} <Z_i(t)>`, with `<Z_i> = (n_{bit i = 0} − n_{bit i = 1}) / shots`.
Bit `i` of the classical register is qubit `i`. `A(t) > 0` at every period means
the magnetization flips sign every period: the response has twice the drive period.

## 4. Endpoints (all must pass)

| id | statement | ideal | model | stress |
|---|---|---|---|---|
| G-R | instrument gate: `A(0) ≥ 0.80` in both arms | 1.000 | 0.970 | 0.940 |
| E1 | `A_interacting(t) ≥ 0.25` at every `t = 0 … 10` | min 0.560 | min 0.504 | min 0.406 |
| E2 | `A_interacting(10) ≥ 0.25` | 0.632 | 0.549 | 0.414 |
| E3 | `A_control(10) ≤ -0.10` | −0.357 | −0.295 | −0.193 |
| E4 | mean over `t = 6 … 10` of `A_interacting − A_control` ≥ 0.40 | 0.697 | 0.610 | 0.465 |

The same thresholds, in micro-units, as `np_pathway.py` applies them:

```json
{"interacting_t10_min_micro": 250000, "control_t10_max_micro": -100000, "late_gap_min_micro": 400000, "interacting_every_period_min_micro": 250000, "t0_min_micro": 800000}
```

`model` and `stress` are exact density-matrix results under assumed noise
(depolarizing 3e-4 per 1q gate and 3e-3 per CX with 1.5% readout flips; and three
times worse in every channel). They size the effect; they are not calibrations.
At 1,000 shots per circuit, 2,000 of 2,000 simulated runs pass every endpoint
under each model.

A coherent over-rotation of the flip toward π would push both arms toward +1 and
mimic locking; E3 fails in that case. If G-R fails, the run is void (readout or
bit-order fault), not a negative result. Each endpoint is reported with a 95%
bootstrap interval (10,000 multinomial resamples per circuit, seed 20261207); the
intervals are descriptive.

## 5. Budget and execution

- 22 circuits × 1,000 shots = 22,000 shots in one SamplerV2 job, default options
  (no dynamical decoupling, no twirling: both would act on the very pulses under
  test). At the rate of the ECHO windows (`docs/research/OSIRIS_QPE_RESEARCH_PLAN_V2_1.md`
  §1 records 38 s for ECHO-CONFIRM W1 + W2, 2 × 61,440 shots), about 7 s of QPU
  time. Estimate only; G2 measures it.
- It does not run while the ECHO-CONFIRM W6 reserve or the QPE stage caps (same
  plan, §4) need the window.
- No optional stopping, no reruns that replace data. A job that returns fewer
  than 1,000 shots for any circuit is void.

## 6. Gates before hardware

- **G0** (this file): circuits, frozen predictions, thresholds. Done offline.
- **G1:** independent review — a clean-room statevector of the 22 circuits agrees
  with `predictions.json` to `1e-6`, and the control circuits are confirmed to be
  identities on the ZZ bonds.
- **G2:** staging tool (not written yet) — line layout from the live calibration,
  transpilation that keeps every barrier, ISA bundle, target snapshot and
  dependency lock hashed; the analysis repeated under a noise model built from
  that calibration must keep power ≥ 0.8. It follows the seven-point checklist in
  `OSIRIS_QPE_RESEARCH_PLAN_V2_1.md` §6.
- **G3:** operator approval and a live quota check. Only the operator submits.

Results from a real job are labeled PHYSICAL_QPU; nothing produced offline is.
