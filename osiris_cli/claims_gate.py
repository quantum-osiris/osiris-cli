"""SYS-024 artifact firewall: block affirmative use of retracted constants in commit
messages, Markdown reports and Zenodo manifests; let explicit retractions through.

Rule: a sentence that contains a retracted constant passes only if the same sentence
carries an explicit retraction marker (RETRACTED, refuted, erratum/errata, withdrawn,
superseded, not supported, NOT_MEASURED, or the register verdict ARTIFACT in capitals).
Generic negation ("no", "not", "null") is deliberately NOT a marker: "51.843 is not a
coincidence" asserts the constant.

Sentences are split at [.!?] followed by whitespace, and at line breaks, so a decimal
like 51.843 stays inside its sentence. Code fences are scanned too (fail closed).

Not covered: the spec's "unverified ... 4-backend totals" has no defined pattern.

Research claims (S118): `scan_research_claims` adds item-aware screens for the research lifecycle's
CLAIMS_FIREWALL gate, on top of the retracted constants: quantum advantage, novelty, certainty
("proves", "robust", "conclusive"), equivalence asserted from a nonsignificant difference (unless the
sentence names an equivalence test), hardware language for a simulator item, and every number that
does not appear in the frozen analysis. A rule is waived only when a negation precedes the match in
its sentence ("we do not claim quantum advantage"). This is a deterministic screen, not a semantic
judge; the archived claims still need the operator's sign-off. `scan_text` and the commit-message
hook are unchanged.

CLI:  python -m osiris_cli.claims_gate [--commit-msg] FILE...
      exit 0 = clean, 1 = blocked, 2 = usage/read error
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import List, Optional, Sequence, Set, Tuple

RETRACTED_CONSTANTS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("THETA_LOCK", re.compile(r"(?<![\d.])51\.843(?!\d)")),
    ("F_MAX", re.compile(r"(?<![\d.])0\.97871(?!\d)")),
    ("LAMBDA_PHI", re.compile(r"(?<![\d.])2\.176435(?!\d)")),
    ("ENTROPY_SUPPRESSION_Z29", re.compile(r"ENTROPY_SUPPRESSION_Z29", re.I)),
    ("SHOTS_740K", re.compile(r"(?<![\d,.])740(?:,000|000|\s*[kK])\s*(?:-\s*)?shots?\b", re.I)),
)

_MARKER_CI = re.compile(
    r"\b(?:retract\w*|refut\w*|errat(?:um|a)|withdrawn|superseded|not[\s_]+supported|"
    r"not[\s_]+measured|disproven|invalidated)\b", re.I)
_MARKER_CAPS = re.compile(r"\bARTIFACT\b")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_SCISSORS = "# ------------------------ >8 ------------------------"


@dataclass(frozen=True)
class ClaimHit:
    constant_id: str
    line_no: int
    sentence: str


def _is_retraction(sentence: str) -> bool:
    return bool(_MARKER_CI.search(sentence) or _MARKER_CAPS.search(sentence))


def scan_text(text: str) -> List[ClaimHit]:
    hits: List[ClaimHit] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for sentence in _SENTENCE_SPLIT.split(line):
            if not sentence.strip():
                continue
            for cid, rx in RETRACTED_CONSTANTS:
                if rx.search(sentence) and not _is_retraction(sentence):
                    hits.append(ClaimHit(cid, line_no, sentence.strip()[:160]))
    return hits


RESEARCH_RULES: Tuple[Tuple[str, re.Pattern, str], ...] = (
    ("QUANTUM_ADVANTAGE", re.compile(r"\bquantum[\s-]+(?:advantage|supremacy|speed[\s-]?ups?)\b", re.I), "any"),
    ("NOVELTY", re.compile(r"\b(?:first[\s-]+ever|for\s+the\s+first\s+time|world'?s\s+first|unprecedented|"
                           r"breakthrough|novel)\b", re.I), "any"),
    ("CERTAINTY", re.compile(r"\b(?:prove[sn]?|proof\s+(?:of|that)|conclusive(?:ly)?|definitive(?:ly)?|"
                             r"robust(?:ly|ness)?)\b", re.I), "any"),
    ("EQUIVALENCE_FROM_NONSIGNIFICANCE", re.compile(r"\b(?:equivalen(?:t|ce)|no\s+difference|did\s+not\s+differ|"
                                                    r"indistinguishable)\b", re.I), "any"),
    ("HARDWARE_CLAIM_FOR_SIMULATOR", re.compile(
        r"\b(?:on|using|via)\s+(?:an?\s+|the\s+)?(?:real\s+|physical\s+)?(?:quantum\s+)?(?:hardware|QPU|"
        r"quantum\s+(?:computer|processor|device))\b|\bibm_[a-z0-9]+\b|\bHARDWARE_ATTESTED\b|"
        r"\bphysical\s+(?:execution|device|qubits?)\b", re.I), "simulator"),
)
_NEGATION_BEFORE = re.compile(r"\b(?:no|not|never|without|cannot|nor|neither)\b(?!\s+only\b)(?:\W+\w+){0,5}\W*$",
                              re.I)
_EQUIVALENCE_TEST = re.compile(r"\b(?:TOST|equivalence\s+(?:test|margin|bound)s?)\b", re.I)
_NUMBER = re.compile(r"(?<![\w.\-])(\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)(?!\w|\.\d)")


def _norm_number(token: str) -> Optional[Decimal]:
    try:
        return Decimal(token).normalize()
    except InvalidOperation:
        return None


def _numbers(text: str) -> Set[Decimal]:
    return {d for d in (_norm_number(t) for t in _NUMBER.findall(text)) if d is not None}


def scan_research_claims(text: str, *, execution_target: str,
                         analysis_text: Optional[str] = None) -> List[ClaimHit]:
    """Retracted constants plus the research screens above. With `analysis_text`, every number in an
    affirmative sentence must appear in it (single-digit integers excepted: enumerations, not results)."""
    hits = scan_text(text)
    measured = _numbers(analysis_text) if analysis_text is not None else None
    for line_no, line in enumerate(text.splitlines(), 1):
        for sentence in _SENTENCE_SPLIT.split(line):
            if not sentence.strip():
                continue
            for rule_id, rx, applies in RESEARCH_RULES:
                if applies not in ("any", execution_target):
                    continue
                for m in rx.finditer(sentence):
                    if _NEGATION_BEFORE.search(sentence[:m.start()]):
                        continue
                    if rule_id == "EQUIVALENCE_FROM_NONSIGNIFICANCE" and _EQUIVALENCE_TEST.search(sentence):
                        continue
                    hits.append(ClaimHit(rule_id, line_no, sentence.strip()[:160]))
                    break
            if measured is None or _is_retraction(sentence):
                continue
            for token in _NUMBER.findall(sentence):
                d = _norm_number(token)
                if d is None or (d == d.to_integral_value() and 0 <= d <= 9):
                    continue
                if d not in measured:
                    hits.append(ClaimHit(f"NUMBER_NOT_IN_ANALYSIS:{token}", line_no, sentence.strip()[:160]))
    return hits


def strip_commit_comments(message: str) -> str:
    """Drop git comment lines and everything below the verbose-commit scissors line."""
    kept = []
    for line in message.splitlines():
        if line.startswith(_SCISSORS):
            break
        if not line.startswith("#"):
            kept.append(line)
    return "\n".join(kept)


class ClaimsFirewallViolation(Exception):
    def __init__(self, hits: Sequence[ClaimHit]) -> None:
        super().__init__(f"{len(hits)} affirmative retracted-constant mention(s)")
        self.hits = list(hits)


def enforce(text: str) -> None:
    hits = scan_text(text)
    if hits:
        raise ClaimsFirewallViolation(hits)


def main(argv: Sequence[str]) -> int:
    args = list(argv)
    commit_mode = "--commit-msg" in args
    paths = [a for a in args if a != "--commit-msg"]
    if not paths:
        print("usage: python -m osiris_cli.claims_gate [--commit-msg] FILE...", file=sys.stderr)
        return 2
    blocked = False
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            return 2
        if commit_mode:
            text = strip_commit_comments(text)
        for hit in scan_text(text):
            blocked = True
            print(f"{path}:{hit.line_no}: SYS-024 {hit.constant_id}: {hit.sentence}")
    return 1 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
