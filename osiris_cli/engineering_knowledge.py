"""Engineering knowledge on the existing retrieval ledger.

Only verified engineering runs become findings. Each row binds the objective, repository,
source and post-image digests, patch digest, verification result, failed attempts, limitations
and the evidence file. Retrieval is deterministic token overlap over those findings; it does
not call a model and does not promote anything to training data.
"""

from __future__ import annotations

import os
import pathlib
import re
import time
from typing import Any, Dict, List, Sequence

from .retrieval.evidence import RetrievalLedger

KIND = "engineering_finding"
SCHEMA = "osiris.engineering-finding/v1"
WORDS = re.compile(r"[a-z0-9_]+")


def _home() -> pathlib.Path:
    return (pathlib.Path(os.environ.get("OSIRIS_HOME") or (pathlib.Path.home() / ".osiris"))).expanduser().resolve()


def ledger_path() -> pathlib.Path:
    return _home() / "retrieval" / "ledger.jsonl"


def _tokens(text: str) -> set[str]:
    return {word for word in WORDS.findall(text.lower()) if len(word) > 2}


def record(evidence: Dict[str, Any], *, finding: str, limitations: Sequence[str] = (),
           learning_eligible: bool = False, supersedes: str = "") -> Dict[str, Any]:
    if evidence.get("state") != "VERIFIED":
        raise ValueError("only a VERIFIED engineering run can become a finding")
    payload = {
        "schema": SCHEMA,
        "run_id": evidence["run_id"],
        "objective": evidence["objective"],
        "workspace": evidence["workspace"],
        "repository": evidence.get("workspace"),
        "source_revision": evidence.get("source_revision", ""),
        "target": evidence["target"],
        "original_sha256": evidence.get("original_sha256", ""),
        "post_image_sha256": evidence.get("post_image_sha256", ""),
        "diff_sha256": evidence.get("diff_sha256", ""),
        "verification": {"state": evidence["state"],
                         "post_exit_code": (evidence.get("test", {}).get("post") or {}).get("exit_code")},
        "failed_hypotheses": [{"attempt": item.get("attempt"), "result": item.get("result"),
                               "code": item.get("code")}
                              for item in evidence.get("attempts", []) if item.get("result") != "VERIFIED"],
        "finding": finding,
        "limitations": list(limitations),
        "trust_state": "VERIFIED_ENGINEERING_FINDING",
        "learning_eligible": bool(learning_eligible),
        "model_weight_update": False,
        "recorded_epoch_s": int(time.time()),
        "evidence_file": str(_home() / "engineering" / evidence["run_id"] / "evidence.json"),
        "supersedes": supersedes,
    }
    ledger = RetrievalLedger(str(ledger_path()))
    row = ledger.append(KIND, payload)
    return {"row_hash": row["hash"], "prev": row["prev"], "payload": payload,
            "ledger": str(ledger.path)}


def retrieve(query: str, *, limit: int = 3) -> List[Dict[str, Any]]:
    ledger = RetrievalLedger(str(ledger_path()))
    wanted = _tokens(query)
    rows = [row for row in ledger.rows() if row.get("kind") == KIND]
    superseded = {str((row.get("payload") or {}).get("supersedes") or "")
                  for row in rows}
    scored = []
    for row in rows:
        payload = row.get("payload") or {}
        if payload.get("trust_state") != "VERIFIED_ENGINEERING_FINDING":
            continue
        if row["hash"] in superseded:
            continue
        score = len(wanted & _tokens(str(payload.get("objective", "")) + " " + str(payload.get("finding", ""))))
        if score:
            scored.append((score, row["hash"], payload))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [dict(payload, ledger_row_hash=row_hash) for _, row_hash, payload in scored[:limit]]


def context_for(query: str, *, limit: int = 2) -> str:
    findings = retrieve(query, limit=limit)
    if not findings:
        return ""
    lines = ["Verified prior engineering findings (retrieval ledger):"]
    for item in findings:
        lines.append(f"- {item['finding']} (target={item['target']}, evidence_row={item['ledger_row_hash'][:12]})")
    return "\n".join(lines)
