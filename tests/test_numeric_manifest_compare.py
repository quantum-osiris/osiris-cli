"""Adversarial tests for the exact/approximate manifest comparator and the published BT2T artifacts."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from tests._numeric_manifest import (
    ATOL,
    RTOL,
    STRICT_ENV,
    assert_regeneration_reproduces,
    compare_manifests,
    verify_self_hash,
)

REPO = Path(__file__).resolve().parents[1]
PUBLISHED = {
    # manifest path -> (paper SHA256SUMS file, how the manifest is listed there)
    "experiments/bt2t_primitives/manifest_bt2t002.json":
        ("papers/bt2t002_mul_and_nonabelian_qft/SHA256SUMS.txt", "experiments/bt2t_primitives/manifest_bt2t002.json"),
    "experiments/bt2t_plaquette/manifest_bt2t003.json":
        ("papers/bt2t003_kogut_susskind_plaquette/SHA256SUMS.txt", "../../experiments/bt2t_plaquette/manifest_bt2t003.json"),
    "experiments/bt2t_multiplaquette/manifest_bt2t004.json":
        ("papers/rep5_fez_softmwpm_and_bt2t004_ladder/SHA256SUMS.txt",
         "experiments/bt2t_multiplaquette/manifest_bt2t004.json"),
}
BASE = {"id": "X", "n": 3, "ok": True, "none": None, "err": 2.3e-15, "slope": 2.0000000001,
        "nested": {"vals": [1.0, 0.5, 1e-13], "tags": ["a", "b"]}}


def test_identical_and_within_tolerance_pass():
    assert compare_manifests(BASE, copy.deepcopy(BASE)) == []
    near = copy.deepcopy(BASE)
    near["err"] = 7.2e-15                     # round-off residual moved: |Δ| ≪ ATOL
    near["slope"] = 2.0000000001 + 8.8e-11    # fitted slope moved within RTOL·|value|
    assert compare_manifests(BASE, near) == []


@pytest.mark.parametrize("mutate, fragment", [
    (lambda m: m.__setitem__("id", "Y"), "/id"),
    (lambda m: m.__setitem__("n", 4), "/n"),
    (lambda m: m.__setitem__("ok", False), "/ok"),
    (lambda m: m.__setitem__("n", 3.0), "type int != float"),
    (lambda m: m.__setitem__("ok", 1), "type bool != int"),
    (lambda m: m.__setitem__("none", 0.0), "type null != float"),
    (lambda m: m.__setitem__("err", "2.3e-15"), "type float != str"),
    (lambda m: m.__setitem__("err", 2.3e-15 + 10 * ATOL), "/err"),
    (lambda m: m.__setitem__("slope", 2.0 * (1 + 100 * RTOL)), "/slope"),
    (lambda m: m.__setitem__("err", float("nan")), "non-finite"),
    (lambda m: m.__setitem__("err", float("inf")), "non-finite"),
    (lambda m: m.pop("err"), "keys differ"),
    (lambda m: m.__setitem__("extra", 1), "keys differ"),
    (lambda m: m["nested"]["vals"].append(0.0), "list length"),
    (lambda m: m["nested"]["tags"].reverse(), "/nested/tags[0]"),
])
def test_mutations_are_detected(mutate, fragment):
    bad = copy.deepcopy(BASE)
    mutate(bad)
    violations = compare_manifests(BASE, bad)
    assert violations and any(fragment in v for v in violations), violations


def test_self_hash_is_skipped_in_comparison_but_verified_per_copy():
    import rfc8785

    def sealed(m):
        m = dict(m)
        m["rfc8785_canonical_sha256"] = hashlib.sha256(rfc8785.dumps(m)).hexdigest()
        return m

    saved = sealed(BASE)
    near = copy.deepcopy(BASE)
    near["err"] = 7.2e-15
    regen = sealed(near)
    assert saved["rfc8785_canonical_sha256"] != regen["rfc8785_canonical_sha256"]
    assert compare_manifests(saved, regen) == []
    assert verify_self_hash(saved) and verify_self_hash(regen)
    assert_regeneration_reproduces("saved", saved, regen, "regen")
    forged = dict(regen, id="Y")              # content changed, hash left stale
    with pytest.raises(AssertionError):
        assert_regeneration_reproduces("saved", saved, forged, "forged")


def test_strict_mode_requires_bytes(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "1")
    with pytest.raises(AssertionError, match=STRICT_ENV):
        assert_regeneration_reproduces("a", BASE, BASE, "b")
    assert_regeneration_reproduces("a", BASE, BASE, "a")


@pytest.mark.parametrize("rel", sorted(PUBLISHED))
def test_published_manifests_are_unchanged_and_self_consistent(rel):
    sums_rel, listed_as = PUBLISHED[rel]
    data = (REPO / rel).read_bytes()
    pins = {line.split()[1]: line.split()[0]
            for line in (REPO / sums_rel).read_text(encoding="utf-8").splitlines() if line.strip()}
    assert pins[listed_as] == hashlib.sha256(data).hexdigest(), "published manifest bytes changed"
    manifest = json.loads(data)
    if "rfc8785_canonical_sha256" in manifest:
        assert verify_self_hash(manifest)
