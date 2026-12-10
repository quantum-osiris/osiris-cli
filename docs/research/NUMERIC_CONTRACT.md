# Numeric contract for regenerated manifests (S117 WP-05)

This document covers how a regenerated simulation manifest is compared with its committed, published copy. It
audits the comparator merged in #126 (`tests/_numeric_manifest.py`, `docs/research/BT2T_MANIFEST_REPRODUCIBILITY.md`)
and defines the equivalence classes that the comparator now reports.

Historical manifests are not modified. Each published BT2T manifest still matches its paper's `SHA256SUMS.txt`
pin, and the tests check that.

## Equivalence classes

The classes are reported by `classify_regeneration(saved_text, regen_text)`. Each one says something different.
None of them implies a stronger one.

| class | meaning | established by |
|---|---|---|
| `BYTE_IDENTICAL` | The regenerated text is the committed bytes, and both copies are `CANONICALLY_VALID`. | byte comparison |
| `CANONICALLY_VALID` (per copy) | Strict JSON, meaning no duplicate keys, no `NaN`/`Infinity` tokens and no float literal that overflows. It must canonicalise under RFC 8785. Its own top-level `rfc8785_canonical_sha256`, if present, must match its content (`VERIFIED`; `ABSENT` is allowed, `MISMATCH` is not). This is validity, **not** equivalence. | `canonical_validity` |
| `NUMERICALLY_EQUIVALENT` | Both copies are valid. Key sets, list lengths, types, strings, ints, bools and nulls are identical. Floats named as exact (below) are bit-identical, including the sign of zero. Every other finite float satisfies \|regen − saved\| ≤ 1e-12 + 1e-9·\|saved\|. `canonical_bytes_equal` reports whether the RFC 8785 bytes are also equal. | `compare_manifests` |
| `SEMANTICALLY_EQUIVALENT` | The two manifests support the same scientific claims. **Always `NOT_ASSESSED` here.** It needs a declared, manifest-specific predicate and review. Tolerance agreement does not establish it, and a tolerance failure does not refute it. | not automated |

A failing comparison is `NOT_EQUIVALENT`. A copy that is not canonically valid makes the result `INVALID`, even
when the two texts are byte-identical. An identical copy of a corrupt manifest is still corrupt.

`OSIRIS_STRICT_BITWISE_MANIFESTS=1` additionally demands `BYTE_IDENTICAL`.

## Exact fields

These compare with no tolerance:

- Strings, integers, booleans, nulls, key sets, list lengths and JSON types. An int must not become a float, and
  a bool must not become an int.
- **Floats that are inputs, or exact IEEE operations on exact inputs** (`BT2T_EXACT_FLOAT_KEYS`). These are not
  diagnostics:
  - `dt`, `t_final`, `g_ym_sq`: simulation parameters written as `float(<literal>)`.
  - `qubit_reduction_*`: literals or a ratio of two integers.
  - `cz_compression_ratio_*`: `round(<int> / <int>, 4)`.

  Correctly rounded IEEE division and Python's `round` give the same bits on every conforming platform. The
  published manifests hold 2 (BT2T-002), 37 (BT2T-003) and 34 (BT2T-004) such leaves. The tests pin these counts,
  so a renamed key cannot silently drop out of the exact set.

Float values computed numerically stay tolerance-compared diagnostics, even when they happen to be round numbers.
Examples are character values from matrix traces (`fundamental_character_distinct_values`) and sums of
probabilities (`q8_1d_total_weight`). Declaring them exact would be a claim about BLAS that has not been verified.

## Audit of the merged comparator (3c076afd)

Each probe case was run through `assert_regeneration_reproduces`. The probe is reproduced by
`tests/test_numeric_manifest_compare.py`.

| case | 3c076afd | now |
|---|---|---|
| input `dt` moved by 5e-10 relative (inside `rtol`) | **accepted** | rejected: `exact float` |
| input `g_ym_sq` moved by 1e-13 (inside `atol`) | **accepted** | rejected: `exact float` |
| input `0.0` → `-0.0` | **accepted** | rejected: `exact float` |
| a nested key that is merely named `rfc8785_canonical_sha256` changed | **accepted** (exempt at any depth) | rejected (only the top-level self-hash is exempt) |
| regenerated *text* has a duplicate key (the dict compared was clean) | **accepted** | `INVALID` |
| regenerated text has a `NaN` token (the dict compared was clean) | **accepted** | `INVALID` |
| regenerated text has `1e400` (overflows to `inf` when parsed) | **accepted** | `INVALID` |
| byte-identical texts whose self-hash is stale | **accepted** (early return before any check) | `INVALID` |
| a residual growing from 2.3e-15 to 9e-13 (~390×) | accepted | **accepted, by declaration**: inside the 1e-12 absolute floor |

**Root causes:**

1. Every float was treated as a diagnostic.
2. The self-hash exemption matched the key name at any depth.
3. The in-memory dicts were compared instead of the texts that are written and pinned.
4. Byte equality short-circuited the validity checks.

**What the fix does:**

- The texts are authoritative. The dicts the caller passes must equal their strict parses.
- Exact keys are declared.
- The exemption applies at the top level only.
- Validity is checked before any equivalence class is assigned.

**Limit that stays, by design.** The absolute floor of 1e-12 is about 80× the largest residual change observed
across machines and thread counts (1.2e-14). A residual that is mathematically zero can therefore grow by up to that
floor and still be `NUMERICALLY_EQUIVALENT`. That is a statement about agreement at a declared tolerance. It is
not a statement that the residual is unchanged, and it is not `SEMANTICALLY_EQUIVALENT`. Tightening the floor needs
cross-machine evidence, including the CI runner's CPU and Node Alpha (aarch64), which is not available
(`BT2T_MANIFEST_REPRODUCIBILITY.md`, "Not done").

## Results (Node Beta, 2026-12-09 UTC)

- `tests/test_numeric_manifest_compare.py`: 37 passed.
- Under the hardened contract, the three BT2T regeneration tests gave 3 passed, exit 0, in 174.9 s. qiskit,
  pytket and rfc8785 were present, so every regeneration branch ran. Every declared exact float regenerated
  bit-identically. The registry record is `S117-WP-05A`, operation `bt2t-three-hardened`, log sha256
  `eff7a8b9d113195a8e5220847e4c8511bb8cdee843f6497a874f7bb2c03605f5`.
- Not run: the CI runner and Node Alpha (aarch64). On those machines, an exact float is bit-identical by the IEEE
  argument above. That argument is a statement about conforming floating-point arithmetic, not a measurement.
