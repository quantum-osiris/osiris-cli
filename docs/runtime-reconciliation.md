# Runtime Namespace Reconciliation — Preregistration & Compatibility Note (ACT-04)

- **Status:** STAGED PROPOSAL (`GATE-RT-03`, uncommitted)
- **Canonical Namespace:** `osiris_cli.runtime`
- **Compatibility Namespace:** `osiris.runtime` (retained during Phase A fold; shim removal deferred to a separate future change per ACT-04 Rule 4)
- **Baseline Commit:** `5b20b122f16a5b6c25b8860d1f1378b3cef9afe8`

## 1. Import-Order & PEP 420 Probe Findings (VERIFIED)

1. Both `osiris_cli` and `osiris` contain explicit `__init__.py` files (`PEP 420` implicit namespace packages are **not** used), preventing accidental directory shadowing across unrelated working directories.
2. Fresh interpreter probes from `/home/osiris/src/quantum-osiris/osiris-cli`, `/tmp` (unrelated `cwd`), and `/home/osiris/src/quantum-osiris/quantum-ide` resolve `osiris_cli.runtime` and `osiris.runtime` deterministically to the active editable checkout.

## 2. Life-Support Contracts Preserved Untouched

| Surface | Canonical Owner | Contract Invariant |
| :--- | :--- | :--- |
| `task_context` kinds & risk tiers | `osiris_cli/task_context.py` | `LOW`, `MEDIUM`, `HIGH`, `CRITICAL`; intake/open/close lifecycle untouched |
| Task & evidence ledgers | `$OSIRIS_HOME/tasks/task_runs.jsonl` & `genome_ledger.py` | Append-only SHA-256 hash-chained RFC 8785 JSONL |
| Session history | `osiris_cli.runtime.FileHistoryProvider` | Append-only integrity-checked session turns |
| Governance gates | `SYS-024` (`EvidenceFirewallMiddleware`), `SYS-025` (`ast_firewall`), `SYS-026` (`SPEAK_BPB = 2.0`) | All thresholds and fail-closed refusals untouched |

## 3. Defect Eliminated by Phase A Fold

- **Parallel SQLite Store Removed:** `osiris/runtime/persistence.py` previously opened a `sqlite3` database and serialized receipts with `json.dumps(payload, sort_keys=True)`. The Phase A fold routes `SessionStore` through append-only `rfc8785.dumps(...)` SHA-256 hash-chained JSONL while keeping `start_session`, `put_artifact`, `get_artifact`, `record`, `checkpoint`, and `close` signature-compatible.
- **Single Canonical Policy Loader:** `osiris/runtime/policy.py` `RuntimePolicy` now loads and validates `osiris.runtime-policy.v1` via `osiris_cli.runtime.load_runtime_policy()` at construction time so malformed or missing canonical policy fails closed across both namespaces.
