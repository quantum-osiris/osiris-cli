"""Live-chain handling for the REP7 A/B: the run chain must come from the arm's stage lock, and the
frozen qec001 snapshot only covers its pinned 13Q chain — decoding on any other chain must fail closed,
not silently use the wrong qubits' SoftDrift priors."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip("qiskit")  # 3.9 CI does not install qiskit (see .github/workflows/ci.yml)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dry = _load("rep7_sim_dryrun", "scripts/rep7_sim_dryrun.py")
stage = _load("rep7_preregister_and_stage", "scripts/rep7_preregister_and_stage.py")

SNAP = dry.load_frozen_fez_snapshot()
LIVE_CHAIN = [59, 75, 74, 73, 79, 93, 92, 91, 98, 111, 110, 109, 118]   # what ibm_fez auto-selected 2026-12-15
DD_LOCK = REPO_ROOT / "scripts" / "rep7_preregistration_lock_dd_staggered_xy4.json"


def test_priors_default_is_the_pinned_chain_byte_for_byte():
    a = dry.build_softdrift_priors(SNAP, d_start=0, distance=7)
    b = dry.build_softdrift_priors(SNAP, d_start=0, distance=7, chain=dry.PINNED_FEZ_13Q_CHAIN)
    assert a == b and a["data_qubits"][0] == dry.PINNED_FEZ_13Q_CHAIN[0]


def test_live_chain_without_snapshot_coverage_fails_closed():
    # the frozen snapshot covers only its pinned chain; priors for the auto-selected live chain
    # must raise, not silently borrow another chain's qubit calibration
    with pytest.raises(ValueError, match="lacks calibration"):
        dry.build_softdrift_priors(SNAP, d_start=0, distance=7, chain=LIVE_CHAIN)
    with pytest.raises(ValueError, match="lacks calibration"):
        dry.build_fez_calibrated_aer_noise(SNAP, chain=LIVE_CHAIN)


def test_resolve_run_chain_validates():
    assert dry.resolve_run_chain(None) == dry.PINNED_FEZ_13Q_CHAIN
    with pytest.raises(ValueError, match="13 distinct"):
        dry.resolve_run_chain([1, 2, 3])
    with pytest.raises(ValueError, match="13 distinct"):
        dry.resolve_run_chain(list(range(13)) + [0])


@pytest.mark.skipif(not DD_LOCK.is_file(), reason="DD-arm stage lock not generated on this checkout")
def test_run_chain_from_lock_verifies_hash_and_returns_live_chain():
    chain = dry.run_chain_from_lock(DD_LOCK)
    assert list(chain) == LIVE_CHAIN
    lock = json.loads(DD_LOCK.read_text(encoding="utf-8"))
    assert lock["qpy_sha256"].startswith("8594aa59")     # byte-identical to the sandbox-tested DD build


def test_validate_forced_chain_accepts_contiguous_and_rejects_broken():
    pinned = list(dry.PINNED_FEZ_13Q_CHAIN)
    adj = {q: set() for q in pinned}
    for a, b in zip(pinned, pinned[1:]):
        adj[a].add(b)
        adj[b].add(a)
    stage.validate_forced_chain(adj, pinned)                      # ok
    with pytest.raises(ValueError, match="not contiguous"):
        stage.validate_forced_chain(adj, pinned[:-1] + [0])       # distinct qubit, but 122-0 is not an edge
    with pytest.raises(ValueError, match="13 distinct"):
        stage.validate_forced_chain(adj, pinned[:-1])


def test_write_submission_receipt_appends_without_touching_lock(tmp_path):
    lock_payload = {"arm": "dd_idle_staggered_xy4", "qpy_sha256": "ab" * 32,
                    "preregistration_rfc8785_sha256": "cd" * 32}
    out = tmp_path / "rep7_preregistration_lock_dd_staggered_xy4.json"
    out.write_bytes(b"original-lock-bytes")
    submitted = [{"shots": 512, "pubs": 2, "job_id": "j_sentinel"},
                 {"shots": 4096, "pubs": 40, "job_id": "j_data"}]
    receipt = stage.write_submission_receipt(str(out), lock_payload, submitted, "ibm_fez", LIVE_CHAIN)
    assert out.read_bytes() == b"original-lock-bytes"              # WAL lock untouched
    on_disk = json.loads((tmp_path / (out.name + ".submission.json")).read_text(encoding="utf-8"))
    assert on_disk == {k: v for k, v in receipt.items() if not k.startswith("_")}
    assert on_disk["hardware_submitted"] is True and on_disk["chain"] == LIVE_CHAIN
    assert on_disk["jobs"] == submitted
    assert on_disk["preregistration_rfc8785_sha256"] == "cd" * 32
