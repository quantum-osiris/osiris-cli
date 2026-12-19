# Legacy research tooling: Quantinuum-targeted modules

**Status (2026-12-19):** kept for the research record only. These modules are not an offered service, not a reviewed or endorsed integration, and not a partnership. osiris-cli and Agile Defense Systems LLC are not affiliated with or endorsed by Quantinuum. Quantinuum, Nexus, TKET, Guppy, Helios and System Model H2 are trademarks or service marks of Quantinuum.

Provider work in osiris-cli is being consolidated around IBM Quantum, PennyLane and BlueQubit (see the README's provider status table). Nothing in this file has been run against a live Nexus job from this repository.

## Modules

| Module | What it does |
| --- | --- |
| `osiris_cli/quantinuum_cli.py` | Subcommands: propose, verify, bench, grant-tier3, run, ledger |
| `osiris_cli/quantinuum_gate.py` | H2-1SC gatekeeper, Tier 3 signed tokens, SHA-256 ledger |
| `osiris_cli/nexus_ledger.py` | NexusDisposition hash-chain ledger and receipt uploader |
| `osiris_cli/providers/quantinuum_nexus.py` | Older hand-written REST client (its paths are not part of the Nexus API; see `docs/quantinuum/NEXUS_SDK_QUICKSTART.md`) |
| `osiris_cli/providers/nexus_sdk.py` | `osiris nexus` wrapper around the official `qnexus` SDK (optional extra `nexus`) |
| `osiris_cli/providers/tket_wrapper.py` | TKET / OpenQASM 2.0 lowering |
| `osiris_cli/providers/quantinuum.py` | H2 / Helios specs, HQC model, all-to-all vs heavy-hex router |
| `osiris_cli/providers/local_qccd.py` | Local OpenQASM / Guppy parser and trajectory emulator |
| `examples/quantinuum/` | QEC and mid-circuit feed-forward example circuits |

Optional extras in `pyproject.toml`: `quantinuum` (pytket), `nexus` (qnexus 0.51.4), `guppy` (guppylang, selene-sim). None is a base dependency.

Environment variables used only by these modules: `QUANTINUUM_NEXUS_TOKEN`, `OSIRIS_MAX_HQC`, `OSIRIS_ALLOW_LIVE_NEXUS_SUBMIT`.

## Former README walkthrough (moved here unchanged)

### 2. Propose & Verify a Quantinuum QEC Circuit
```bash
# 1. Generate a candidate circuit with mid-circuit measurement, reset & feedforward
osiris propose "3-qubit bit-flip QEC with mid-circuit syndrome reset" \
  --target quantinuum \
  --out examples/quantinuum/bitflip_qec.qasm

# 2. Run deterministic pre-flight (H2-1SC static check + local QCCD trajectory emulation)
osiris verify examples/quantinuum/bitflip_qec.qasm \
  --target H2-1SC \
  --emulate qccd \
  --shots 1024 \
  --record-ledger
```

### 3. Benchmark All-to-All QCCD vs. Heavy-Hex Routing
```bash
osiris bench examples/quantinuum/steane_7q_x_syndrome.qasm \
  --compare quantinuum_h2_1,quantinuum_helios,ibm_fez \
  --format markdown
```

### 4. Submit to Live Hardware (Tier 3 Governed)
```bash
# Mint an operator-signed approval token bound to exact circuit SHA-256, target, shots & HQC cap
export OSIRIS_TIER3_TOKEN="$(osiris grant-tier3 examples/quantinuum/bitflip_qec.qasm --target H2-1 --shots 500 --budget-hqc 25 --quiet)"

# Fails closed unless H2-1SC passes, HQC estimate <= budget, and approval token verifies
osiris run examples/quantinuum/bitflip_qec.qasm \
  --target H2-1 \
  --shots 500 \
  --budget-hqc 25 \
  --approval-token "$OSIRIS_TIER3_TOKEN"
```


## Former tier table

| Tier | Targets | Approval Required | Disposition Label |
| --- | --- | --- | --- |
| **Tier 1 (Free / Local)** | Local Statevector, `H2-1SC` / `H2-2SC` / `Helios-SC` Syntax Checkers | None | `SIMULATED` |
| **Tier 2 (Emulation)** | Local QCCD Trajectory Simulator, `H2-1E` / `H2-2E` / `Helios-E` | Shot & HQC Budget Cap | `SIMULATED` |
| **Tier 3 (Live QPU)** | Quantinuum `H2-1`, `H2-2`, `Helios` (via Nexus), IBM Quantum | Signed Approval Token + HQC Cap | `HARDWARE_ATTESTED` |

> **Strict Integrity Guarantee**: Simulated, syntax-checker, and pre-flight dry-run executions never emit `hardware: true` or `HARDWARE_ATTESTED`.

---
