"""REPL access to capabilities OSIRIS already has (S118 P1).

Each command adapts one existing implementation and keeps no state of its own:

| command | existing implementation |
|---|---|
| /tasks, /resume, /reconcile | `work_packages.WorkPackageRegistry` (task envelopes under `$OSIRIS_HOME/tasks`) and `task_context.TaskLedger` (`tasks/task_runs.jsonl`) |
| /research show, /research verify | `research_lifecycle.ResearchLifecycle` |
| /compile, /compile tket, lcid, pcid | dnalang-core (`parse`, `check`, `lower`, `compute_and_verify_lcid`, `lower_and_verify_pcid`) and `providers.dnalang_tket.compile_canonical` |
| /nexus verify | `quantinuum_gate.verify_all_quantum_ledgers` |
| /agents | `models_cli.COUNCIL_AGENTS`, the registry's `agent` field and `research_ops.ResourceLeaseManager` |
| /doctor | `probes`, `policy_router.discover` (local only), the ledgers' own verifiers, `protege.load_ledger` |

Nothing here runs a model, submits a job or contacts a remote service. `/resume` and `/reconcile` write only what
`WorkPackageRegistry.reconcile` writes: dead `STARTED` operations become `INTERRUPTED`, and a fresh git
observation is recorded. Nothing is re-run.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

FINAL_STATUSES = ("INTEGRATED", "SUPERSEDED")
PathArg = Optional[str]


# ---------------------------------------------------------------- shared helpers


def _state_root(osiris_home: PathArg) -> Path:
    from osiris_cli import artifact_ingest
    return artifact_ingest.resolve_state_root(osiris_home)


def _registry(osiris_home: PathArg):
    from osiris_cli.research_ops import TaskCoordinator
    from osiris_cli.work_packages import WorkPackageRegistry
    return WorkPackageRegistry(TaskCoordinator(osiris_home=osiris_home))


def _envelopes(reg) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Every task envelope that verifies, and the ids of those that do not (one bad file hides nothing else)."""
    tasks_dir = reg.coord.tasks_dir
    if not tasks_dir.is_dir():
        return [], []
    good, bad = [], []
    for p in sorted(tasks_dir.glob("*.json")):
        if p.name.startswith("."):
            continue
        try:
            good.append(reg.coord.load_task(p.stem))
        except Exception as exc:  # noqa: BLE001 - reported, never skipped silently
            bad.append(f"{p.stem} ({type(exc).__name__})")
    return good, bad


def _task_runs_path(osiris_home: PathArg) -> Path:
    return _state_root(osiris_home) / "tasks" / "task_runs.jsonl"


def _short(value: Any, n: int = 10) -> str:
    return str(value)[:n] if value else "-"


def _pr_label(pr: Any) -> str:
    if not pr:
        return "-"
    tail = str(pr).rstrip("/").rsplit("/", 1)[-1]
    return f"#{tail}" if tail.isdigit() else str(pr)


def _last_op(wp: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    ops = wp.get("operations") or []
    return ops[-1] if ops else None


def _op_line(op: Mapping[str, Any]) -> str:
    counts = op.get("pytest") or {}
    tally = ", ".join(f"{v} {k}" for k, v in counts.items()) if counts else ""
    exit_code = op.get("exit_code")
    return (f"{op.get('name')}: {op.get('status')}"
            + (f" exit {exit_code}" if exit_code is not None else "")
            + (f" ({tally})" if tally else ""))


def _dead_started(wp: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    from osiris_cli.research_ops import _pid_alive
    return [op for op in wp.get("operations") or []
            if op.get("status") == "STARTED" and not _pid_alive(int(op.get("pid", 0) or 0))]


def _task_runs_summary(osiris_home: PathArg) -> str:
    from osiris_cli import task_context
    path = _task_runs_path(osiris_home)
    if not path.exists():
        return f"Task runs ({path}): none recorded"
    ledger = task_context.TaskLedger(str(path))
    try:
        v = ledger.verify()
        open_runs = ledger.open_runs()
    except Exception as exc:  # noqa: BLE001
        return f"Task runs ({path}): UNREADABLE ({type(exc).__name__}: {exc})"
    chain = ("chain intact" if v.get("intact") else
             f"CHAIN BROKEN ({v.get('status')}): {v.get('error') or 'entry ' + str(v.get('broken_at'))}")
    return (f"Task runs ({path}): {v.get('entries', '?')} entries, {chain}, "
            f"{len(open_runs)} opened without a close")


# ---------------------------------------------------------------- /tasks


def tasks(args: str = "", *, osiris_home: PathArg = None) -> str:
    words = args.split()
    reg = _registry(osiris_home)
    if words and words[0] != "all":
        return _task_card(reg, words[0])
    show_all = bool(words) and words[0] == "all"
    envs, bad = _envelopes(reg)
    wps = [t for t in envs if t.get("work_package")]
    active = [t for t in wps if t["work_package"].get("status") not in FINAL_STATUSES]
    shown = wps if show_all else active
    lines = [f"Work packages ({reg.coord.tasks_dir}): {len(active)} active, {len(wps) - len(active)} finished"
             + ("" if show_all else " (/tasks all lists them)")]
    for t in shown:
        wp = t["work_package"]
        lines.append(f"  {t['id']:<22} {wp.get('status', '-'):<22} {_pr_label(wp.get('pr')):<6} "
                     f"head {_short(wp.get('head_sha'))}")
        if wp.get("next_step") and wp.get("status") not in FINAL_STATUSES:
            lines.append(f"      next: {wp['next_step']}")
        last = _last_op(wp)
        if last:
            lines.append(f"      last: {_op_line(last)}")
    if not shown:
        lines.append("  (none)")
    for b in bad:
        lines.append(f"  UNVERIFIABLE envelope: {b}")
    lines.append(_task_runs_summary(osiris_home))
    lines.append("/tasks <id> shows one package; /resume shows what can be picked up.")
    return "\n".join(lines)


def _task_card(reg, task_id: str, header: str = "") -> str:
    try:
        task = reg.get(task_id)
    except FileNotFoundError:
        return f"No task envelope {task_id!r}. /tasks lists them."
    except Exception as exc:  # noqa: BLE001
        return f"Task {task_id!r} could not be verified ({type(exc).__name__}: {exc}); nothing was read from it."
    wp = task.get("work_package") or {}
    if not wp:
        return f"{task_id}: envelope status {task.get('status')}; it has no work_package block."
    lines = [header] if header else []
    lines += [
        f"{task_id}  {wp.get('status')}  (envelope {task.get('status')})",
        f"  repository {wp.get('repository') or '-'}  branch {wp.get('branch') or '-'}  agent {wp.get('agent') or '-'}",
        f"  base {_short(wp.get('base_sha'))}  head {_short(wp.get('head_sha'))}  pr {_pr_label(wp.get('pr'))}",
        f"  worktree {wp.get('worktree') or '-'}",
        f"  next: {wp.get('next_step') or '-'}",
    ]
    for label, key in (("blocker", "blockers"), ("needs authorization", "authorization_required")):
        for item in wp.get(key) or []:
            lines.append(f"  {label}: {item}")
    steps = wp.get("completed_steps") or []
    if steps:
        lines.append(f"  done ({len(steps)} steps; last 3):")
        lines += [f"    - {s}" for s in steps[-3:]]
    ops = wp.get("operations") or []
    if ops:
        lines.append(f"  operations ({len(ops)}; last 5):")
        lines += [f"    {op.get('started_utc', '?')}  {_op_line(op)}" for op in ops[-5:]]
    obs = (wp.get("observations") or [])[-1:] or None
    if obs and not obs[0].get("worktree_exists"):
        lines.append("  git: the recorded worktree was not found at the last reconcile")
    elif obs:
        o = obs[0]
        lines.append(f"  git at {o.get('observed_utc', '?')}: head {_short(o.get('head_sha'))} in "
                     f"{o.get('main_ref', 'main')}: {o.get('head_in_main')}, {o.get('dirty_count', 0)} uncommitted paths")
    return "\n".join(lines)


# ---------------------------------------------------------------- /resume and /reconcile


def resume(args: str = "", *, osiris_home: PathArg = None) -> str:
    words = args.split()
    reg = _registry(osiris_home)
    if words:
        task_id = words[0]
        try:
            reg.reconcile(task_id)
        except FileNotFoundError:
            return f"No task envelope {task_id!r}. /resume lists what can be picked up."
        except Exception as exc:  # noqa: BLE001
            return f"{task_id}: reconcile refused ({type(exc).__name__}: {exc}); nothing was changed."
        card = _task_card(reg, task_id, header="Reconciled just now (git re-read, dead operations marked INTERRUPTED).")
        wp = reg.get(task_id).get("work_package") or {}
        interrupted = [op for op in wp.get("operations") or [] if op.get("status") == "INTERRUPTED"]
        tail = []
        if interrupted:
            from osiris_cli.work_packages import MAX_ATTEMPTS
            op = interrupted[-1]
            used = sum(1 for o in wp.get("operations") or [] if o.get("name") == op.get("name"))
            tail = ["  last interrupted operation, as recorded:",
                    f"    cwd  {op.get('cwd')}",
                    f"    argv {' '.join(str(a) for a in op.get('argv') or [])}",
                    f"    acceptance: {op.get('acceptance') or '-'}   attempts used {used} of {MAX_ATTEMPTS}",
                    "  resume it (re-runs that argv under its recorded lease, bounded):",
                    f"    python -m osiris_cli.work_packages resume {task_id} --op {op.get('name')}"]
        return "\n".join([card, *tail, "Nothing was re-run."])
    envs, bad = _envelopes(reg)
    by_id = {t["id"]: t for t in envs}
    try:
        rows = reg.runnable()
    except Exception as exc:  # noqa: BLE001 - an unverifiable envelope must not hide the rest
        rows = [{"id": t["id"], "runnable": False, "reasons": [f"schedule unavailable ({type(exc).__name__})"],
                 "claimed_by": None} for t in envs
                if t.get("work_package") and t["work_package"].get("status") not in FINAL_STATUSES]
    lines = ["What can be picked up (dependencies first):"]
    found = False
    for row in rows:
        t = by_id.get(row["id"])
        if t is None:
            continue
        wp = t.get("work_package") or {}
        found = True
        dead = _dead_started(wp)
        state = "RUNNABLE" if row["runnable"] else "waiting: " + "; ".join(row["reasons"])
        who = f" [claimed by {row['claimed_by']}]" if row.get("claimed_by") else ""
        lines.append(f"  {t['id']:<22} {state}{who}")
        lines.append(f"      next: {wp.get('next_step') or '-'}")
        for op in dead:
            lines.append(f"      {op.get('name')} was STARTED by pid {op.get('pid')}, which is gone "
                         f"(/resume {t['id']} marks it INTERRUPTED)")
        for item in wp.get("authorization_required") or []:
            lines.append(f"      waits on authorization: {item}")
    if not found:
        lines.append("  no active work packages")
    for b in bad:
        lines.append(f"  UNVERIFIABLE envelope: {b}")
    lines.append(_task_runs_summary(osiris_home))
    lines.append("/resume <id> reconciles one package with git and shows where to pick it up.")
    return "\n".join(lines)


def reconcile(args: str = "", *, osiris_home: PathArg = None) -> str:
    words = args.split()
    reg = _registry(osiris_home)
    if words:
        ids = [words[0]]
    else:
        envs, _bad = _envelopes(reg)
        ids = [t["id"] for t in envs
               if t.get("work_package") and t["work_package"].get("status") not in FINAL_STATUSES]
    if not ids:
        return "No active work packages to reconcile."
    lines = ["Reconciled with git (no fetch: run git fetch first for fresh remote state):"]
    for task_id in ids:
        try:
            task = reg.reconcile(task_id)
        except FileNotFoundError:
            lines.append(f"  {task_id}: no such task envelope")
            continue
        except Exception as exc:  # noqa: BLE001
            lines.append(f"  {task_id}: refused ({type(exc).__name__}: {exc})")
            continue
        wp = task.get("work_package") or {}
        obs = (wp.get("observations") or [{}])[-1] if wp.get("worktree") else {}
        where = ("no worktree recorded" if not wp.get("worktree") else
                 "worktree absent" if not obs.get("worktree_exists") else
                 f"head {_short(obs.get('head_sha'))} in {obs.get('main_ref')}: {obs.get('head_in_main')}, "
                 f"{obs.get('dirty_count', 0)} uncommitted")
        interrupted = sum(1 for op in wp.get("operations") or [] if op.get("status") == "INTERRUPTED")
        lines.append(f"  {task_id:<22} {wp.get('status', '-'):<22} {where}"
                     + (f"; {interrupted} interrupted operations" if interrupted else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------- /research show | verify


def research(args: str = "", *, osiris_home: PathArg = None) -> str:
    from osiris_cli.research_lifecycle import ResearchLifecycle
    words = args.split()
    action = words[0].lower() if words else ""
    item = words[1] if len(words) > 1 else None
    lc = ResearchLifecycle(osiris_home=osiris_home)
    if action == "verify" and not item:
        return "Usage: /research verify <item_id>   (/research show lists items)"
    if action == "show" and not item:
        envs, bad = _envelopes(_registry(osiris_home))
        items = [t for t in envs if t.get("research_lifecycle")]
        lines = [f"Research lifecycle items: {len(items)}"]
        for t in items:
            rl = t["research_lifecycle"]
            lines.append(f"  {t['id']:<28} {rl.get('state', '-'):<22} target {rl.get('execution_target', '-')}")
        lines += [f"  UNVERIFIABLE envelope: {b}" for b in bad]
        lines.append("/research show <id> | /research verify <id>")
        return "\n".join(lines)
    try:
        if action == "show":
            rl = lc.load(item)["research_lifecycle"]
            lines = [f"{item}: state {rl.get('state')}  target {rl.get('execution_target')}  "
                     f"policy {rl.get('policy_version')}"]
            for key in sorted(rl):
                if key in ("state", "execution_target", "policy_version", "schema"):
                    continue
                val = rl[key]
                shown = (f"{len(val)} entries" if isinstance(val, (list, dict))
                         else str(val) if len(str(val)) <= 72 else str(val)[:69] + "...")
                lines.append(f"  {key}: {shown}")
            lines.append(f"Full record: python -m osiris_cli.research_lifecycle show {item}")
            return "\n".join(lines)
        res = lc.verify_item(item)
    except FileNotFoundError:
        return f"No research item {item!r}. /research show lists them."
    except Exception as exc:  # noqa: BLE001
        return f"{item}: {type(exc).__name__}: {exc}"
    verdict = "VERIFIED" if res.get("ok") else "FAILED"
    lines = [f"{item}: {verdict}  state {res.get('state')}  transitions {res.get('transitions')}  "
             f"receipts checked {res.get('receipts_checked')}"]
    for p in res.get("problems") or []:
        lines.append(f"  problem: {p}")
    for key in ("authenticity", "authority_assurance", "evidence_assurance"):
        if res.get(key):
            lines.append(f"  {key}: {json.dumps(res[key], sort_keys=True)}")
    lines.append("A verified chain shows integrity. Authenticity is only what the signatures above establish.")
    return "\n".join(lines)


# ---------------------------------------------------------------- /compile

COMPILE_USAGE = ("Usage: /compile <file.dna>                  canonical parse, check, lower; LCID\n"
                 "       /compile tket <file.dna> [target]   TKET receipt (default target H2-1)\n"
                 "       /compile lcid <file.dna> [lcid]     LCID and DD parity; optional expected LCID\n"
                 "       /compile pcid <file.dna> [backend]  OpenQASM 3 + PCID (default aer_simulator)\n"
                 "Paths are relative to the current repository. Compilation only: nothing is submitted.")
MAX_SOURCE_BYTES = 1_000_000


def _read_source(raw: str, root: Optional[str] = None) -> Tuple[str, str]:
    """(confined real path, text) for a repository-relative .dna file, or ValueError."""
    from osiris_cli import code_workspace
    root = root or os.getcwd()
    try:
        path = code_workspace.confine(root, raw)
    except code_workspace.WorkspaceError as exc:
        raise ValueError(str(exc)) from None
    if not path.endswith(".dna"):
        raise ValueError(f"'{raw}' is not a .dna file")
    if not os.path.isfile(path):
        raise ValueError(f"'{raw}' does not exist under {os.path.realpath(root)}")
    if os.path.getsize(path) > MAX_SOURCE_BYTES:
        raise ValueError(f"'{raw}' is larger than {MAX_SOURCE_BYTES} bytes")
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        return path, data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"'{raw}' is not UTF-8") from None


def _toolchain() -> List[str]:
    import importlib.metadata as md
    out = []
    try:
        import dnalang
        missing = [n for n in ("parse", "check", "lower", "compute_and_verify_lcid", "lower_and_verify_pcid")
                   if not hasattr(dnalang, n)]
        out.append(f"dnalang (canonical compiler) {getattr(dnalang, '__version__', '?')}"
                   + (f": lacks {', '.join(missing)}" if missing else ""))
    except ImportError:
        out.append("dnalang (canonical compiler): NOT INSTALLED")
    for dist in ("pytket", "rfc8785"):
        try:
            out.append(f"{dist} {md.version(dist)}")
        except md.PackageNotFoundError:
            out.append(f"{dist}: NOT INSTALLED")
    return out


def _organism(source: str):
    from osiris_cli.providers import dnalang_tket
    return dnalang_tket.canonical_circuit(source)          # (organism, IR circuit, LCID); refuses invalid input


def compile_command(args: str = "", *, root: Optional[str] = None) -> str:
    words = args.split()
    if not words:
        return "Toolchain:\n  " + "\n  ".join(_toolchain()) + "\n" + COMPILE_USAGE
    mode = words[0].lower() if words[0].lower() in ("tket", "lcid", "pcid") else "canonical"
    rest = words[1:] if mode != "canonical" else words
    if not rest:
        return COMPILE_USAGE
    try:
        path, source = _read_source(rest[0], root)
    except ValueError as exc:
        return f"Refused: {exc}"
    from osiris_cli.providers import dnalang_tket
    try:
        if mode == "tket":
            target = rest[1] if len(rest) > 1 else "H2-1"
            rec = dnalang_tket.compile_canonical(source, target=target).receipt
            parity = rec.get("parity") or {}
            lines = [f"TKET {'OK' if rec.get('ok') else 'NOT OK'}  {rec['execution_tier']}  target {rec['target']}",
                     f"  source sha256 {rec['source_sha256'][:16]}  LCID {rec['lcid'][:16]}",
                     f"  native gate check {rec['tket']['native_gate_check']}  qubit indexing {rec['qubit_indexing']}"
                     f"  measurement map preserved {rec['measurement_map_preserved']}",
                     f"  unitary parity {parity.get('status')}  QASM3 round trip {rec['qasm3']['roundtrip']}",
                     f"  compiled: {rec['compiled']['two_qubit_gates']} two-qubit gates  "
                     f"{json.dumps(rec['compiled']['op_counts'], sort_keys=True)}",
                     f"  pytket {rec['tket']['pytket_version']}  optimisation level {rec['tket']['optimisation_level']}",
                     f"  QASM2 sha256 {rec['compiled']['qasm2_sha256'][:16]}"]
            return "\n".join(lines)
        org, circ, lcid = _organism(source)
        if mode == "canonical":
            ops: Dict[str, int] = {}
            for o in circ.ops:
                ops[o.name] = ops.get(o.name, 0) + 1
            return "\n".join([f"Canonical DNA-Lang OK: {os.path.relpath(path, root or os.getcwd())}",
                              f"  {circ.n_qubits} qubits, {circ.n_cbits} classical bits, "
                              f"ops {json.dumps(dict(sorted(ops.items())))}",
                              f"  LCID {lcid}",
                              "  /compile tket|lcid|pcid for a target-specific receipt."])
        import dnalang
        if mode == "lcid":
            expected = rest[1] if len(rest) > 1 else None
            r = dnalang.compute_and_verify_lcid(org, expected_lcid=expected, source_bytes=source.encode("utf-8"))
            lines = [f"LCID {'VERIFIED' if r.verified else 'NOT VERIFIED'}: {r.reason}",
                     f"  lcid {r.lcid}",
                     f"  schema {r.lcid_schema}  canonicalizer {r.canonicalizer}  {r.canonical_bytes_len} bytes",
                     f"  DD parity ({r.dd_policy}): {r.dd_ok}" + (f"  violations: {', '.join(r.dd_violations)}"
                                                                  if r.dd_violations else ""),
                     "  authority granted: no (an LCID is identity evidence, never execution authority)"]
            return "\n".join(lines)
        backend = rest[1] if len(rest) > 1 else "aer_simulator"
        _qasm, r = dnalang.lower_and_verify_pcid(org, backend_name=backend)
        return "\n".join([f"PCID {'VERIFIED' if r.verified else 'NOT VERIFIED'}: {r.reason}",
                          f"  pcid {r.pcid}",
                          f"  lcid {r.lcid}",
                          f"  backend {r.backend_name}  provenance {r.provenance_tier}",
                          f"  QASM3 sha256 {r.qasm3_sha256[:16]}  IR sha256 {r.circuit_ir_sha256[:16]}",
                          "  compilation evidence only: no job was submitted and no authority was granted"])
    except dnalang_tket.CanonicalToolchainUnavailable as exc:
        return f"Unavailable: {exc}"
    except (dnalang_tket.CanonicalDnaLangError, dnalang_tket.UnsupportedForTket) as exc:
        return f"Refused by the canonical compiler: {exc}"
    except Exception as exc:  # noqa: BLE001 - LCID/PCID verification errors fail closed with their reason
        return f"Refused: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- /nexus verify


def nexus(args: str = "", *, osiris_home: PathArg = None) -> str:
    words = args.split()
    if words and words[0].lower() != "verify":
        return f"Unknown /nexus subcommand {words[0]!r}. Usage: /nexus verify"
    from osiris_cli.quantinuum_gate import verify_all_quantum_ledgers
    report = verify_all_quantum_ledgers(osiris_home)
    lines = []
    ok = True
    for key, label in (("nexus_receipts", "Nexus receipts"), ("nexus_dispositions", "Nexus dispositions")):
        r = report["ledgers"][key]
        ok = ok and bool(r.get("valid"))
        state = ("absent (nothing recorded)" if not r.get("exists") else
                 f"{r.get('entries')} entries, {'chain valid' if r.get('valid') else 'CHAIN INVALID'}")
        lines.append(f"  {label}: {state}  ({r.get('path')})")
        lines += [f"    error: {e}" for e in (r.get("errors") or [])[:3]]
    head = f"Nexus ledgers: {'VALID' if ok else 'INVALID'}"
    return "\n".join([head, *lines, "Hash chains show integrity, not that a provider ran anything."])


# ---------------------------------------------------------------- /agents


def agents(args: str = "", *, osiris_home: PathArg = None) -> str:
    from osiris_cli.models_cli import COUNCIL_AGENTS
    from osiris_cli.research_ops import ResourceLeaseManager
    lines = [f"Council roles ({len(COUNCIL_AGENTS)}): routing policies, not running workers."]
    for a in COUNCIL_AGENTS:
        lines.append(f"  {a['id']:<29} {a['policy']}")
    from osiris_cli.work_packages import _claim_live
    envs, _bad = _envelopes(_registry(osiris_home))
    accepted: Dict[str, List[str]] = {}
    proposed: Dict[str, List[str]] = {}
    for t in envs:
        wp = t.get("work_package") or {}
        if not wp or wp.get("status") in FINAL_STATUSES:
            continue
        held = wp.get("claim")
        if held and _claim_live(held):
            accepted.setdefault(held["agent"], []).append(f"{t['id']} ({wp.get('status')}, pid {held.get('pid')})")
        else:
            proposed.setdefault(wp.get("agent") or "unassigned", []).append(f"{t['id']} ({wp.get('status')})")
    for title, group in (("Accepted by a live worker (claim):", accepted),
                         ("Proposed only (no live claim):", proposed)):
        lines.append(title)
        for who, ids in sorted(group.items()):
            lines.append(f"  {who} ({len(ids)}):")
            lines += [f"    {i}" for i in ids]
        if not group:
            lines.append("  none")
    leases = ResourceLeaseManager(osiris_home=osiris_home)._load_active_unlocked(time.time())
    lines.append("Live resource leases:")
    lines += [f"  {lz.get('workload')}: {lz.get('holder')} (pid {lz.get('pid')})" for lz in leases] or ["  none"]
    return "\n".join(lines)


# ---------------------------------------------------------------- /doctor


def doctor(args: str = "", *, osiris_home: PathArg = None, workspace: Optional[str] = None,
           gate: Optional[Callable[[], Tuple[bool, str]]] = None) -> str:
    """One local health report. Cloud providers and credential files are not touched."""
    from osiris_cli import probes
    problems: List[str] = []
    lines = ["OSIRIS doctor (this machine only; nothing leaves it)"]

    sysr = probes.probe_system(workspace_root=workspace, osiris_home=osiris_home)
    lines += ["  " + ln for ln in sysr.summary.splitlines()[:4]]

    from osiris_cli.providers import policy_router as pr
    disc = pr.discover(env={**os.environ, "OSIRIS_NO_CLOUD": "1"}, timeout=2.0)
    ol = disc.providers.get("ollama", {})
    lines.append(f"  Ollama {ol.get('endpoint', '')}: {ol.get('status')}"
                 + (f", {ol.get('models')} models" if ol.get("status") == "healthy" else ""))
    if ol.get("status") != "healthy":
        problems.append("Ollama unavailable")

    led = probes.probe_ledger(osiris_home)                 # exchanges, genome, retrieval chains; orphan runs
    lines += ["  " + ln for ln in led.summary.splitlines() if not ln.startswith("osiris_home:")]
    if led.exit_code != 0:
        problems.append("OSIRIS ledgers (see above)")

    runs = _task_runs_summary(osiris_home)
    lines.append("  " + runs)
    if "BROKEN" in runs or "UNREADABLE" in runs:
        problems.append("task-run ledger")

    from osiris_cli.quantinuum_gate import verify_all_quantum_ledgers
    q = verify_all_quantum_ledgers(osiris_home)
    bad_q = [k for k, v in q["ledgers"].items() if not v.get("valid")]
    lines.append(f"  quantum ledgers: {'valid' if not bad_q else 'INVALID: ' + ', '.join(bad_q)} "
                 f"({', '.join(k for k, v in q['ledgers'].items() if v.get('exists')) or 'none recorded'})")
    if bad_q:
        problems.append("quantum ledgers")

    try:
        import protege
        entries, problem = protege.load_ledger(protege.BENCH_DIR)
        if problem and not entries and "does not exist" in problem:
            lines.append("  bench ledger: none recorded")
        else:
            lines.append(f"  bench ledger: {len(entries)} entries" + (f", PROBLEM: {problem}" if problem else ""))
            if problem:
                problems.append("bench ledger")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"  bench ledger: not checked ({type(exc).__name__})")

    envs, bad = _envelopes(_registry(osiris_home))
    wps = [t["work_package"] for t in envs if t.get("work_package")]
    by: Dict[str, int] = {}
    for wp in wps:
        by[wp.get("status", "?")] = by.get(wp.get("status", "?"), 0) + 1
    dead = sum(len(_dead_started(wp)) for wp in wps)
    lines.append(f"  work registry: {json.dumps(dict(sorted(by.items())))}"
                 + (f", {dead} STARTED operations whose process is gone (/reconcile)" if dead else ""))
    if bad:
        problems.append(f"{len(bad)} unverifiable task envelopes")

    if gate is not None:
        try:
            is_open, note = gate()
            lines.append(f"  speaking gate (SYS-026): {note}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"  speaking gate (SYS-026): not read ({type(exc).__name__})")

    try:
        from osiris_cli import edge_ipc_client
        status_fn = getattr(edge_ipc_client, "node_alpha_status", None)
        line_fn = getattr(edge_ipc_client, "node_alpha_line", None)
        if status_fn and line_fn:
            lines.append("  " + line_fn(status_fn(probe=False)) + " (not probed here; /status probes)")
        else:
            lines.append("  Node Alpha: UNAVAILABLE (no verified transport in this build)")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"  Node Alpha: UNAVAILABLE (status not read: {type(exc).__name__})")

    lines.append("  cloud providers and credentials: not checked here (osiris providers list, osiris env audit)")
    lines.append(f"Doctor: {len(problems)} problems" + (f": {'; '.join(problems)}" if problems else ""))
    return "\n".join(lines)
