# ECHO-FEZ-CONFIRM v1.1.0: correction candidate (WP-11)

**Status: CANDIDATE.** It was generated locally on 2026-12-09. No Zenodo draft exists and nothing has been
published. Creating the new version (Zenodo `actions/newversion`), uploading files or publishing each needs
explicit operator authorization. The v1.0.0 record (doi:10.5281/zenodo.24988612) and every file in
`papers/echo_fez_confirm_six_window/` are unchanged; `tests/test_echo_confirm_v110_candidate.py` checks all 37
uploaded files against the v1.0.0 receipt.

Regenerate with `python generate_v1_1_0_candidate.py`. The output is byte-identical on every run, and the same
test checks that too.

## 1. Dependency-closure audit of v1.0.0

`experiments/echo_fez_confirmatory/archive_closure_check.py` rebuilds the repository layout from exactly the 37
uploaded files, each verified against its receipt sha256. It then reruns the archived scripts with `python -I`,
with `osiris_cli` and `dnalang` blocked. The result is in `archive_closure_check.json`.

| question | result |
|---|---|
| Numbers reproduced from the record alone? | **Yes.** The rerun `echo_confirm_numbers.json` is identical to the archived file. |
| Paper reproduced from the record alone? | **Yes.** The PDF, the TeX and all four figure files are byte-identical to the uploads. |
| Import-closed? | **No.** `stage_and_harvest_echo_fez.py` imports `osiris_cli.ibm_credentials` at module load. Analysis never calls it, but without a stub the import fails. |
| Frozen calibration snapshot (`echo_fez_staged/echo_fez_calibration_snapshot.json`) needed? | No. The frozen (C2) scores are taken from the archived staging manifest. The snapshot is design provenance only and is not archived. |
| Placement source (`echo_placement/artifacts/echo_stopgo_report.json`), `echo_placement_gate.py` | Not needed to reproduce. They are needed to audit *how* the 10 placements and the circuit templates were chosen, and neither is archived. |
| Dependency lock | None is archived. The record lists the acquisition stack only (`qiskit_ibm_runtime-0.52.1, qiskit-2.6.2, qiskit_aer-0.18.4` in `job_metadata`). The reproduction ran on Python 3.14.4, numpy 2.5.5, scipy 1.18.1 and qiskit 2.6.2. |
| `SHA256SUMS.txt` against the uploads | It lists 2 files that were never uploaded (`publish_echo_confirm_to_zenodo.py`, `zenodo_metadata.json`). It does not list 2 uploaded files: `_pdf_preprint_renderer.py`, whose sha256 is in the receipt, and `SHA256SUMS.txt` itself. |

## 2. Corrections in v1.1.0 (no number changes)

| id | v1.0.0 | v1.1.0 |
|---|---|---|
| E1 | "The preregistration … was committed at 2026-11-30 14:48:44 UTC, before W1 was submitted …" | The commit time is set by git and **not independently attested**. The first third-party timestamp is GitHub PR #95, opened 2026-12-01 07:01 UTC, after W1 and W2 and before W3. The constant hash shows consistency for W1 and W2, *not* prospective registration. |
| E2 | Abstract: "measured hours before a job runs" | "measured before a job runs". The properties timestamp was 0.27–1.18 h old at submission. |
| E3 | TMAP-02/TMAP-04 reference titles | Full DataCite titles, ending in "(TESSERACT-MAP-02)" and "(TESSERACT-MAP-04)". |
| E4 | Data availability | The sanitized public records are described, and so are the closure gap and the closure check. |

A "Correction notice" section opens the PDF. The upload plan in `CANDIDATE_MANIFEST.json` has 43 files plus
`SHA256SUMS.txt`, against v1.0.0:

- **Unchanged:** 25 files.
- **Replaced:** 11 files, namely the PDF, the TeX and 9 sanitized records.
- **New:** 7 files, namely the closure check, the independent re-analysis and its output, the errata proposal,
  `public_export.py`, this generator and the export manifest.

The new `SHA256SUMS.txt` lists exactly the planned uploads.

**Post hoc context for E1 (descriptive; not a test, not in the paper).** On the four windows acquired after the
external timestamp (W3–W6), the primary Δ is 0.218, 0.061, 0.230 and 0.218: mean 0.182, all four positive.
Across all six windows the mean is 0.141, with W1 at −0.121. The preregistered rule is not defined for fewer than
six windows. With n = 4 the exact two-sided sign test is p = 0.125. This does not replace the confirmatory result
and does not strengthen it.

## 3. Credential provenance in public artifacts

- **Where the fingerprint appears.** v1.0.0 publishes `key_file_sha256_prefix16`, a 64-bit prefix of an
  unsalted SHA-256 of an IBM API key. It appears in 6 window records, the staging manifest and the pilot results,
  and is copied into `echo_confirm_numbers.json`. There are 4 distinct values. A prefix cannot be inverted, but it
  links records made with the same key, and anyone holding a candidate key can confirm it offline.
- **What v1.1.0 does.** It replaces that one field in public copies (`osiris_cli/public_export.py`, ruleset
  `osiris.public_export.v1`). `public_records/PUBLIC_EXPORT_MANIFEST.json` maps each v1.0.0 sha256 to its
  sanitized sha256 and lists the changed JSON path. No raw file and no historical hash is altered.
- **Science is unchanged.** The archived analysis rerun on the sanitized records reproduces the archived numbers
  exactly, except for the redacted field.
- **v1.0.0 still carries the values.** Zenodo versions are immutable, so v1.1.0 limits further exposure but
  cannot withdraw it. Rotating the affected IBM keys would end the linkage. That is the operator's decision and
  needs separate authorization (credential rotation is out of scope here).
- **Not uploaded.** `publish_echo_confirm_to_zenodo.py`, which logs the Zenodo token's length and an 8-hex hash
  prefix to stderr, was never uploaded and is not in the v1.1.0 plan either. A publisher for v1.1.0 should print
  only the variable name.
