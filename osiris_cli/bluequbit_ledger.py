"""
osiris_cli/bluequbit_ledger.py
Append-only RFC 8785 (JCS) hash-chained audit ledger for `BlueQubitDisposition` receipts.

Persists governed BlueQubit execution dispositions to `$OSIRIS_HOME/quantum/bluequbit_dispositions.jsonl`
(`0o600`), enforces simulator vs hardware provenance non-substitution, and supports offline
hash-chain + checkpoint verification (`verify_ledger_chain`).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from . import execution_capsule
from .providers.bluequbit_adapter import (
    BlueQubitDisposition,
    BlueQubitGovernanceError,
    verify_bluequbit_disposition_receipt,
)
from .quantum_readiness import default_osiris_home
from .vaultmind_gate import verify_ledger_chain

BLUEQUBIT_LEDGER_ID = "osiris-bluequbit-dispositions-v1"
PathArg = Optional[Union[os.PathLike, str]]


def default_bluequbit_ledger_path(osiris_home: PathArg = None) -> Path:
    if osiris_home is None:
        override = os.environ.get("OSIRIS_BLUEQUBIT_DISPOSITIONS_LOG")
        if override:
            return Path(override).expanduser().resolve()
    return default_osiris_home(osiris_home) / "quantum" / "bluequbit_dispositions.jsonl"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class BlueQubitAuditLedger:
    """Append-only RFC 8785 JCS SHA-256 hash-chained ledger for `BlueQubitDisposition`."""

    def __init__(self, osiris_home: PathArg = None, *, ledger_path: Optional[Path] = None) -> None:
        self.path = (ledger_path or default_bluequbit_ledger_path(osiris_home)).resolve()
        self._ledger = execution_capsule.PersistentCapsuleLedger(
            self.path, ledger_id=BLUEQUBIT_LEDGER_ID
        )

    def append_disposition(
        self,
        disposition: BlueQubitDisposition,
        *,
        timestamp: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = disposition.to_dict(include_receipt=True)
        if not verify_bluequbit_disposition_receipt(payload):
            raise BlueQubitGovernanceError(
                "Refusing to persist BlueQubitDisposition that failed offline receipt/provenance verification."
            )
        ts = timestamp or _utc_now_iso()
        entry = self._ledger.append(
            "BLUEQUBIT_DISPOSITION",
            str(payload["job_id"]),
            str(payload["receipt_sha256"]),
            payload,
            ts,
        )
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return {
            "receipt_sha256": payload["receipt_sha256"],
            "entry_sha256": entry["entry_sha256"],
            "sequence": entry["sequence"],
            "ledger_path": str(self.path),
        }

    def list_entries(self) -> List[Dict[str, Any]]:
        return self._ledger.entries

    def find_receipt(self, identifier: str) -> Dict[str, Any]:
        needle = identifier.strip()
        if not needle:
            raise ValueError("Empty BlueQubit receipt identifier.")
        for entry in reversed(self.list_entries()):
            body = entry.get("payload", {})
            r_sha = str(body.get("receipt_sha256", ""))
            e_sha = str(entry.get("entry_sha256", ""))
            job_id = str(body.get("job_id", ""))
            if (
                r_sha == needle
                or (len(needle) >= 8 and r_sha.startswith(needle))
                or e_sha == needle
                or (len(needle) >= 8 and e_sha.startswith(needle))
                or job_id == needle
            ):
                return dict(body)
        raise KeyError(f"No BlueQubit disposition receipt matching {identifier!r} in {self.path}")

    def verify(self, *, checkpoint: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        entries = self.list_entries()
        chain_rep = verify_ledger_chain(entries, checkpoint=checkpoint)
        for idx, entry in enumerate(entries):
            payload = entry.get("payload", {})
            if not verify_bluequbit_disposition_receipt(payload):
                raise BlueQubitGovernanceError(
                    f"Persisted BlueQubit receipt failed integrity/provenance check at sequence {idx}."
                )
        return chain_rep
