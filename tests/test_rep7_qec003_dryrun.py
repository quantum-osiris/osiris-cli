"""
Offline unit & provenance tests for OSIRIS-QEC-003 prospective 3-job REP7 SoftDrift + Blossom MWPM
preregistration package (`scripts/rep7_sim_dryrun.py` and `osiris_qec003_rep7_preregistration.json`).
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_rep7_dryrun_module():
    script_path = REPO_ROOT / "scripts" / "rep7_sim_dryrun.py"
    spec = importlib.util.spec_from_file_location("rep7_sim_dryrun", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_softdrift_blossom_mwpm_noiseless_and_single_fault_recovery() -> None:
    mod = _load_rep7_dryrun_module()
    snap = mod.load_frozen_fez_snapshot()
    pri7 = mod.build_softdrift_priors(snap, d_start=0, distance=7)
    dec7 = mod.SoftDriftBlossomDecoder(distance=7, rounds=3, priors=pri7)

    # 1. Noiseless no-reset cumulative syndrome trajectory on randomized gauge [1,0,1,1,0,1,0]
    init_bits = [1, 0, 1, 1, 0, 1, 0]
    true_s = [init_bits[k] ^ init_bits[k + 1] for k in range(6)]
    syn_rounds = [true_s, [0] * 6, true_s]
    err, defs = dec7.decode_subchain_no_reset(init_bits, syn_rounds, init_bits, d_start=0)
    assert err == 0 and defs == 0

    # 2. Single bit-flip fault on D_0 (left boundary representative) prior to final readout is corrected by Blossom MWPM
    flipped_d0 = list(init_bits)
    flipped_d0[0] ^= 1
    err_corr, defs_corr = dec7.decode_subchain_no_reset(flipped_d0, syn_rounds, init_bits, d_start=0)
    assert defs_corr == 1
    assert err_corr == 0

    # 3. Two-qubit bit-flip fault on D_0 and D_2 in d=7 is also corrected cleanly
    flipped_two = list(init_bits)
    flipped_two[0] ^= 1
    flipped_two[2] ^= 1
    err_two, defs_two = dec7.decode_subchain_no_reset(flipped_two, syn_rounds, init_bits, d_start=0)
    assert defs_two >= 2
    assert err_two == 0


def test_qec003_rep7_preregistration_manifest_and_qpu_lock() -> None:
    mod = _load_rep7_dryrun_module()
    manifest_path = REPO_ROOT / "experiments" / "qec003_rep7" / "osiris_qec003_rep7_preregistration.json"
    assert manifest_path.is_file(), f"Missing {manifest_path}"

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert mod.verify_rep7_qec003_manifest(manifest) is True
    assert manifest["campaign_id"] == "OSIRIS-QEC-003"
    assert manifest["execution_class"] == "CLASSICAL_SIMULATOR"
    assert manifest["hardware"] is False
    assert manifest["hardware_submitted"] is False
    assert manifest["live_qpu_submission_locked"] is True
    assert manifest["pinned_13q_chain"] == [111, 110, 109, 108, 107, 106, 105, 117, 125, 124, 123, 122, 121]

    sched = manifest["schedule_policy"]
    assert sched["prospective_jobs"] == 3
    assert sched["min_inter_job_spacing_minutes"] == 90
    assert sched["rounds_slate"] == [1, 3, 5, 7, 9]
    assert sched["shots_per_data_pub"] == 4096
    assert sched["total_shots_per_job"] == 164864
    assert sched["campaign_total_shots"] == 494592

    dry = manifest["offline_aer_dryrun_summary"]
    assert dry["ru_consumed"] == 0.0
    assert dry["lambda_3_to_5"] > 1.0
    assert dry["lambda_5_to_7"] > 1.0
    assert dry["lambda_3_to_7"] > dry["lambda_3_to_5"]

    # Spacing guard rejects jobs < 90 min apart
    assert mod.validate_inter_job_spacing(["2026-12-06T14:00:00Z", "2026-12-06T15:29:00Z"], 90) is False
    assert mod.validate_inter_job_spacing(["2026-12-06T14:00:00Z", "2026-12-06T15:30:00Z"], 90) is True

    # Live QPU submit flag fails closed
    with pytest.raises(SystemExit, match="GATE0_QPU_LOCK"):
        mod.main(["--submit-hardware"])
