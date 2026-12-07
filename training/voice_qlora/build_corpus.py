"""Deterministic offline corpus sanitizer for OSIRIS-VOICE-1 (`SYS-024` + `SYS-025` + paste-storm guard).

Never prints or logs matched secret substrings -- records only `(record_index, rule_id)` counts
and emits an RFC 8785 `corpus_manifest.json` sealing the sanitized ChatML JSONL digest.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover
    _rfc8785 = None

SECRET_RULES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("SYS025_TOKEN_PREFIX", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|sbp_[A-Za-z0-9]{12,}|sb_secret_[A-Za-z0-9_-]{10,}|sb_publishable_[A-Za-z0-9_-]{10,}|AIza[A-Za-z0-9_-]{16,}|vcel_[A-Za-z0-9_-]{10,}|tskey-[A-Za-z0-9_-]{10,})\b")),
    ("SYS025_JWT_SHAPE", re.compile(r"\beyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{10,}\b")),
    ("SYS025_ENV_ASSIGNMENT", re.compile(r"(?im)^\s*(?:export\s+)?[A-Z0-9_]*(?:SECRET|TOKEN|API_KEY|PASSWORD|POSTGRES_URL|DATABASE_URL|SERVICE_ROLE_KEY|PRIVATE_KEY)[A-Z0-9_]*\s*[:=]")),
    ("SYS025_HEX_CREDENTIAL", re.compile(r"(?i)(?:key|token|secret|password)\s*[:=]\s*['\"]?[0-9a-f]{32,}")),
    # Required by docs/prereg/VOICE-1.md ("keys, tokens, emails, IBM CRNs, PEM blocks").
    ("SYS025_PEM_PRIVATE_KEY", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("SYS025_EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")),
    ("SYS025_IBM_CRN", re.compile(r"\bcrn:v1:[A-Za-z0-9:/._-]+")),
    ("SYS025_PROVIDER_KEY_FORMAT", re.compile(r"\b(?:hf_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[abposr]-[A-Za-z0-9-]{10,}|AQ\.[A-Za-z0-9_-]{20,}|mstrl_[A-Za-z0-9_-]{16,})")),
    # Keys passed in headers or flags, e.g. curl -H 'X-goog-api-key: ...'.
    ("SYS025_KEY_HEADER", re.compile(r"(?i)\b(?:x-[a-z-]*api-key|api[_-]?key|authorization)\s*[:=]\s*['\"]?(?:bearer\s+)?[A-Za-z0-9._~+/=-]{20,}")),
)

PASTE_STORM_RULES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("PASTE_POWERSHELL_PROMPT", re.compile(r"PS\s+C:\\Users\\")),
    ("PASTE_UNMARKED_REPL_ECHO", re.compile(r"arrived unmarked with other lines while OSIRIS was answering")),
    ("PASTE_RAW_TRACEBACK", re.compile(r"Traceback \(most recent call last\):")),
)

REFUTED_CONSTANT_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("SYS024_THETA_LOCK", re.compile(r"\b51\.843\b")),
    ("SYS024_TAU_COHERENCE", re.compile(r"\b46\.9(?:79|8)\b")),
    ("SYS024_LAMBDA_PHI", re.compile(r"2\.176435e-8", re.IGNORECASE)),
    ("SYS024_F_MAX", re.compile(r"\b0\.97871\b")),
    ("SYS024_PHI_THRESHOLD", re.compile(r"\b0\.7734\b")),
    ("SYS024_11D_CRSM", re.compile(r"\b11D[-\s]*CRSM\b", re.IGNORECASE)),
    ("SYS024_W2_112X", re.compile(r"\bW[_2²]?\s*112\s*[x×]", re.IGNORECASE)),
)

REFUTATION_CONTEXT_RE = re.compile(r"\b(?:REFUTED|NOT_MEASURED|ARTIFACT|retracted|errata|falsified|invalidated|deprecated)\b", re.IGNORECASE)
OVERCLAIM_RE = re.compile(r"\b(?:quantum advantage|hardware[-\s]+verified)\b", re.IGNORECASE)
RECEIPT_ANCHOR_RE = re.compile(r"\b(?:PHYSICAL_QPU|10\.5281/zenodo\.|ibm_fez|ibm_marrakesh|job[_\s-]*id)\b", re.IGNORECASE)

GOVERNED_SYSTEM_PROMPT = (
    "You are OSIRIS, a governed dual-substrate systems and quantum engineering assistant. "
    "Models propose; deterministic software authorizes, evaluates, and records. "
    "Always separate CLASSICAL_SIMULATOR, HARDWARE_EMULATOR, EDGE_MOBILE, and PHYSICAL_QPU evidence, "
    "and classify historical CRSM parameters (51.843, 46.98 us, 0.7734, 0.97871, 2.176435e-8, W2 112x) "
    "strictly as REFUTED or ARTIFACT."
)


def _jcs_bytes(payload: Mapping[str, Any]) -> bytes:
    plain = dict(payload)
    if _rfc8785 is not None:
        return bytes(_rfc8785.dumps(plain))
    from osiris_cli.execution_capsule import jcs_canonicalize

    return jcs_canonicalize(plain).encode("utf-8")


@dataclass(frozen=True)
class SanitizationReport:
    accepted_count: int
    rejected_count: int
    rejected_by_rule: Dict[str, int]
    corpus_sha256: str
    manifest_sha256: str


def screen_exchange_record(record: Mapping[str, Any]) -> Tuple[bool, Optional[str]]:
    """Return `(True, None)` if safe for training, or `(False, RULE_ID)` without echoing secrets."""
    user_text = str(record.get("user") or record.get("prompt") or "").strip()
    assistant_text = str(record.get("assistant") or record.get("response") or "").strip()
    curated = bool(record.get("curated", False))

    if not user_text or not assistant_text:
        return False, "EMPTY_EXCHANGE"

    if record.get("input_transport") in ("bracketed_paste", "unknown") and not curated:
        return False, "UNCURATED_PASTE_TRANSPORT"

    combined = user_text + "\n" + assistant_text
    for rule_id, pat in SECRET_RULES:
        if pat.search(combined):
            return False, rule_id

    if not curated:
        for rule_id, pat in PASTE_STORM_RULES:
            if pat.search(combined):
                return False, rule_id
        if len(user_text.splitlines()) > 40 and "```" not in user_text:
            return False, "PASTE_UNFENCED_MULTISCREEN"

    # SYS-024 check on assistant completion: refuted constants may ONLY appear alongside explicit refutation labels
    for rule_id, pat in REFUTED_CONSTANT_PATTERNS:
        if pat.search(assistant_text) and not REFUTATION_CONTEXT_RE.search(assistant_text):
            return False, rule_id

    if OVERCLAIM_RE.search(assistant_text) and not RECEIPT_ANCHOR_RE.search(assistant_text):
        return False, "SYS024_UNANCHORED_HARDWARE_CLAIM"

    return True, None


def format_chatml_record(user_text: str, assistant_text: str, system_prompt: str = GOVERNED_SYSTEM_PROMPT) -> str:
    text = (
        f"<|im_start|>system\n{system_prompt}<|im_end|>\n"
        f"<|im_start|>user\n{user_text.strip()}<|im_end|>\n"
        f"<|im_start|>assistant\n{assistant_text.strip()}<|im_end|>"
    )
    return json.dumps({"text": text}, ensure_ascii=False, sort_keys=True)


def build_sanitized_corpus(
    records: Iterable[Mapping[str, Any]],
    *,
    output_dir: Path | str,
) -> SanitizationReport:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    corpus_path = out / "corpus_sanitized.jsonl"
    manifest_path = out / "corpus_manifest.json"

    accepted_lines: List[str] = []
    rejected_by_rule: Dict[str, int] = {}
    rejected_total = 0

    for rec in records:
        ok, rule_id = screen_exchange_record(rec)
        if not ok:
            key = rule_id or "UNKNOWN_REJECTION"
            rejected_by_rule[key] = rejected_by_rule.get(key, 0) + 1
            rejected_total += 1
            continue
        user_text = str(rec.get("user") or rec.get("prompt") or "")
        assistant_text = str(rec.get("assistant") or rec.get("response") or "")
        accepted_lines.append(format_chatml_record(user_text, assistant_text))

    corpus_bytes = ("\n".join(accepted_lines) + ("\n" if accepted_lines else "")).encode("utf-8")
    corpus_path.write_bytes(corpus_bytes)
    corpus_sha = hashlib.sha256(corpus_bytes).hexdigest()

    manifest_obj = {
        "accepted_count": len(accepted_lines),
        "corpus_file": "corpus_sanitized.jsonl",
        "corpus_sha256": corpus_sha,
        "rejected_by_rule": dict(sorted(rejected_by_rule.items())),
        "rejected_count": rejected_total,
        "schema": "osiris.voice1.corpus.v1",
    }
    manifest_bytes = _jcs_bytes(manifest_obj)
    manifest_path.write_bytes(manifest_bytes + b"\n")
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    return SanitizationReport(
        accepted_count=len(accepted_lines),
        rejected_count=rejected_total,
        rejected_by_rule=rejected_by_rule,
        corpus_sha256=corpus_sha,
        manifest_sha256=manifest_sha,
    )
