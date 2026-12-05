"""Genome ledger: an entry hashed in a foreign format is accepted only through an attested correction,
and only if its content is exactly what its writer hashed. Everything else still fails closed."""
import json
import os
import shutil

import pytest

import genome_ledger as gl

# dnalang-core is a separate package; without it, use the pinned copy of its ledger.py
# (v0.2.0) so these cases run everywhere instead of being skipped.
FIXTURE_LEDGER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "dnalang_ledger_v0_2_0.py")


@pytest.fixture(autouse=True)
def _dnalang_ledger_source(monkeypatch):
    if not os.path.exists(gl.LEDGER_SRC):
        monkeypatch.setattr(gl, "LEDGER_SRC", FIXTURE_LEDGER)
        monkeypatch.setattr(gl, "_ledger_mod", None)


def _foreign_append(path, payload):
    """Append the way the 2026-10-01 Antigravity script did (prev inside the body, default separators)."""
    entries = [json.loads(line) for line in open(path) if line.strip()]
    prev = entries[-1]["hash"] if entries else gl.GENESIS
    entry = {"kind": "ZENODO_DRAFT_DEPOSITED", "prev": prev, "payload": payload, "ts": "2026-10-01T11:08:52Z"}
    entry["hash"] = gl._antigravity_inline_hash(entry)
    with open(path, "a") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def _correction(index, entry):
    canonical = gl._dnalang_hash(entry["prev"], entry)
    return {"action": "RECORD_SUPERSEDED", "superseded_block_index": index,
            "superseded_observed_hash": entry["hash"], "corrected_canonical_hash": canonical,
            "resolution_policy": "supersede_and_attest", "reason": "test"}


@pytest.fixture
def broken(tmp_path):
    path = str(tmp_path / "genome_ledger.jsonl")
    led = gl.GenomeLedger(path)
    led.append("A", {"n": 1})
    led.append("B", {"n": 2})
    bad = _foreign_append(path, {"deposition_id": 1, "title": "x"})
    return path, led, bad


def test_foreign_entry_breaks_the_chain(broken):
    _, led, _ = broken
    assert not led.verify() and led.problem() == "entry 2: hash mismatch"


def test_attested_correction_restores_the_chain(broken):
    _, led, bad = broken
    led.append(gl.SUPERSESSION_KIND, _correction(2, bad))
    assert led.verify(), led.problem()
    assert any("antigravity-inline-2026-10-01" in n and "superseded by entry 3" in n for n in led.notes())
    led.append("C", {"n": 3})                       # the chain keeps growing from the correction
    assert led.verify()


def test_entry_edited_after_hashing_still_fails(broken):
    path, led, bad = broken
    lines = open(path).read().splitlines()
    rec = json.loads(lines[2])
    rec["payload"]["title"] = "edited"               # content no longer what its writer hashed
    lines[2] = json.dumps(rec)
    open(path, "w").write("\n".join(lines) + "\n")
    # a correction computed for the edited content does not rescue it: the stored hash no longer
    # reproduces under the foreign formula
    led.append(gl.SUPERSESSION_KIND, _correction(2, rec))
    assert led.problem() == "entry 2: hash mismatch"


@pytest.mark.parametrize("field,value", [("superseded_observed_hash", "0" * 64),
                                         ("corrected_canonical_hash", "1" * 64),
                                         ("superseded_block_index", 1)])
def test_correction_must_name_the_exact_entry_and_hash(broken, field, value):
    _, led, bad = broken
    corr = _correction(2, bad)
    corr[field] = value
    led.append(gl.SUPERSESSION_KIND, corr)
    assert led.problem() == "entry 2: hash mismatch"


def test_tampered_correction_fails(broken):
    path, led, bad = broken
    led.append(gl.SUPERSESSION_KIND, _correction(2, bad))
    lines = open(path).read().splitlines()
    rec = json.loads(lines[3])
    rec["payload"]["reason"] = "rewritten"
    lines[3] = json.dumps(rec)
    open(path, "w").write("\n".join(lines) + "\n")
    assert led.problem() == "entry 3: hash mismatch"


def test_correction_cannot_precede_the_entry(tmp_path):
    path = str(tmp_path / "l.jsonl")
    led = gl.GenomeLedger(path)
    led.append("A", {"n": 1})
    probe = {"kind": "ZENODO_DRAFT_DEPOSITED", "prev": "x", "payload": {}, "ts": "t"}
    led.append(gl.SUPERSESSION_KIND, {"superseded_block_index": 2, "superseded_observed_hash": "h",
                                      "corrected_canonical_hash": gl._dnalang_hash("x", probe)})
    _foreign_append(path, {})
    assert led.problem() == "entry 2: hash mismatch"


def test_real_ledger_copy_verifies_with_notes(tmp_path):
    if not os.path.exists(gl.DEFAULT_PATH):
        pytest.skip("no ~/.osiris/genome_ledger.jsonl on this machine")
    copy = str(tmp_path / "copy.jsonl")
    shutil.copyfile(gl.DEFAULT_PATH, copy)
    led = gl.GenomeLedger(copy)
    if not any(e.get("kind") == gl.SUPERSESSION_KIND for e in led.chain):
        pytest.skip("this machine's ledger has no correction record")
    assert led.verify(), led.problem()
    assert led.notes()


def test_genome_ledger_emits_v2_and_validates_semantic_versions(tmp_path):
    path = str(tmp_path / "v2_ledger.jsonl")
    led = gl.GenomeLedger(path)
    # Append legacy v1 entry directly through underlying ledger
    e1 = led._ledger.append("LEGACY_OP", {"payload": {"step": 1}})
    assert "v" not in e1
    assert gl.entry_version(e1) == 1

    # Append via GenomeLedger.append -> emits "v": 2
    e2 = led.append("MODERN_OP", {"step": 2, "ratio": 1.0})
    assert e2["v"] == 2
    assert gl.entry_version(e2) == 2
    assert led.verify()
    assert len(led.validated_entries()) == 2

    # A future v=99 record with valid hash chain passes check_chain() / verify()
    # but fails semantic version validation (UnsupportedVersionError).
    e99 = led._ledger.append("FUTURE_OP", {"v": 99, "payload": {"step": 3}})
    assert e99["v"] == 99
    assert led.verify()
    with pytest.raises(gl.UnsupportedVersionError):
        led.validated_entries()
    import run_record
    with pytest.raises(gl.UnsupportedVersionError):
        run_record.orphans(led.chain, runs_dir=str(tmp_path))
    with pytest.raises(gl.UnsupportedVersionError):
        run_record.stats(led.chain, runs_dir=str(tmp_path))
    for bad_v in (0, 4, 99, -1, True, False, "2", "3", None, 2.0, 3.0):
        with pytest.raises(gl.UnsupportedVersionError):
            gl.check_version(bad_v)
    for good_v in (1, 2, 3):
        assert gl.check_version(good_v) == good_v


def _write_raw(path, entry):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _v3_entry(prev, preimage):
    """A "v": 3 entry hashed with the given preimage function. The float 1.0 is where RFC 8785 ("1")
    and the legacy _canon ("1.0") disagree, so the two hashes differ."""
    entry = {"prev": prev, "ts": "2026-12-05T00:00:00Z", "kind": "RECEIPT", "v": 3,
             "payload": {"ratio": 1.0, "name": "v3 receipt"}}
    body = {k: v for k, v in entry.items() if k != "prev"}
    entry["hash"] = __import__("hashlib").sha256((prev + preimage(body)).encode()).hexdigest()
    return entry


def test_v3_entry_verifies_only_under_its_rfc8785_preimage(tmp_path):
    assert gl._jcs_canon({"x": 1.0}) != gl._canon({"x": 1.0})
    path = str(tmp_path / "v3.jsonl")
    led = gl.GenomeLedger(path)
    e1 = led.append("MODERN_OP", {"step": 1})
    e3 = _v3_entry(e1["hash"], gl._jcs_canon)
    _write_raw(path, e3)
    assert led.verify(), led.problem()
    rows = led.validated_entries()
    assert [gl.entry_version(r) for r in rows] == [2, 3]

    # The same "v": 3 body hashed with the legacy preimage is not a valid v3 record.
    bad = str(tmp_path / "v3_legacy.jsonl")
    led_bad = gl.GenomeLedger(bad)
    b1 = led_bad.append("MODERN_OP", {"step": 1})
    _write_raw(bad, _v3_entry(b1["hash"], gl._canon))
    assert not led_bad.verify()
    assert led_bad.problem() == "entry 1: hash mismatch"


def test_v3_entry_that_rfc8785_cannot_serialize_fails_closed(tmp_path):
    path = str(tmp_path / "v3_nan.jsonl")
    led = gl.GenomeLedger(path)
    e1 = led.append("MODERN_OP", {"step": 1})
    entry = {"prev": e1["hash"], "ts": "2026-12-05T00:00:00Z", "kind": "RECEIPT", "v": 3,
             "payload": {"ratio": float("nan")}, "hash": "0" * 64}
    _write_raw(path, entry)
    assert not led.verify()
    assert led.problem().startswith("entry 1: cannot compute its v3 (RFC 8785) hash")


def test_genome_ledger_does_not_write_v3_through_the_legacy_ledger(tmp_path):
    led = gl.GenomeLedger(str(tmp_path / "no_v3_write.jsonl"))
    with pytest.raises(gl.UnsupportedVersionError):
        led.append("RECEIPT", {"step": 1}, version=3)
    assert led.chain == []


def test_record_written_by_dnalang_jcsledger_verifies_in_genome_ledger(tmp_path):
    lv = pytest.importorskip("dnalang.ledger_version")
    if not hasattr(lv, "JCSLedger"):
        pytest.skip("installed dnalang has no JCSLedger (predates ledger v3)")
    path = str(tmp_path / "jcs.jsonl")
    led = gl.GenomeLedger(path)
    led.append("MODERN_OP", {"step": 1})
    jl = lv.JCSLedger(path)
    written = lv.append_versioned(jl, "RECEIPT", {"payload": {"ratio": 1.0}}, version=3)
    assert written["v"] == 3
    assert jl.verify() is None
    assert led.verify(), led.problem()
    assert [gl.entry_version(r) for r in led.validated_entries()] == [2, 3]
