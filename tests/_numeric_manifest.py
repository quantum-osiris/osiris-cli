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
"""

from __future__ import annotations

import hashlib
import math
import os
from typing import Any, List, Mapping

import rfc8785

ATOL = 1e-12
RTOL = 1e-9
SELF_HASH_KEYS = frozenset({"rfc8785_canonical_sha256"})
STRICT_ENV = "OSIRIS_STRICT_BITWISE_MANIFESTS"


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
                      path: str = "") -> List[str]:
    """Return every violation; an empty list means the regeneration reproduces the committed manifest."""
    ks, kr = _kind(saved), _kind(regen)
    if ks != kr:
        return [f"{path or '/'}: type {ks} != {kr}"]
    if ks == "dict":
        out: List[str] = []
        if set(saved) != set(regen):
            out.append(f"{path or '/'}: keys differ: missing {sorted(set(saved) - set(regen))}, "
                       f"extra {sorted(set(regen) - set(saved))}")
        for k in sorted(set(saved) & set(regen)):
            if k in SELF_HASH_KEYS:
                continue
            out += compare_manifests(saved[k], regen[k], atol=atol, rtol=rtol, path=f"{path}/{k}")
        return out
    if ks == "list":
        if len(saved) != len(regen):
            return [f"{path}: list length {len(saved)} != {len(regen)}"]
        out = []
        for i, (a, b) in enumerate(zip(saved, regen)):
            out += compare_manifests(a, b, atol=atol, rtol=rtol, path=f"{path}[{i}]")
        return out
    if ks == "float":
        if not (math.isfinite(saved) and math.isfinite(regen)):
            return [f"{path}: non-finite value {saved!r} / {regen!r}"]
        if abs(regen - saved) > atol + rtol * abs(saved):
            return [f"{path}: {regen!r} differs from {saved!r} beyond atol={atol} rtol={rtol}"]
        return []
    return [] if saved == regen else [f"{path}: {saved!r} != {regen!r}"]


def verify_self_hash(manifest: Mapping[str, Any], key: str = "rfc8785_canonical_sha256") -> bool:
    """The stored self-hash equals SHA-256 of the RFC 8785 bytes of the manifest without that key."""
    body = {k: v for k, v in manifest.items() if k != key}
    return hashlib.sha256(rfc8785.dumps(body)).hexdigest() == manifest.get(key)


def assert_regeneration_reproduces(saved_text: str, saved: Mapping[str, Any], regenerated: Mapping[str, Any],
                                   regen_text: str) -> None:
    """Shared assertion for the BT2T manifest tests."""
    if strict_bitwise():
        assert regen_text == saved_text, f"{STRICT_ENV}=1 requires byte-identical regeneration"
    if regen_text == saved_text:
        return
    violations = compare_manifests(saved, regenerated)
    assert not violations, "regenerated manifest differs:\n" + "\n".join(violations[:20])
    for key in SELF_HASH_KEYS & set(saved):
        assert verify_self_hash(saved, key), f"committed manifest {key} does not match its own content"
        assert verify_self_hash(regenerated, key), f"regenerated manifest {key} does not match its own content"
