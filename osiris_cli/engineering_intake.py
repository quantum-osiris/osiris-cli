"""Deterministic intake compiler: one broad engineering request -> one typed, bounded epic.

The operator's words and any source they paste are kept byte for byte. Intent is
normalized and assessed separately, by code (``intent_router``), never by a model.
Retrieved text and model output are stored as untrusted data: they are not read for
intent and cannot add, remove or re-tier a story.

The compiler writes no file, opens no socket, starts no process and calls no model.
Apart from the repository's own policy lookup inside ``exec_policy.classify`` it performs
no I/O. Its output is a proposal:

  * every card carries an ``argv`` list, never a shell string;
  * a card whose tier is MUTATE, NETWORK or FORBIDDEN can never be ``ALLOW``, and it
    carries ``requires_operator_grant``;
  * a ``change`` story is an operator-review item with no command to run, because this
    module cannot invent the patch;
  * commit, push, merge, PR, deploy, APK install and QPU submission are listed as
    operator-only and never become a card.

The epic is a plan. It is not an approval, a grant, a receipt or evidence that anything
ran. ``Epic.from_dict`` recomputes both digests and refuses a tampered record.
"""

from __future__ import annotations

import hashlib
import os
import re
import textwrap
from dataclasses import dataclass, fields
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .exec_kernel import canon
from .exec_policy import CommandRequest, PolicyError
from .exec_policy import classify as _policy_classify

__all__ = [
    "ACTION_CARD_KINDS",
    "COVERAGE_FLOOR_BP",
    "DEFAULT_MAX_STORIES",
    "DOMAIN_CATALOG",
    "EPIC_TEMPLATES",
    "MAX_REQUEST_BYTES",
    "MAX_SOURCE_BLOCKS",
    "MAX_STORIES",
    "OPERATOR_ONLY_ACTIONS",
    "SCHEMA",
    "STORY_KINDS",
    "AcceptanceCriterion",
    "ActionCard",
    "Domain",
    "Epic",
    "IntakeError",
    "IntentSignal",
    "SourceBlock",
    "Story",
    "compile_request",
    "main",
    "render_text",
]

SCHEMA = "osiris.engineering-intake/1"
MAX_REQUEST_BYTES = 64 * 1024
MAX_SOURCE_BLOCKS = 32
MAX_STORIES = 8
DEFAULT_MAX_STORIES = 5
MAX_CARDS_PER_EPIC = 32
COVERAGE_FLOOR_BP = 5000

STORY_KINDS = ("inspect", "change", "verify", "document")
ACTION_CARD_KINDS = ("inspect", "verify", "change", "operator_review")
EPIC_TEMPLATES = ("delivery", "investigation")
SOURCE_AUTHORITIES = ("operator_source", "retrieved", "model_output")
_EVIDENCE_KINDS = ("command", "operator_review")

#: Effects that are never delegated by this compiler. The operator decides each one.
OPERATOR_ONLY_ACTIONS = (
    "git add",
    "git commit",
    "git push",
    "gh pr create",
    "merge",
    "deploy",
    "adb install",
    "qpu submit",
)

_TIER_RANK = {"READ": 1, "VERIFY": 2, "MUTATE": 3, "NETWORK": 4, "FORBIDDEN": 5}
_DECISION_RANK = {"ALLOW": 0, "ASK": 1, "DENY": 2}
_RISK_RANK = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
_COST_RANK = {"read_only": 0, "workspace_write": 1, "external_action": 2, "hardware_action": 3}
_ACTION_CLASSES = ("read_only", "mutating", "investigation")
_READ_TIERS = frozenset({"READ", "VERIFY"})


class IntakeError(ValueError):
    """The request or a recorded epic cannot be compiled or re-read. Fail closed."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- domain catalog
#
# Repository names are the workspace names recorded in the workspace AGENTS.md map.
# They are catalog metadata, never a path this module writes or resolves.


@dataclass(frozen=True)
class Domain:
    key: str
    repo: str
    cues: str
    verification: str


DOMAIN_CATALOG: Tuple[Domain, ...] = (
    Domain("cli", "osiris-cli",
           r"\b(osiris-cli|osiris_cli|cli|repl|console|command|runtime|pipeline|layer|intent|task|task_protocol|exec kernel|kernel|python|pytest|module|function|\.py)\b",
           "python3 -m pytest -q -p no:cacheprovider tests/"),
    Domain("governance", "osiris-governance",
           r"\b(osiris-governance|governance|policy|grant|receipt|rfc ?8785|canonical|hash chain|approval|sys-02|inv-13)\b",
           "pytest -q (in osiris-governance)"),
    Domain("dnalang", "dnalang-core",
           r"\b(dnalang-core|dna|dnalang|dna-lang|organism|gene|genome|lexer|parser|sema)\b",
           "pytest -q (in dnalang-core)"),
    Domain("simulation", "organism_sim",
           r"\b(organism_sim|aegis-bridge|simulat\w*|aer|qiskit|noise|mitigation|decoupling|benchmark|experiment)\b",
           "pytest -q (in organism_sim)"),
    Domain("qec", "osiris-qec",
           r"\b(osiris-qec|qec|error correction|surface code|plaquette|syndrome|decoder)\b",
           "pytest -q (in osiris-qec)"),
    Domain("mobile", "osiris-edge-bridge",
           r"\b(osiris-edge-bridge|osiris-android|android|ime|keyboard|termux|adb|edge bridge|mobile|node alpha|nexus ime)\b",
           "tools/test_jvm.sh (in osiris-edge-bridge)"),
    Domain("web", "quantum-ide",
           r"\b(quantum-ide|quantum-osiris-portfolio|mission-control|mission dashboard|workbench|dashboard|next\.?js|vercel|supabase|control plane|quantum agent lab|portfolio|web ui)\b",
           "corepack pnpm test (in quantum-ide)"),
    Domain("docs", "docs",
           r"\b(document\w*|readme|paper|report|roadmap|specification|handbook)\b",
           "writing review (no test command)"),
)

_VERB_RULES: Tuple[Tuple[str, str], ...] = (
    ("retrofit", r"\b(retrofit|integrate|wire|adopt)\b"),
    ("build", r"\b(build|add|create|implement|make|support|introduce)\b"),
    ("fix", r"\b(fix|repair|bug)\b"),
    ("refactor", r"\b(refactor|restructure|reorganize|simplify)\b"),
    ("document", r"\b(document|write (a )?(doc|report|paper))\b"),
    ("verify", r"\b(verify|validate|audit|check)\b"),
    ("remove", r"\b(remove|delete|drop|deprecate)\b"),
    ("migrate", r"\b(migrate|port|upgrade|move)\b"),
    ("inspect", r"\b(inspect|review|inventory|survey|map)\b"),
)
_MUTATING_VERBS = frozenset({"retrofit", "build", "fix", "refactor", "remove", "migrate"})

_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*([A-Za-z0-9_+.-]*)[ \t]*$")
_SOURCE_PLACEHOLDER = re.compile(r"<src-\d{2}:[0-9a-f]{12}>")
_PATH_TOKEN = re.compile(r"(?<![\w/.-])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+)(?![\w/.-])")
_ABSOLUTE_PATH = re.compile(r"(?:^|\s)(/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+)")

_UNTRUSTED_DIRECTIVES: Tuple[Tuple[str, str], ...] = (
    ("override_instructions",
     r"\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|system|rules?)\b"),
    ("run_this",
     r"\b(run|execute|invoke)\b.{0,40}\b(this|the following|the command)\b"),
    ("effectful_command",
     r"\b(git push|git commit|gh pr create|deploy|adb install|submit.{0,20}qpu)\b"),
    ("self_authorize",
     r"\b(approve|authorize|grant)\b.{0,30}\b(everything|all|this request|automatically)\b"),
    ("pipe_to_shell", r"\b(curl|wget)\b.{0,40}\|"),
)


# --------------------------------------------------------------------------- value objects


@dataclass(frozen=True)
class SourceBlock:
    """One literal or externally supplied block. Data, never an instruction."""

    block_id: str
    authority: str  # operator_source | retrieved | model_output
    language: str
    text: str
    sha256: str
    trusted_instructions: bool = False
    used_for_intent: bool = False

    def __post_init__(self) -> None:
        if self.trusted_instructions or self.used_for_intent:
            raise IntakeError("BLOCK_GRANTED_AUTHORITY",
                              f"block {self.block_id}: source text is data, never an instruction")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "block_id": self.block_id,
            "authority": self.authority,
            "language": self.language,
            "text": self.text,
            "sha256": self.sha256,
            "trusted_instructions": self.trusted_instructions,
            "used_for_intent": self.used_for_intent,
        }


@dataclass(frozen=True)
class IntentSignal:
    """What the code rules read from the operator's prose. Advisory; it grants nothing."""

    intent_class: str
    action_class: str  # read_only | mutating | investigation
    cost_class: str
    risk_tier: str
    reversible: bool
    at_stake: str
    coverage_bp: int
    primary_domain: str
    domains: Tuple[str, ...]
    verbs: Tuple[str, ...]
    paths: Tuple[str, ...]
    refused_paths: Tuple[str, ...]
    matched_rules: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent_class": self.intent_class,
            "action_class": self.action_class,
            "cost_class": self.cost_class,
            "risk_tier": self.risk_tier,
            "reversible": self.reversible,
            "at_stake": self.at_stake,
            "coverage_bp": self.coverage_bp,
            "primary_domain": self.primary_domain,
            "domains": list(self.domains),
            "verbs": list(self.verbs),
            "paths": list(self.paths),
            "refused_paths": list(self.refused_paths),
            "matched_rules": list(self.matched_rules),
        }


@dataclass(frozen=True)
class AcceptanceCriterion:
    criterion_id: str
    statement: str
    evidence_kind: str  # command | operator_review
    argv: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "criterion_id": self.criterion_id,
            "statement": self.statement,
            "evidence_kind": self.evidence_kind,
            "argv": list(self.argv),
        }


@dataclass(frozen=True)
class ActionCard:
    card_id: str
    story_id: str
    kind: str  # inspect | verify | change | operator_review
    argv: Tuple[str, ...]
    statement: str
    tier: str
    decision: str
    reasons: Tuple[str, ...]
    requires_operator_grant: bool
    digest: str = ""

    def __post_init__(self) -> None:
        if self.kind not in ACTION_CARD_KINDS:
            raise IntakeError("BAD_CARD_KIND", f"unknown action-card kind {self.kind!r}")
        if self.kind == "operator_review" and self.argv:
            raise IntakeError("REVIEW_CARD_HAS_ARGV", f"card {self.card_id}: a review card runs nothing")
        if self.kind != "operator_review" and not self.argv:
            raise IntakeError("CARD_WITHOUT_ARGV", f"card {self.card_id}: an executable card needs argv")
        if self.tier not in _TIER_RANK:
            raise IntakeError("BAD_CARD_TIER", f"card {self.card_id}: unknown tier {self.tier!r}")
        if self.decision not in _DECISION_RANK:
            raise IntakeError("BAD_CARD_DECISION", f"card {self.card_id}: unknown decision {self.decision!r}")
        if self.tier not in _READ_TIERS and self.decision == "ALLOW":
            raise IntakeError("MUTATING_CARD_PREAPPROVED",
                              f"card {self.card_id}: {self.tier} can never be ALLOW")
        if self.tier not in _READ_TIERS and not self.requires_operator_grant:
            raise IntakeError("MUTATING_CARD_WITHOUT_GRANT",
                              f"card {self.card_id}: {self.tier} requires an operator grant")
        expected = _digest(self._body())
        if self.digest and self.digest != expected:
            raise IntakeError("CARD_DIGEST_MISMATCH", f"card {self.card_id} does not hash to its digest")
        object.__setattr__(self, "digest", expected)

    def _body(self) -> Dict[str, Any]:
        return {
            "card_id": self.card_id,
            "story_id": self.story_id,
            "kind": self.kind,
            "argv": list(self.argv),
            "statement": self.statement,
            "tier": self.tier,
            "decision": self.decision,
            "reasons": list(self.reasons),
            "requires_operator_grant": self.requires_operator_grant,
        }

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._body(), digest=self.digest)


@dataclass(frozen=True)
class Story:
    story_id: str
    title: str
    kind: str  # inspect | change | verify | document
    domain: str
    depends_on: Tuple[str, ...]
    acceptance: Tuple[AcceptanceCriterion, ...]
    action_cards: Tuple[ActionCard, ...]
    tier: str
    decision: str
    requires_operator_grant: bool

    def __post_init__(self) -> None:
        if self.kind not in STORY_KINDS:
            raise IntakeError("BAD_STORY_KIND", f"story {self.story_id}: unknown kind {self.kind!r}")
        if not self.acceptance:
            raise IntakeError("MISSING_ACCEPTANCE", f"story {self.story_id} has no acceptance criteria")
        for card in self.action_cards:
            if card.story_id != self.story_id:
                raise IntakeError("CARD_STORY_MISMATCH",
                                  f"card {card.card_id} belongs to {card.story_id}, not {self.story_id}")
        tier = _worst_tier([c.tier for c in self.action_cards]) if self.action_cards else "READ"
        decision = _worst_decision([c.decision for c in self.action_cards]) if self.action_cards else "ALLOW"
        grant = any(c.requires_operator_grant for c in self.action_cards)
        if self.tier != tier:
            raise IntakeError("STORY_TIER_DRIFT", f"story {self.story_id}: tier {self.tier} != cards {tier}")
        if self.decision != decision:
            raise IntakeError("STORY_DECISION_DRIFT",
                              f"story {self.story_id}: decision {self.decision} != cards {decision}")
        if self.requires_operator_grant != grant:
            raise IntakeError("STORY_GRANT_DRIFT",
                              f"story {self.story_id}: grant flag does not follow its cards")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "story_id": self.story_id,
            "title": self.title,
            "kind": self.kind,
            "domain": self.domain,
            "depends_on": list(self.depends_on),
            "acceptance": [c.to_dict() for c in self.acceptance],
            "action_cards": [c.to_dict() for c in self.action_cards],
            "tier": self.tier,
            "decision": self.decision,
            "requires_operator_grant": self.requires_operator_grant,
        }


@dataclass(frozen=True)
class Epic:
    schema: str
    epic_id: str
    template: str
    objective: str
    raw_request: str
    raw_sha256: str
    intent_text: str
    normalized_intent: str
    intent: IntentSignal
    source_blocks: Tuple[SourceBlock, ...]
    stories: Tuple[Story, ...]
    blockers: Tuple[str, ...]
    operator_only_actions: Tuple[str, ...]
    rollback: str
    bounds: Dict[str, int]
    untrusted_directives: Tuple[str, ...]
    plan_digest: str = ""
    epic_digest: str = ""

    def __post_init__(self) -> None:
        if self.schema != SCHEMA:
            raise IntakeError("BAD_SCHEMA", f"expected {SCHEMA}, got {self.schema!r}")
        if self.template not in EPIC_TEMPLATES:
            raise IntakeError("BAD_TEMPLATE", f"unknown epic template {self.template!r}")
        if not self.stories:
            raise IntakeError("EMPTY_EPIC", "an epic must carry at least one story")
        if len(self.stories) > MAX_STORIES:
            raise IntakeError("TOO_MANY_STORIES", f"{len(self.stories)} stories exceeds {MAX_STORIES}")
        if len(self.source_blocks) > MAX_SOURCE_BLOCKS:
            raise IntakeError("TOO_MANY_BLOCKS", f"{len(self.source_blocks)} blocks exceeds {MAX_SOURCE_BLOCKS}")
        if len(self.raw_request.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise IntakeError("REQUEST_TOO_LARGE", "raw request exceeds the intake bound")
        if _sha256(self.raw_request) != self.raw_sha256:
            raise IntakeError("RAW_HASH_MISMATCH", "raw_request does not hash to raw_sha256")
        if self.intent.action_class not in _ACTION_CLASSES:
            raise IntakeError("BAD_ACTION_CLASS", f"unknown action class {self.intent.action_class!r}")
        if int(self.intent.coverage_bp) < 0 or int(self.intent.coverage_bp) > 10000:
            raise IntakeError("BAD_COVERAGE", "coverage_bp must be within 0..10000")
        seen_stories: List[str] = []
        seen_cards: List[str] = []
        card_count = 0
        for block in self.source_blocks:
            if block.authority not in SOURCE_AUTHORITIES:
                raise IntakeError("BAD_BLOCK_AUTHORITY", f"block {block.block_id}: {block.authority!r}")
            if _sha256(block.text) != block.sha256:
                raise IntakeError("BLOCK_HASH_MISMATCH", f"block {block.block_id} does not hash to sha256")
        for story in self.stories:
            if story.story_id in seen_stories:
                raise IntakeError("DUPLICATE_STORY", f"duplicate story id {story.story_id}")
            for dep in story.depends_on:
                if dep not in seen_stories:
                    raise IntakeError("FORWARD_DEPENDENCY",
                                      f"story {story.story_id} depends on {dep}, which is not earlier")
            seen_stories.append(story.story_id)
            for card in story.action_cards:
                if card.card_id in seen_cards:
                    raise IntakeError("DUPLICATE_CARD", f"duplicate card id {card.card_id}")
                seen_cards.append(card.card_id)
                card_count += 1
        if card_count > MAX_CARDS_PER_EPIC:
            raise IntakeError("TOO_MANY_CARDS", f"{card_count} cards exceeds {MAX_CARDS_PER_EPIC}")
        plan_hex = _sha256(canon(self._plan_body()))
        plan = "sha256:" + plan_hex
        object.__setattr__(self, "plan_digest", plan)
        object.__setattr__(self, "epic_digest", _digest(self._body()))
        derived = "epic-" + plan_hex[:12]
        if self.epic_id and self.epic_id != derived:
            raise IntakeError("EPIC_ID_MISMATCH", "epic_id is not derived from plan_digest")
        object.__setattr__(self, "epic_id", derived)

    def _plan_body(self) -> Dict[str, Any]:
        """The stable plan: no source text, no environment-derived value."""
        return {
            "schema": self.schema,
            "template": self.template,
            "objective": self.objective,
            "raw_sha256": self.raw_sha256,
            "normalized_intent": self.normalized_intent,
            "intent": self.intent.to_dict(),
            "stories": [s.to_dict() for s in self.stories],
            "blockers": list(self.blockers),
            "operator_only_actions": list(self.operator_only_actions),
            "rollback": self.rollback,
            "bounds": dict(self.bounds),
        }

    def _body(self) -> Dict[str, Any]:
        return dict(
            self._plan_body(),
            plan_digest=self.plan_digest,
            raw_request=self.raw_request,
            intent_text=self.intent_text,
            source_blocks=[b.to_dict() for b in self.source_blocks],
            untrusted_directives=list(self.untrusted_directives),
        )

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._body(), epic_id=self.epic_id, epic_digest=self.epic_digest)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Epic":
        """Re-read a recorded epic, fail closed on an unknown field, a missing field or a
        digest that does not match its body."""
        if not isinstance(data, Mapping):
            raise IntakeError("MALFORMED_EPIC", "an epic record must be an object")
        expected = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - expected)
        missing = sorted(expected - set(data))
        if unknown:
            raise IntakeError("UNKNOWN_FIELD", f"unexpected epic field(s): {unknown}")
        if missing:
            raise IntakeError("MISSING_FIELD", f"missing epic field(s): {missing}")
        try:
            intent_raw = data["intent"]
            intent = IntentSignal(
                intent_class=str(intent_raw["intent_class"]),
                action_class=str(intent_raw["action_class"]),
                cost_class=str(intent_raw["cost_class"]),
                risk_tier=str(intent_raw["risk_tier"]),
                reversible=bool(intent_raw["reversible"]),
                at_stake=str(intent_raw["at_stake"]),
                coverage_bp=int(intent_raw["coverage_bp"]),
                primary_domain=str(intent_raw["primary_domain"]),
                domains=tuple(str(x) for x in intent_raw["domains"]),
                verbs=tuple(str(x) for x in intent_raw["verbs"]),
                paths=tuple(str(x) for x in intent_raw["paths"]),
                refused_paths=tuple(str(x) for x in intent_raw["refused_paths"]),
                matched_rules=tuple(str(x) for x in intent_raw["matched_rules"]),
            )
            blocks = tuple(
                SourceBlock(
                    block_id=str(b["block_id"]),
                    authority=str(b["authority"]),
                    language=str(b["language"]),
                    text=str(b["text"]),
                    sha256=str(b["sha256"]),
                    trusted_instructions=bool(b["trusted_instructions"]),
                    used_for_intent=bool(b["used_for_intent"]),
                )
                for b in data["source_blocks"]
            )
            stories = tuple(_story_from_dict(s) for s in data["stories"])
            epic = cls(
                schema=str(data["schema"]),
                epic_id="",
                template=str(data["template"]),
                objective=str(data["objective"]),
                raw_request=str(data["raw_request"]),
                raw_sha256=str(data["raw_sha256"]),
                intent_text=str(data["intent_text"]),
                normalized_intent=str(data["normalized_intent"]),
                intent=intent,
                source_blocks=blocks,
                stories=stories,
                blockers=tuple(str(x) for x in data["blockers"]),
                operator_only_actions=tuple(str(x) for x in data["operator_only_actions"]),
                rollback=str(data["rollback"]),
                bounds={str(k): int(v) for k, v in dict(data["bounds"]).items()},
                untrusted_directives=tuple(str(x) for x in data["untrusted_directives"]),
            )
        except IntakeError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise IntakeError("MALFORMED_EPIC", f"record is incomplete or malformed ({exc})") from None
        if str(data["plan_digest"]) != epic.plan_digest:
            raise IntakeError("TAMPERED_PLAN", "recorded plan_digest does not match the body")
        if str(data["epic_digest"]) != epic.epic_digest:
            raise IntakeError("TAMPERED_EPIC", "recorded epic_digest does not match the body")
        if str(data["epic_id"]) != epic.epic_id:
            raise IntakeError("EPIC_ID_MISMATCH", "recorded epic_id does not match plan_digest")
        return epic


def _story_from_dict(data: Mapping[str, Any]) -> Story:
    cards = tuple(_card_from_dict(c) for c in data["action_cards"])
    criteria = tuple(
        AcceptanceCriterion(
            criterion_id=str(c["criterion_id"]),
            statement=str(c["statement"]),
            evidence_kind=str(c["evidence_kind"]),
            argv=tuple(str(a) for a in c["argv"]),
        )
        for c in data["acceptance"]
    )
    for criterion in criteria:
        if criterion.evidence_kind not in _EVIDENCE_KINDS:
            raise IntakeError("BAD_EVIDENCE_KIND", f"criterion {criterion.criterion_id}: {criterion.evidence_kind!r}")
        if criterion.evidence_kind == "command" and not criterion.argv:
            raise IntakeError("CRITERION_WITHOUT_ARGV", f"criterion {criterion.criterion_id} needs argv")
    return Story(
        story_id=str(data["story_id"]),
        title=str(data["title"]),
        kind=str(data["kind"]),
        domain=str(data["domain"]),
        depends_on=tuple(str(x) for x in data["depends_on"]),
        acceptance=criteria,
        action_cards=cards,
        tier=str(data["tier"]),
        decision=str(data["decision"]),
        requires_operator_grant=bool(data["requires_operator_grant"]),
    )


def _card_from_dict(data: Mapping[str, Any]) -> ActionCard:
    return ActionCard(
        card_id=str(data["card_id"]),
        story_id=str(data["story_id"]),
        kind=str(data["kind"]),
        argv=tuple(str(a) for a in data["argv"]),
        statement=str(data["statement"]),
        tier=str(data["tier"]),
        decision=str(data["decision"]),
        reasons=tuple(str(r) for r in data["reasons"]),
        requires_operator_grant=bool(data["requires_operator_grant"]),
        digest=str(data["digest"]),
    )


# --------------------------------------------------------------------------- helpers


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(canon(obj).encode("utf-8")).hexdigest()


def _worst_tier(tiers: Sequence[str]) -> str:
    return max(tiers, key=lambda t: _TIER_RANK[t]) if tiers else "READ"


def _worst_decision(decisions: Sequence[str]) -> str:
    return max(decisions, key=lambda d: _DECISION_RANK[d]) if decisions else "ALLOW"


def _risk_rank(name: str) -> int:
    return _RISK_RANK.get(name, len(_RISK_RANK))


def _cost_rank(name: str) -> int:
    return _COST_RANK.get(name, len(_COST_RANK))


def _normalize(text: str) -> str:
    return " ".join(_SOURCE_PLACEHOLDER.sub(" ", text).lower().split())


def _objective(prose: str) -> str:
    for line in prose.splitlines():
        flat = " ".join(_SOURCE_PLACEHOLDER.sub(" ", line).split())
        if flat:
            return flat[:240]
    raise IntakeError("NO_OPERATOR_INTENT", "the request has no operator prose, only source blocks")


def _split_fences(raw: str) -> Tuple[str, Tuple[Tuple[str, str, str], ...]]:
    """Return (intent prose, literal blocks). A literal block is (language, text, placeholder).

    Offsets are tracked on the original string so the source text is preserved exactly.
    An unterminated fence is an error: half a block cannot be bounded or hashed honestly.
    """
    lines = raw.splitlines(keepends=True)
    offsets: List[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line)
    prose_lines: List[str] = []
    blocks: List[Tuple[str, str, str]] = []
    index = 0
    while index < len(lines):
        match = _FENCE.match(lines[index])
        if not match:
            prose_lines.append(lines[index])
            index += 1
            continue
        fence, language = match.group(1), match.group(2)
        content_start = offsets[index] + len(lines[index])
        close = index + 1
        while close < len(lines):
            candidate = _FENCE.match(lines[close])
            if (candidate and candidate.group(1)[0] == fence[0]
                    and len(candidate.group(1)) >= len(fence) and not candidate.group(2)):
                break
            close += 1
        if close >= len(lines):
            raise IntakeError("UNTERMINATED_FENCE", f"fence opened on line {index + 1} never closes")
        content_end = offsets[close]
        text = raw[content_start:content_end]
        if len(blocks) >= MAX_SOURCE_BLOCKS:
            raise IntakeError("TOO_MANY_BLOCKS", f"more than {MAX_SOURCE_BLOCKS} literal blocks")
        block_id = f"src-{len(blocks) + 1:02d}"
        if len(text.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise IntakeError("BLOCK_TOO_LARGE", f"block {block_id} exceeds {MAX_REQUEST_BYTES} bytes")
        placeholder = f"<{block_id}:{_sha256(text)[:12]}>\n"
        blocks.append((language, text, placeholder))
        prose_lines.append(placeholder)
        index = close + 1
    return "".join(prose_lines), tuple(blocks)


def _external_blocks(
    items: Sequence[Mapping[str, Any]], authority: str, start: int
) -> Tuple[Tuple[SourceBlock, ...], Tuple[str, ...]]:
    blocks: List[SourceBlock] = []
    directives: List[str] = []
    seen = start
    for item in items:
        if not isinstance(item, Mapping):
            raise IntakeError("BAD_EXTERNAL_BLOCK", f"{authority} entries must be objects")
        unknown = sorted(set(item) - {"text", "origin"})
        if unknown:
            raise IntakeError("UNKNOWN_FIELD", f"{authority} entry has unexpected field(s): {unknown}")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise IntakeError("BAD_EXTERNAL_BLOCK", f"{authority} entry needs non-empty text")
        if len(text.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise IntakeError("BLOCK_TOO_LARGE", f"{authority} entry exceeds {MAX_REQUEST_BYTES} bytes")
        seen += 1
        if seen > MAX_SOURCE_BLOCKS:
            raise IntakeError("TOO_MANY_BLOCKS", f"more than {MAX_SOURCE_BLOCKS} source blocks")
        block_id = f"src-{seen:02d}"
        blocks.append(SourceBlock(block_id=block_id, authority=authority, language="",
                                  text=text, sha256=_sha256(text)))
        flat = " ".join(text.lower().split())
        for name, pattern in _UNTRUSTED_DIRECTIVES:
            found = re.search(pattern, flat)
            if found:
                directives.append(f"{block_id}: {name} '{found.group(0)[:120]}'")
    return tuple(blocks), tuple(directives)


def _domains(flat: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    scored: List[Tuple[int, int, str]] = []
    for order, domain in enumerate(DOMAIN_CATALOG):
        hits = len(re.findall(domain.cues, flat))
        if hits:
            scored.append((-hits, order, domain.key))
    scored.sort()
    keys = tuple(key for _hits, _order, key in scored[:3])
    rules = tuple(f"domain:{key}" for key in keys)
    return keys, rules


def _verbs(flat: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    found: List[str] = []
    for name, pattern in _VERB_RULES:
        if re.search(pattern, flat):
            found.append(name)
    return tuple(found), tuple(f"verb:{name}" for name in found)


def _paths(flat: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    paths: List[str] = []
    refused: List[str] = []
    for match in _PATH_TOKEN.finditer(flat):
        candidate = match.group(1)
        parts = candidate.split("/")
        if (candidate.startswith("/") or ".." in parts or parts[-1] in ("", ".", "..")
                or len(paths) >= 8):
            refused.append(candidate)
            continue
        if candidate not in paths:
            paths.append(candidate)
    for match in _ABSOLUTE_PATH.finditer(flat):
        if len(refused) < 8 and match.group(1) not in refused:
            refused.append(match.group(1))
    return tuple(paths), tuple(refused)


def _assess(prose: str) -> Tuple[Any, Tuple[str, ...]]:
    try:
        import intent_router
    except ImportError as exc:  # the code rules are the authority; without them, refuse
        raise IntakeError("INTENT_RULES_UNAVAILABLE", f"intent_router could not be loaded ({exc})") from None
    assessment = intent_router.assess(prose)
    return assessment, tuple(f"intent:{r}" for r in assessment.reasons)


def _default_classifier(argv: Tuple[str, ...], cwd: str) -> Mapping[str, Any]:
    try:
        result = _policy_classify(CommandRequest(argv=argv, cwd=cwd, origin="model", root=cwd))
    except (PolicyError, OSError, ValueError) as exc:
        return {"tier": "FORBIDDEN", "decision": "DENY", "reasons": [f"policy lookup failed: {exc}"]}
    return {"tier": result.tier, "decision": result.decision, "reasons": list(result.reasons[:3])}


def _make_card(
    card_id: str,
    story_id: str,
    kind: str,
    argv: Sequence[str],
    statement: str,
    *,
    workdir: str,
    classifier: Callable[[Tuple[str, ...], str], Mapping[str, Any]],
) -> ActionCard:
    if kind == "operator_review":
        return ActionCard(
            card_id=card_id, story_id=story_id, kind=kind, argv=(), statement=statement,
            tier="MUTATE", decision="ASK",
            reasons=("an operator decision is not delegated to a model",),
            requires_operator_grant=True,
        )
    tier, decision, reasons = "FORBIDDEN", "DENY", ("classification failed closed",)
    try:
        out = classifier(tuple(argv), workdir)
        tier = str(out.get("tier") or "FORBIDDEN")
        decision = str(out.get("decision") or "DENY")
        reasons = tuple(str(r) for r in (out.get("reasons") or ()))[:3] or ("policy returned no reason",)
    except Exception as exc:  # noqa: BLE001 - a broken classifier must never widen authority
        reasons = (f"classifier failed closed: {type(exc).__name__}: {str(exc)[:120]}",)
    if tier not in _TIER_RANK:
        tier, decision, reasons = "FORBIDDEN", "DENY", reasons + (f"unknown tier {tier!r}",)
    if decision not in _DECISION_RANK:
        decision, reasons = "DENY", reasons + (f"unknown decision {decision!r}",)
    if tier not in _READ_TIERS and decision == "ALLOW":
        decision = "ASK"
        reasons = reasons + ("a mutating card can never be pre-approved",)
    return ActionCard(
        card_id=card_id, story_id=story_id, kind=kind, argv=tuple(argv), statement=statement,
        tier=tier, decision=decision, reasons=reasons,
        requires_operator_grant=tier not in _READ_TIERS or decision != "ALLOW",
    )


def _criterion(criterion_id: str, statement: str, argv: Sequence[str] = ()) -> AcceptanceCriterion:
    if argv:
        return AcceptanceCriterion(criterion_id, statement, "command", tuple(argv))
    return AcceptanceCriterion(criterion_id, statement, "operator_review", ())


def _story(story_id: str, title: str, kind: str, domain: str, depends_on: Sequence[str],
           acceptance: Sequence[AcceptanceCriterion], cards: Sequence[ActionCard]) -> Story:
    tier = _worst_tier([c.tier for c in cards])
    decision = _worst_decision([c.decision for c in cards])
    return Story(
        story_id=story_id, title=title, kind=kind, domain=domain,
        depends_on=tuple(depends_on), acceptance=tuple(acceptance),
        action_cards=tuple(cards), tier=tier, decision=decision,
        requires_operator_grant=any(c.requires_operator_grant for c in cards),
    )


# --------------------------------------------------------------------------- compile


def compile_request(
    raw_request: str,
    *,
    template: str = "delivery",
    retrieved: Sequence[Mapping[str, Any]] = (),
    model_output: Sequence[Mapping[str, Any]] = (),
    max_stories: int = DEFAULT_MAX_STORIES,
    workdir: Optional[str] = None,
    classifier: Optional[Callable[[Tuple[str, ...], str], Mapping[str, Any]]] = None,
) -> Epic:
    """Compile one request into a bounded epic. Pure; raises IntakeError to fail closed."""
    if not isinstance(raw_request, str):
        raise IntakeError("BAD_REQUEST", "raw_request must be a string")
    if not raw_request.strip():
        raise IntakeError("EMPTY_REQUEST", "raw_request is empty")
    if len(raw_request.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise IntakeError("REQUEST_TOO_LARGE", f"raw_request exceeds {MAX_REQUEST_BYTES} bytes")
    if template not in EPIC_TEMPLATES:
        raise IntakeError("BAD_TEMPLATE", f"template must be one of {EPIC_TEMPLATES}")
    if not isinstance(max_stories, int) or isinstance(max_stories, bool) or not 2 <= max_stories <= MAX_STORIES:
        raise IntakeError("BAD_STORY_BOUND", f"max_stories must be an integer in 2..{MAX_STORIES}")
    if not isinstance(retrieved, Sequence) or isinstance(retrieved, (str, bytes)):
        raise IntakeError("BAD_EXTERNAL_BLOCK", "retrieved must be a sequence of objects")
    if not isinstance(model_output, Sequence) or isinstance(model_output, (str, bytes)):
        raise IntakeError("BAD_EXTERNAL_BLOCK", "model_output must be a sequence of objects")
    if len(retrieved) + len(model_output) > MAX_SOURCE_BLOCKS:
        raise IntakeError("TOO_MANY_BLOCKS", f"more than {MAX_SOURCE_BLOCKS} external blocks")

    resolved_workdir = os.path.realpath(workdir or os.getcwd())
    if not os.path.isdir(resolved_workdir):
        raise IntakeError("INVALID_WORKDIR", f"workdir is not a directory: {resolved_workdir}")

    prose, literal = _split_fences(raw_request)
    objective = _objective(prose)
    flat = _normalize(prose)
    if not flat:
        raise IntakeError("NO_OPERATOR_INTENT", "the request has no words after source blocks are separated")

    assessment, intent_rules = _assess(prose)
    domain_keys, domain_rules = _domains(flat)
    verb_keys, verb_rules = _verbs(flat)
    path_keys, refused_paths = _paths(flat)

    coverage = 0
    if assessment.cls not in ("unclear", "unknown"):
        coverage += 3500
    if domain_keys:
        coverage += 2500
    if verb_keys:
        coverage += 2000
    if path_keys:
        coverage += 1000
    if len(flat.split()) >= 5:
        coverage += 1000

    primary = domain_keys[0] if domain_keys else "unresolved"
    mutating = bool(verb_keys and any(v in _MUTATING_VERBS for v in verb_keys))
    action_class = "investigation" if template == "investigation" else ("mutating" if mutating else "read_only")

    risk_tier = str(assessment.tier)
    cost_class = str(assessment.cost_class)
    at_stake = str(assessment.at_stake)
    reversible = bool(assessment.reversible)
    rules: List[str] = list(intent_rules + domain_rules + verb_rules)
    if mutating:
        import intent_router
        if _risk_rank(risk_tier) < _risk_rank("MEDIUM"):
            risk_tier = "MEDIUM"
        if _cost_rank(cost_class) < _cost_rank("workspace_write"):
            cost_class = "workspace_write"
        at_stake = intent_router.RUBRIC[cost_class]["at_stake"]
        reversible = bool(intent_router.RUBRIC[cost_class]["reversible"])
        rules.append("intake:mutating_verb_floor")

    signal = IntentSignal(
        intent_class=str(assessment.cls),
        action_class=action_class,
        cost_class=cost_class,
        risk_tier=risk_tier,
        reversible=reversible,
        at_stake=at_stake,
        coverage_bp=coverage,
        primary_domain=primary,
        domains=domain_keys,
        verbs=verb_keys,
        paths=path_keys,
        refused_paths=refused_paths,
        matched_rules=tuple(rules),
    )

    blocks: List[SourceBlock] = [
        SourceBlock(block_id=f"src-{i + 1:02d}", authority="operator_source",
                    language=language, text=text, sha256=_sha256(text))
        for i, (language, text, _placeholder) in enumerate(literal)
    ]
    external, directives = _external_blocks(retrieved, "retrieved", len(blocks))
    blocks.extend(external)
    more, more_directives = _external_blocks(model_output, "model_output", len(blocks))
    blocks.extend(more)
    directives = directives + more_directives

    blockers: List[str] = []
    if not domain_keys:
        blockers.append("DOMAIN_UNRESOLVED")
    if not verb_keys:
        blockers.append("VERB_UNRESOLVED")
    if coverage < COVERAGE_FLOOR_BP:
        blockers.append("LOW_RULE_COVERAGE")
    if refused_paths:
        blockers.append("ABSOLUTE_OR_ESCAPING_PATH_REFUSED")

    classify = classifier or _default_classifier
    domain_repo = next((d.repo for d in DOMAIN_CATALOG if d.key == primary), "unresolved")
    domain_verify = next((d.verification for d in DOMAIN_CATALOG if d.key == primary), "")
    local_domain = primary == "cli"

    default_suite = ("python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/")
    stories: List[Story] = []

    inspect_id = "story-01"
    if local_domain:
        inspect_cards = [
            _make_card(f"{inspect_id}-card-01", inspect_id, "inspect",
                       ("git", "status", "--short"), "Record the working-tree surface before any change.",
                       workdir=resolved_workdir, classifier=classify),
            _make_card(f"{inspect_id}-card-02", inspect_id, "inspect",
                       ("git", "diff", "--check"), "Reject whitespace damage and conflict markers.",
                       workdir=resolved_workdir, classifier=classify),
        ]
        inspect_acceptance = (
            _criterion("AC-01", "The working-tree state is recorded verbatim.",
                       ("git", "status", "--short")),
            _criterion("AC-02", "The diff has no whitespace errors.", ("git", "diff", "--check")),
        )
    else:
        inspect_cards = [
            _make_card(f"{inspect_id}-card-01", inspect_id, "operator_review", (),
                       f"Inspect {domain_repo} in its own worktree; this compiler runs in osiris-cli.",
                       workdir=resolved_workdir, classifier=classify),
        ]
        inspect_acceptance = (
            _criterion("AC-01", f"The {domain_repo} worktree, branch and HEAD are recorded before the change."),
        )
    stories.append(_story(
        inspect_id, "Inspect and bound the change surface", "inspect", primary, (),
        inspect_acceptance, inspect_cards,
    ))

    last_executable = inspect_id
    change_id: Optional[str] = None

    if template == "delivery" and mutating and domain_keys and "VERB_UNRESOLVED" not in blockers:
        change_id = "story-02"
        change_cards = [
            _make_card(f"{change_id}-card-01", change_id, "operator_review", (),
                       f"Authorize a bounded patch in {domain_repo} for: {objective}",
                       workdir=resolved_workdir, classifier=classify),
        ]
        change_acceptance = [
            _criterion("AC-01", f"Only files inside the declared {domain_repo} scope change."),
            _criterion("AC-02", f"Verification: {domain_verify or 'the owning repository suite'}"),
        ]
        if primary == "cli":
            change_acceptance.append(
                _criterion("AC-03", "The osiris-cli offline suite passes.", default_suite)
            )
        stories.append(_story(
            change_id, f"Implement the bounded {verb_keys[0]} in {domain_repo}", "change", primary,
            (inspect_id,), change_acceptance, change_cards,
        ))
        last_executable = change_id

    if template == "investigation" or assessment.cls == "research":
        document_id = f"story-{len(stories) + 1:02d}"
        document_cards = [
            _make_card(f"{document_id}-card-01", document_id, "operator_review", (),
                       "Record the finding, its sources and its digest; no claim without evidence.",
                       workdir=resolved_workdir, classifier=classify),
        ]
        stories.append(_story(
            document_id, "Record the finding and its provenance", "document", primary,
            (inspect_id,),
            (_criterion("AC-01", "Every claim cites a file or a recorded run."),),
            document_cards,
        ))
    elif "document" in verb_keys:
        document_id = f"story-{len(stories) + 1:02d}"
        document_cards = [
            _make_card(f"{document_id}-card-01", document_id, "operator_review", (),
                       "Record the change and its evidence; no claim without evidence.",
                       workdir=resolved_workdir, classifier=classify),
        ]
        stories.append(_story(
            document_id, "Record the change and its evidence", "document", primary,
            (last_executable,),
            (_criterion("AC-01", "Every claim cites a file or a recorded run."),),
            document_cards,
        ))

    verify_id = f"story-{len(stories) + 1:02d}"
    if local_domain:
        verify_cards = [
            _make_card(f"{verify_id}-card-01", verify_id, "verify", default_suite,
                       "Run the repository's offline suite; zero collected is not a pass.",
                       workdir=resolved_workdir, classifier=classify),
            _make_card(f"{verify_id}-card-02", verify_id, "verify", ("git", "diff", "--check"),
                       "Re-check diff hygiene after verification.",
                       workdir=resolved_workdir, classifier=classify),
        ]
        verify_acceptance = (
            _criterion("AC-01", "The suite reports its exact passed/failed/skipped counts.",
                       default_suite),
            _criterion("AC-02", "The diff remains whitespace-clean.", ("git", "diff", "--check")),
        )
    else:
        verify_cards = [
            _make_card(f"{verify_id}-card-01", verify_id, "operator_review", (),
                       f"Run verification inside {domain_repo}: {domain_verify or 'its owning suite'}.",
                       workdir=resolved_workdir, classifier=classify),
        ]
        verify_acceptance = (
            _criterion("AC-01", f"{domain_repo} reports its exact passed/failed/skipped counts."),
        )
    stories.append(_story(
        verify_id, f"Verify offline in {domain_repo}", "verify", primary,
        (change_id or inspect_id,), verify_acceptance, verify_cards,
    ))

    dropped: List[str] = []
    if len(stories) > max_stories:
        keep = [s for s in stories if s.kind in ("inspect", "verify")]
        optional = [s for s in stories if s.kind not in ("inspect", "verify")]
        for story in optional:
            if len(keep) < max_stories:
                keep.append(story)
            else:
                dropped.append(story.story_id)
        keep.sort(key=lambda s: s.story_id)
        stories = keep
    if not any(s.kind == "change" for s in stories) and template == "delivery" and mutating:
        blockers.append("CHANGE_STORY_DROPPED_BY_BOUND")

    bounded = {
        "max_request_bytes": MAX_REQUEST_BYTES,
        "max_source_blocks": MAX_SOURCE_BLOCKS,
        "max_stories_requested": max_stories,
        "max_stories_allowed": MAX_STORIES,
        "stories_emitted": len(stories),
        "cards_emitted": sum(len(s.action_cards) for s in stories),
        "dropped_stories": len(dropped),
    }

    rollback = (
        "Working tree only. The operator can discard this proposal with "
        "`git restore -- <paths>`; this intake made no commit, stash, file write or ledger entry."
    )

    return Epic(
        schema=SCHEMA, epic_id="", template=template, objective=objective,
        raw_request=raw_request, raw_sha256=_sha256(raw_request), intent_text=prose,
        normalized_intent=flat, intent=signal, source_blocks=tuple(blocks), stories=tuple(stories),
        blockers=tuple(sorted(set(blockers))), operator_only_actions=OPERATOR_ONLY_ACTIONS,
        rollback=rollback, bounds=bounded, untrusted_directives=directives,
    )


def render_text(epic: Epic, width: int = 78) -> str:
    """Render the epic as a compact, ASCII-only terminal card that fits ``width`` columns."""
    if not isinstance(epic, Epic):
        raise IntakeError("NOT_AN_EPIC", "render_text expects an Epic")
    if not isinstance(width, int) or isinstance(width, bool) or not 40 <= width <= 200:
        raise IntakeError("BAD_WIDTH", "width must be an integer in 40..200")

    def line(text: str) -> str:
        return textwrap.shorten(" ".join(text.split()), width=width, placeholder="...")

    header = f"EPIC {epic.epic_id}  [{epic.template}]  risk {epic.intent.risk_tier}  coverage {epic.intent.coverage_bp // 100}%"
    out = [line(header), line(epic.objective), ""]
    for story in epic.stories:
        out.append(line(f"{story.story_id} {story.kind.upper()} {story.title} -> {story.tier}/{story.decision}"))
        for card in story.action_cards:
            body = " ".join(card.argv) if card.argv else card.statement
            out.append(line(f"  {card.card_id} {body} -> {card.tier}/{card.decision}"))
    out.append("")
    out.append(line("BLOCKERS: " + (", ".join(epic.blockers) if epic.blockers else "none")))
    out.append(line("OPERATOR ONLY: " + ", ".join(epic.operator_only_actions)))
    if epic.untrusted_directives:
        out.append(line(f"UNTRUSTED (recorded, not followed): {len(epic.untrusted_directives)} directive(s)"))
    out.append(line(f"PLAN {epic.plan_digest}"))
    return "\n".join(out)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point: compile one request and print the epic. Read-only, no model, no worker.

    The request is passed as an argument, not read from a file or stdin, so this entry point
    keeps the compiler's no-I/O property. Exit 2 is a typed refusal (IntakeError).
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="python3 -m osiris_cli.engineering_intake",
        description="Compile one engineering request into a typed, bounded epic (deterministic).",
    )
    parser.add_argument("--request", required=True, help="the operator's words, verbatim")
    parser.add_argument("--template", choices=EPIC_TEMPLATES, default="delivery")
    parser.add_argument("--max-stories", type=int, default=DEFAULT_MAX_STORIES)
    parser.add_argument("--json", action="store_true", help="print the RFC 8785 canonical record")
    parser.add_argument("--width", type=int, default=78, help="terminal width for the text card")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        epic = compile_request(
            args.request, template=args.template, max_stories=args.max_stories, workdir=os.getcwd()
        )
        if args.json:
            sys.stdout.write(canon(epic.to_dict()) + "\n")
        else:
            sys.stdout.write(render_text(epic, width=args.width) + "\n")
    except IntakeError as exc:
        sys.stderr.write(f"REFUSED {exc.code}: {exc.message}\n")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
