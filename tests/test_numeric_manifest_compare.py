"""Adversarial tests for the exact/approximate manifest comparator and the published BT2T artifacts."""
from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path

import pytest

from tests._numeric_manifest import (
    ATOL,
    BT2T_EXACT_FLOAT_KEYS,
    RTOL,
    STRICT_ENV,
    assert_regeneration_reproduces,
    canonical_validity,
    classify_regeneration,
    compare_manifests,
    load_strict,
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
EXPECTED_SELF_HASH = {"experiments/bt2t_primitives/manifest_bt2t002.json": "ABSENT",
                      "experiments/bt2t_plaquette/manifest_bt2t003.json": "VERIFIED",
                      "experiments/bt2t_multiplaquette/manifest_bt2t004.json": "VERIFIED"}
EXPECTED_EXACT_FLOATS = {"experiments/bt2t_primitives/manifest_bt2t002.json": 2,
                         "experiments/bt2t_plaquette/manifest_bt2t003.json": 37,
                         "experiments/bt2t_multiplaquette/manifest_bt2t004.json": 34}
BASE = {"id": "X", "n": 3, "ok": True, "none": None, "err": 2.3e-15, "slope": 2.0000000001,
        "nested": {"vals": [1.0, 0.5, 1e-13], "tags": ["a", "b"]}}


def _text(m):
    return json.dumps(m, indent=2, sort_keys=True) + "\n"


def _sealed(m):
    import rfc8785

    m = {k: v for k, v in m.items() if k != "rfc8785_canonical_sha256"}
    m["rfc8785_canonical_sha256"] = hashlib.sha256(rfc8785.dumps(m)).hexdigest()
    return m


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
    assert assert_regeneration_reproduces(_text(saved), saved, regen, _text(regen))["class"] == \
        "NUMERICALLY_EQUIVALENT"
    forged = dict(regen, id="Y")              # content changed, hash left stale
    with pytest.raises(AssertionError):
        assert_regeneration_reproduces(_text(saved), saved, forged, _text(forged))


def test_strict_mode_requires_bytes(monkeypatch):
    monkeypatch.setenv(STRICT_ENV, "1")
    same_values_other_bytes = json.dumps(BASE, sort_keys=True) + "\n"
    with pytest.raises(AssertionError, match=STRICT_ENV):
        assert_regeneration_reproduces(_text(BASE), BASE, BASE, same_values_other_bytes)
    assert assert_regeneration_reproduces(_text(BASE), BASE, BASE, _text(BASE))["class"] == "BYTE_IDENTICAL"


# ------------------------------------------------------------------------------------- S117 WP-05 hardening

EXACT = {"dt": 0.015625, "g_ym_sq": 0.5, "qubit_reduction_factor": 3.5, "err": 2.3e-15,
         "series": [{"dt": 0.125, "strang_error": 1.1e-6}], "fundamental_character_distinct_values": [-2.0, 0.0]}


@pytest.mark.parametrize("path, value", [
    (("dt",), math.nextafter(0.015625, 1.0)),                 # one ulp
    (("dt",), 0.015625 * (1 + 5e-10)),                        # inside RTOL, still an input change
    (("g_ym_sq",), 0.5 + 1e-13),                              # inside ATOL
    (("qubit_reduction_factor",), 3.5000000001),
    (("series", 0, "dt"), 0.125 + 1e-15),
])
def test_exact_float_inputs_get_no_tolerance(path, value):
    bad = copy.deepcopy(EXACT)
    t = bad
    for k in path[:-1]:
        t = t[k]
    t[path[-1]] = value
    assert compare_manifests(EXACT, bad) == []                # the pre-WP-05 contract accepted these
    v = compare_manifests(EXACT, bad, exact_float_keys=BT2T_EXACT_FLOAT_KEYS)
    assert v and "exact float" in v[0], v


def test_exact_float_sign_of_zero_and_diagnostics_still_tolerant():
    zero = dict(EXACT, dt=0.0)
    assert compare_manifests(zero, dict(EXACT, dt=-0.0), exact_float_keys=BT2T_EXACT_FLOAT_KEYS)
    near = copy.deepcopy(EXACT)
    near["err"] = 7.2e-15
    near["series"][0]["strang_error"] = 1.1e-6 * (1 + 1e-10)
    near["fundamental_character_distinct_values"][0] = -2.0 + 1e-15   # numerically computed: a diagnostic
    assert compare_manifests(EXACT, near, exact_float_keys=BT2T_EXACT_FLOAT_KEYS) == []


def test_only_the_top_level_self_hash_is_exempt():
    saved = _sealed({"x": 1, "inner": {"rfc8785_canonical_sha256": "a" * 64}})
    regen = _sealed({"x": 1, "inner": {"rfc8785_canonical_sha256": "b" * 64}})
    v = compare_manifests(saved, regen)
    assert v == ["/inner/rfc8785_canonical_sha256: '" + "a" * 64 + "' != '" + "b" * 64 + "'"]


@pytest.mark.parametrize("text, fragment", [
    ('{"a": 1, "a": 2}', "duplicate key"),
    ('{"a": NaN}', "non-finite"),
    ('{"a": Infinity}', "non-finite"),
    ('{"a": -Infinity}', "non-finite"),
    ('{"a": 1e400}', "not finite"),
    ('{"a": -1e400}', "not finite"),
])
def test_strict_loader_rejects(text, fragment):
    with pytest.raises(ValueError, match=fragment):
        load_strict(text)
    assert canonical_validity(text)["valid"] is False
    assert classify_regeneration(_text({"a": 1}), text)["class"] == "INVALID"


def test_classification_ladder():
    base = _sealed(dict(EXACT))
    t = _text(base)
    rec = classify_regeneration(t, t)
    assert rec["class"] == "BYTE_IDENTICAL" and rec["canonical_bytes_equal"] is True
    assert rec["canonically_valid"]["saved"]["self_hash"] == "VERIFIED"
    compact = json.dumps(base, sort_keys=True, separators=(",", ":"))
    rec = classify_regeneration(t, compact)
    assert rec["class"] == "NUMERICALLY_EQUIVALENT" and rec["canonical_bytes_equal"] is True
    near = copy.deepcopy(base)
    near["err"] = 7.2e-15
    rec = classify_regeneration(t, _text(_sealed(near)))
    assert rec["class"] == "NUMERICALLY_EQUIVALENT" and rec["canonical_bytes_equal"] is False
    far = copy.deepcopy(base)
    far["err"] = 1e-11
    rec = classify_regeneration(t, _text(_sealed(far)))
    assert rec["class"] == "NOT_EQUIVALENT" and rec["violations"] == ["/err: 1e-11 differs from 2.3e-15 beyond "
                                                                       f"atol={ATOL} rtol={RTOL}"]
    stale = dict(base, rfc8785_canonical_sha256="c" * 64)
    rec = classify_regeneration(_text(stale), _text(stale))
    assert rec["byte_identical"] is True and rec["class"] == "INVALID"      # bytes equal, but not valid
    for r in (classify_regeneration(t, t), rec):
        assert r["semantically_equivalent"] == "NOT_ASSESSED"


def test_absolute_floor_is_a_documented_limit():
    """A residual growing ~390x inside the 1e-12 floor is NUMERICALLY_EQUIVALENT by declaration, not unchanged."""
    grown = dict(EXACT, err=9e-13)
    assert classify_regeneration(_text(EXACT), _text(grown))["class"] == "NUMERICALLY_EQUIVALENT"


def test_caller_dicts_must_match_the_texts():
    other = dict(BASE, id="Z")
    with pytest.raises(AssertionError, match="strict parse of the committed text"):
        assert_regeneration_reproduces(_text(BASE), other, BASE, _text(BASE))
    with pytest.raises(AssertionError, match="does not serialise"):
        assert_regeneration_reproduces(_text(BASE), BASE, other, _text(BASE))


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
    text = data.decode("utf-8")
    validity = canonical_validity(text)
    assert validity["valid"] and validity["self_hash"] == EXPECTED_SELF_HASH[rel]
    assert classify_regeneration(text, text)["class"] == "BYTE_IDENTICAL"

    def exact_leaves(x, key=""):
        if isinstance(x, dict):
            return sum(exact_leaves(v, k) for k, v in x.items())
        if isinstance(x, list):
            return sum(exact_leaves(v, key) for v in x)
        return int(isinstance(x, float) and bool(BT2T_EXACT_FLOAT_KEYS.match(key)))

    assert exact_leaves(load_strict(text)) == EXPECTED_EXACT_FLOATS[rel], "exact-float declaration drifted"
