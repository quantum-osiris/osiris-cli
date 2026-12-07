"""CLI surface for governed Node Beta <-> Node Alpha synchronization (`osiris sync`).

Delegates pure contract/ledger validation to `osiris_governance.alpha_beta_sync` and durable
file-locked persistence to `osiris_governance.alpha_beta_sync_store` when available (Python >= 3.10),
while remaining import-safe and functional for quarantine/discovery checks on Python 3.9.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# The repo's credential-name rule (AGENTS.md / runtime_policy.json) plus signing keystores. A file
# whose name matches is never read, hashed or copied by `osiris sync`.
FORBIDDEN_SECRET_PATTERNS: Tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.env",
    "apikey.json",
    "*apikey*.json",
    "*credentials*",
    "*secret*",
    "*token*",
    "id_rsa*",
    "id_ed25519*",
    "*.pem",
    "*.key",
    "*.age",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    ".netrc",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_sync_root(explicit_root: Optional[str] = None) -> Path:
    raw = explicit_root or os.environ.get("OSIRIS_SYNC_ROOT") or os.path.expanduser("~/OSIRIS")
    return Path(raw).resolve()


def is_forbidden_secret_filename(path_or_name: str) -> bool:
    name = os.path.basename(path_or_name).lower()
    return any(fnmatch.fnmatch(name, pat.lower()) for pat in FORBIDDEN_SECRET_PATTERNS)


def parse_adb_devices_output(raw_output: str) -> List[Dict[str, str]]:
    """Parse `adb devices -l` lines into structured endpoint dicts without mutating ADB state."""
    endpoints: List[Dict[str, str]] = []
    for line in raw_output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("List of devices") or stripped.startswith("*"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta: Dict[str, str] = {"endpoint": serial, "state": state}
        for tok in parts[2:]:
            if ":" in tok:
                k, v = tok.split(":", 1)
                meta[k] = v
        if "._adb-tls-connect._tcp" in serial or ":" in serial:
            meta["transport"] = "adb-wireless-tls"
        else:
            meta["transport"] = "adb-usb"
        endpoints.append(meta)
    return endpoints


def discover_adb_endpoints(
    runner: Optional[Callable[[Sequence[str]], Tuple[int, str]]] = None,
) -> Dict[str, Any]:
    osiris_adb = os.path.expanduser("~/.local/bin/osiris-adb")
    adb_bin = osiris_adb if os.path.isfile(osiris_adb) and os.access(osiris_adb, os.X_OK) else shutil.which("adb")
    if not adb_bin and runner is None:
        return {"adb_available": False, "adb_binary": None, "endpoints": []}

    def _default_run(cmd: Sequence[str]) -> Tuple[int, str]:
        proc = subprocess.run(list(cmd), text=True, capture_output=True, timeout=8)
        return proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()

    exec_fn = runner or _default_run
    rc, out = exec_fn([adb_bin or "adb", "devices", "-l"])
    parsed = parse_adb_devices_output(out) if rc == 0 else []
    online = [ep for ep in parsed if ep.get("state") == "device"]
    preferred = next((ep for ep in online if ep["transport"] == "adb-usb"), online[0] if online else None)
    return {
        "adb_available": rc == 0,
        "adb_binary": adb_bin or "adb",
        "endpoints": parsed,
        "online_count": len(online),
        "preferred_endpoint": preferred["endpoint"] if preferred else None,
        "preferred_transport": preferred["transport"] if preferred else None,
    }


def run_sync_command(
    argv: Sequence[str],
    *,
    sync_root: Optional[str] = None,
    adb_runner: Optional[Callable[[Sequence[str]], Tuple[int, str]]] = None,
) -> Tuple[int, Dict[str, Any]]:
    parser = argparse.ArgumentParser(prog="osiris sync", add_help=True)
    parser.add_argument("--root", default=sync_root, help="Sync boundary root (default: $OSIRIS_SYNC_ROOT or ~/OSIRIS)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    sub = parser.add_subparsers(dest="subcmd")

    sub.add_parser("status", help="Inspect sync root, durable ledger tail, offline queue, and ADB transport")
    sub.add_parser("discover", help="Discover attached Node Alpha USB / Wireless TLS ADB endpoints")

    p_verify = sub.add_parser("verify", help="Verify osiris.sync.v1 JSONL ledger integrity and truncation seal")
    p_verify.add_argument("--ledger", default=None, help="Explicit ledger JSONL path")

    p_plan = sub.add_parser("plan", help="Dry-run validate a Beta->Alpha sync intent without mutating the ledger")
    p_plan.add_argument("--run-id", required=True)
    p_plan.add_argument("--data-class", default="source_code_dnalang")
    p_plan.add_argument("--artifact", required=True, help="Relative path under sync boundary (e.g. deployments/node_alpha/app.dna)")
    p_plan.add_argument("--revision", required=True,
                        help="Source revision the artifact was built from (e.g. git rev-parse HEAD)")

    p_quar = sub.add_parser("quarantine", help="List or stage untrusted files in <sync_root>/quarantine/")
    p_quar.add_argument("--stage", default=None,
                        help="Path to a local file to copy into quarantine (credential-named files are refused)")

    p_rec = sub.add_parser("reconcile", help="Reconcile queued offline Node Alpha receipts into durable sync ledger")
    p_rec.add_argument("--transport", default="adb-usb", choices=["adb-usb", "adb-wireless-tls"])

    args = parser.parse_args(list(argv))
    root = resolve_sync_root(args.root)
    ledger_path = root / "manifests" / "sync_ledger.jsonl"
    queue_path = root / "receipts" / "alpha_offline_queue.jsonl"
    quarantine_dir = root / "quarantine"
    subcmd = args.subcmd or "status"

    if subcmd == "discover":
        disc = discover_adb_endpoints(runner=adb_runner)
        return 0, {"ok": True, "command": "discover", "sync_root": str(root), **disc}

    if subcmd == "quarantine":
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        if args.stage:
            given = Path(args.stage)
            src = given.resolve()
            # Both names: a harmless-looking symlink to a key file resolves to the key's name.
            if is_forbidden_secret_filename(given.name) or is_forbidden_secret_filename(src.name):
                return 2, {
                    "ok": False,
                    "command": "quarantine",
                    "code": "SYS025_SECRET_BLOCKED",
                    "error": f"Refusing to stage secret-matching filename {src.name!r} into quarantine.",
                }
            if not src.is_file():
                return 1, {"ok": False, "command": "quarantine", "error": f"File not found: {src}"}
            digest = "sha256:" + hashlib.sha256(src.read_bytes()).hexdigest()
            dest = quarantine_dir / src.name
            if dest.exists():
                # Quarantined bytes are evidence: a same-named different file never replaces them.
                held = "sha256:" + hashlib.sha256(dest.read_bytes()).hexdigest()
                if held != digest:
                    return 1, {
                        "ok": False,
                        "command": "quarantine",
                        "code": "QUARANTINE_NAME_COLLISION",
                        "error": f"{dest.name} is already quarantined with different content ({held}); "
                                 "rename the file or review the quarantined copy first.",
                    }
                return 0, {"ok": True, "command": "quarantine", "staged": str(dest),
                           "artifact_sha256": digest, "already_staged": True}
            shutil.copy2(str(src), str(dest))
            return 0, {
                "ok": True,
                "command": "quarantine",
                "staged": str(dest),
                "artifact_sha256": digest,
            }
        items = sorted(p.name for p in quarantine_dir.iterdir() if p.is_file())
        return 0, {"ok": True, "command": "quarantine", "quarantine_dir": str(quarantine_dir), "files": items}

    try:
        from osiris_governance.alpha_beta_sync import (
            DataClass,
            GENESIS_DIGEST,
            NODE_ALPHA,
            NODE_BETA,
            SyncLedger,
            SyncOperation,
            TransportKind,
        )
        from osiris_governance.alpha_beta_sync_store import (
            DurableAlphaQueueStore,
            DurableSyncLedgerStore,
        )
        from osiris_governance.errors import SyncContractError
        gov_available = True
    except ImportError:
        gov_available = False

    if subcmd == "status":
        disc = discover_adb_endpoints(runner=adb_runner)
        entry_count = 0
        tail_hash = "sha256:" + ("0" * 64)
        pending_q = 0
        if gov_available and ledger_path.exists():
            try:
                entry_count, tail_hash = DurableSyncLedgerStore(ledger_path).verify()
            except SyncContractError as exc:
                return 2, {"ok": False, "command": "status", "code": exc.code,
                           "error": f"sync ledger failed verification: {exc}"}
        if gov_available and queue_path.exists():
            pending_q = len(DurableAlphaQueueStore(queue_path).pending_receipts())
        return 0, {
            "ok": True,
            "command": "status",
            "sync_root": str(root),
            "governance_engine_available": gov_available,
            "ledger_path": str(ledger_path),
            "ledger_entries": entry_count,
            "ledger_tail_hash": tail_hash,
            "offline_queue_pending": pending_q,
            "adb": disc,
        }

    if not gov_available:
        return 3, {
            "ok": False,
            "command": subcmd,
            "code": "OSIRIS_GOVERNANCE_UNAVAILABLE",
            "error": "osiris_governance (Python >= 3.10) is required for ledger verification/planning/reconciliation.",
        }

    if subcmd == "verify":
        target_ledger = Path(args.ledger).resolve() if args.ledger else ledger_path
        if not target_ledger.exists():
            return 0, {
                "ok": True,
                "command": "verify",
                "ledger_path": str(target_ledger),
                "entry_count": 0,
                "latest_hash": GENESIS_DIGEST,
            }
        try:
            count, latest = DurableSyncLedgerStore(target_ledger).verify()
            return 0, {
                "ok": True,
                "command": "verify",
                "ledger_path": str(target_ledger),
                "entry_count": count,
                "latest_hash": latest,
            }
        except SyncContractError as exc:
            return 2, {"ok": False, "command": "verify", "code": exc.code, "error": str(exc)}

    if subcmd == "plan":
        if is_forbidden_secret_filename(args.artifact):
            return 2, {
                "ok": False,
                "command": "plan",
                "code": "SYS025_SECRET_BLOCKED",
                "error": f"Secret-matching artifact path {args.artifact!r} is forbidden.",
            }
        full_artifact = (root / args.artifact).resolve()
        if not full_artifact.is_relative_to(root):
            return 2, {
                "ok": False,
                "command": "plan",
                "code": "ARTIFACT_OUTSIDE_SYNC_ROOT",
                "error": f"Artifact {args.artifact!r} resolves outside the sync root {root}.",
            }
        if is_forbidden_secret_filename(full_artifact.name):
            return 2, {
                "ok": False,
                "command": "plan",
                "code": "SYS025_SECRET_BLOCKED",
                "error": f"Artifact {args.artifact!r} resolves to a secret-matching file.",
            }
        if not full_artifact.is_file():
            # A digest of the path string is not a content hash; the plan binds real bytes or nothing.
            return 1, {
                "ok": False,
                "command": "plan",
                "code": "ARTIFACT_NOT_FOUND",
                "error": f"No file at {full_artifact}; build the artifact before planning its sync.",
            }
        art_sha = "sha256:" + hashlib.sha256(full_artifact.read_bytes()).hexdigest()
        try:
            dry_ledger = SyncLedger()
            rec, manifest_hash = dry_ledger.record_intent(
                run_id=args.run_id,
                source_node=NODE_BETA,
                target_node=NODE_ALPHA,
                data_class=DataClass(args.data_class),
                artifact_path=args.artifact,
                artifact_sha256=art_sha,
                source_revision=args.revision,
                build_id=f"plan-{args.run_id}",
                transport=TransportKind.ADB_USB,
                operation=SyncOperation.DEPLOY,
                timestamp_utc=_utc_now(),
                expected_result="DRY_RUN_VALIDATED",
            )
            return 0, {
                "ok": True,
                "command": "plan",
                "dry_run": True,
                "run_id": rec.run_id,
                "artifact_path": rec.artifact_path,
                "artifact_sha256": art_sha,
                "intent_manifest_hash": manifest_hash,
            }
        except Exception as exc:  # noqa: BLE001
            return 2, {"ok": False, "command": "plan", "error": str(exc)}

    if subcmd == "reconcile":
        try:
            l_store = DurableSyncLedgerStore(ledger_path)
            q_store = DurableAlphaQueueStore(queue_path)
            committed = q_store.reconcile_into_durable_ledger(
                l_store,
                transport=TransportKind(args.transport),
                reconciled_at_utc=_utc_now(),
            )
            count, tail = l_store.verify()
            return 0, {
                "ok": True,
                "command": "reconcile",
                "reconciled_count": len(committed),
                "committed_hashes": list(committed),
                "ledger_entries": count,
                "ledger_tail_hash": tail,
            }
        except Exception as exc:  # noqa: BLE001
            return 2, {"ok": False, "command": "reconcile", "error": str(exc)}

    return 1, {"ok": False, "command": subcmd, "error": f"Unknown sync subcommand {subcmd!r}"}


def main_sync_cli(argv: Sequence[str]) -> int:
    as_json = "--json" in argv
    rc, payload = run_sync_command(argv)
    if as_json:
        print(json.dumps(payload, sort_keys=True))
    else:
        status = "OK" if payload.get("ok") else "FAIL"
        print(f"[OSIRIS::SYNC::{payload.get('command', 'status').upper()}] {status}")
        for k, v in payload.items():
            if k not in ("ok", "command"):
                print(f"  {k}: {v}")
    return rc
