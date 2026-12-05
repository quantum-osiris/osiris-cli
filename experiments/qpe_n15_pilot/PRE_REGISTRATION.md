# OSIRIS-QPE-N15-PILOT — Preregistration

Stage 1 of "OSIRIS Hardware Research Plan v2" (2026-12-01). Instrumentation pilot that must pass
before any N=21 precision-cost run is interpreted. Written and hashed before staging; the
SHA-256 of this file is bound into the approval string. Any edit after staging fails the submit closed.

## Question

Does the OSIRIS → Qiskit → IBM Heron pipeline preserve a simple, exactly representable QPE
distribution, with correct bit order, and does the recovered order exceed a uniform-noise null
and a matched no-multiplier hardware control?

## Circuits (PUB order is fixed)

| # | Name | Content | Ideal outcome |
|---|------|---------|---------------|
| 0 | qpe_m4 | QPE, N=15, a=2, m=4 counting + 4 work qubits, work = \|1> | y ∈ {0,4,8,12}, 0.25 each |
| 1 | qpe_m2 | same, m=2 | y ∈ {0,1,2,3}, 0.25 each |
| 2 | nomult_m4 | qpe_m4 with all controlled multipliers removed | y = 0 |
| 3 | fixture_y5_m4 | X on counting qubits 0 and 2, measure | y = 5 |
| 4 | ones_y15_m4 | X on all counting qubits, measure | y = 15 |

Controlled U^(2^j) for U = ×2 mod 15 is a controlled cyclic rotation of the 4 work bits; for
N = 2^4 − 1 this is the exact identity-extended operator on all 16 basis states (checked
exhaustively in `--verify`). The rotation follows from the register width; the order r = 4 is used
only by the evaluator.

Known limitation: N=15, a=2 is a textbook structured case. This pilot validates instrumentation;
it is not evidence about scalable modular arithmetic or factoring.

## Execution

- 2,048 shots per PUB, 10,240 total, one SamplerV2 job, default options (no DD, no twirling).
- Backend: chosen at staging from {ibm_fez, ibm_marrakesh, ibm_kingston} by the highest
  target-error-product success estimate for qpe_m4 (seed 20261201, optimization level 3). PUBs 2–4
  reuse the qpe_m4 physical layout. The choice is frozen in `manifest.json` before submission.
- QPU cap 40 s; 76 s are reserved for ECHO-CONFIRM W3–W6 and are never spent here.
- Submitted at most once. A failed or cancelled job is reported as such, not rerun silently.

## Frozen post-processing rule (primary)

Parse y with the big-endian Qiskit key convention (verified by PUB 3). A shot recovers the order
if any continued-fraction convergent p/q of y/2^m has p ≠ 0, 1 < q < 15, 2^q ≡ 1 (mod 15) and no
proper divisor of q satisfies the same. No multiples of q are tried.

Ideal and uniform-null values under this rule (exact): m=4 ideal 0.50, uniform null 0.125 (only y=4 and y=12 pass);
m=2 ideal 0.50, uniform null 0.50 (m=2 cannot separate signal from noise under this rule and is
reported descriptively only).

## Gates and hypotheses

- **G1 (bit order):** fraction of fixture_y5_m4 shots at y=5 ≥ 0.80. If G1 fails, no other result
  is interpreted.
- **G2 (support):** qpe_m4 mass on {0,4,8,12} ≥ 0.50 (ideal 1.00, uniform 0.25).
- **H1:** qpe_m4 direct recovery, 95% Wilson lower bound > uniform null 0.125.
- **H2:** qpe_m4 direct recovery, 95% Wilson lower bound > nomult_m4 Wilson upper bound.
- Descriptive only: TVD to ideal for qpe_m4 and qpe_m2; ones_y15_m4 readout fraction.

Dispositions: SUPPORTED if the gate/hypothesis holds; REFUTED if not; INCONCLUSIVE if the job
fails or returns fewer than 2,048 shots for a PUB.

## Decision consequence

G1 ∧ G2 ∧ H1 ∧ H2 → proceed to Stage 2 design (N=21 structured multiplier) on the same backend
family. Any failure → diagnose instrumentation before spending further QPU time.
