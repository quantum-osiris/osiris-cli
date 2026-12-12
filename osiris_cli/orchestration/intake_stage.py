"""Stage-only intake view for the REPL and task-graph surfaces.

This module renders an ``engineering_intake.Epic`` for a person to read. It never runs a
card, mints a grant, writes a ledger or dispatches a worker. The REPL hook is one call to
``handle_repl_epic``; the fixed next action is prose, not a command substitution.

``authorization`` is a display state, not an authority: GRANTED here still means the
operator must use the task-graph approval path with the bound action digest.
"""

from __future__ import annotations

import hashlib
import os
import textwrap
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..exec_kernel import canon

SCHEMA = "osiris.intake-stage/v1"
AUTHORIZATION_STATES = ("NOT_REQUESTED", "REQUESTED", "GRANTED", "DENIED")
EXECUTION_STATES = ("NONE",)


class StageError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _fixed_next_action(epic: Any) -> str:
    for story in epic.stories:
        if story.kind == "change" and story.requires_operator_grant:
            return f"AUTHORIZE {story.story_id}: operator decision; nothing has been executed"
    for story in epic.stories:
        if story.kind == "inspect":
            return f"INSPECT {story.story_id}: read-only"
    return "REVIEW the epic; nothing has been executed"


def stage_epic(epic: Any, *, routes: Optional[Mapping[str, Sequence[str]]] = None,
               authorization: str = "NOT_REQUESTED",
               next_action: Optional[str] = None) -> Dict[str, Any]:
    """Build a display-only stage record. No card runs and no authority is created."""
    from ..engineering_intake import Epic

    if not isinstance(epic, Epic):
        raise StageError("NOT_AN_EPIC", "stage_epic expects an engineering_intake.Epic")
    if authorization not in AUTHORIZATION_STATES:
        raise StageError("BAD_AUTHORIZATION", f"authorization must be one of {AUTHORIZATION_STATES}")
    stories: List[Dict[str, Any]] = []
    for story in epic.stories:
        stories.append({
            "story_id": story.story_id,
            "title": story.title,
            "kind": story.kind,
            "domain": story.domain,
            "tier": story.tier,
            "decision": story.decision,
            "requires_operator_grant": story.requires_operator_grant,
            "acceptance": [
                {"criterion_id": c.criterion_id, "statement": c.statement,
                 "evidence_kind": c.evidence_kind, "argv": list(c.argv)}
                for c in story.acceptance
            ],
            "action_cards": [
                {"card_id": c.card_id, "kind": c.kind, "argv": list(c.argv),
                 "statement": c.statement, "tier": c.tier, "decision": c.decision,
                 "requires_operator_grant": c.requires_operator_grant, "digest": c.digest}
                for c in story.action_cards
            ],
        })
    route_record = {str(role): [str(c) for c in candidates]
                    for role, candidates in (routes or {}).items()}
    body: Dict[str, Any] = {
        "schema": SCHEMA,
        "epic_id": epic.epic_id,
        "objective": epic.objective,
        "plan_digest": epic.plan_digest,
        "epic_digest": epic.epic_digest,
        "authorization": authorization,
        "execution": "NONE",
        "executes": False,
        "dispatch": "none",
        "kernel_calls": 0,
        "cloud_allowed": False,
        "next_action": next_action or _fixed_next_action(epic),
        "routes": route_record,
        "stories": stories,
        "blockers": list(epic.blockers),
        "operator_only_actions": list(epic.operator_only_actions),
    }
    body["stage_digest"] = "sha256:" + hashlib.sha256(canon(body).encode("utf-8")).hexdigest()
    return body


def render_stage(stage: Mapping[str, Any], width: int = 78) -> str:
    if not isinstance(stage, Mapping) or stage.get("schema") != SCHEMA:
        raise StageError("NOT_A_STAGE", "render_stage expects an osiris.intake-stage/v1 record")
    if not isinstance(width, int) or isinstance(width, bool) or not 40 <= width <= 200:
        raise StageError("BAD_WIDTH", "width must be an integer in 40..200")

    def line(text: str) -> str:
        return textwrap.shorten(" ".join(str(text).split()), width=width, placeholder="...")

    out = [
        line(f"STAGE {stage['epic_id']}  authorization {stage['authorization']}  "
             f"executes=no  dispatch=none"),
        line(stage["objective"]),
        line(f"NEXT: {stage['next_action']}"),
    ]
    for story in stage["stories"]:
        out.append(line(f"{story['story_id']} {story['kind'].upper()} {story['title']} "
                        f"-> {story['tier']}/{story['decision']}"))
        for card in story["action_cards"]:
            body = " ".join(card["argv"]) if card["argv"] else card["statement"]
            out.append(line(f"  {card['card_id']} {body} -> {card['tier']}/{card['decision']}"))
    out.append(line("BLOCKERS: " + (", ".join(stage["blockers"]) if stage["blockers"] else "none")))
    out.append(line("OPERATOR ONLY: " + ", ".join(stage["operator_only_actions"])))
    out.append(line(f"STAGE {stage['stage_digest']}"))
    return "\n".join(out)


def handle_repl_epic(text: str, *, workdir: Optional[str] = None, width: int = 78) -> str:
    """The REPL's stage-only handler: compile, stage, render. It never executes a card."""
    from ..engineering_intake import compile_request

    epic = compile_request(text, workdir=workdir or os.getcwd())
    return render_stage(stage_epic(epic), width=width)


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="python3 -m osiris_cli.orchestration.intake_stage",
        description="Compile and render a stage-only intake view. It never dispatches.",
    )
    parser.add_argument("--request", required=True)
    parser.add_argument("--width", type=int, default=78)
    parser.add_argument("--authorization", choices=AUTHORIZATION_STATES, default="NOT_REQUESTED")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        from ..engineering_intake import compile_request

        epic = compile_request(args.request, workdir=os.getcwd())
        sys.stdout.write(render_stage(stage_epic(epic, authorization=args.authorization),
                                      width=args.width) + "\n")
    except ValueError as exc:
        sys.stderr.write(f"REFUSED {type(exc).__name__}: {exc}\n")
        return 2
    return 0
