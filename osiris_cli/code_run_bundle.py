"""Move a headless /code run between devices (PC, browser host, Android/Termux).

    python -m osiris_cli.code_task --export RUN_ID --out run.bundle.json
    python -m osiris_cli.code_task --import-bundle run.bundle.json --root REPO
    python -m osiris_cli.code_task --resume RUN_ID

A bundle is one JSON file (``osiris.code_run_bundle/1``) holding the run record (with its
proposals and their full content), the hash-chained receipt rows that name the run, the base
commit the proposals were made against, and SHA-256 digests over each part and the whole.

What an import does and does not carry over:

* The signed approval grant, session grant and file lease are bound to the origin device: its
  enclave keys, its consumed-grant registry and its absolute repository root (the root is part
  of the signed payload). None of them can authorize a write on another device, so the import
  drops them, keeps their ids under ``imported_from``, and the run needs a fresh local approval.
* A run that had reached VERIFYING with proposals goes back to AWAITING_APPROVAL here: its files
  were written on the origin's disk, not this one. ``code_task.apply_idempotent`` then writes only
  the files whose bytes here still match the proposal-time hash, skips those that already match
  the approved content, and refuses any file that matches neither.
* Origin receipts are kept in the run record as evidence, each row's self-hash checked. They are
  never appended to the local receipt chain (two chains cannot be concatenated); the import itself
  is receipted locally as ``code.run.import``.

The import refuses a bundle whose digests do not match, a proposal whose content does not hash
to its approved value, a path that escapes the repository, a repository whose HEAD is not the
bundle's base commit (for a run that can still write), and a local run of the same id that came
from anywhere else.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import time
from typing import Any, Dict, List, Optional

from osiris_cli import code_workspace
from osiris_cli.code_runs import SCHEMA as RUN_SCHEMA
from osiris_cli.code_runs import TERMINAL, RunError, RunStore

BUNDLE_SCHEMA = "osiris.code_run_bundle/1"
_ORIGIN_BOUND = ("approval_grant", "session_grant", "lease", "write_approval")


class BundleError(RunError):
    """A bundle that cannot be exported or imported as asked."""


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False, default=str).encode("utf-8")


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _run_receipts(receipts_path: Optional[str], run_id: str) -> List[Dict[str, Any]]:
    if not receipts_path or not os.path.isfile(receipts_path):
        return []
    rows = []
    with open(receipts_path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            payload = row.get("payload") or {}
            if isinstance(payload, dict) and payload.get("run_id") == run_id:
                rows.append(row)
    return rows


def _row_self_hash_ok(row: Dict[str, Any]) -> bool:
    from osiris_cli.trio_authz import _digest

    body = {k: row[k] for k in row if k != "hash"}
    return isinstance(row.get("hash"), str) and row["hash"] == _digest(body)


def _base_commit(run: Dict[str, Any]) -> Optional[str]:
    commits = {p.get("base_commit") for p in run.get("proposals") or [] if p.get("base_commit")}
    if len(commits) > 1:
        raise BundleError(f"run {run['run_id']} has proposals against {len(commits)} different commits")
    if commits:
        return commits.pop()
    return (run.get("source") or {}).get("git_head")


def _proposal_hashes(run: Dict[str, Any]) -> Dict[str, str]:
    from osiris_cli.code_task import _validate_rel_path
    from osiris_cli.pqc_enclave import GrantVerificationError

    out: Dict[str, str] = {}
    for p in run.get("proposals") or []:
        try:
            rel = _validate_rel_path(p.get("rel_path"))
        except GrantVerificationError as exc:
            raise BundleError(str(exc)) from None
        if rel != p.get("rel_path") or rel in out:
            raise BundleError(f"proposal path {p.get('rel_path')!r} is non-canonical or repeated")
        content = p.get("content")
        if not isinstance(content, str):
            raise BundleError(f"proposal for {rel!r} has no string content")
        actual = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if actual != p.get("after_sha256"):
            raise BundleError(f"proposal content for {rel!r} does not hash to its approved after_sha256")
        out[rel] = actual
    return out


def export_bundle(store: RunStore, run_id: str, out_path: str) -> Dict[str, Any]:
    """Write ``out_path`` (never overwriting) and return the bundle's header fields."""
    run = store.load(run_id)
    receipts = _run_receipts(run.get("receipts_path"), run_id)
    body = {
        "schema": BUNDLE_SCHEMA,
        "run_id": run_id,
        "exported_at": _now(),
        "origin": {"root": run.get("root"), "node": platform.node(), "state": run.get("state")},
        "base_commit": _base_commit(run),
        "run": run,
        "receipts": receipts,
        "hashes": {
            "run_sha256": _sha(run),
            "receipts_sha256": _sha(receipts),
            "proposals": _proposal_hashes(run),
        },
    }
    bundle = dict(body, bundle_sha256=_sha(body))
    target = os.path.abspath(os.path.expanduser(out_path))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise BundleError(f"{target} already exists; not overwritten") from None
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(bundle, indent=1, sort_keys=True, default=str) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return {"path": target, "run_id": run_id, "state": run.get("state"),
            "base_commit": body["base_commit"], "bundle_sha256": bundle["bundle_sha256"],
            "files": sorted(body["hashes"]["proposals"]), "receipts": len(receipts)}


def load_bundle(path: str) -> Dict[str, Any]:
    """Read a bundle and check every digest in it; raise BundleError on any mismatch."""
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            bundle = json.load(fh)
    except (OSError, ValueError) as exc:
        raise BundleError(f"cannot read bundle {path}: {exc}") from None
    if not isinstance(bundle, dict) or bundle.get("schema") != BUNDLE_SCHEMA:
        raise BundleError(f"not an {BUNDLE_SCHEMA} file")
    body = {k: v for k, v in bundle.items() if k != "bundle_sha256"}
    if _sha(body) != bundle.get("bundle_sha256"):
        raise BundleError("bundle_sha256 does not match the bundle's content")
    run = bundle.get("run")
    if not isinstance(run, dict) or run.get("schema") != RUN_SCHEMA:
        raise BundleError("bundle has no osiris.code_run/1 record")
    if run.get("run_id") != bundle.get("run_id"):
        raise BundleError("bundle run_id does not match its run record")
    hashes = bundle.get("hashes") or {}
    if _sha(run) != hashes.get("run_sha256"):
        raise BundleError("run record does not match run_sha256")
    receipts = bundle.get("receipts")
    if not isinstance(receipts, list) or _sha(receipts) != hashes.get("receipts_sha256"):
        raise BundleError("receipts do not match receipts_sha256")
    bad = [r.get("kind") for r in receipts if not isinstance(r, dict) or not _row_self_hash_ok(r)]
    if bad:
        raise BundleError(f"{len(bad)} receipt row(s) fail their self-hash")
    if _proposal_hashes(run) != hashes.get("proposals"):
        raise BundleError("proposal hashes do not match the bundle's manifest")
    if _base_commit(run) != bundle.get("base_commit"):
        raise BundleError("bundle base_commit does not match its proposals")
    return bundle


def _file_status(root: str, proposal: Dict[str, Any]) -> str:
    from osiris_cli.code_task import _regular_file_sha256, _resolve_confined_target
    from osiris_cli.pqc_enclave import GrantVerificationError

    try:
        disk = _regular_file_sha256(_resolve_confined_target(root, proposal["rel_path"]))
    except GrantVerificationError:
        return "REFUSED"
    if disk == proposal["after_sha256"]:
        return "ALREADY_APPLIED"
    if disk == proposal["before_sha256"] and (disk is not None or not proposal["existed_at_proposal"]):
        return "PENDING"
    return "STALE"


def import_bundle(path: str, store: RunStore, root: str, *, receipts_path: Optional[str]) -> Dict[str, Any]:
    """Verify ``path`` and record its run in ``store`` bound to the local ``root``.

    Writes nothing to the workspace. Returns the run's local state and, per proposed file, what
    a local resume would do with it right now (ALREADY_APPLIED, PENDING or STALE).
    """
    bundle = load_bundle(path)
    origin_run = bundle["run"]
    run_id = bundle["run_id"]
    real_root = os.path.realpath(os.path.expanduser(root))
    proposals = origin_run.get("proposals") or []
    origin_state = origin_run.get("state")
    can_write = origin_state not in TERMINAL and bool(proposals)
    # A bundle is hash-checked, not signed: anything in it may be attacker-chosen. Only runs whose
    # next step is a fresh local approval (which binds the files and the acceptance command) or
    # that are finished may be imported. A non-terminal run without proposals would go straight to
    # its acceptance command on resume with no local approval, so it is refused.
    if origin_state not in TERMINAL and not (can_write and origin_state in ("AWAITING_APPROVAL", "VERIFYING")):
        raise BundleError(f"run {run_id} is {origin_state} with {len(proposals)} proposal(s); only a run awaiting "
                          "approval, a run with proposals in VERIFYING, or a finished run can be imported")
    if can_write:
        ident = code_workspace.git_identity(real_root)
        here = (ident or {}).get("base_commit")
        if here != bundle["base_commit"]:
            raise BundleError(f"{real_root} is at {(here or 'no commit')[:12]}, the run was proposed against "
                              f"{str(bundle['base_commit'])[:12]}; check out that commit first")

    with store.locked(run_id):
        try:
            existing = store.load(run_id)
        except RunError:
            existing = None
        if existing is not None:
            if (existing.get("imported_from") or {}).get("bundle_sha256") == bundle["bundle_sha256"]:
                return {"run_id": run_id, "state": existing["state"], "result": "DUPLICATE",
                        "bundle_sha256": bundle["bundle_sha256"], "files": _statuses(existing)}
            raise BundleError(f"run {run_id} already exists in {store.dir} with other history; not overwritten")

        run = json.loads(json.dumps(origin_run))
        grant = origin_run.get("approval_grant") if isinstance(origin_run.get("approval_grant"), dict) else {}
        run["imported_from"] = {
            "bundle_sha256": bundle["bundle_sha256"],
            "exported_at": bundle.get("exported_at"),
            "origin_root": origin_run.get("root"),
            "origin_node": (bundle.get("origin") or {}).get("node"),
            "origin_state": origin_run.get("state"),
            "origin_receipts_path": origin_run.get("receipts_path"),
            "origin_applied": origin_run.get("applied", []),
            "origin_grant_id": grant.get("grant_id"),
            "origin_key_fingerprint": grant.get("key_fingerprint"),
            "origin_receipts": bundle["receipts"],
        }
        for key in _ORIGIN_BOUND:
            run.pop(key, None)
        run["applied"] = []
        run["root"] = real_root
        run["receipts_path"] = receipts_path
        opts = dict(run.get("options") or {})
        opts["enclave_dir"] = None
        opts["trusted_keys_path"] = None
        run["options"] = opts
        if can_write:
            # The bundle's diff text is not bound to the content that would be written; rebuild
            # what the operator reviews from this device's file and the hash-checked content.
            for p in run["proposals"]:
                p["diff"] = _local_diff(real_root, p)
        run["history"].append({"event": "IMPORTED", "ts": _now(),
                               "reason": f"from {run['imported_from']['origin_node']}:{origin_run.get('root')} "
                                         f"in {origin_state}; bundle {bundle['bundle_sha256'][:12]}"[:500]})
        if can_write and origin_state == "VERIFYING":
            run["state"] = "AWAITING_APPROVAL"
            run["history"].append({"state": "AWAITING_APPROVAL", "ts": _now(),
                                   "reason": "imported: the origin's files and approval do not carry to this "
                                             "device; approve here to apply what is not yet applied"})
        store.save(run)

    files = _statuses(run)
    if receipts_path:
        from osiris_cli.code_agent import append_receipt

        append_receipt(receipts_path, "code.run.import", {
            "run_id": run_id, "bundle_sha256": bundle["bundle_sha256"], "base_commit": bundle["base_commit"],
            "origin_node": run["imported_from"]["origin_node"], "origin_root": origin_run.get("root"),
            "origin_state": origin_state, "local_root": real_root, "local_state": run["state"],
            "files": files,
        })
    return {"run_id": run_id, "state": run["state"], "origin_state": origin_state, "result": "IMPORTED",
            "bundle_sha256": bundle["bundle_sha256"], "files": files}


def _local_diff(root: str, proposal: Dict[str, Any]) -> str:
    import difflib

    from osiris_cli.code_task import _resolve_confined_target

    status = _file_status(root, proposal)
    if status == "ALREADY_APPLIED":
        return "(already applied on this device: the file matches the approved content)"
    if status != "PENDING":
        return f"({status}: this device's file is not the proposal-time content; resume will refuse it)"
    target = _resolve_confined_target(root, proposal["rel_path"])
    existed = os.path.isfile(target)
    old = open(target, "rb").read().decode("utf-8", errors="replace") if existed else ""
    rel = proposal["rel_path"]
    return "".join(difflib.unified_diff(
        old.splitlines(keepends=True), proposal["content"].splitlines(keepends=True),
        fromfile=f"a/{rel}" if existed else "/dev/null", tofile=f"b/{rel}"))


def _statuses(run: Dict[str, Any]) -> Dict[str, str]:
    if run.get("state") in TERMINAL:
        return {p["rel_path"]: "TERMINAL" for p in run.get("proposals") or []}
    return {p["rel_path"]: _file_status(run["root"], p) for p in run.get("proposals") or []}
