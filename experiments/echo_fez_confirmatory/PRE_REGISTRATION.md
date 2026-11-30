# Write-Ahead Preregistration — `OSIRIS-ECHO-FEZ-CONFIRM` (Card B, confirmatory)

- **Status:** DRAFT. This preregistration takes effect only when it is committed **before** window W1 is submitted. Its SHA-256 is recorded in every window receipt.
- **Parent protocol:** `OSIRIS-ECHO-FEZ` (`experiments/echo_fez_staged/PRE_REGISTRATION.md`, sha256 `fa43b80d…`).
- **Backend:** `ibm_fez` (IBM Heron r2, 156 qubits).
- **Circuits:** the frozen parent bundle is reused unchanged: `experiments/echo_fez_staged/echo_fez_staged_circuits.qpy`, sha256 `538af9bec5fd1ab2536272e5b33c50021d4e87247cb6f84cbbb415df3b406011`. That is 240 PUBs (10 placements × 8 circuits × 3 interleaved blocks) at 256 shots each, 61,440 shots per window. On 2026-11-30 the bundle re-validated with 0 unsupported instructions against the live `ibm_fez` target.
- **Credential:** IBM Quantum Platform, `open-instance` (Open plan), loaded through the `IBM_QUANTUM_TOKEN` environment fallback of `osiris_cli/ibm_credentials.py`. This is a **different IBM account** from the one that ran the pilot windows. Only the redacted provenance (source label and a 16-hex fingerprint) is recorded.

## 1. Question

Across independent calibration windows, does the 16-CZ echo probe rank the 10 disjoint T5 placements by held-out performance better than the comparators do?

## 2. Pilot data (excluded from inference)

| Window | Job | ρ_echo | ρ_cal (frozen 11-24) | Δ |
|---|---|---|---|---|
| P1 | `dc35e35s2omc738cvcug` | 0.7212 | 0.7818 | −0.0606 |
| P2 (in BT2T-003) | `dc38nreq4uuc73a6g0k0` | 0.9483 | 0.4545 | +0.4938 |

The pilot windows motivated this test. They are reported alongside the result but **do not enter** the confirmatory statistic.

## 3. Windows and spacing

- **N = 6 windows**, W1–W6, fixed in advance. There is no optional stopping and no extension.
- Each window is exactly one job running the full 240-PUB bundle.
- **Spacing gate**, enforced in code: the backend `properties().last_update_date` at submission must differ from every earlier confirmatory window, **and** at least 12 h must have passed since the previous window's submission.
- If a job ends in ERROR or CANCELLED, that window is resubmitted under the same window ID. The failed job ID is kept in the window record. Partial results are never analysed.
- If quota runs out before W6, the test is reported as **INCOMPLETE (n = k)**. The decision rule below is **not** applied to fewer than 6 windows.

## 4. Per-window measurements (unchanged from the parent)

- Success probability per (placement, workload) cell, pooled over the 3 blocks (768 shots per cell).
- Held-out fidelity per placement: mean of `CLIFFORD_30CZ`, `MIRROR_24CZ`, and the mean of `BT2T_72CZ_x{00,02,08}`.
- `ρ_echo` = Spearman(echo return, held-out fidelity) across the 10 placements.

## 5. Comparators

- **C1, primary: fresh calibration.** `calibration_rank_score = −(16·mean CZ error + 5·mean readout error + 20·mean SX error)`, the same formula as the parent. It is computed from `ibm_fez` properties fetched **immediately before submission** of the same window and recorded in that window's snapshot. This is the stronger and fairer comparator.
- **C2, secondary: frozen calibration.** The same formula, using the 2026-11-24 staging snapshot stored in the parent manifest. This replicates the pilot's comparator.
- **C3: topology degree score**, as in the parent.

## 6. Endpoint and decision rule

- **Primary endpoint:** `Δ_w = ρ_echo,w − max(ρ_C1,w, ρ_C3,w)` for each window w.
- **Statistic:** mean Δ over W1–W6, with a 95% percentile bootstrap CI over windows (10,000 resamples, seed `20261130`).
- **Verdict:**
  - **SUPPORTED** if the lower CI bound is > 0.
  - **REFUTED** if the upper CI bound is < 0.
  - **INCONCLUSIVE** otherwise.
- **Secondary analyses (descriptive, not decisive):**
  - the same statistic against C2;
  - an exact two-sided sign test on the 6 values of Δ_w;
  - SPAM-normalised echo (echo divided by identity return), labelled **post-hoc** as in the parent.

## 7. Budget and gates

- About 19 s of QPU per window, measured on the pilots (16–19 s). Expected total about 115 s of the 600 s rolling allowance.
- The code refuses to submit if `usage_remaining_seconds < 25`.
- **Operator approval for each window:** submission requires `--approve ECHO-CONF-W<n>:<qpy_sha256[:16]>`. The owner supplies this string separately for each window.
- A `--dry-run` path runs every gate and captures the fresh calibration snapshot without submitting (0 s QPU).

## 8. Outputs

- `windows/W<n>/`: calibration snapshot, redacted job metadata, gzipped raw counts with their SHA-256, and per-window results. The runner refuses to overwrite an existing completed window.
- `confirmatory_results.json`: aggregate statistic and verdict, written only by `--analyze`.
- Results are labelled `HARDWARE_ATTESTED` only when the provider returns a job ID with status `DONE`.
