# Errata proposal for the ECHO-FEZ-CONFIRM paper v1.0.0 (Zenodo 10.5281/zenodo.24988612)

- **Status:** PROPOSED. Nothing in the published record has been changed. A corrected v1.1.0 (Zenodo
  `actions/newversion`) or a metadata-only note needs explicit operator authorization.
- **Basis:** `independent_reanalysis.py` (independent of the original runner; output in
  `independent_reanalysis.json`) and a reconciliation of the record, run on 2026-12-08 at about 23:00 UTC.

## Verified: no numerical errata

The independent re-implementation reproduces every number printed in v1.0.0 from the W1–W6 raw counts. This
includes all per-window correlations and Δ, the seeded and exact bootstrap intervals, the Student-t interval
(own t distribution: t₀.₉₇₅,₅ = 2.570582), the exact sign test (0.21875), the exact Wilcoxon test (0.09375, with
average ranks for the tied |Δ|), both verdicts and dz.

It also confirms the following:

- **Ideal targets:** all 240 circuits' manifest targets are their ideal most-likely outputs (statevector check).
- **Ties:** no ranking vector contains ties.
- **Window eligibility:** every eligibility gate holds.
- **Archive integrity:** the 37 archived files match the receipt by sha256 after download from Zenodo. The
  paper files also match PR #124's commit `d74cb139`, and the data files match `origin/main`.

## Proposed corrections

| id | where | published text | issue and evidence | proposed text |
|---|---|---|---|---|
| E1 | §2, last paragraph | "The preregistration … was committed at 2026-11-30 14:48:44 UTC, before W1 was submitted at 14:48:57 UTC" | True by the git committer timestamp, but a git timestamp is set by the committer. The earliest third-party timestamp found for commit `2df624e5` is GitHub PR #95, opened 2026-12-01T07:01:31Z, after W1 and W2 ran. No CI run or push event on that commit was found before then. All six window records carry the same preregistration hash, so there is no sign of a change, but the order cannot be shown independently. | Add: "This timestamp is recorded by git and is not independently attested; the preregistration first appeared publicly on 2026-12-01 at 07:01 UTC (PR #95), after W1 and W2 had run. All six window records carry its hash." |
| E2 | Abstract, sentence 1 | "…published calibration data, which is measured hours before a job runs…" | In this study the backend's properties timestamp was 0.27–1.18 h old at submission (`independent_reanalysis.json` → `calibration_age_at_submission_h`). That timestamp marks the most recent update to any property, so individual parameters can be older; "hours" is not shown by these data. | "…published calibration data, which is measured before a job runs and can miss faults…" |
| E3 | References [6], [7] | TMAP-02 and TMAP-04 titles | Their DataCite titles end with "(TESSERACT-MAP-02)" and "(TESSERACT-MAP-04)". | Cite the full titles. |
| — | Reference [12] | "Nat. Phys. 18, 75–79 (2022)" | Crossref `issued` is 2021 (online). Volume 18 is the 2022 print volume. | No change: the print citation is conventional. |

The remaining references match Crossref, DataCite or arXiv on title, authors, venue, volume, pages and year. Each
supports the claim it is cited for.

## Provenance and security findings (not errata of the science)

- **Public key fingerprints.** The archived window records include `credential_provenance.key_file_sha256_prefix16`.
  That is the first 64 bits of an unsalted SHA-256 of the IBM API key: two values across the six windows, and a
  third for the pilot. It cannot be inverted, but it does link records made with the same key, and anyone holding a
  candidate key can confirm it offline. **Proposal:** in future public bundles, replace it with an HMAC under a
  local secret, or drop it from published copies. Changing `osiris_cli/ibm_credentials.py` is a separate,
  reviewed change.
- **Token logging.** `papers/echo_fez_confirm_six_window/publish_echo_confirm_to_zenodo.py` prints the token's
  variable name, length and an 8-hex sha256 prefix to stderr. Those bytes are listed in the archived
  `SHA256SUMS.txt`, so the file is left as archived. **Proposal:** if a v1.1.0 is authorized, print only the
  variable name and regenerate `SHA256SUMS.txt` in the same change.

## Exploratory: why the frozen calibration out-ranked the fresh one (post hoc; tests nothing)

The figures below come from `independent_reanalysis.json` → `frozen_vs_fresh_exploratory`. They describe these
six windows only. They are hypotheses for a new preregistered study, not findings.

1. **The two snapshots largely agree on ranking.** The Spearman correlation between their placement scores falls
   from 0.95 (W1) to 0.76 (W6) as the frozen snapshot ages. The divergence is in a few placements: 2, 6, 8 and 9.
2. **Fresh CZ errors are the better ranker on their own.** Mean ρ with held-out fidelity is 0.731 for fresh CZ
   errors against 0.630 for frozen. The fresh composite loses ground through its other two terms:
   - **SX term:** fresh SX errors alone average ρ = 0.511, against 0.644 for frozen, and 0.091 in W4.
   - **Readout term:** fresh readout-mean errors alone give ρ = 0.04, and fresh readout-max ρ = −0.13.

   The fixed weights (16, 5, 20) give these weak terms a say in the ranking.
3. **One placement is mis-ranked by both snapshots.** Placement 7, qubits [49, 50, 51, 52, 58], is ranked about
   4 places too favourably by both. The echo probe ranks it near the bottom, which agrees with its held-out
   fidelity. This is consistent with a persistent fault that the published calibration does not report, of the
   kind TMAP-04 found on ibm_marrakesh. It is not established.
4. **Calibration age does not explain it in this range.** The ages were 0.27–1.18 h. The Spearman correlation
   between age and ρ_fresh across the six windows is 0.43, with n = 6: no evidence either way.

Any predictor built from these observations, such as reweighted components or an echo/calibration hybrid, was
shaped by W1–W6. It must be tested on new windows and, preferably, on other processors.
