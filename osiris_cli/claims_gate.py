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

CLI:  python -m osiris_cli.claims_gate [--commit-msg] FILE...
      exit 0 = clean, 1 = blocked, 2 = usage/read error
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import List, Sequence, Tuple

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
