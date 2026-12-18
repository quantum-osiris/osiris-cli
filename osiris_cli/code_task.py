"""Headless governed coding task: model proposes, critic screens, operator approves, runner verifies.

    python -m osiris_cli.code_task --root REPO --accept "python -m pytest -q" "fix the failing test"
    python -m osiris_cli.code_task --list | --status RUN | --resume RUN | --cancel RUN
    python -m osiris_cli.code_task --export RUN --out FILE | --import-bundle FILE --root REPO

Stages, each a state in the durable run record (``osiris_cli.code_runs``) and receipted:

1. CONTEXT_READY: source snapshot (git HEAD, status digest);
2. RUNNING: the /code tool loop (reads, staged writes, commands only with ``--allow-commands``
   plus a y/N each); a model that answers with a prose diff gets one recorded RETRYING nudge;
3. critic (``osiris_cli.code_critic``): protected paths, test edits, AST firewall, optional
   second-model review. It can only block, before anything is written;
4. AWAITING_APPROVAL: each diff plus a readable action/scope summary is shown; on approval
   (y/N on stdin, or ``--approve-writes``), the local enclave signs a hybrid Ed25519 + ML-DSA-65
   grant bound to the exact root, file paths, and before/after hashes. ``apply_idempotent``
   verifies that grant against explicitly trusted operator public keys before any write;
5. VERIFYING: the runner, not the model, runs the ``--accept`` command and checks hashes.

Fail before, pass after: when ``--accept`` is given, the runner first runs it on the base tree
(after CONTEXT_READY, before the model is called) and requires it to FAIL. A command that already
passes, times out, cannot start, or is refused blocks the run before anything is proposed, since a
pass afterwards would prove nothing. That baseline is receipted (``code.agent.fail_before``),
stored on the run as ``baseline``, bound into the signed approval grant, and linked from the
verify receipt; VERIFIED needs the recorded failure on the base tree and exit 0 after the change.

Every run is issued a task context (``osiris_cli.task_context``) before the tool loop starts:
its run ID, the risk tier and cost class of the task's words, which tools the loop may use, and
its budget. The loop is stopped at any cap (STOPPED_BUDGET) and nothing it staged is applied.

Exit codes: 0 SUCCEEDED (VERIFIED); 1 FAILED, BLOCKED or CANCELLED; 2 model or daemon
unavailable; 3 no acceptance command (UNVERIFIED: nothing proves the work); 4 STOPPED_BUDGET.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import stat
import sys
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from osiris_cli import code_critic, code_workspace, session_approval, task_context
from osiris_cli.code_agent import (
    CodeAgent,
    Denied,
    append_receipt,
    edit_claims,
    run_acceptance,
    verify_applied,
)
from osiris_cli.code_runs import DEFAULT_DIR, TERMINAL, RunError, RunStore, osiris_home, source_snapshot
from osiris_cli.orchestration.lease_contract import FencingViolation, LeaseError
from osiris_cli.orchestration.lease_runtime import FencedFileWriter, LeaseStore
from osiris_cli.pqc_enclave import (
    ApprovalDeniedError,
    GrantVerificationError,
    KeySetupRequired,
    PQCEnclaveGate,
    default_enclave_dir,
    keys_present,
    load_or_onboard,
    onboarding_text,
)

DEFAULT_RECEIPTS = os.path.join(osiris_home(), "code", "receipts.jsonl")
NO_ACCEPT = "no --accept command: nothing checks this work"
FAIL_BEFORE_PASSED = (
    "acceptance command already passes on the base tree, so a pass after the change "
    "would not show that the change repaired anything"
)
NO_FAIL_BEFORE = "no recorded fail-before result for this acceptance command; a pass now would prove nothing"


def _stdin_confirm(prompt: str) -> bool:
    sys.stderr.write(prompt)
    sys.stderr.flush()
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def _err(s: str) -> None:
    print(s, file=sys.stderr)


class StaleTarget(Exception):
    pass


def _task_ledger_for_store(store: RunStore, explicit: Optional[str] = None) -> str:
    """The task ledger beside the run store: the shared one for the default store, a private one
    for any other (so a test or a second store never writes ~/.osiris/tasks)."""
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    if os.path.realpath(store.dir) == os.path.realpath(DEFAULT_DIR):
        return task_context.DEFAULT_LEDGER
    return os.path.join(store.dir, "_tasks", "task_runs.jsonl")


def _enclave_dir_for_store(store: RunStore, explicit_dir: Optional[str] = None) -> str:
    if explicit_dir:
        return os.path.abspath(os.path.expanduser(explicit_dir))
    if os.path.realpath(store.dir) == os.path.realpath(DEFAULT_DIR):
        return default_enclave_dir()
    return os.path.join(store.dir, "_enclave")


def _lease_store_for_run_store(store: RunStore) -> LeaseStore:
    if os.path.realpath(store.dir) == os.path.realpath(DEFAULT_DIR):
        return LeaseStore()
    return LeaseStore(os.path.join(store.dir, "_leases"))


def _detect_lease_substrate_and_node() -> Tuple[str, str]:
    if sys.platform.startswith("win"):
        return ("windows", "beta")
    if os.environ.get("TERMUX_VERSION") or "com.termux" in os.environ.get("PREFIX", ""):
        return ("termux", "alpha")
    return ("wsl2", "beta")


def _validate_rel_path(rel_path: Any) -> str:
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
        raise GrantVerificationError(f"invalid target path {rel_path!r}")
    norm_slash = rel_path.replace("\\", "/")
    if norm_slash.startswith("/") or (len(norm_slash) > 1 and norm_slash[1] == ":"):
        raise GrantVerificationError(f"target path {rel_path!r} must be workspace-relative")
    parts = [seg for seg in norm_slash.split("/") if seg]
    if not parts or any(seg in (".", "..") for seg in parts):
        raise GrantVerificationError(f"target path {rel_path!r} escapes or is non-canonical")
    return "/".join(parts)


def _resolve_confined_target(root: str, rel_path: Any) -> str:
    """Resolve `rel_path` strictly inside `root`, rejecting path traversal, symlinks, and directories."""
    clean_rel = _validate_rel_path(rel_path)
    real_root = os.path.realpath(root)
    cur = real_root
    parts = clean_rel.split("/")
    for idx, part in enumerate(parts):
        cur = os.path.join(cur, part)
        is_last = idx == len(parts) - 1
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise GrantVerificationError(f"target path {rel_path!r} traverses or points to a symlink; refusing write")
        if is_last:
            if stat.S_ISDIR(st.st_mode):
                raise GrantVerificationError(f"target path {rel_path!r} is a directory; refusing write")
            if not stat.S_ISREG(st.st_mode):
                raise GrantVerificationError(f"target path {rel_path!r} is not a regular file; refusing write")
        elif not stat.S_ISDIR(st.st_mode):
            raise GrantVerificationError(f"parent component of {rel_path!r} is not a directory")
    candidate = os.path.normpath(os.path.join(real_root, *parts))
    if not candidate.startswith(real_root.rstrip(os.sep) + os.sep):
        raise GrantVerificationError(f"target path {rel_path!r} resolves outside workspace root")
    return candidate


def _regular_file_sha256(path: str) -> Optional[str]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise GrantVerificationError(f"target {path!r} is a symlink or non-regular file")
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _existing_apply_receipt_hash(
    receipts_path: Optional[str], run_id: str, rel_path: str, after_sha256: Optional[str]
) -> Optional[str]:
    if not receipts_path or not os.path.isfile(receipts_path):
        return None
    try:
        with open(receipts_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row.get("kind") != "code.agent.apply_write":
                    continue
                payload = row.get("payload") or {}
                if (
                    payload.get("run_id") == run_id
                    and payload.get("path") == rel_path
                    and payload.get("after_sha256") == after_sha256
                    and isinstance(row.get("hash"), str)
                ):
                    return row["hash"]
    except (OSError, ValueError):
        return None
    return None


def _base_commit_moved(root: str, base_commit: Optional[str]) -> Optional[str]:
    """Why the workspace is no longer at the commit a proposal was made against, or None."""
    if not base_commit:
        return None
    ident = code_workspace.git_identity(root)
    now = (ident or {}).get("base_commit")
    if now == base_commit:
        return None
    return f"repository HEAD moved from {base_commit[:12]} to {(now or 'nothing')[:12]} since the proposal"


def _bytecode_files(root: str) -> set:
    """Regular ``*.pyc`` files under ``__pycache__`` directories in ``root`` (``.git`` skipped)."""
    found = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        if os.path.basename(dirpath) != "__pycache__":
            continue
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                if name.endswith(".pyc") and stat.S_ISREG(os.lstat(path).st_mode):
                    found.add(path)
            except OSError:
                continue
    return found


def _remove_new_bytecode(root: str, before: set) -> int:
    """Remove ``*.pyc`` files the baseline run created, so none can stand in for the changed source.

    CPython checks a ``.pyc`` against its source's mtime in whole seconds and its size, so a
    same-size edit applied within the same second as the baseline would otherwise run the old
    bytecode. Only files that did not exist before the baseline run are removed.
    """
    removed = 0
    for path in sorted(_bytecode_files(root) - before):
        try:
            os.unlink(path)
            removed += 1
        except OSError:
            pass
    return removed


def run_fail_before(
    root: str,
    accept: str,
    *,
    timeout: float,
    run_id: str,
    receipts_path: Optional[str],
    source: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run the acceptance command on the untouched base tree and classify the result.

    ``decision`` is FAILED (nonzero exit: the expected baseline), PASSED (exit 0: the command
    cannot show a repair) or BLOCKED (refused, could not start, or timed out: inconclusive).
    Only FAILED lets the run continue. The record is receipted when ``receipts_path`` is set.
    """
    src = source or {}
    rec: Dict[str, Any] = {
        "tool": "fail_before",
        "run_id": run_id,
        "command": accept,
        "git_head": src.get("git_head"),
        "git_status_sha256": src.get("git_status_sha256"),
        "git_dirty": src.get("git_dirty"),
    }
    reasons: List[str] = []
    bytecode_before = _bytecode_files(root)
    try:
        res = run_acceptance(root, accept, timeout)
    except Denied as exc:
        decision = "BLOCKED"
        reasons.append(f"acceptance command refused: {exc}")
    else:
        rec.update(res)
        if "start_error" in res:
            decision = "BLOCKED"
            reasons.append(f"acceptance command could not start on the base tree: {res['start_error']}")
        elif res.get("timed_out"):
            decision = "BLOCKED"
            reasons.append(
                f"acceptance command timed out on the base tree after {timeout:.0f}s; "
                "a baseline that never finishes is not a failure"
            )
        elif res.get("exit_code") == 0:
            decision = "PASSED"
            reasons.append(FAIL_BEFORE_PASSED)
        else:
            decision = "FAILED"
    rec["bytecode_removed"] = _remove_new_bytecode(root, bytecode_before)
    rec.update(decision=decision, reasons=reasons)
    if receipts_path:
        rec["receipt_hash"] = append_receipt(
            receipts_path, "code.agent.fail_before", {k: x for k, x in rec.items() if k != "output_tail"}
        )
    return rec


def fail_before_binding(baseline: Any) -> Optional[Dict[str, Any]]:
    """The part of a fail-before record that the approval grant and verify receipt carry."""
    if not isinstance(baseline, dict):
        return None
    return {
        "command": baseline.get("command"),
        "decision": baseline.get("decision"),
        "exit_code": baseline.get("exit_code"),
        "output_sha256": baseline.get("output_sha256"),
        "receipt_hash": baseline.get("receipt_hash"),
    }


def _grant_fail_before(run: Dict[str, Any], grant_schema: Any) -> Optional[Dict[str, Any]]:
    """The fail-before binding to expect when re-deriving a grant spec for ``run``."""
    if isinstance(grant_schema, dict) and "fail_before" in grant_schema:
        return fail_before_binding(run.get("baseline"))
    return None


def proposals_grant_spec(
    root: str,
    proposals: Sequence[Dict[str, Any]],
    *,
    accept: Optional[str] = None,
    fail_before: Optional[Dict[str, Any]] = None,
) -> Tuple[str, List[str], Dict[str, Any], str]:
    """Build deterministic `(payload_sha256, scope, operation_schema, summary)` for staged writes
    and (when supplied) the bound acceptance command and its fail-before result."""
    real_root = os.path.realpath(root)
    ordered = sorted(proposals, key=lambda p: str(p["rel_path"]))
    seen_paths = set()
    for p in ordered:
        rel = _validate_rel_path(p.get("rel_path"))
        if rel in seen_paths:
            raise GrantVerificationError(f"duplicate proposal path: {rel}")
        seen_paths.add(rel)
    files_spec = [
        {
            "after_sha256": p["after_sha256"],
            "before_sha256": p["before_sha256"],
            "existed_at_proposal": bool(p["existed_at_proposal"]),
            "rel_path": p["rel_path"],
        }
        for p in ordered
    ]
    schema: Dict[str, Any] = {
        "action": "code.apply_writes",
        "files": files_spec,
        "root": real_root,
    }
    if accept is not None:
        schema["accept_command"] = str(accept)
    if fail_before is not None:
        schema["fail_before"] = dict(fail_before)
    canon = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    payload_sha256 = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    scope = ["code.apply_writes", real_root, *[p["rel_path"] for p in ordered]]
    file_parts = ", ".join(
        f"{p['rel_path']} ({(p['before_sha256'] or 'new')[:10]}->{str(p['after_sha256'])[:10]})"
        for p in ordered
    )
    summary = f"Apply {len(ordered)} staged file change(s): {file_parts}"
    if accept is not None:
        summary += f" | verify: {accept}"
    if fail_before is not None:
        summary += f" (failed before: exit {fail_before.get('exit_code')})"
    return payload_sha256, scope, schema, summary


def _session_write_grant(signer, run, session_grant, payload_sha, scope, schema, out):
    """A child grant for this run's writes when the session covers every file, else None
    (the caller then asks the operator about this change)."""
    ok, why, sscope = session_approval.verify_session_grant(signer, session_grant)
    covered = (session_approval.covers_paths(sscope, run["root"], [p["rel_path"] for p in run["proposals"]])
               if ok else (False, why))
    if not covered[0]:
        out(f"  [session] this change is not covered ({covered[1]}); asking you")
        return None
    try:
        grant = session_approval.issue_child_grant(
            signer, session_grant, action="code.apply_writes", scope=scope,
            payload_sha256=payload_sha, operation_schema=schema, covered=covered)
    except GrantVerificationError as exc:
        out(f"  [session] not covered ({exc}); asking you")
        return None
    out(f"  [session] applying {len(run['proposals'])} change(s) inside your session approval")
    return grant


def apply_idempotent(
    run: Dict[str, Any],
    store: RunStore,
    *,
    enclave_dir: Optional[str] = None,
    trusted_keys_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Verify the signed operator approval grant against pinned trusted public keys, then
    sequentially apply the run's approved proposals via per-file atomic replacement with
    idempotent same-run resume (not an atomic multi-file transaction)."""
    grant = run.get("approval_grant")
    if not isinstance(grant, dict):
        raise GrantVerificationError("missing signed operator approval grant")

    # Never read enclave_dir or trusted_keys_path from mutable run['options'].
    eff_enclave_dir = _enclave_dir_for_store(store, enclave_dir)
    eff_trusted = trusted_keys_path
    try:
        verifier = PQCEnclaveGate.verifier_from_enclave_dir(
            eff_enclave_dir, trusted_keys_path=eff_trusted
        )
    except Exception as exc:
        raise GrantVerificationError(str(exc)) from exc

    root, receipts = run["root"], run.get("receipts_path")
    grant_schema = grant.get("operation_schema")
    bound_accept = run.get("accept") if (isinstance(grant_schema, dict) and "accept_command" in grant_schema) else None
    expected_sha, expected_scope, _schema, _summary = proposals_grant_spec(
        root, run["proposals"], accept=bound_accept, fail_before=_grant_fail_before(run, grant_schema)
    )
    # Verify actual staged content bytes match signed after_sha256 and paths stay confined
    # (no traversal, no symlinks, no directory collisions) BEFORE consuming the grant.
    resolved_targets: List[Tuple[Dict[str, Any], str, bytes]] = []
    for p in run["proposals"]:
        moved = _base_commit_moved(root, p.get("base_commit"))
        if moved:
            # The proposal was reasoned against another commit (P0-02 base commit binding).
            raise StaleTarget(f"{p.get('rel_path')}: {moved}")
        content = p.get("content")
        if not isinstance(content, str):
            raise GrantVerificationError(f"proposal for {p.get('rel_path')!r} missing string content")
        raw_bytes = content.encode("utf-8")
        actual_after = hashlib.sha256(raw_bytes).hexdigest()
        if actual_after != p.get("after_sha256"):
            raise GrantVerificationError(
                f"proposal content SHA-256 mismatch for {p.get('rel_path')!r}: "
                f"{actual_after[:16]}… != {str(p.get('after_sha256'))[:16]}…"
            )
        target = _resolve_confined_target(root, p["rel_path"])
        resolved_targets.append((p, target, raw_bytes))

    # Verify session parent link BEFORE consuming the child grant so an invalid link never spends it.
    ok_link, link_reason = session_approval.verify_child_link(
        verifier, grant, run.get("session_grant")
    )
    if not ok_link:
        raise GrantVerificationError(link_reason)

    ok, reason = verifier.verify_grant_integrity(
        grant,
        expected_payload_sha256=expected_sha,
        expected_scope=expected_scope,
        expected_event_type="code.apply_writes",
        consume=True,
        consumer_id=run["run_id"],
    )
    if not ok:
        raise GrantVerificationError(reason)

    plan = []
    for p, target, raw_bytes in resolved_targets:
        disk = _regular_file_sha256(target)
        if disk == p["after_sha256"]:
            plan.append((p, target, raw_bytes, False))
        elif disk == p["before_sha256"] and (disk is not None or not p["existed_at_proposal"]):
            plan.append((p, target, raw_bytes, True))
        else:
            raise StaleTarget(
                f"{p['rel_path']} changed since the proposal "
                f"(proposal-time {str(p['before_sha256'])[:12]}, now {str(disk)[:12]})"
            )
    lease_store = _lease_store_for_run_store(store)
    grant_canon = json.dumps(grant, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    grant_digest = hashlib.sha256(grant_canon.encode("utf-8")).hexdigest()
    policy_sha256 = hashlib.sha256(b"osiris.code_task.v1").hexdigest()
    raw_head = str((run.get("source") or {}).get("git_head") or "").strip().lower()
    src_rev = raw_head if (len(raw_head) == 40 and all(c in "0123456789abcdef" for c in raw_head)) else "UNKNOWN"
    substrate_name, node_name = _detect_lease_substrate_and_node()
    opts = run.get("options") or {}
    ttl_s = max(120, int(opts.get("accept_timeout") or 600) + 60)
    lease_rec = lease_store.acquire(
        task_id=run["run_id"],
        worker_id=f"code-task:{run['run_id']}",
        agent_id="code-agent",
        node=node_name,
        substrate=substrate_name,
        source_revision=src_rev,
        policy_sha256=policy_sha256,
        grant_digest=grant_digest,
        intent_digest=expected_sha,
        worktree=os.path.realpath(root),
        ttl_s=ttl_s,
    )["record"]
    lease_id = lease_rec["lease_id"]
    fencing_token = int(lease_rec["fencing_token"])
    run["lease"] = {
        "lease_id": lease_id,
        "fencing_token": fencing_token,
        "grant_digest": grant_digest,
        "intent_digest": expected_sha,
        "disposition": "EXECUTING",
    }
    fenced_writer = FencedFileWriter(lease_store, root)

    for p, target, raw_bytes, write in plan:
        if write:
            # Re-verify confinement and pre-write digest immediately before fenced replacement.
            target = _resolve_confined_target(root, p["rel_path"])
            disk_now = _regular_file_sha256(target)
            if disk_now != p["before_sha256"] or (disk_now is None and p["existed_at_proposal"]):
                raise StaleTarget(
                    f"{p['rel_path']} changed between validation and write "
                    f"(expected {str(p['before_sha256'])[:12]}, now {str(disk_now)[:12]})"
                )
            fenced_writer.write(
                lease_id=lease_id,
                fencing_token=fencing_token,
                path=target,
                data=raw_bytes,
            )
        after_on_disk = _regular_file_sha256(target)
        rec = {
            "tool": "apply_write",
            "decision": "GRANTED",
            "run_id": run["run_id"],
            "path": p["rel_path"],
            "before_sha256": p["before_sha256"],
            "after_sha256": after_on_disk,
            "approval": run.get("write_approval"),
            "grant_id": grant["grant_id"],
            "key_fingerprint": grant["key_fingerprint"],
            "approval_mode": grant.get("approval_mode"),
            "session_grant_id": (run.get("session_grant") or {}).get("grant_id")
            if grant.get("approval_mode") == "session" else None,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
            "already_applied": not write,
        }
        prior = next((a for a in run.get("applied", []) if a["path"] == p["rel_path"]), None)
        if prior and prior.get("receipt_hash"):
            rec["receipt_hash"] = prior["receipt_hash"]
        elif receipts:
            existing_hash = _existing_apply_receipt_hash(
                receipts, run["run_id"], p["rel_path"], after_on_disk
            )
            if existing_hash:
                rec["receipt_hash"] = existing_hash
            else:
                rec["receipt_hash"] = append_receipt(receipts, "code.agent.apply_write", rec)
        run["applied"] = [a for a in run.get("applied", []) if a["path"] != p["rel_path"]] + [rec]
        store.save(run)  # each write is on record before the next one starts
    return run["applied"]


def _advance(
    store: RunStore,
    run: Dict[str, Any],
    *,
    approve_writes: bool,
    confirm: Callable[[str], bool],
    out: Callable[[str], None],
    enclave_dir: Optional[str] = None,
    trusted_keys_path: Optional[str] = None,
) -> Dict[str, Any]:
    opts = run["options"]
    # Derive enclave & trust store strictly from caller args / store default, never run['options'].
    eff_enclave_dir = _enclave_dir_for_store(store, enclave_dir)
    eff_trusted = trusted_keys_path

    while run["state"] not in TERMINAL:
        if store.cancel_requested(run["run_id"]):
            store.transition(run, "CANCELLED", "cancel requested")
            break
        state = run["state"]
        if state in ("CREATED", "CONTEXT_READY", "RUNNING"):
            store.transition(
                run,
                "FAILED",
                f"interrupted in {state}; writes are only staged before "
                "AWAITING_APPROVAL, so nothing was written; start a new run",
            )
        elif state == "AWAITING_APPROVAL":
            for p in run["proposals"]:
                out(f"\n--- proposed change to {p['rel_path']} ---\n{p['diff'] or '(no textual change)'}")
            if not isinstance(run.get("approval_grant"), dict):
                payload_sha, scope, schema, summary_text = proposals_grant_spec(
                    run["root"],
                    run["proposals"],
                    accept=run.get("accept"),
                    fail_before=fail_before_binding(run.get("baseline")),
                )
                try:
                    signer = load_or_onboard(eff_enclave_dir, confirm=confirm, out=out)
                    grant = None
                    session_grant = run.get("session_grant")
                    if session_grant is not None:
                        grant = _session_write_grant(signer, run, session_grant, payload_sha, scope, schema, out)
                    if grant is None:
                        grant = signer.request_approved_grant(
                            action="code.apply_writes",
                            scope=scope,
                            summary=summary_text,
                            payload_sha256=payload_sha,
                            operation_schema=schema,
                            confirm=confirm,
                            out=out,
                            prompt=f"Apply {len(run['proposals'])} change(s) to {run['root']}? [y/N] ",
                            approved_by_flag=approve_writes,
                        )
                except KeySetupRequired as exc:
                    run["verification"] = {"decision": "BLOCKED", "reasons": [str(exc)]}
                    store.transition(run, "BLOCKED", "no signing key set up; nothing written")
                    out(f"\n{exc}")
                    break
                except ApprovalDeniedError:
                    run["write_approval"] = None
                    run["applied"] = [
                        {
                            "tool": "apply_write",
                            "decision": "DENIED",
                            "path": p["rel_path"],
                            "reason": "operator declined",
                        }
                        for p in run["proposals"]
                    ]
                    run["verification"] = {"decision": "FAILED", "reasons": ["operator declined the change"]}
                    store.transition(run, "FAILED", "operator declined the change; nothing written")
                    break
                except (GrantVerificationError, RuntimeError, ValueError) as exc:
                    run["verification"] = {"decision": "BLOCKED", "reasons": [f"grant signing refused: {exc}"]}
                    store.transition(run, "BLOCKED", f"grant signing refused: {exc}; nothing written")
                    break

                run["approval_grant"] = grant
                run["write_approval"] = grant.get("approval_mode")
                store.save(run)

            try:
                apply_idempotent(
                    run,
                    store,
                    enclave_dir=eff_enclave_dir,
                    trusted_keys_path=eff_trusted,
                )
            except StaleTarget as exc:
                store.transition(run, "BLOCKED", f"stale target: {exc}; nothing written")
                break
            except (GrantVerificationError, FencingViolation, LeaseError) as exc:
                run["verification"] = {"decision": "BLOCKED", "reasons": [f"grant/lease verification failed: {exc}"]}
                store.transition(run, "BLOCKED", f"grant/lease verification failed: {exc}; nothing written")
                break
            store.transition(
                run,
                "VERIFYING",
                "applied "
                + ", ".join(
                    f"{a['path']}{' (already applied)' if a['already_applied'] else ''}"
                    for a in run["applied"]
                ),
            )
        elif state == "VERIFYING":
            if not run.get("accept"):
                run["verification"] = {"decision": "UNVERIFIED", "reasons": [NO_ACCEPT]}
                store.transition(run, "BLOCKED", NO_ACCEPT)
                break
            baseline = run.get("baseline") if isinstance(run.get("baseline"), dict) else None
            if opts.get("require_fail_before") and not (
                baseline and baseline.get("decision") == "FAILED" and baseline.get("command") == run.get("accept")
            ):
                run["verification"] = {"decision": "BLOCKED", "reasons": [NO_FAIL_BEFORE]}
                store.transition(run, "BLOCKED", NO_FAIL_BEFORE)
                break
            # Re-verify signed approval_grant binding before executing persisted run["accept"]
            # so tampering run["accept"] in <run_id>.json on disk fails closed before spawn.
            if isinstance(run.get("approval_grant"), dict):
                try:
                    v_gate = PQCEnclaveGate.verifier_from_enclave_dir(
                        eff_enclave_dir, trusted_keys_path=eff_trusted
                    )
                    g_doc = run["approval_grant"]
                    g_schema = g_doc.get("operation_schema")
                    if not isinstance(g_schema, dict):
                        raise GrantVerificationError("approval_grant missing operation_schema")
                    bind_acc = run.get("accept") if "accept_command" in g_schema else None
                    if opts.get("require_fail_before") and "fail_before" not in g_schema:
                        raise GrantVerificationError("approval grant does not bind the fail-before result")
                    exp_sha, exp_scope, _sch, _sum = proposals_grant_spec(
                        run["root"],
                        run["proposals"],
                        accept=bind_acc,
                        fail_before=_grant_fail_before(run, g_schema),
                    )
                    ok_v, why_v = v_gate.verify_grant_integrity(
                        g_doc,
                        expected_payload_sha256=exp_sha,
                        expected_scope=exp_scope,
                        expected_event_type="code.apply_writes",
                        consume=False,
                        consumer_id=run["run_id"],
                    )
                    if not ok_v:
                        raise GrantVerificationError(why_v)
                    if "accept_command" in g_schema and g_schema.get("accept_command") != run.get("accept"):
                        raise GrantVerificationError(
                            "persisted acceptance command does not match signed approval grant"
                        )
                except Exception as exc:
                    reason = f"acceptance grant verification failed: {exc}"
                    run["verification"] = {"decision": "BLOCKED", "reasons": [reason]}
                    store.transition(run, "BLOCKED", reason)
                    break
            lease_info = run.get("lease") if isinstance(run.get("lease"), dict) else None
            lease_store = _lease_store_for_run_store(store) if lease_info else None
            if lease_info and lease_store:
                try:
                    lease_store.check_writer(
                        lease_info["lease_id"],
                        fencing_token=int(lease_info["fencing_token"]),
                    )
                except (FencingViolation, LeaseError) as exc:
                    reason = f"lease invalid before verification: {exc}"
                    run["verification"] = {"decision": "BLOCKED", "reasons": [reason]}
                    store.transition(run, "BLOCKED", reason)
                    break

            applied = [a for a in run.get("applied", []) if a.get("decision") == "GRANTED"]
            v = verify_applied(
                run["root"],
                applied,
                run["accept"],
                require_change=opts["require_change"],
                timeout=opts["accept_timeout"],
                run_id=run["run_id"],
                unbacked=[] if applied else edit_claims(run.get("answer", "")),
            )
            if baseline:
                v["fail_before"] = fail_before_binding(baseline)
            lease_lost_exc: Optional[Exception] = None
            if lease_info and lease_store:
                try:
                    lease_store.check_writer(
                        lease_info["lease_id"],
                        fencing_token=int(lease_info["fencing_token"]),
                    )
                except (FencingViolation, LeaseError) as exc:
                    lease_lost_exc = exc
                    try:
                        lease_store.recover()
                    except LeaseError:
                        pass
                    v["decision"] = "UNKNOWN"
                    v.setdefault("reasons", []).append(f"lease lost during verification: {exc}")
                    lease_info["disposition"] = "UNKNOWN"
                else:
                    v["lease_id"] = lease_info["lease_id"]
                    v["fencing_token"] = int(lease_info["fencing_token"])

            if run.get("receipts_path"):
                v["receipt_hash"] = append_receipt(
                    run["receipts_path"],
                    "code.agent.verify",
                    {k: x for k, x in v.items() if k != "output_tail"},
                )
            run["verification"] = v
            if lease_lost_exc is not None:
                store.transition(
                    run,
                    "BLOCKED",
                    f"lease lost during verification (UNKNOWN/RECONCILING): {lease_lost_exc}",
                )
            elif store.cancel_requested(run["run_id"]):
                if lease_info and lease_store:
                    try:
                        lease_store.cancel(lease_info["lease_id"], reason="operator cancel requested")
                        lease_info["disposition"] = "CANCELLED"
                    except LeaseError:
                        pass
                store.transition(
                    run,
                    "CANCELLED",
                    f"cancel arrived during verification ({v['decision']}); result not promoted",
                )
            elif v["decision"] == "VERIFIED":
                if lease_info and lease_store:
                    lease_store.complete(
                        lease_info["lease_id"],
                        fencing_token=int(lease_info["fencing_token"]),
                        outcome="VERIFIED",
                        evidence_sha256=str(v.get("receipt_hash") or v.get("output_sha256") or ("0" * 64)),
                    )
                    lease_info["disposition"] = "VERIFIED"
                store.transition(run, "SUCCEEDED", f"acceptance exited 0 in {v.get('elapsed_s')}s")
            else:
                if lease_info and lease_store:
                    lease_outcome = (
                        str(v["decision"])
                        if str(v["decision"]) in ("VERIFIED", "FAILED", "CANCELLED", "UNKNOWN")
                        else "FAILED"
                    )
                    ev_sha = str(v.get("receipt_hash") or v.get("output_sha256") or "")
                    if len(ev_sha) != 64 or not all(c in "0123456789abcdef" for c in ev_sha):
                        ev_sha = "0" * 64
                    try:
                        lease_store.complete(
                            lease_info["lease_id"],
                            fencing_token=int(lease_info["fencing_token"]),
                            outcome=lease_outcome,
                            evidence_sha256=ev_sha,
                        )
                        lease_info["disposition"] = lease_outcome
                    except (FencingViolation, LeaseError):
                        pass
                store.transition(run, v["decision"], "; ".join(v["reasons"]))
    return run


def summarize(run: Dict[str, Any]) -> Dict[str, Any]:
    state = run["state"]
    v = run.get("verification") or None
    disposition = {"SUCCEEDED": "VERIFIED"}.get(state, state)
    if state == "BLOCKED" and v and v.get("decision") == "UNVERIFIED":
        disposition = "UNVERIFIED"
    elif state == "BLOCKED" and v and v.get("decision") == "UNKNOWN":
        disposition = "UNKNOWN"
    model = run.get("model") or {}
    grant = run.get("approval_grant") if isinstance(run.get("approval_grant"), dict) else {}
    return {
        "run_id": run["run_id"],
        "state": state,
        "disposition": disposition,
        "status": run.get("status"),
        "error": run.get("error", ""),
        "requested_model": model.get("requested"),
        "resolved_model": model.get("resolved"),
        "resolved_digest": model.get("digest"),
        "run_receipt": run.get("run_receipt"),
        "answer": run.get("answer", ""),
        "unbacked_claims": run.get("unbacked_claims", []),
        "tool_calls": run.get("tool_calls", []),
        "critic": run.get("critic"),
        "firewall": run.get("firewall"),
        "applied": run.get("applied", []),
        "lease": run.get("lease"),
        "write_approval": run.get("write_approval"),
        "grant_id": grant.get("grant_id"),
        "key_fingerprint": grant.get("key_fingerprint"),
        "baseline": run.get("baseline"),
        "verification": v,
        "source": run.get("source"),
        "history": run["history"],
        "task_run": run.get("task_run"),
    }


def run_task(
    task: str,
    *,
    root: str,
    accept: Optional[str],
    model: Optional[str] = None,
    multi: bool = False,
    approve_writes: bool = False,
    allow_commands: bool = False,
    require_change: bool = True,
    receipts: Optional[str] = DEFAULT_RECEIPTS,
    accept_timeout: float = 600.0,
    chat: Optional[Callable[..., Dict[str, Any]]] = None,
    confirm: Callable[[str], bool] = _stdin_confirm,
    out: Callable[[str], None] = _err,
    runs_dir: Optional[str] = None,
    store: Optional[RunStore] = None,
    critic_model: Optional[str] = None,
    allow_test_edits: bool = False,
    critic_chat: Optional[Callable[..., Dict[str, Any]]] = None,
    critic_installed: Optional[Dict[str, str]] = None,
    stop_after: Optional[str] = None,
    enclave_dir: Optional[str] = None,
    trusted_keys_path: Optional[str] = None,
    session: Optional[session_approval.SessionScope] = None,
    context: Optional[task_context.TaskRunContext] = None,
    task_ledger: Optional[str] = None,
    clock: Optional[Callable[[], float]] = None,
    require_fail_before: bool = True,
) -> Dict[str, Any]:
    """Run one task through every stage and return its summary.

    With ``accept`` set and ``require_fail_before`` (the default), the acceptance command is run
    on the base tree before the model is called and must fail; see the module docstring.

    ``context`` is the run's task context. When none is given one is minted here, by code, from
    the task's words (risk tier, cost class) and the operator's flags (what the loop may do); it
    is never read from the model. The run takes the context's run ID. ``task_ledger`` is the
    path the run is opened and closed in; by default the ledger beside the run store.

    ``session`` is an operator-approved scope (see ``osiris_cli.session_approval``): the
    operator approves it once at the start, and writes and commands inside it then need no
    further prompt. Anything outside it is asked about as before.

    ``stop_after`` ends this process's work at that state, as a crash would (tests).
    """
    store = store or RunStore(runs_dir or DEFAULT_DIR)
    eff_enclave_dir = _enclave_dir_for_store(store, enclave_dir)
    cmd_enclave = None
    session_grant = None
    if allow_commands or session is not None:
        cmd_enclave = load_or_onboard(eff_enclave_dir, confirm=confirm, out=out)
    if session is not None:
        # The one approval for the whole session. Declining it raises ApprovalDeniedError.
        session_grant = session_approval.request_session_grant(cmd_enclave, session, confirm=confirm, out=out)
    max_writes = 4 if multi else 1
    if context is None:
        context = task_context.new_context(
            task, kind="code", run_id=f"code-{uuid.uuid4().hex[:12]}", max_writes=max_writes,
            perms=task_context.permissions(propose_writes=True, run_commands=allow_commands))
    run_id = context.run_id
    ledger_path = _task_ledger_for_store(store, task_ledger)
    agent = CodeAgent(
        root=root,
        model=model,
        chat=chat,
        confirm=(confirm if allow_commands else (lambda prompt: False)),
        propose_write=lambda path, content: True,  # staged in the agent; nothing is written here
        has_pending_write=lambda: False,
        out=out,
        max_writes=max_writes,
        receipts_path=receipts,
        write_nudges=1 if require_change else 0,
        enclave=cmd_enclave,
        session_grant=session_grant if allow_commands else None,
        context=context,
        task_ledger=task_context.TaskLedger(ledger_path),
        **({"clock": clock} if clock is not None else {}),
    )
    run = store.create(
        run_id,
        task=task,
        task_sha256=hashlib.sha256(task.encode("utf-8")).hexdigest(),
        root=agent.root,
        accept=accept,
        receipts_path=receipts,
        model={"requested": model},
        options={
            "require_change": require_change,
            "accept_timeout": accept_timeout,
            "multi": multi,
            "allow_commands": allow_commands,
            "critic_model": critic_model,
            "allow_test_edits": allow_test_edits,
            "enclave_dir": eff_enclave_dir,
            "trusted_keys_path": trusted_keys_path,
            "require_fail_before": bool(accept) and bool(require_fail_before),
        },
    )
    if session_grant is not None:
        run["session_grant"] = session_grant
    run["task_run"] = {"context": context.to_dict(), "ledger": ledger_path, "stop_reason": None, "usage": {}}
    store.save(run)
    out(f"  task run {context.summary()}")
    with store.locked(run_id):
        run["source"] = source_snapshot(agent.root)
        store.transition(run, "CONTEXT_READY", f"git HEAD {run['source']['git_head']}")
        if store.cancel_requested(run_id):
            store.transition(run, "CANCELLED", "cancel requested")
            return summarize(run)
        if run["options"]["require_fail_before"]:
            baseline = run_fail_before(
                agent.root,
                accept,
                timeout=accept_timeout,
                run_id=run_id,
                receipts_path=receipts,
                source=run["source"],
            )
            run["baseline"] = baseline
            store.event(
                run,
                "FAIL_BEFORE",
                f"{baseline['decision']} (exit {baseline.get('exit_code')}) on git HEAD {run['source']['git_head']}",
            )
            if baseline["decision"] != "FAILED":
                reasons = [f"fail-before: {r}" for r in baseline["reasons"]]
                run["verification"] = {"decision": "BLOCKED", "reasons": reasons}
                store.transition(run, "BLOCKED", "; ".join(reasons) + "; model not called, nothing written")
                return summarize(run)
            if store.cancel_requested(run_id):
                store.transition(run, "CANCELLED", "cancel requested")
                return summarize(run)
        store.transition(run, "RUNNING", f"model {agent.model}")
        if stop_after == "RUNNING":
            return summarize(run)
        result = agent.run(task, run_id=run_id)
        run.update(
            status=result.status,
            error=result.error,
            answer=result.answer,
            unbacked_claims=result.unbacked_claims,
            run_receipt=result.receipt_hash,
            model={
                "requested": result.requested_model,
                "resolved": result.resolved_model,
                "digest": result.resolved_digest,
            },
            tool_calls=[
                {
                    k: d.get(k)
                    for k in ("tool", "decision", "reason", "path", "exit_code", "grant_id", "approval_mode")
                    if d.get(k) is not None
                }
                for d in result.decisions
            ],
        )
        run["task_run"].update(stop_reason=result.stop_reason, usage=result.usage)
        for d in result.decisions:
            if d.get("decision") == "RETRY":
                store.event(run, "RETRYING", d.get("reason", ""))
        if result.status == task_context.STOPPED_BUDGET:
            store.transition(run, "STOPPED_BUDGET", f"{result.error}; nothing written")
            return summarize(run)
        if result.status == task_context.BLOCKED:
            store.transition(run, "BLOCKED", f"{result.error}; nothing written")
            return summarize(run)
        if result.status in ("UNAVAILABLE", "MODEL_UNAVAILABLE"):
            store.transition(run, "UNAVAILABLE", result.error)
            return summarize(run)
        if result.status != "SUCCESS":
            store.transition(run, "FAILED", f"tool loop ended {result.status}: {result.error}")
            return summarize(run)
        run["proposals"] = [
            {
                k: p[k]
                for k in (
                    "rel_path",
                    "existed_at_proposal",
                    "before_sha256",
                    "after_sha256",
                    "content",
                    "diff",
                )
            }
            | {k: p.get(k) for k in ("base_commit", "candidate_sha256", "firewall")}
            for p in agent._pending_proposals.values()
        ]
        if not run["proposals"] and agent.firewall_rejections:
            # Every candidate was rejected before it could be staged (P0-03); none reached the
            # critic or an approval prompt.
            run["firewall"] = {"verdict": "REJECT", "rejections": agent.firewall_rejections}
            codes = sorted({f["code"] for r in agent.firewall_rejections for f in r["findings"]})
            store.transition(run, "BLOCKED", f"proposal firewall rejected {len(agent.firewall_rejections)} "
                             f"candidate(s): {', '.join(codes)}; nothing written")
            return summarize(run)
        if run["proposals"]:
            for_critic = [
                dict(
                    p,
                    before_content=(
                        open(
                            os.path.join(agent.root, p["rel_path"]),
                            encoding="utf-8",
                            errors="replace",
                        ).read()
                        if p["existed_at_proposal"]
                        else ""
                    ),
                )
                for p in run["proposals"]
            ]
            run["critic"] = code_critic.critique(
                task,
                for_critic,
                accept=accept,
                allow_test_edits=allow_test_edits,
                critic_model=critic_model,
                author_model=result.resolved_model,
                chat=critic_chat,
                installed=critic_installed,
            )
            if run["critic"]["verdict"] == "BLOCK":
                store.transition(
                    run,
                    "BLOCKED",
                    "critic: "
                    + "; ".join(f["reason"] for f in run["critic"]["findings"])
                    + "; nothing written",
                )
                return summarize(run)
            store.transition(run, "AWAITING_APPROVAL", f"{len(run['proposals'])} proposal(s), critic PASS")
        else:
            store.transition(run, "VERIFYING", "no proposals")
        if stop_after == run["state"]:
            return summarize(run)
        return summarize(
            _advance(
                store,
                run,
                approve_writes=approve_writes,
                confirm=confirm,
                out=out,
                enclave_dir=eff_enclave_dir,
                trusted_keys_path=trusted_keys_path,
            )
        )


def resume(
    run_id: str,
    *,
    store: RunStore,
    approve_writes: bool = False,
    confirm: Callable[[str], bool] = _stdin_confirm,
    out: Callable[[str], None] = _err,
    enclave_dir: Optional[str] = None,
    trusted_keys_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Continue a run from its last committed state, with the options it was created with."""
    with store.locked(run_id):
        run = store.load(run_id)
        if run["state"] in TERMINAL:
            raise RunError(f"run {run_id} is already {run['state']}; nothing to resume")
        store.event(run, "RESUMED", f"from {run['state']}")
        return summarize(
            _advance(
                store,
                run,
                approve_writes=approve_writes,
                confirm=confirm,
                out=out,
                enclave_dir=enclave_dir,
                trusted_keys_path=trusted_keys_path,
            )
        )


class ApprovalRequired(RunError):
    """The run is waiting for a write approval; a plain resume must not answer it."""


class ApprovalMismatch(RunError):
    """The approval names a payload digest other than the run's current staged changes."""


class NothingToApprove(RunError):
    """An approval was sent for a run that is not waiting for one."""


def pending_approval(run: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What an operator would approve for this run right now, or None when nothing waits.

    ``payload_sha256`` is the same digest the signed grant binds (root, files, before/after
    hashes, acceptance command), so a client that echoes it back approves exactly what it showed."""
    if run.get("state") != "AWAITING_APPROVAL" or isinstance(run.get("approval_grant"), dict):
        return None
    payload_sha, _scope, _schema, _summary = proposals_grant_spec(
        run["root"], run.get("proposals") or [], accept=run.get("accept")
    )
    return {
        "payload_sha256": payload_sha,
        "files": sorted(str(p["rel_path"]) for p in run.get("proposals") or []),
        "accept": run.get("accept"),
    }


def resume_from_channel(
    run_id: str,
    *,
    store: RunStore,
    channel: str,
    approve_payload_sha256: Optional[str] = None,
    enclave_dir: Optional[str] = None,
    trusted_keys_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Resume a run for a non-terminal client (the loopback IDE API), with no stdin prompt.

    Without ``approve_payload_sha256`` this only continues runs that need no new approval; a
    run waiting for one raises ApprovalRequired and is left untouched (a plain resume never
    counts as "no"). With it, the digest must equal the run's current ``pending_approval``
    digest and the operator's signing key must already be set up (key setup stays a terminal
    step); then the local enclave signs the same grant ``resume`` would, and that single
    approval is the only prompt answered "yes". Every refusal happens under the run lock and
    before the run record is changed."""
    eff_enclave_dir = _enclave_dir_for_store(store, enclave_dir)
    with store.locked(run_id):
        run = store.load(run_id)
        if run["state"] in TERMINAL:
            raise RunError(f"run {run_id} is already {run['state']}; nothing to resume")
        pending = pending_approval(run)
        if approve_payload_sha256 is None:
            if pending is not None:
                raise ApprovalRequired(
                    f"run {run_id} is waiting for write approval of payload {pending['payload_sha256']}"
                )
            answers: List[bool] = []
            reason = f"from {run['state']} via {channel}"
        else:
            if pending is None:
                raise NothingToApprove(f"run {run_id} is {run['state']} and not waiting for write approval")
            if not hmac.compare_digest(str(pending["payload_sha256"]), str(approve_payload_sha256)):
                raise ApprovalMismatch(
                    f"approval is for payload {str(approve_payload_sha256)[:16]}…, but run {run_id} "
                    f"now stages {pending['payload_sha256'][:16]}…; reload the run and review it again"
                )
            if not keys_present(eff_enclave_dir):
                raise KeySetupRequired(onboarding_text(eff_enclave_dir))
            answers = [True]
            reason = (f"from {run['state']} via {channel}; operator approved payload "
                      f"{pending['payload_sha256'][:16]}")

        def confirm(_prompt: str) -> bool:
            # One recorded yes for the approval the client sent; any other prompt is a no.
            return answers.pop(0) if answers else False

        store.event(run, "RESUMED", reason)
        return summarize(
            _advance(
                store,
                run,
                approve_writes=False,
                confirm=confirm,
                out=lambda _s: None,
                enclave_dir=enclave_dir,
                trusted_keys_path=trusted_keys_path,
            )
        )


def exit_code(summary: Dict[str, Any]) -> int:
    return {"VERIFIED": 0, "UNAVAILABLE": 2, "UNVERIFIED": 3, "STOPPED_BUDGET": 4}.get(summary["disposition"], 1)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m osiris_cli.code_task", description=__doc__.split("\n\n")[0])
    ap.add_argument("task", nargs="?", help="what to do (quote it)")
    ap.add_argument("--root", default=None,
                    help="repository the tools are confined to (default: the current directory, "
                         "which must be inside a git work tree and not the home directory)")
    ap.add_argument(
        "--accept",
        help="acceptance command the runner executes on the base tree (it must fail) and again "
        "after applying (it must pass), e.g. "
        "'python -m pytest -q tests/test_x.py' (one program, no shell)",
    )
    ap.add_argument("--model", help="pin an installed Ollama model (no substitution)")
    ap.add_argument(
        "--critic-model", help="second, different Ollama model that reviews the diff (can only block)"
    )
    ap.add_argument("--allow-test-edits", action="store_true", help="let the patch change tests")
    ap.add_argument("--multi", action="store_true", help="allow up to 4 staged file writes")
    ap.add_argument(
        "--approve-writes",
        action="store_true",
        help="apply proposed writes without a prompt (recorded as operator-flag approval)",
    )
    ap.add_argument(
        "--allow-commands",
        action="store_true",
        help="let the model request commands (each still needs a y/N on stdin)",
    )
    ap.add_argument("--no-change-ok", action="store_true", help="VERIFIED is possible without an applied write")
    ap.add_argument("--receipts", default=DEFAULT_RECEIPTS, help="hash-chained receipt file")
    ap.add_argument("--runs-dir", default=DEFAULT_DIR, help="durable run records")
    ap.add_argument("--enclave-dir", default=None, help="local operator PQC enclave key directory")
    ap.add_argument("--accept-timeout", type=float, default=600.0)
    ap.add_argument(
        "--session-edit", action="append", default=[], metavar="GLOB",
        help="session approval: files the agent may change without asking, relative to --root "
        "(repeatable, e.g. 'src/*.py'). You approve the whole session once at the start.",
    )
    ap.add_argument(
        "--session-command", action="append", default=[], metavar="CMD",
        help="session approval: an exact test/build command that may run without asking "
        "(repeatable, e.g. 'python -m pytest -q'). Shells, network, installs, deletes, "
        "pushes and deploys are refused.",
    )
    ap.add_argument("--session-minutes", type=int, default=session_approval.DEFAULT_SESSION_MINUTES)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--resume", metavar="RUN_ID")
    g.add_argument("--cancel", metavar="RUN_ID")
    g.add_argument("--status", metavar="RUN_ID")
    g.add_argument("--list", action="store_true")
    g.add_argument("--export", metavar="RUN_ID",
                   help="write the run, its proposals, receipts, base commit and hashes to --out")
    g.add_argument("--import-bundle", metavar="FILE",
                   help="record a run exported on another device, bound to --root (writes no files; "
                        "then --resume it, which asks for a local approval)")
    ap.add_argument("--out", help="bundle path for --export (never overwritten)")
    a = ap.parse_args(argv)
    store = RunStore(a.runs_dir)
    try:
        if a.list:
            print(json.dumps(store.list(), indent=2))
            return 0
        if a.status:
            print(json.dumps(summarize(store.load(a.status)), indent=2, default=str))
            return 0
        if a.export:
            from osiris_cli.code_run_bundle import export_bundle

            if not a.out:
                ap.error("--export needs --out FILE")
            print(json.dumps(export_bundle(store, a.export, a.out), indent=2))
            return 0
        if a.import_bundle:
            from osiris_cli.code_run_bundle import import_bundle

            try:
                root = code_workspace.select_workspace(a.root, require_git=True).root
            except code_workspace.WorkspaceError as exc:
                _err(f"[code_task] not imported: {exc}")
                return 2
            print(json.dumps(import_bundle(a.import_bundle, store, root, receipts_path=a.receipts), indent=2))
            return 0
        if a.cancel:
            store.request_cancel(a.cancel)
            print(json.dumps({"run_id": a.cancel, "cancel_requested": True}))
            return 0
        if a.resume:
            summary = resume(
                a.resume, store=store, approve_writes=a.approve_writes, enclave_dir=a.enclave_dir
            )
        else:
            if not a.task:
                ap.error("a task is required (or --list/--status/--resume/--cancel)")
            try:
                a.root = code_workspace.select_workspace(a.root, require_git=True).root
            except code_workspace.WorkspaceError as exc:
                _err(f"[code_task] not started: {exc}")
                return 2
            session = None
            if a.session_edit or a.session_command:
                try:
                    session = session_approval.SessionScope.build(
                        a.root, a.session_edit, a.session_command, a.session_minutes)
                except session_approval.SessionScopeError as exc:
                    _err(f"[code_task] session not started: {exc}")
                    return 2
            try:
                summary = _run_cli_task(a, store, session)
            except KeySetupRequired as exc:
                _err(f"[code_task] {exc}")
                return 2
            except ApprovalDeniedError:
                _err("[code_task] session not approved; nothing ran")
                return 1
    except RunError as exc:
        _err(f"[code_task] {exc}")
        return 1
    print(json.dumps(summary, indent=2, default=str))
    return exit_code(summary)


def _run_cli_task(a: argparse.Namespace, store: RunStore, session: Optional[session_approval.SessionScope]):
    return run_task(
        a.task,
        root=a.root,
        accept=a.accept,
        model=a.model,
        multi=a.multi,
        approve_writes=a.approve_writes,
        allow_commands=a.allow_commands or bool(session and session.commands),
        require_change=not a.no_change_ok,
        receipts=a.receipts,
        accept_timeout=a.accept_timeout,
        store=store,
        critic_model=a.critic_model,
        allow_test_edits=a.allow_test_edits,
        enclave_dir=a.enclave_dir,
        session=session,
            )


if __name__ == "__main__":
    sys.exit(main())
