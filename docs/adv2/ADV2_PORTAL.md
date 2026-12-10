# ADV-2: Peaked Portal benchmark (milestone 1)

**Status:** an offline tool. It uses no QPU, cloud simulator or BlueQubit device, and it submits nothing. Recovering a peak with a classical simulator, or having an answer accepted by the Portal, is not evidence of quantum advantage.

BlueQubit's Peaked Portal publishes circuits whose output hides one bitstring with probability far above uniform. ADV-0 named "a published challenge circuit" as its next test. ADV-2 runs one through five steps: import, proposal, bounded run, independent check, private receipt.

## Use

```
python -m adv2.benchmark run P1.qasm --problem-id P1
python -m adv2.benchmark rows RECEIPT --out rows.private.json
python -m adv2.benchmark summary RECEIPT --approval approval.json
```

| `run` option | Default | Effect |
|---|---|---|
| `--wall-s` | 600 | Time for the whole run. 75% goes to solving; the rest is kept for the check. |
| `--memory-mb` | 4096 | Data-memory limit for each process |
| `--threads` | 8 | Simulator threads |
| `--proposal` | built-in policy | Which methods to run (see below) |
| `--out` | `$OSIRIS_HOME/adv2/receipts` | Receipt directory |
| `--show-answer` | off | Print the candidate. It is withheld from the terminal by default. |

Exit codes: 0 found a candidate, 2 found none, 1 refused the request.

## Solver proposals

The Workbench Copilot may propose methods as data. The runner refuses unknown fields and out-of-range values, so a proposal cannot contain code, an answer or a budget.

```json
{"schema": "osiris.adv2.solver_proposal.v1", "proposed_by": "copilot",
 "steps": [{"method": "exact"}, {"method": "mps", "chi": 64, "shots": 1000, "seed": 7}]}
```

| Method | What it does |
|---|---|
| `exact` | Full statevector, when it fits the memory budget. If it finds a unique peak, later steps are skipped. |
| `mps` | Matrix-product-state sampling, with the bond dimension capped at `chi` |
| `light_cone` | Exact probability of each bit, when every qubit's light cone is small enough |
| `pauli` | Approximate probability of each bit, by truncated Pauli propagation |

Per-bit methods are guaranteed to give the peak only when its probability is above 1/2.

## What a result means

`result_kind` is `exact`, `approximate` or `unresolved`. `verification_level` says what the independent check established:

| Level | Meaning |
|---|---|
| `GLOBAL_PEAK_VERIFIED` | The check computed every outcome probability (up to 22 qubits), and the candidate is the unique maximum |
| `CANDIDATE_CHECKED` | The candidate's probability was estimated, or it ties for the maximum. Another string could be as likely or more likely. |
| `CANDIDATE_REFUTED` | Another string is more likely. The result becomes `unresolved`. |
| `NOT_RUN` | No check, with the reason |

Up to 22 qubits the check shares no code with the solver: pytket parses the file and NumPy simulates it. Above that it is a truncated MPS estimate, and `independent` is false if the solver also used MPS. OpenQASM 3 files are solved but not checked at this level, because pytket reads OpenQASM 2 only.

## Bit order

`bitstring` always has qubit 0 first. `bitstring_qiskit` is the reverse, and `bitstring_clbits` follows the file's own measurements, if any. The Portal's example (`0110`) reads the same both ways, so `adv2/fixtures/bit_order_0011.qasm` (qubit 0 first `0011`, Qiskit order `1100`) tests the order. **Which order the Portal wants is still unknown: check before submitting, since attempts are limited.**

## Privacy

- Receipts hold the answer. They are written outside the repo, readable by the owner only, and never overwritten.
- `core_sha256` is the same for two runs that reproduce each other. Keep it private: for a small circuit it could be used to guess the answer.
- `summary` refuses to run without an operator approval that names that exact receipt. Its output has no bitstring or probability, only a salted commitment.

```json
{"approved_by": "...", "approved_utc": "2026-01-01T00:00:00Z", "receipt_sha256": "..."}
```

## Neon

`adv2/sql/0001_peaked_benchmark.sql` proposes the four tables and an approved-only public view. **It has not been applied or executed.** `rows` writes the matching records for the first three tables; the fourth, `submission_receipts`, is the operator's.

## Untrusted files

Challenge files are parsed in a separate process with a small environment. Only `qelib1.inc` and `stdgates.inc` may be included: Qiskit's loader otherwise opens any named local file and quotes it in the error. Resets, classical control and operations after a measurement are refused.

## Not covered

- The Copilot and Workbench side in quantum-ide: an upload form, a route, and the Neon writer.
- Downloading from the Portal or submitting to it.
- GPU or tensor-network contraction beyond Aer MPS, and structure-aware attacks.
