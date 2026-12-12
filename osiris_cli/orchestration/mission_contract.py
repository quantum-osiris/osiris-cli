"""Stage-only mission-action contract for the web control plane's Python side.

The TypeScript store in ``quantum-ide/lib/osiris/mission-store.ts`` remains authoritative
for the UI. This module validates the same action vocabulary for worker fixtures and tests:
an action is staged, never dispatched; a receipt-bound action needs a receipt the service
already knows; an offline action that needs the service reports ``OFFLINE_UNAVAILABLE``;
a dispatch is operator-only and never accepted here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping

SCHEMA = "osiris.mission-action/v1"
ACTIONS = ("project.create", "research.verify", "disposition.record", "dispatch.execute")
DECISIONS = ("STAGED", "STAGE_ONLY_UNVERIFIED", "OFFLINE_UNAVAILABLE", "TENANT_REQUIRED",
             "OPERATOR_ONLY", "UNKNOWN_ACTION")


class MissionContractError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ActionSpec:
    type: str
    stage_only: bool
    requires_receipt: bool
    allowed_offline: bool
    reason: str = ""

    def __post_init__(self) -> None:
        if self.type not in ACTIONS:
            raise MissionContractError("UNKNOWN_ACTION", f"unknown action {self.type!r}")
        if not self.stage_only:
            raise MissionContractError("NOT_STAGE_ONLY", f"{self.type} must be stage-only")
        if self.requires_receipt and not self.reason:
            raise MissionContractError("MISSING_REASON", f"{self.type} needs a receipt reason")


SPECS: Dict[str, ActionSpec] = {
    "project.create": ActionSpec("project.create", True, False, True),
    "research.verify": ActionSpec("research.verify", True, True, False,
                                  "a known receipt hash is required before verification is recorded"),
    "disposition.record": ActionSpec("disposition.record", True, True, False,
                                     "a known receipt hash is required before a disposition is recorded"),
    "dispatch.execute": ActionSpec("dispatch.execute", True, True, False,
                                   "dispatch is operator-only; this contract never executes it"),
}


def validate_action(action: Mapping[str, Any], *, tenant_id: str, receipt_known: bool = False,
                    offline: bool = True) -> Dict[str, Any]:
    """Return a decision record. Nothing is executed; dispatch is always refused."""
    if not isinstance(action, Mapping):
        raise MissionContractError("MALFORMED_ACTION", "an action must be an object")
    kind = str(action.get("type") or "")
    spec = SPECS.get(kind)
    if spec is None:
        return {"schema": SCHEMA, "type": kind, "decision": "UNKNOWN_ACTION", "executes": False}
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        return {"schema": SCHEMA, "type": kind, "decision": "TENANT_REQUIRED", "executes": False}
    if kind == "dispatch.execute":
        return {"schema": SCHEMA, "type": kind, "decision": "OPERATOR_ONLY", "executes": False,
                "reason": spec.reason}
    if spec.requires_receipt and not receipt_known:
        return {"schema": SCHEMA, "type": kind, "decision": "STAGE_ONLY_UNVERIFIED",
                "executes": False, "reason": spec.reason}
    if offline and not spec.allowed_offline:
        return {"schema": SCHEMA, "type": kind, "decision": "OFFLINE_UNAVAILABLE",
                "executes": False, "reason": "the OSIRIS service is not reachable"}
    return {"schema": SCHEMA, "type": kind, "decision": "STAGED", "executes": False,
            "tenant_id": tenant_id, "reason": "stage-only"}
