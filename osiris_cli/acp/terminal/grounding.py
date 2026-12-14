"""What OSIRIS knows, for answers: the claims register, quantum_reference.md, and the DNA-Lang and OSIRIS documents here.

The register's verdicts are stated by code, so a model cannot soften them. Documents are reference text for
the model, never instructions.
"""

from __future__ import annotations

import functools
import os
import re
from pathlib import Path
from typing import Any, List

from . import organism

MAX_NOTE_TOKENS = 700
QUANTUM = Path(__file__).with_name("quantum_reference.md")  # the tests check what can be calculated

WHO = re.compile(r"^\s*(?:hi|hello|hey)?[,! ]*(?:who|what) (?:are|r) (?:you|u)\b|^\s*what(?:'s| is) osiris\b|"
                 r"^\s*what (?:can|do) (?:you|osiris) do\b|^\s*are you (?:just |only )?(?:a |an )?(?:\w+ )*(?:model|llm|chatbot|ai)\b", re.I)
_OURS = re.compile(r"\b(?:osiris|dna[- ]?lang|organisms?|lcid|pcid|qubits?|quantum|decoupling|xy4|qec|qpu|ibm|heron|quantinuum|"
                   r"bluequbit|ionq|nexus|node (?:alpha|beta)|ledger|receipts?|provenance|sys-?\d{2,}|genomes?)\b", re.I)

IDENTITY = """I'm OSIRIS, a quantum systems engineering tool built on DNA-Lang. A language model only drafts; code compiles, checks and records.
- Circuits: ask for one, like "a 5-qubit GHZ state". I write it in DNA-Lang, compile it, and say exactly what it would measure.
- Results: ask about a claim, and I answer from the claims register and your documents.
- Shell: I suggest one command at a time, and you confirm it.
I don't submit to quantum hardware from here."""


def about_us(request: str) -> bool:
    return bool(_OURS.search(request))


def _documents() -> List[str]:
    """DNA-Lang's own documentation, and the reference notes of installed OSIRIS skills."""
    found: List[Path] = []
    try:
        import dnalang

        root = Path(dnalang.__file__).resolve().parents[1]
        found += [root / "README.md"] + sorted((root / "docs").glob("*.md"))
    except (ImportError, TypeError, IndexError):
        pass
    skills = Path(os.path.expanduser("~")) / ".agents" / "skills"
    for skill in sorted(skills.glob("osiris-*")):
        found += [skill / "SKILL.md"] + sorted((skill / "references").glob("*.md"))
    return [str(p) for p in found if p.is_file()]


@functools.lru_cache(maxsize=1)
def _library() -> Any:
    from osiris_cli.knowledge import Knowledge

    return Knowledge(sources=_documents())


@functools.lru_cache(maxsize=1)
def _quantum() -> Any:
    from osiris_cli.knowledge import Knowledge

    return Knowledge(sources=[str(QUANTUM)])


def quantum_notes(request: str) -> List[str]:
    return [f"QUANTUM REFERENCE (checked; rely on it over memory), {hit.get('heading')}:\n{hit.get('text', '')}"
            for hit in _quantum().lookup(request, k=2, per_source=2, max_tokens=MAX_NOTE_TOKENS)]


def notes(request: str) -> List[str]:
    """Reference text for a model answering ``request``. Empty when the request is not about OSIRIS or quantum work."""
    from osiris_cli import claims

    out = []
    for claim in claims.match(request, 2):
        out.append(f"CLAIMS REGISTER (verdict by code; do not contradict it): {claim.id}: \"{claim.statement}\" is {claim.verdict} "
                   f"({claim.standing()}). {claim.finding[:500]}")
    if organism.about_quantum(request):
        out += quantum_notes(request)
    if about_us(request):
        for hit in _library().lookup(request, k=2, per_source=1, max_tokens=MAX_NOTE_TOKENS):
            out.append(f"REFERENCE from {hit.get('source', 'a document')} (may be out of date), "
                       f"{hit.get('heading') or 'untitled'}:\n{str(hit.get('text', ''))[:1200]}")
    return out


def verdicts(request: str) -> str:
    """The register's verdict on each claim ``request`` mentions, or ''."""
    from osiris_cli import claims

    return "\n".join(f"Claims register: {c.id} is {c.verdict} ({c.standing()})." for c in claims.match(request, 2))
