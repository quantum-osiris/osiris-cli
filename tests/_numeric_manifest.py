"""Compare a regenerated simulation manifest with its committed (published) copy.

The committed BT2T manifests are pinned by SHA-256 in published paper bundles, so their bytes never change. A
regeneration on another machine reproduces every exact field, but not the last bits of floating-point
diagnostics. Those are round-off residuals from BLAS/LAPACK, whose summation order depends on the CPU kernel
OpenBLAS dispatches to and on the thread count (see `docs/research/BT2T_MANIFEST_REPRODUCIBILITY.md`).

`compare_manifests` therefore separates:

- **Exact fields:** str, int, bool, None, the key sets and the list lengths. These must be identical. An int
  must not become a float or a bool, and the reverse is also an error.
- **Approximate fields:** finite floats. They must satisfy |regen − saved| ≤ atol + rtol·|saved|. Non-finite
  values are always errors.
- **Derived self-hashes** (`rfc8785_canonical_sha256`). They are not compared across machines, because their
  preimage contains the approximate fields. `verify_self_hash` instead checks each copy against its own content.

Set `OSIRIS_STRICT_BITWISE_MANIFESTS=1` to require byte-identical regeneration as well, for example on the
pinned CI stack that produced the committed bytes.

S117 WP-05 hardening (see `docs/research/NUMERIC_CONTRACT.md`):

- **Exact floats.** Inputs and values computed by exact IEEE operations on exact inputs (`EXACT_FLOAT_KEYS`) must
  be bit-identical, including the sign of zero. They are not diagnostics and get no tolerance.
- **The self-hash exemption applies only at the top level.** A nested key that merely has the same name is compared.
- **The texts are authoritative.** Both texts are parsed strictly: duplicate keys, `NaN`/`Infinity` tokens and float
  literals that overflow are errors. The dicts the caller passes must equal those parses.
- **`classify_regeneration`** reports `BYTE_IDENTICAL`, `CANONICALLY_VALID` (per copy), `NUMERICALLY_EQUIVALENT` and
  `SEMANTICALLY_EQUIVALENT`. The last is never inferred from numbers and is always `NOT_ASSESSED` here.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Any, Dict, List, Mapping, Optional, Pattern

import rfc8785

ATOL = 1e-12
RTOL = 1e-9
SELF_HASH_KEYS = frozenset({"rfc8785_canonical_sha256"})
STRICT_ENV = "OSIRIS_STRICT_BITWISE_MANIFESTS"
CLASSIFICATION_SCHEMA = "osiris.numeric_equivalence/1"
# BT2T float leaves that are inputs, or exact IEEE operations on exact inputs: compared bit for bit.
#   dt, t_final, g_ym_sq   - simulation parameters, float(<literal>)
#   qubit_reduction_*      - literals or a ratio of two integers
#   cz_compression_ratio_* - round(<int> / <int>, 4)
# Anything computed through BLAS/LAPACK, sums of probabilities or traces stays a tolerance-compared diagnostic.
BT2T_EXACT_FLOAT_KEYS: Pattern[str] = re.compile(r"^(dt|t_final|g_ym_sq|qubit_reduction_\w+|cz_compression_ratio_\w+)$")


def strict_bitwise() -> bool:
    return os.environ.get(STRICT_ENV) == "1"


def _kind(x: Any) -> str:
    if x is None:
        return "null"
    if isinstance(x, bool):
        return "bool"
    if isinstance(x, int):
        return "int"
    if isinstance(x, float):
        return "float"
    if isinstance(x, str):
        return "str"
    if isinstance(x, list):
        return "list"
    if isinstance(x, dict):
        return "dict"
    return type(x).__name__


def compare_manifests(saved: Any, regen: Any, *, atol: float = ATOL, rtol: float = RTOL,
                      exact_float_keys: Optional[Pattern[str]] = None, path: str = "",
                      _key: str = "") -> List[str]:
    """Return every violation; an empty list means the regeneration reproduces the committed manifest.

    Floats under a dict key matching `exact_float_keys` (or in a list under such a key) must be bit-identical."""
    kw: Dict[str, Any] = {"atol": atol, "rtol": rtol, "exact_float_keys": exact_float_keys}
    ks, kr = _kind(saved), _kind(regen)
    if ks != kr:
        return [f"{path or '/'}: type {ks} != {kr}"]
    if ks == "dict":
        out: List[str] = []
        if set(saved) != set(regen):
            out.append(f"{path or '/'}: keys differ: missing {sorted(set(saved) - set(regen))}, "
                       f"extra {sorted(set(regen) - set(saved))}")
        for k in sorted(set(saved) & set(regen)):
            if k in SELF_HASH_KEYS and not path:          # only the document's own self-hash is derived
                continue
            out += compare_manifests(saved[k], regen[k], path=f"{path}/{k}", _key=k, **kw)
        return out
    if ks == "list":
        if len(saved) != len(regen):
            return [f"{path}: list length {len(saved)} != {len(regen)}"]
        out = []
        for i, (a, b) in enumerate(zip(saved, regen)):
            out += compare_manifests(a, b, path=f"{path}[{i}]", _key=_key, **kw)
        return out
    if ks == "float":
        if not (math.isfinite(saved) and math.isfinite(regen)):
            return [f"{path}: non-finite value {saved!r} / {regen!r}"]
        if exact_float_keys is not None and exact_float_keys.match(_key):
            return [] if saved.hex() == regen.hex() else [f"{path}: exact float {regen!r} != {saved!r}"]
        if abs(regen - saved) > atol + rtol * abs(saved):
            return [f"{path}: {regen!r} differs from {saved!r} beyond atol={atol} rtol={rtol}"]
        return []
    return [] if saved == regen else [f"{path}: {saved!r} != {regen!r}"]


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON token {name}")


def _finite_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError(f"float literal {literal} is not finite")
    return value


def _unique_pairs(pairs: List[Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def load_strict(text: str) -> Any:
    """Parse JSON text, rejecting duplicate keys, NaN/Infinity tokens and literals that overflow to infinity."""
    return json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant,
                      parse_float=_finite_float)


def canonical_validity(text: str, key: str = "rfc8785_canonical_sha256") -> Dict[str, Any]:
    """CANONICALLY_VALID: strict JSON, RFC 8785-canonicalisable, and its own top-level self-hash (if any) verifies."""
    try:
        doc = load_strict(text)
        canonical = bytes(rfc8785.dumps(doc))
    except Exception as exc:                     # noqa: BLE001 - any parse/canonicalisation failure is invalid
        return {"valid": False, "self_hash": "NOT_CHECKED", "error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(doc, dict) or key not in doc:
        state = "ABSENT"
    else:
        state = "VERIFIED" if verify_self_hash(doc, key) else "MISMATCH"
    return {"valid": state != "MISMATCH", "self_hash": state, "canonical_sha256": hashlib.sha256(canonical).hexdigest()}


def classify_regeneration(saved_text: str, regen_text: str, *, atol: float = ATOL, rtol: float = RTOL,
                          exact_float_keys: Optional[Pattern[str]] = BT2T_EXACT_FLOAT_KEYS) -> Dict[str, Any]:
    """Classify a regenerated manifest text against the committed text.

    `class` is BYTE_IDENTICAL, NUMERICALLY_EQUIVALENT, NOT_EQUIVALENT, or INVALID (a copy is not CANONICALLY_VALID).
    `semantically_equivalent` is always NOT_ASSESSED: whether two manifests support the same scientific claims
    needs a declared, manifest-specific predicate and review. Tolerance agreement does not establish it, and a
    tolerance failure does not refute it."""
    validity = {"saved": canonical_validity(saved_text), "regenerated": canonical_validity(regen_text)}
    rec: Dict[str, Any] = {
        "schema": CLASSIFICATION_SCHEMA,
        "byte_identical": saved_text == regen_text,
        "canonically_valid": validity,
        "canonical_bytes_equal": None,
        "numerically_equivalent": None,
        "tolerance": {"atol": atol, "rtol": rtol,
                      "exact_float_keys": exact_float_keys.pattern if exact_float_keys is not None else None},
        "violations": [],
        "semantically_equivalent": "NOT_ASSESSED",
    }
    if not (validity["saved"]["valid"] and validity["regenerated"]["valid"]):
        rec["class"] = "INVALID"
        return rec
    rec["canonical_bytes_equal"] = validity["saved"]["canonical_sha256"] == validity["regenerated"]["canonical_sha256"]
    violations = compare_manifests(load_strict(saved_text), load_strict(regen_text), atol=atol, rtol=rtol,
                                   exact_float_keys=exact_float_keys)
    rec["violations"] = violations
    rec["numerically_equivalent"] = not violations
    rec["class"] = ("BYTE_IDENTICAL" if rec["byte_identical"] else
                    "NUMERICALLY_EQUIVALENT" if not violations else "NOT_EQUIVALENT")
    return rec


def verify_self_hash(manifest: Mapping[str, Any], key: str = "rfc8785_canonical_sha256") -> bool:
    """The stored self-hash equals SHA-256 of the RFC 8785 bytes of the manifest without that key."""
    body = {k: v for k, v in manifest.items() if k != key}
    return hashlib.sha256(rfc8785.dumps(body)).hexdigest() == manifest.get(key)


def assert_regeneration_reproduces(saved_text: str, saved: Mapping[str, Any], regenerated: Mapping[str, Any],
                                   regen_text: str) -> Dict[str, Any]:
    """Shared assertion for the BT2T manifest tests; returns the classification record."""
    assert load_strict(saved_text) == saved, "the committed dict is not the strict parse of the committed text"
    rec = classify_regeneration(saved_text, regen_text)
    assert rec["class"] != "INVALID", f"manifest copy is not CANONICALLY_VALID: {rec['canonically_valid']}"
    assert load_strict(regen_text) == json.loads(json.dumps(regenerated)), \
        "the regenerated text does not serialise the regenerated manifest"
    if strict_bitwise():
        assert rec["byte_identical"], f"{STRICT_ENV}=1 requires byte-identical regeneration"
    assert rec["class"] in ("BYTE_IDENTICAL", "NUMERICALLY_EQUIVALENT"), \
        "regenerated manifest differs:\n" + "\n".join(rec["violations"][:20])
    return rec
