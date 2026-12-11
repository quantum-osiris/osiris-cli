# BT2T-002/003/004 manifest reproducibility: diagnosis and fix (WP-05, 2026-12-09)

## Symptom

On Node Beta three tests failed, on `main` at `1b030d53` and on unchanged checkouts alike, while CI passed:

- `test_manifest_bt2t002_deterministic_schema_and_reproducibility`
- `test_manifest_bt2t003_determinism_and_rfc8785_jcs`
- `test_manifest_bt2t004_determinism_and_rfc8785_jcs`

Each test regenerates a simulation manifest and required the JSON text to equal the committed file byte for
byte. The committed manifests are pinned by SHA-256 in published paper bundles:

| manifest | pinned in |
|---|---|
| `manifest_bt2t002.json` | `papers/bt2t002_mul_and_nonabelian_qft/SHA256SUMS.txt` |
| `manifest_bt2t003.json` | `papers/bt2t003_kogut_susskind_plaquette/SHA256SUMS.txt` (and its Zenodo receipt) |
| `manifest_bt2t004.json` | `papers/rep5_fez_softmwpm_and_bt2t004_ladder/SHA256SUMS.txt` |

Their bytes must therefore never be regenerated.

## Environment

| item | Node Beta (fails) | CI `test (3.12)`, run 48185592009 (passes) |
|---|---|---|
| Python | 3.14.4 | 3.12 |
| numpy | 2.5.5 | 2.5.5 |
| scipy | 1.18.1 | 1.18.1 |
| qiskit | 2.6.2 | 2.6.3 |
| BLAS | scipy-openblas 0.3.34 (numpy wheel), runtime target `X86_V3` (AVX2; no AVX-512) | same wheel family; CPU not recorded in the log |
| CPU | Intel Core Ultra 9 290HX Plus, 24 logical CPUs, WSL2 | GitHub-hosted runner |

The numpy and scipy versions are the same on both. The library version is not the cause.

## Field-by-field comparison

`scripts/bt2t_manifest_regeneration_diff.py` regenerated each manifest and diffed every leaf against the committed
file. It was run with the default OpenBLAS threading, with `OPENBLAS_NUM_THREADS` = 1 and 4, with
`OPENBLAS_CORETYPE=Zen` at 1, 2 and 4 threads, and with `OPENBLAS_CORETYPE=Haswell` at 4 threads. No setting
reproduced the committed bytes: every run differed in 3–4 BT2T-002, 3–4 BT2T-003 and 37–41 BT2T-004 leaves.

- **Exact fields are identical in every run.** That covers the circuit and encoding hashes, CX and gate counts,
  string labels, integer parameters, `null`s and every check boolean.
- **Every differing value is a float diagnostic:**

  | field class | typical value | largest change seen |
  |---|---|---|
  | round-off residuals (`phase_aligned_max_abs_error`, `*_l2_error`, `*_min_eigenvalue`, `*_isospectral_max_diff`, `*_leakage_l2`) | about 1e-15 to 1e-12 | about 1.2e-14 |
  | derived quantities (`ground_energy_576`, `connected_correlator_c12`, Strang errors) | — | at most 2e-14 |
  | log-log Strang slopes | ≈ 2.0 | 8.8e-11 (relative 4.4e-11) |

- **The only non-float difference is derived.** In BT2T-003 and BT2T-004 `rfc8785_canonical_sha256` changes,
  because it is the SHA-256 of the manifest's RFC 8785 bytes, and that preimage includes the float diagnostics.
- **The set of differing fields depends on the thread count.** For example, `ub_2link_15q_statevector_l2_error`
  differs only with 1 thread, and `ground_energy_576` only with default threading.

## Cause

The manifests embed results of BLAS/LAPACK computations: dense matrix products of 1024×1024 unitaries, `eigh`,
and `expm`. Their last bits depend on the order of floating-point reductions.

- **Thread count (demonstrated).** OpenBLAS's blocking and reduction order depend on the number of threads;
  changing it changes which residuals differ.
- **Instruction-set kernel (plausible, NOT VERIFIED).** It also depends on the kernel OpenBLAS dispatches for
  the CPU, for example AVX2 or AVX-512. Forcing the Zen or Haswell kernels on this AVX2 machine did not
  reproduce the committed bytes. An AVX-512 kernel on the CI runner remains a candidate, but this CPU cannot execute it.

Quantities that are mathematically zero are where this bites. The generators round floats to 13 significant
digits (`_clean_float`, `.12e`) before hashing. Relative rounding cannot remove an absolute noise floor: for a
residual of 2e-15 all 13 retained digits are round-off. That rounding was already an attempt to make an identity
preimage independent of the platform, and it is insufficient by construction.

Python 3.14 against 3.12 and the qiskit patch release were not isolated. qiskit only enters BT2T-002, through
`Operator(...)`.

## Fix in this change (tests only; no manifest or generator changes)

`tests/_numeric_manifest.py` (`compare_manifests`, `verify_self_hash`, `assert_regeneration_reproduces`) replaces
the byte-equality assertion in the three tests:

1. **Exact fields** (str, int, bool, null, key sets, list lengths) must be identical, and types must not change
   (int↔float, bool↔int, null↔float).
2. **Finite floats** must satisfy |regen − saved| ≤ 1e-12 + 1e-9·|saved|. Non-finite values always fail.
   - The 1e-12 absolute floor is about 80× the largest residual change observed.
   - The 1e-9 relative band is about 20× the largest slope change.
   - A real change to a physics result (for example a fitted slope moving at the 1e-7 level, or a residual
     growing from 1e-15 to 1e-11) still fails.
3. **Self-hashes are not compared across machines.** Instead, each copy must match its own content. Both
   committed manifests (BT2T-003 and BT2T-004) verify with the pinned `rfc8785` library.
4. **Strict mode.** `OSIRIS_STRICT_BITWISE_MANIFESTS=1` still demands byte-identical regeneration, for a pinned
   environment such as the one that produced the committed bytes.

`tests/test_numeric_manifest_compare.py` covers the comparator and the published artifacts:

- 15 mutation cases: a changed string, int or bool; a type change; a key added or removed; a list length or order
  change; NaN or ±inf; a float moved beyond tolerance;
- the self-hash rules, including a forged manifest with a stale hash;
- strict mode;
- a check that each published manifest still matches its paper's `SHA256SUMS.txt` pin.

**Result on Node Beta:** the four affected test files pass (63 passed), and so does the full suite (4254 passed,
42 skipped, exit 0, in 13 min 19 s). On the same machine at `1b030d53` the three manifest tests failed.

Why this is not a weaker test: byte equality tested the BLAS build and the thread pool, not the experiment code.
Every field that identifies the experiment is still compared exactly. The approximate fields are compared at a
tolerance far below any physics threshold in the manifests.

## Proposed (not implemented): manifest schema v2

Historical manifests stay as published. For new simulation manifests:

- **Identity block:** exact data only (circuit and encoding hashes, parameters, gate census, check booleans). The
  identity hash `identity_sha256` is computed over this block only.
- **Diagnostics block:** floats, each with a declared `atol`/`rtol`, recorded with the producing environment
  (Python, numpy, scipy, BLAS runtime target, threads), and excluded from the identity hash.
- **Version tag:** `schema: "<experiment>.manifest.v2"`, with verifiers that fail closed on unknown versions and
  keep verifying v1 manifests byte-for-byte against their published pins.

## Not done

- **CI runner CPU:** not recorded, so the AVX-512 hypothesis is untested.
- **Node Alpha (aarch64):** NOT_RUN. It is not reachable from this session.

## Follow-up: S117 WP-05 hardening

An adversarial audit of this comparator found the following gaps:

- input parameters such as `dt` and `g_ym_sq` were compared with tolerance;
- the self-hash exemption applied at any depth;
- the written text was never parsed strictly;
- byte equality skipped the self-hash check.

`docs/research/NUMERIC_CONTRACT.md` records the findings, the fix and the equivalence classes now reported:
`BYTE_IDENTICAL`, `CANONICALLY_VALID`, `NUMERICALLY_EQUIVALENT`, and `SEMANTICALLY_EQUIVALENT`, which is
`NOT_ASSESSED`. The tolerances above are unchanged.
