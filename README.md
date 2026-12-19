# osiris-cli

**Governed CLI for AI-assisted quantum programming: LLMs propose circuits; deterministic verifiers, budget gates and approval tokens decide, measure, and record cryptographic receipts.**  
*Models propose; deterministic code decides, measures, and records.*

[![CI](https://github.com/quantum-osiris/osiris-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/quantum-osiris/osiris-cli/actions/workflows/ci.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-OSIRIS--Dual--v1.0-green.svg)](LICENSE)

`osiris-cli` is a local-first, cryptographically auditable console that sits between language models and quantum backends. It keeps AI agents from spending hardware time on invalid or unapproved circuits by enforcing pre-flight checks, shot budget caps, operator-signed approval tokens and tamper-evident SHA-256 execution receipts.

---

## Provider status (2026-12-19)

Provider work is being consolidated around IBM Quantum, PennyLane and BlueQubit. This table says what exists today; anything marked planned is not implemented.

| Provider | What exists | Evidence status |
| --- | --- | --- |
| **IBM Quantum** (Qiskit, Aer) | Read-only credential and auth checks; Aer and fake-backend analysis code with offline tests; per-experiment `experiments/*/stage_and_harvest_*.py` scripts that submit only with `--submit`. No `osiris` CLI command submits to IBM yet (planned). | Archived hardware records (job IDs and results committed in this repository and on Zenodo); local Aer simulation |
| **BlueQubit** | `GovernedBlueQubitAdapter` (`osiris_cli/providers/bluequbit_adapter.py`) behind a single-use Tier 3 approval token; reached from the CLI only through `osiris quantum bluequbit-route`, which plans a backend choice and runs nothing. | No committed BlueQubit run |
| **PennyLane** | Not implemented (planned). | None |
| Quantinuum | Legacy research modules kept for the record; not an offered or supported integration. See [docs/legacy/QUANTINUUM_TOOLING.md](docs/legacy/QUANTINUUM_TOOLING.md). | No live Nexus job from this repository |

---

## Quickstart

```bash
pip install -e .
pytest -q               # offline test suite
osiris ledger verify    # verify receipt chains offline
```

---

## Why `osiris-cli`?

Autonomous coding agents are useful at proposing quantum circuits and QEC routines, but unreliable at self-verifying them. `osiris-cli` separates **proposal** from **execution**:

1. **Deterministic pre-flight**: model-generated circuits are parsed, resource-checked and simulated locally before any paid call is allowed. Today's `osiris verify` pre-flight is the legacy Quantinuum-targeted path; an IBM / Aer pre-flight is planned.
2. **Hard budget and tiered approval gates**: per-job shot caps (`OSIRIS_MAX_SHOTS`) and operator-signed Tier 3 approval tokens bound to the exact circuit hash, target and shot count, so neither a human typo nor an AI loop can submit an unapproved or mutated hardware job.
3. **Cryptographic evidence ledger**: runs write `exec-canon-1` SHA-256 hash-chained receipts (`SIMULATED`, `PREVIEW_COMPLETE`, or `HARDWARE_ATTESTED`) with the circuit hash and raw integer shot counts, verifiable offline with `osiris ledger verify`.

---

## Verify Receipt Chains Offline
```bash
osiris ledger verify
```

---

## Governance & Execution Tiers

| Tier | Targets | Approval Required | Disposition Label |
| --- | --- | --- | --- |
| **Tier 1 (Free / Local)** | Local statevector and Aer simulation | None | `SIMULATED` |
| **Tier 2 (Cloud simulation)** | BlueQubit simulators (adapter exists; no committed run) | Shot budget cap | `SIMULATED` |
| **Tier 3 (Live QPU)** | IBM Quantum (per-experiment scripts today; CLI submission planned) | Signed approval token + shot cap | `HARDWARE_ATTESTED` |

> **Strict Integrity Guarantee**: Simulated, syntax-checker, and pre-flight dry-run executions never emit `hardware: true` or `HARDWARE_ATTESTED`.

---

## Repository Structure

```text
osiris-cli/
├── osiris_cli/
│   ├── osiris_repl.py         # Universal CLI & interactive console entrypoint
│   ├── quantum_readiness.py   # Coherence budget & Kraus noise-sensitivity readiness gate
│   ├── exec_kernel.py         # Single governed execution kernel & exec-canon-1 hash chain
│   └── providers/             # Provider adapters (BlueQubit, local models; legacy modules listed in docs/legacy/)
├── experiments/               # Preregistered IBM Quantum experiments, staging/harvest scripts and archived results
├── tests/                     # Deterministic offline pytest suite (Python 3.9–3.12)
├── POLICY.md                  # Execution governance, Tier 1–3 controls & integrity policy
└── pyproject.toml
```

---

## Configuration

Configure governance limits and optional provider credentials via environment variables:

```bash
export OSIRIS_MAX_SHOTS=10000                 # Hard per-job shot ceiling
export OSIRIS_TIER3_HMAC_SECRET="..."         # Optional HMAC secret (defaults to local Ed25519 keypair)
export NEON_DATABASE_URL="postgresql://..."   # Optional supplementary Neon Postgres telemetry mirror (db_ledger.py)
```

### Self-Hosting Telemetry & Agent Branching with Neon (Lakebase Postgres)

For developers self-hosting `osiris-cli`, we recommend [Neon](https://neon.tech) (Lakebase Postgres) as an optional cloud Postgres mirror alongside local flat-file ledgers:

- **Zero-Native-Build Mirroring (`db_ledger.py`):** `db_ledger.py` mirrors provenance-tagged telemetry lines into `osiris_telemetry` when `NEON_DATABASE_URL` is set using pure-Python `pg8000` (avoiding `libpq`/`pg_config` native build failures on ARM64 Termux and WSL2), while local `~/.osiris/telemetry/` flat-file ledgers remain the offline source of truth.
- **Branch-per-Agent / Experiment Isolation:** Use Neon's copy-on-write branching to isolate Postgres state across agent runs and test sandboxes without writing `.env` secrets into the git working tree:

```bash
neon checkout agent-sandbox --create --no-env-pull
neon-env run -- python3 db_ledger.py
```

---

## Testing

```bash
pytest -q
```

All tests execute deterministically offline with zero external network calls required.

---

## License

OSIRIS Source-Available Dual License v1.0 — see [LICENSE](LICENSE) and [CITATION.cff](CITATION.cff).
