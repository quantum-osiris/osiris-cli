"""Deterministic sanitization of private execution records into public scientific exports.

Private records (for example an ECHO window record) may carry metadata derived from a secret. One example is
`credential_provenance.key_file_sha256_prefix16`, the first 64 bits of an unsalted SHA-256 of an API key. It
cannot be inverted. It does let anyone holding a candidate key confirm it offline, and it links every record made
with the same key. Such fields stay in the private record, as internal provenance, and are replaced in public
copies.

Rules (`RULESET`):

- A key is **secret-derived** if its name matches `SECRET_DERIVED_KEY`: hashes, fingerprints, prefixes or lengths
  of a key, token, secret or password. Its value is replaced by `REDACTED`, whatever its type. Counts of model
  tokens (`tokens`, plural) are not secrets and are kept.
- Keys that identify *public* cryptographic material (`public_key*`, `pubkey*`) are never touched.
- Nothing else changes. Key order and every other value are preserved, and raw data files are never rewritten;
  only JSON records go through `sanitize`.

`export_json` writes a new file and never overwrites its source. `build_manifest` records each output's source
sha256, output sha256, ruleset and the JSON paths changed, so the transformation is auditable. It is also
reproducible: the same input always gives the same bytes.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

RULESET = "osiris.public_export.v1"
MANIFEST_SCHEMA = "osiris.public_export.manifest.v1"
REDACTED = "<redacted:secret-derived>"
SECRET_DERIVED_KEY = re.compile(
    r"(?i)^(?!public_?key|pubkey)"
    r".*(key|token(?!s)|secret|password|passphrase|credential)"
    r".*(sha\d*|hash|fingerprint|fp|digest|prefix\d*|len|length)$"
)


class PublicExportError(ValueError):
    """Raised instead of producing an export that could overwrite or misdescribe its source."""


def is_secret_derived(key: str) -> bool:
    return bool(SECRET_DERIVED_KEY.match(key))


def sanitize(obj: Any, path: str = "") -> Tuple[Any, List[Dict[str, str]]]:
    """Return (sanitized copy, transformations). Idempotent: an already-redacted value is left as is."""
    changes: List[Dict[str, str]] = []
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            p = f"{path}/{k}"
            if is_secret_derived(str(k)) and v is not None and v != REDACTED:
                out[k] = REDACTED
                changes.append({"path": p, "action": "replace", "original_type": type(v).__name__})
            else:
                out[k], sub = sanitize(v, p)
                changes += sub
        return out, changes
    if isinstance(obj, list):
        items = []
        for i, v in enumerate(obj):
            s, sub = sanitize(v, f"{path}[{i}]")
            items.append(s)
            changes += sub
        return items, changes
    return obj, changes


def _dumps(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def export_json(src: Path, dst: Path, source_label: Optional[str] = None) -> Dict[str, Any]:
    """Sanitize one JSON record from `src` into the new file `dst`; return its manifest entry.

    The entry names the source by `source_label` (default: its file name), never by an absolute local path."""
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        raise PublicExportError(f"refusing to overwrite the source record {src}")
    raw = src.read_bytes()
    clean, changes = sanitize(json.loads(raw))
    data = _dumps(clean)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    return {"source": source_label or src.name, "source_sha256": hashlib.sha256(raw).hexdigest(),
            "output": dst.name, "output_sha256": hashlib.sha256(data).hexdigest(),
            "ruleset": RULESET, "transformations": changes}


def build_manifest(entries: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    return {"schema": MANIFEST_SCHEMA, "ruleset": RULESET, "redaction_value": REDACTED,
            "entries": sorted((dict(e) for e in entries), key=lambda e: e["output"])}


def verify_manifest(manifest: Mapping[str, Any], out_dir: Path) -> List[str]:
    """Check every export against its manifest entry and against a fresh sanitization of nothing but itself."""
    problems: List[str] = []
    if manifest.get("schema") != MANIFEST_SCHEMA or manifest.get("ruleset") != RULESET:
        return [f"unknown manifest schema/ruleset {manifest.get('schema')!r}/{manifest.get('ruleset')!r}"]
    for e in manifest["entries"]:
        p = Path(out_dir) / e["output"]
        data = p.read_bytes()
        if hashlib.sha256(data).hexdigest() != e["output_sha256"]:
            problems.append(f"{e['output']}: output hash differs from manifest")
        _, residual = sanitize(json.loads(data))
        if residual:
            problems.append(f"{e['output']}: still contains secret-derived fields {[c['path'] for c in residual]}")
    return problems
