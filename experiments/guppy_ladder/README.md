# Guppy → HUGR → Selene evidence ladder (S117 WP-08)

`osiris_cli/providers/guppy_ladder.py` takes seven Guppy programs through five stages. Each stage calls the
installed library and records what it returned.

| stage | what counts as passing |
|---|---|
| SOURCE_GENERATED | Guppy source written to disk, hashed, and accepted by Python `ast.parse`. This step is static and is **not** compilation. |
| COMPILED | `GuppyFunctionDefinition.compile()` returns a `hugr.package.Package`. The envelope bytes are hashed and are byte-identical on a second compile. |
| IR_VALIDATED | `hugr.cli.validate` (the Rust `hugr validate`) and `selene_hugr_qis_compiler.check_hugr` both accept the envelope. |
| SIMULATOR_EXECUTED | `selene_sim.build(...).run_shots(...)` runs with fixed seeds on Quest (state vector). Stim (stabilizer) also runs every rung: it must produce shots on the Clifford rungs and refuse the non-Clifford ones. |
| REFERENCE_MATCHED | Every simulator's shots satisfy the analytic reference. Equalities must hold on every shot, and probabilities must pass an exact two-sided binomial test at α = 1e-4 per test, fixed before any run. |

## Rungs

1. **single_qubit:** X|0⟩.
2. **bell:** H, then CX.
3. **ghz3:** a three-qubit GHZ state.
4. **parameterized_rotation:** Ry(2π/3) with P(1) = 3/4. Guppy `angle` counts half-turns.
5. **mid_circuit_measurement:** a non-destructive `project_z` followed by a second measurement. Both must agree on every shot.
6. **classical_feed_forward:** teleportation of Ry(2π/3)|0⟩ with a conditional X and a conditional Z.
7. **stabilizer_syndrome_extraction:** a three-qubit bit-flip code with an injected X error. The syndrome is decoded as feed-forward.

## Observed on Node Beta

The run is recorded in `ladder_evidence_node_beta.json`. It was taken at 2026-12-10T00:43:03Z on x86_64 / WSL2 with:

- Python 3.14.4
- guppylang 0.21.6
- hugr 0.14.4
- selene-sim 0.2.18 (the module reports `__version__` 0.2.10; both values are recorded)
- selene-hugr-qis-compiler 0.2.11

Results:

- All seven rungs reached REFERENCE_MATCHED on Quest.
- The five Clifford rungs also matched on Stim.
- On the two rotation rungs, Stim panicked with "not representable in stabiliser form". The ladder records this as `UNSUPPORTED_BY_SIMULATOR` and does not count it.

This was not run on Node Alpha (aarch64 / Termux), so nothing is claimed there.

## Negative controls (`tests/test_guppy_ladder.py`)

| sabotage | stage that must fail |
|---|---|
| Python syntax error | SOURCE_GENERATED |
| linearity violation (a qubit measured twice) | COMPILED |
| truncated HUGR envelope | IR_VALIDATED (both validators) |
| feed-forward with the conditional X removed | REFERENCE_MATCHED, in exactly the two m_a = 1 branches |
| a wrong reference probability | REFERENCE_MATCHED |

## Not covered

- **Physical execution:** no Quantinuum job was submitted, and none is authorized. The execution tier is LOCAL_SIMULATOR.
- **Timed delays and dynamical decoupling:** Guppy 0.21.6 has no such construct, which was checked by attribute lookup on the installed modules. DNA-Lang `wait` therefore has no Guppy form.
- **DNA-Lang lowering:** there is no canonical DNA-Lang → Guppy lowering. DNA-Lang reaches Quantinuum through `osiris_cli.providers.dnalang_tket` (TKET).
- **`local_qccd.parse_guppy_ast` and `tket_wrapper._lower_guppy_to_qasm2`:** both are static AST readers, not Guppy compilation.
- **`quantinuum_gate --emulate qccd`:** this is OSIRIS's own model, not selene-sim. `--emulate selene` is now refused instead of silently running that model under the selene-sim name.

## Reproduce

```bash
pip install -e ".[guppy]"
python -m osiris_cli.providers.guppy_ladder --json ladder.json   # exit 0 only if every rung reached REFERENCE_MATCHED
pytest -q tests/test_guppy_ladder.py
```
