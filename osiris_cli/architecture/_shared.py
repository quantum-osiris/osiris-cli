"""Shared, deterministic primitives for the verification-aware architecture map.

Every digest in the architecture manifest is produced here, one way only:
RFC 8785 canonical JSON (JCS) serialized to UTF-8 bytes and hashed with SHA-256.
`rfc8785` is a declared runtime dependency (pyproject.toml); when it is missing the
digest functions fail closed with a RuntimeError instead of silently falling back to
`json.dumps(sort_keys=True)`, whose number and string escaping differ from JCS.

NodeSpec: every track (evidence_resolver, seam_contracts, substrate_topology) describes
an architecture node as a plain dict with at least the keys in NODE_SPEC_KEYS, so the
resolver can assign a status to any node without importing the track that declared it.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Tuple

NODE_SPEC_KEYS: Tuple[str, ...] = (
    "node_id",      # stable id, e.g. "L3.claims_register" / "seam.exec_kernel.run" / "substrate.beta.ram"
    "layer",        # "L0".."L8", or "SEAM" / "SUBSTRATE" / "SYNC"
    "title",        # one human line
    "source_path",  # repo-relative POSIX path, or "" when the node has no source in this repo
    "symbol",       # top-level or dotted symbol defined in source_path ("" when none)
    "test_path",    # repo-relative test file that exercises the node ("" when none)
)

STATUS_CODES: Tuple[str, ...] = ("V", "I", "P", "B", "U")

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _rfc8785():
    try:
        import rfc8785  # type: ignore
    except ImportError as exc:  # fail closed: no non-JCS fallback
        raise RuntimeError(
            "rfc8785 is required for canonical architecture digests (pip extra: core dependency)"
        ) from exc
    return rfc8785


def canonical_bytes(obj: Any) -> bytes:
    """RFC 8785 canonical JSON of `obj` as UTF-8 bytes."""
    return _rfc8785().dumps(obj)


def sha256_canonical(obj: Any) -> str:
    """SHA-256 hex digest of the RFC 8785 canonical UTF-8 bytes of `obj`."""
    return hashlib.sha256(canonical_bytes(obj)).hexdigest()


def sha256_file(path: Path) -> str:
    """SHA-256 hex digest of a file's raw bytes (streamed)."""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64.match(value))


def missing_node_keys(spec: Mapping[str, Any]) -> Tuple[str, ...]:
    """NODE_SPEC_KEYS absent from `spec` (empty tuple when the spec is well formed)."""
    return tuple(k for k in NODE_SPEC_KEYS if k not in spec)


def node_spec(node_id: str, layer: str, title: str, source_path: str = "", symbol: str = "",
              test_path: str = "", **extra: Any) -> Dict[str, Any]:
    """Build a NodeSpec dict; extra keys (e.g. trust_zone, contract) are carried through."""
    spec: Dict[str, Any] = {
        "node_id": node_id,
        "layer": layer,
        "title": title,
        "source_path": source_path,
        "symbol": symbol,
        "test_path": test_path,
    }
    spec.update(extra)
    return spec
