# Publication authorization card: ECHO-FEZ-CONFIRM v1.1.0

Category `ZENODO_DOI_PUBLISH` (schema `osiris.research.gate.v1`). **Status: WAITING_OPERATOR_APPROVAL.**
Nothing below has been done. No Zenodo draft exists. This card is not part of the upload.

## What would be published

- A new version of doi:10.5281/zenodo.24988612 (Zenodo `actions/newversion` on deposition 24988612), version 1.1.0.
- Uploads: the 45 files in `CANDIDATE_MANIFEST.json` plus `CANDIDATE_MANIFEST.json` and `SHA256SUMS.txt` (47 files). Against v1.0.0: 24 unchanged, 12 replaced, 9 new.
- A Zenodo new version starts with copies of all v1.0.0 files. These 13 must be deleted from the draft before publishing, or the fingerprints and the stale checksums stay in v1.1.0:

  - `SHA256SUMS.txt`
  - `W1_window_record.json`
  - `W2_window_record.json`
  - `W3_window_record.json`
  - `W4_window_record.json`
  - `W5_window_record.json`
  - `W6_window_record.json`
  - `echo_confirm_numbers.json`
  - `echo_fez_confirm_six_window.pdf`
  - `echo_fez_confirm_six_window.tex`
  - `echo_fez_staging_manifest.json`
  - `pilot_P1_physical_echo_fez_results.json`
  - `stage_and_harvest_echo_fez.py`

- Metadata: `zenodo_metadata.json` (it adds `isNewVersionOf` 10.5281/zenodo.24988612).

## Hashes to approve

| file | sha256 |
|---|---|
| `SHA256SUMS.txt` | `cd574f45358aa97f01d15ebbb308be7919685095ef95048af751bd456f92a9a8` |
| `CANDIDATE_MANIFEST.json` | `dd19f0e255efd446f84082aedb677a0c14998c1e9e0119c217bcd19d1a364558` |
| `zenodo_metadata.json` | `72199ddcdd6e035da15f10be3f92593ad262602a0da4f922ed71387334ef677f` |

`SHA256SUMS.txt` lists every other uploaded file with its sha256, including `CANDIDATE_MANIFEST.json`.
After download, `sha256sum -c SHA256SUMS.txt` and `python reproduce_from_record.py --record .` check it.

## Irreversibility

Publishing mints a DOI and makes the files permanent. v1.0.0 stays public and keeps the original records,
including the 64-bit key fingerprints; v1.1.0 cannot withdraw them.

## Operator decisions this card does not make

1. Authorize creating the Zenodo draft, uploading, deleting the carried-over files above and publishing.
   Each is a separate external action. The Zenodo token is read from the `ZENODO_TOKEN` line of
   `.env.local` only after that authorization. No v1.1.0 publisher script exists yet; one must print
   only the variable name, never token length or hash.
2. Whether the title ("... a preregistered six-window test ...") should change. The abstract,
   design, discussion and conclusion now state that the earliest independent timestamp is after W2.
3. Whether to rotate the IBM API keys whose fingerprints v1.0.0 published (`SECRET_ACCESS_OR_ROTATION`,
   separate authorization).

## Evidence

- `tests/test_echo_confirm_v110_candidate.py`: v1.0.0 files unchanged, byte-identical regeneration, E1-E4,
  standalone reproduction from a flat copy of the planned record, tamper and isolation checks.
- `REPRODUCTION_RECEIPT.json` (not uploaded): the reproduction run in a separate interpreter environment
  that has only the locked packages.
