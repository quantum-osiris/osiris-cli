"""Compatibility layer routing legacy osiris.runtime.SessionStore to append-only RFC 8785 JSONL.

Eliminates the parallel SQLite store and raw json.dumps(sort_keys=True) path (ACT-04 / Invariant I1)
while preserving the full SessionStore public method contract for legacy callers.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import rfc8785


def _jcs_utf8(obj: Any) -> bytes:
    return rfc8785.dumps(obj)


class SessionStore:
    """Append-only RFC 8785 JSONL hash-chained compatibility store backing osiris.runtime."""

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self._closed = False
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._artifacts: Dict[str, bytes] = {}
        self._entries: List[Dict[str, Any]] = []
        self._prev_hash = "0" * 64
        self._ledger_file: Optional[Path] = None
        if path != ":memory:":
            target = Path(path)
            if target.suffix in {".db", ".sqlite", ".sqlite3"}:
                target = target.with_suffix(".jsonl")
            target.parent.mkdir(parents=True, exist_ok=True)
            self._ledger_file = target
            if target.exists():
                self._replay_existing(target)

    def _replay_existing(self, target: Path) -> None:
        for raw in target.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            entry = json.loads(raw)
            self._entries.append(entry)
            self._prev_hash = str(entry.get("entry_sha256", self._prev_hash))
            etype = entry.get("event")
            if etype == "session_start":
                self._sessions[entry["session_id"]] = entry
            elif etype == "artifact_put":
                self._artifacts[entry["sha256"]] = bytes.fromhex(entry["content_hex"])

    def _append_event(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self._closed:
            raise RuntimeError("SessionStore is closed")
        unsigned = dict(payload)
        unsigned["prev_hash"] = self._prev_hash
        digest = hashlib.sha256(_jcs_utf8(unsigned)).hexdigest()
        signed = dict(unsigned)
        signed["entry_sha256"] = digest
        self._prev_hash = digest
        self._entries.append(signed)
        if self._ledger_file is not None:
            line = _jcs_utf8(signed).decode("utf-8") + "\n"
            with open(self._ledger_file, "a", encoding="utf-8") as fh:
                fh.write(line)
        return signed

    def start_session(self, session_id: str, workspace_root: str) -> None:
        now_ms = int(time.time() * 1000)
        rec = self._append_event(
            {
                "event": "session_start",
                "session_id": session_id,
                "workspace_root": workspace_root,
                "state": "active",
                "created_at_ms": now_ms,
            }
        )
        self._sessions[session_id] = rec

    def put_artifact(self, content: bytes, content_type: str = "application/octet-stream") -> str:
        digest = hashlib.sha256(content).hexdigest()
        if digest not in self._artifacts:
            self._artifacts[digest] = bytes(content)
            self._append_event(
                {
                    "event": "artifact_put",
                    "sha256": digest,
                    "content_type": content_type,
                    "content_hex": bytes(content).hex(),
                    "created_at_ms": int(time.time() * 1000),
                }
            )
        return digest

    def get_artifact(self, digest: str) -> bytes:
        if digest not in self._artifacts:
            raise KeyError("artifact not found")
        content = self._artifacts[digest]
        if hashlib.sha256(content).hexdigest() != digest:
            raise ValueError("artifact integrity check failed")
        return content

    def record(self, receipt_id: str, session_id: str, kind: str, payload: Dict[str, Any]) -> None:
        if session_id not in self._sessions:
            raise KeyError(f"unknown session_id: {session_id}")
        self._append_event(
            {
                "event": "receipt",
                "receipt_id": receipt_id,
                "session_id": session_id,
                "kind": kind,
                "payload": payload,
                "created_at_ms": int(time.time() * 1000),
            }
        )

    def checkpoint(
        self, checkpoint_id: str, session_id: str, commit_sha: Optional[str], snapshot_ref: str
    ) -> None:
        if session_id not in self._sessions:
            raise KeyError(f"unknown session_id: {session_id}")
        self._append_event(
            {
                "event": "checkpoint",
                "checkpoint_id": checkpoint_id,
                "session_id": session_id,
                "commit_sha": commit_sha,
                "snapshot_ref": snapshot_ref,
                "created_at_ms": int(time.time() * 1000),
            }
        )

    def close(self) -> None:
        self._closed = True
