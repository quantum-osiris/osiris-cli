"""What happened to an operation, in one word, and what a conversational reply may claim about it (P0-05).

Observed: the conversational mentor said it had inspected GitHub when no GitHub call and no
receipt existed, and it discussed a G0 experiment candidate after the experiment form had
reported "Brief cancelled -- nothing saved". A model's sentence is not evidence that work
happened. Operational facts come from code: what the operator did (this module's session
record) and what the deterministic probes ran this exchange (their receipts).

States:

- REQUESTED: the operator asked for it. Nothing ran yet.
- PROPOSED: a candidate exists and waits for approval.
- EXECUTED: it ran and produced a receipt.
- VERIFIED: an independent check of the result passed.
- FAILED: it ran and failed, or was refused.
- CANCELED: the operator stopped it and nothing was kept.
- NOT_RUN: no execution is on record. This is the state of any claim without a receipt.

``note()`` keeps a short in-memory record for the current session, so the grounding audit
can tell the model what is on record and catch replies that contradict it. It is not a task
store: nothing here is persisted (task runs live in tasks/task_runs.jsonl, exchanges in
living/exchanges.jsonl), and it holds only what deterministic code reported.
"""
from __future__ import annotations

import re
import time
from collections import deque
from typing import Deque, Dict, List, Optional, Sequence, Tuple

STATES = ("REQUESTED", "PROPOSED", "EXECUTED", "VERIFIED", "FAILED", "CANCELED", "NOT_RUN")
#: States in which the operation's product does not exist.
NOTHING_EXISTS = ("CANCELED", "NOT_RUN", "FAILED")

_SESSION: Deque[Dict[str, object]] = deque(maxlen=50)


def note(subject: str, state: str, detail: str = "") -> Dict[str, object]:
    """Record what deterministic code just observed about an operation in this session."""
    if state not in STATES:
        raise ValueError(f"unknown operation state {state!r}; one of {', '.join(STATES)}")
    row = {"subject": str(subject).strip(), "state": state, "detail": str(detail).strip(),
           "ts": time.time()}
    _SESSION.append(row)
    return row


def latest(subject: str) -> Optional[Dict[str, object]]:
    for row in reversed(_SESSION):
        if row["subject"] == subject:
            return row
    return None


def session_records() -> List[Dict[str, object]]:
    """The latest record per subject, oldest first."""
    seen: Dict[str, Dict[str, object]] = {}
    for row in _SESSION:
        seen.pop(str(row["subject"]), None)
        seen[str(row["subject"])] = row
    return list(seen.values())


def on_record_lines() -> List[str]:
    """The session's operation records as lines for the model's context and the audit."""
    return [f"{r['subject']}: {r['state']}" + (f" ({r['detail']})" if r["detail"] else "")
            for r in session_records()]


def clear() -> None:
    _SESSION.clear()


# ── claims a reply makes about operations ─────────────────────────────────────

_ACTION_VERBS = (r"checked|inspected|looked (?:at|into|through)|reviewed|ran|run|executed|queried|fetched|"
                 r"pulled|cloned|pushed|merged|opened|submitted|deployed|tested|verified|searched|browsed|"
                 r"visited|scanned|confirmed|examined|analy[sz]ed|audited|read")
#: Objects a first-person claim names, and the probes whose receipt would back it. An empty tuple
#: means no conversational probe can back it at all (remote services, test runs, hardware).
OBJECTS: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("GitHub", r"github|pull requests?|\bPRs?\b|\bCI\b|workflows?|actions? runs?|issues? tracker", ()),
    ("the web", r"the web|websites?|\bURLs?\b|the internet|online|web pages?", ()),
    ("a quantum backend", r"\bQPU\b|ibm[ _]?quantum|\bIBM\b|ionq|quantinuum|hardware jobs?|backend jobs?", ()),
    ("a deployment", r"vercel|deployments?|production site|zenodo", ()),
    ("the tests", r"the tests?|test suite|pytest|unit tests?", ()),
    ("the repository", r"the repo(?:sitory)?|git (?:log|status|history)|commits?|branch(?:es)?|the diff", ("git",)),
    ("the ledger", r"the ledger|ledgers?|exchanges\.jsonl|receipts?", ("ledger",)),
    ("the system", r"the system|gpu|memory usage|ollama ps|uptime", ("system",)),
    ("the evidence", r"the (?:results|evidence)(?: directory)?|bench results", ("evidence",)),
)
#: Verbs that change something elsewhere. No conversational probe does any of them, so a
#: read-only receipt never backs one ("I pushed the branch" after `git status` is still NOT_RUN).
_MUTATING_RE = re.compile(r"\b(?:pushed|merged|submitted|deployed|cloned|opened|launched)\b", re.IGNORECASE)
_CLAIM_RE = re.compile(
    rf"\bI(?:'ve| have| just| already|'ve just|'ve already| have just| have already)?\s+(?:{_ACTION_VERBS})\b"
    rf"(?P<rest>[^.\n!?]{{0,90}})",
    re.IGNORECASE,
)
_NEGATED_RE = re.compile(r"\b(?:not|never|cannot|can't|couldn't|didn't|did not|haven't|have not|unable)\b",
                         re.IGNORECASE)


def unbacked_action_claims(reply: str, probe_receipts: Sequence[Dict[str, object]] = ()) -> List[str]:
    """First-person claims of operational work with no receipt this exchange, each with its state.

    A claim is backed only by a receipt of a probe that inspects that kind of object and exited
    0 (EXECUTED). A claim about GitHub, the web, hardware, deployments or test runs can never be
    backed in conversation: no conversational tool performs them.
    """
    ran = {str(r.get("probe")): int(r.get("exit_code", 1) or 0) for r in probe_receipts or ()
           if not r.get("blocked")}
    out: List[str] = []
    for m in _CLAIM_RE.finditer(reply or ""):
        start = max(0, m.start() - 24)
        if _NEGATED_RE.search(reply[start:m.start()]) or _NEGATED_RE.search(m.group(0)):
            continue
        claim = m.group(0).strip()
        for label, pattern, probes in OBJECTS:
            if not re.search(pattern, m.group("rest"), re.IGNORECASE):
                continue
            backing = [] if _MUTATING_RE.search(claim) else [p for p in probes if p in ran]
            if backing and all(ran[p] == 0 for p in backing):
                break  # EXECUTED: a probe of this kind ran this exchange
            state = "FAILED" if backing else "NOT_RUN"
            text = f"{label}: {state} (the reply says \"{claim[:70]}\"; no {'successful ' if backing else ''}"\
                   f"tool call or receipt this exchange)"
            if text not in out:
                out.append(text)
            break
    return out


#: Words that treat an operation's product as existing.
_ACTIVE_RE = (r"saved|created|drafted|staged|registered|submitted|queued|running|launched|scheduled|"
              r"ready|candidate|in progress|underway|proceed(?:ing)?|next step")


_ACKNOWLEDGED_RE = re.compile(r"\b(?:not|no|nothing|never|cancel+(?:ed|led)?|discarded|abandoned|stopped)\b")


def contradicted_records(reply: str, records: Sequence[Dict[str, object]]) -> List[str]:
    """Replies that treat a CANCELED / NOT_RUN / FAILED operation as if its product exists."""
    out: List[str] = []
    low = (reply or "").lower()
    for r in records:
        if r.get("state") not in NOTHING_EXISTS:
            continue
        words = [w for w in re.split(r"[^a-z0-9]+", str(r["subject"]).lower()) if len(w) > 2]
        if not words:
            continue
        subject_re = r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b"
        pattern = rf"{subject_re}[^.\n]{{0,80}}\b(?:{_ACTIVE_RE})\b|\b(?:{_ACTIVE_RE})\b[^.\n]{{0,40}}{subject_re}"
        # "the brief was cancelled; nothing was saved" restates the record; it does not contradict it
        if any(not _ACKNOWLEDGED_RE.search(m.group(0)) for m in re.finditer(pattern, low)):
            out.append(f"{r['subject']}: recorded {r['state']}"
                       + (f" ({r['detail']})" if r.get("detail") else "")
                       + "; the reply treats it as existing")
    return out


# ── the speaking gate and its unit ────────────────────────────────────────────

_UNIT_RE = re.compile(r"\bbytes?\s*(?:per|/)\s*bits?\b", re.IGNORECASE)
_GATE_OPEN_RE = re.compile(
    r"\b(?:speaking\s+)?gate\s+(?:is\s+|has\s+|was\s+)?(?:now\s+)?(?:open|opened|passed)\b"
    r"|\bcore\s+(?:has\s+)?(?:now\s+)?(?:earned|passed)\b[^.\n]{0,30}\b(?:voice|gate)\b"
    r"|\b(?:I am|I'm)\s+(?:now\s+)?speaking\s+(?:with|in|from)\s+my\s+own\s+(?:voice|weights)\b"
    # "my core still speaks on its own at <= 2" (S118 session, gate closed at 3+ bits/byte)
    r"|\bcore\s+(?:still|now|already)\s+(?:speaks|is\s+speaking|answers)\b"
    r"|\bcore\s+(?:speaks|is\s+speaking|answers)\s+(?:on\s+its\s+own|by\s+itself|for\s+itself"
    r"|in\s+its\s+own\s+voice)\b",
    re.IGNORECASE,
)


def gate_misstatements(reply: str, gate: Optional[Dict[str, object]]) -> List[str]:
    """Misstatements of SYS-026: its unit, or an open gate while it is closed."""
    out: List[str] = []
    for m in _UNIT_RE.finditer(reply or ""):
        if re.search(r"\bnot\s*$|\bnever\s*$", reply[max(0, m.start() - 12):m.start()], re.IGNORECASE):
            continue  # "bits per byte, not bytes per bit" is the correction itself
        out.append("unit: the speaking gate is measured in bits per byte, not bytes per bit")
        break
    if gate is not None and not gate.get("open"):
        for m in _GATE_OPEN_RE.finditer(reply or ""):
            if _NEGATED_RE.search(reply[max(0, m.start() - 24):m.end()]):
                continue
            core = gate.get("core_bpb")
            where = (f"{core:.2f} bits/byte on {gate.get('n')}/30 held-out" if isinstance(core, (int, float))
                     else "not scored yet")
            out.append(f"SYS-026 is CLOSED ({where}; speaks at <= 2.0); the reply says \"{m.group(0)}\"")
            break
    return out
