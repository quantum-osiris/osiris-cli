# Correction: the tau-phase anomaly is withdrawn

Date: December 28, 2026

This correction applies to:

- `paper/zenodo_paper.tex` and `paper/zenodo_paper.pdf` (the PDF has not been rebuilt and still shows the original text)
- `paper/arxiv_tau_phase_anomaly_v2.tex`
- `paper/statistical_summary_table.tex`
- `documentation/DEFINITIVE_NOBEL_ASSESSMENT_CORRECTED.md`
- `theoretical/6dCRSM_THEORETICAL_FOUNDATIONS.md`, for the 580-job results it cites. The rest of its theory is not
  assessed here
- the statistics in `data/` that these files quote

## What is withdrawn

The claim that Bell-state fidelity on IBM Quantum hardware varies with a 46 microsecond period, and every
number offered for it: the 1.81x ratio, p = 1.28e-14, Cohen's d = 1.65, Hedges' g = 0.69, the Bayes factor of
28.1 and the estimated period of 52.2 microseconds.

## Why

1. **The values were not fidelities.** The analysis read each job's stored measurement array without
   decompressing it. For all 17 job files that the published results name, the published value equals a bit
   statistic of the compressed bytes. The published maximum, 0.534926, is 291/544, and 544 is the compressed
   length in bytes of job d4csh7ki51bc738kbh5g. Decoded, that job reads 00 or 11 in 97.6% of its shots.
2. **Files were counted more than once.** In the list where repeats can be counted, 13 files appear four times
   and one appears six times. The 580 rows are not 580 independent jobs.
3. **The circuits were not all Bell states.** The files include circuits on 2 to 127 qubits. On compressed
   bytes the statistic mostly depends on circuit width, and the two halves of the clock phase held different
   mixes of widths.
4. **The phase was a clock reading.** It was the job's start time modulo 46 microseconds, not a delay applied
   to the qubits.
5. **Cohen's d = 1.65 came from another comparison.** In `data/deep_pattern_search_results.json` it is stored
   under `phi_transition`, which splits rows by an entropy score.

The full 580-row table is not in the archived files, so the 1.81x ratio itself has not been recomputed. The
job table published beside it, `data/hardware_analysis_results.json`, holds 83 jobs, and its own comparison of
the ten jobs it labels as Bell states runs the other way (0.84x, t = -1.04).

## Later hardware test

The claims register records a three-basis tomography run on ibm_fez on October 31, 2026 (job
dbiobimne4hc73bf2am0, 10.5281/zenodo.23832283). It reports a Bell fidelity of 0.3438 +/- 0.0132 at 46
microseconds and transverse coherence of +0.0029 +/- 0.0221. It found no revival.

## What this correction does not say

The IBM job files are not known to be synthetic. They carry IBM job IDs and execution timestamps.

The related claim that 1 - phi^-8 = 0.9787 is an upper bound on Bell-state fidelity is recorded as refuted
in `osiris_cli/claims.py`. The archived jobs do not support it either: on the Z-basis measure used here, three
of them read above 0.9787.
