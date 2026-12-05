# dnalang-core pin review

Reviewed 2026-11-27. Sprint 1 keeps the pin.

| | |
| --- | --- |
| Installed pin | `5ae0748918bec9c63628fed3b0260cdc9b4b4553` |
| Package version at that pin | `0.4.0` (`dnalang/__init__.py`) |
| Compared main | `90b68053959f4e31627e746facc5dbde68c32e14` |
| Range | 13 commits, 0 behind, 32 files, `ledger.py` unchanged |

`pyproject.toml` and `.github/workflows/dnalang-pytest.yml` still install that pin. This review does not bump it.

## What landed after the pin

The compare is additive in the ledger and breaking in the compiler:

- `dnalang/qc_ir.py` (+274/−28), `dnalang/sema.py` (+265/−44), `dnalang/parser.py`, and `dnalang/lower.py` change the circuit IR and checks.
- `dnalang/timing.py` adds a compiler timing contract (`exact` vs `quantize`). `Circuit.to_qiskit` is now called as `to_qiskit(dt, timing_policy="quantize")` from `dnalang/backends/ibm.py`. `qasm` CLI flags changed (`--dt` is no longer `type=float` only; `--timing-policy` and `--require-dt` were added).
- `dnalang/__init__.py` imports `timing` and `seq_ops` at import time. `seq_ops.py` is a new 781-line module.
- New surfaces: `dnalang/qkernel/` (genotype benchmark, statevector, SVM), `dnalang/passes/wen_plaquette_pass.py`, and tests for those. Later commits lazy-load qkernel exports; the package init still imports `seq_ops` eagerly.
- `dnalang/ledger.py` is not in the diff, so the hash-chain writer this repo already uses is the same bytes at both commits.

## Conclusion

Do not bump the pin in Sprint 1, and do not open a pin-bump PR yet. The ledger format is stable, but the compiler, QASM export, and IBM transpile call are not a drop-in change. A bump needs its own PR that runs the osiris-cli suite against that commit and updates every `to_qiskit` / `to_qasm3` caller. That work is Sprint 2, not this branch.

## Bump to `7a0e5434` (2026-12-04)

The pin moves to `7a0e5434db707829e9ea38f7d8b098850f2aca17` (dnalang-core `main`, merge of PR #4, SYS-021 LCID/PCID). Its package version still reads `0.4.0`, so the version string no longer identifies the tree; the commit does.

What changes for this repo, from a static read of both trees:

- `Circuit.validate()` runs inside `to_qasm3`, `to_qiskit` and `canonical`, so an unknown op raises `IRValidationError` instead of being emitted as a bare gate. `rzz` becomes a valid two-qubit gate.
- `to_qiskit` / `to_qasm3` resolve delays to `dt` ticks only when `dt` is passed (default policy `exact`). No caller in this repo passes `dt` (`vertical_slice.py` calls both with no arguments; `BidirectionalDDCompiler.compile_qiskit` forwards `dt=None` unless a caller sets it, and none does), so no caller needs a code change.
- `canonical()` / `sha256()` change only for circuits that contain delays. No `.dna` file in this repo has a `wait`, and no stored digest here is produced by `dnalang.qc_ir`.
- The DD compiler (`osiris_cli/quantum/bidirectional_dd.py`, `osiris/quantum/bidirectional_dd.py`) switches from its local stand-in to `Circuit.from_staggered_schedule`, which exists from `90b68053` on.
- `dnalang/__init__.py` now imports `lcid` and `ledger_version`, which import `rfc8785`; dnalang-core declares `rfc8785>=0.1.4`.
- `dnalang/passes/wen_plaquette_pass.py` imports `pytket` at module top, but dnalang-core does not declare `pytket`. The package init does not import `passes`, so `import dnalang` works without it; importing the Wen pass does not.

The CI run on the PR that makes this change is the test of record.

### Ledger v3 (decided 2026-12-05: accept v3)

At `7a0e5434`, `genome_ledger.py` takes dnalang's `ledger_version`, whose supported versions are 1, 2 and 3 (v3 = RFC 8785 preimage). The genome ledger now accepts v3 on read: `check_chain` hashes a `"v": 3` body with RFC 8785 and any other body with the legacy `_canon`, the same rule as dnalang's `JCSLedger.verify`, so a v3 record hashed the legacy way fails. Writing stays at v2: `GenomeLedger.append(version=3)` raises `UnsupportedVersionError`, because the base `Ledger` it wraps would write a legacy preimage. The local fallback (no dnalang `ledger_version`, e.g. Python 3.9) supports v3 the same way.
