"""
Regression tests for:
1. OSIRIS REP7 Prospective Preregistration & 13Q Sub-Chain Decoder (`scripts/rep7_preregister_and_stage.py`)
2. Vazquez-Brennan (Oxford OITG DPhil, Hilary 2026) Polyqubit Co-Design & Provenance (`osiris_cli/polyqubit.py`)
3. `osiris.evidence-receipt.v2` physical_carrier_count & ancilla_carrier_isolation_verified enforcement.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from osiris_cli import execution_capsule, polyqubit


def test_polyqubit_carrier_pack_zero_pulse_cz_and_dedicated_ancilla_isolation() -> None:
    """Verify intra-carrier CZ becomes 0-pulse virtual RF phase update and QEC ancillas get dedicated monoqubit carriers."""
    ops = [
        {"op": "cz", "qubits": [0, 1]},
        {"op": "cz", "qubits": [0, 1]},
        {"op": "cx", "qubits": [0, 1]},
        {"op": "cz", "qubits": [2, 3]},
        {"op": "cx", "qubits": [0, 4]},  # data 0 -> syndrome ancilla 4
        {"op": "cx", "qubits": [1, 4]},  # data 1 -> syndrome ancilla 4
        {"op": "cx", "qubits": [2, 5]},  # data 2 -> syndrome ancilla 5
    ]
    res = polyqubit.polyqubit_carrier_pack(
        num_logical_qubits=6,
        operations=ops,
        ancilla_qubits=[4, 5],
        heralded_spam_extra_detections=3,
    )
    assert res["logical_qubit_count"] == 6
    # 4 data qubits packed into two 2-polyqubit carriers + 2 dedicated monoqubit ancilla carriers = 4 physical ions
    assert res["physical_carrier_count"] == 4
    assert res["zero_pulse_virtual_cz_count"] == 3
    assert res["single_pulse_intra_carrier_cnot_count"] == 1
    assert res["inter_carrier_two_ion_gate_count"] == 3
    assert res["baseline_monoqubit_two_ion_gate_count"] == 7
    assert res["ancilla_carrier_isolation_verified"] is True
    assert res["heralded_spam_erasure_detections"] == 3

    prov = polyqubit.evaluate_polyqubit_provenance(
        res["logical_qubit_count"],
        res["physical_carrier_count"],
        res["carriers"],
        ancilla_qubits=[4, 5],
    )
    assert prov["ok"] is True
    assert prov["ancilla_carrier_isolation_verified"] is True
    assert prov["is_polyqubit_encoded"] is True
    assert prov["spatial_entanglement_class"] == "K_BODY_CARRIER_ENTANGLEMENT"
    assert prov["is_genuine_n_body_spatial_non_locality"] is False


def test_sleepy_multiqubit_gates_and_single_pulse_cccz() -> None:
    """Verify partitioned 532 nm Sleepy R_ZZZZ and {3,1}-shift 1-pulse CCCZ at half MS geometric phase."""
    rzzzz = polyqubit.synthesize_sleepy_multiqubit_gate("R_ZZZZ")
    assert rzzzz["logical_qubits"] == 4
    assert rzzzz["physical_ions_required"] == 2
    assert rzzzz["five_thirty_two_nm_light_shift_pulses"] == 1
    assert rzzzz["intra_ion_perimeter_tsr_pulses"] == 4
    assert rzzzz["geometric_phase_relative_to_molmer_sorensen"] == 1.0

    cccz = polyqubit.synthesize_sleepy_multiqubit_gate("CCCZ")
    assert cccz["logical_qubits"] == 4
    assert cccz["physical_ions_required"] == 2
    assert cccz["five_thirty_two_nm_light_shift_pulses"] == 1
    assert cccz["intra_ion_perimeter_tsr_pulses"] == 0
    assert cccz["geometric_phase_relative_to_molmer_sorensen"] == 0.5
    assert cccz["shift_ratio"] == "3:1_SINGLE_PULSE_CCCZ"


def test_cyclic_loop_light_shift_drift_virtual_z_cancellation() -> None:
    """Verify Eq. 5.15 & 5.17 deterministic virtual Z phase cancellation on closed 4-cycle transition graph."""
    res = polyqubit.cancel_cyclic_loop_light_shift_drift(
        (0.04, 0.0, 0.0, 0.0),  # asymmetric single-beam shift -> omega_bar_l = 0.01 rad/us
        [
            {"transition_index": 0, "duration_us": 10.0, "initial_phase_rad": 0.5, "orientation_sign": 1},
            {"transition_index": 1, "duration_us": 20.0, "initial_phase_rad": 1.0, "orientation_sign": 1},
            {"transition_index": 2, "duration_us": 15.0, "initial_phase_rad": 0.0, "orientation_sign": -1},
        ],
    )
    assert res["loop_interferometer_residual_rad_per_us"] == pytest.approx(0.01)
    assert res["non_markovian_loop_drift_present"] is True
    p0, p1, p2 = res["pulses"]
    assert p0["start_time_us"] == 0.0 and p0["virtual_z_correction_rad"] == 0.0
    assert p1["start_time_us"] == 10.0 and p1["virtual_z_correction_rad"] == pytest.approx(-0.1)
    assert p2["start_time_us"] == 30.0 and p2["virtual_z_correction_rad"] == pytest.approx(0.3)


def test_polyqubit_provenance_rejects_shared_ancilla_carrier_and_invalid_receipt_carrier_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify fail-closed rejection when an ancilla shares a polyqubit carrier or physical_carrier_count > num_qubits."""
    bad_prov = polyqubit.evaluate_polyqubit_provenance(
        4,
        2,
        [
            {"carrier_id": 0, "carrier_kind": "DATA_2POLYQUBIT", "logical_qubits": [0, 1], "hilbert_dimension": 4},
            {"carrier_id": 1, "carrier_kind": "DATA_2POLYQUBIT", "logical_qubits": [2, 3], "hilbert_dimension": 4},
        ],
        ancilla_qubits=[3],
    )
    assert bad_prov["ok"] is False
    assert bad_prov["ancilla_carrier_isolation_verified"] is False

    # Verify receipt verifier enforces physical_carrier_count and ancilla_carrier_isolation_verified
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / ".osiris"))
    pub_pem, priv_pem = execution_capsule.generate_ed25519_keypair_pem(
        hashlib.sha256(b"osiris-polyqubit-receipt-test").digest()
    )
    qasm = 'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\nbit[2] c;\nh q[0];\ncx q[0], q[1];\nc = measure q;'
    source = "organism PolyBell { qreg q[2]; h q[0]; cx q[0], q[1]; }"
    req = {
        "schema_version": "osiris.execution-request.v1",
        "request_id": "req-poly-001",
        "template_id": "bell-2q",
        "source": source,
        "source_sha256": execution_capsule.sha256_hex(source),
        "qasm": qasm,
        "qasm_sha256": execution_capsule.sha256_hex(qasm),
        "num_qubits": 2,
        "shots": 1024,
        "seed": 42,
        "hardware": False,
        "requested_capabilities": ["sim:local"],
        "noise": {"depolarizing": 0, "dephasing": 0, "readout": 0},
    }
    preimage = {
        "schema_version": "osiris.execution-capsule.v1",
        "canonicalization": "RFC-8785-JCS",
        "issuer": "quantum-ide-rc1",
        "issued_at": "2026-11-30T12:00:00.000Z",
        "expires_at": "2027-11-30T12:00:00.000Z",
        "nonce": "poly-nonce-0001",
        "scope": "local:cli-sim",
        "handoff_reason": "USER_REQUESTED_CLI",
        "request": req,
    }
    preimage_json = execution_capsule.jcs_canonicalize(preimage)
    cap_sha = execution_capsule.sha256_hex(preimage_json)
    cap = {
        **preimage,
        "capsule_id": cap_sha,
        "capsule_sha256": cap_sha,
        "signature": {
            "status": "SIGNED",
            "algorithm": "Ed25519",
            "key_id": "osiris-poly-key",
            "public_key_pem": pub_pem,
            "signature_hex": execution_capsule.sign_ed25519_pem_message(preimage_json, priv_pem),
        },
        "cli_command": f"osiris run --capsule {cap_sha}",
    }
    outcome = execution_capsule.execute_capsule_bundle(
        cap,
        now_iso="2026-11-30T12:01:00.000Z",
        created_at="2026-11-30T12:01:00.000Z",
        sign_private_key_pem=priv_pem,
        sign_public_key_pem=pub_pem,
        sign_key_id="osiris-poly-key",
    )
    bundle = json.loads(json.dumps(outcome["receipt_bundle"]))
    # Set invalid physical_carrier_count = 5 > num_qubits = 2
    bundle["receipt"]["execution_parameters"]["physical_carrier_count"] = 5
    bundle["receipt"]["execution_parameters"]["ancilla_carrier_isolation_verified"] = False
    rep = execution_capsule.verify_evidence_receipt_bundle(bundle)
    assert rep["ok"] is False
    assert any("Invalid physical_carrier_count" in e for e in rep["errors"])
    assert any("Polyqubit QEC provenance violation" in e for e in rep["errors"])


def test_rep7_subchain_decoder_and_preregistration_lock_integrity() -> None:
    """Verify REP7 sub-chain no-reset detector extraction and sealed RFC 8785 preregistration lock files."""
    import importlib.util
    try:
        import rfc8785 as _rfc8785
    except ImportError:
        _rfc8785 = None

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "rep7_preregister_and_stage.py"
    spec = importlib.util.spec_from_file_location("rep7_preregister_and_stage", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Zero-noise round-trip: init_bits = [1,0,1,0,1,0,1], final = init_bits, cumulative no-reset syndromes
    init_bits = [1, 0, 1, 0, 1, 0, 1]
    true_s = [init_bits[k] ^ init_bits[k + 1] for k in range(6)]
    # Round 0 measurement m_0 = true_s; Round 1 no-reset measurement m_1 = m_0 ^ true_s = [0]*6; Round 2 m_2 = true_s
    syn_rounds = [true_s, [0] * 6, true_s]
    err7, def7 = mod.extract_subchain_logical_error(init_bits, syn_rounds, init_bits, 0, 7)
    assert err7 == 0 and def7 == 0
    for d, starts in ((5, (0, 2)), (3, (0, 2, 4))):
        for st in starts:
            err_sub, def_sub = mod.extract_subchain_logical_error(init_bits, syn_rounds, init_bits, st, d)
            assert err_sub == 0 and def_sub == 0

    for lock_name in ("rep7_preregistration_lock.json", "rep7_preregistration_lock_kingston.json"):
        lock_file = Path(__file__).resolve().parents[1] / "scripts" / lock_name
        assert lock_file.is_file(), f"Missing {lock_file}"
        lock_obj = json.loads(lock_file.read_text(encoding="utf-8"))
        assert lock_obj["campaign"] == "OSIRIS-QEC-REP7-PROSPECTIVE"
        assert lock_obj["hardware_submitted"] is False
        assert lock_obj["pub_count"] == 42
        assert lock_obj["total_shots_per_job"] == 164864
        assert lock_obj["simulated_precheck"]["lambda_3_to_5"] > 1.0
        assert lock_obj["simulated_precheck"]["lambda_5_to_7"] > 1.0
        claimed_sha = lock_obj.pop("preregistration_rfc8785_sha256")
        jcs_bytes = (
            _rfc8785.dumps(lock_obj)
            if _rfc8785 is not None
            else execution_capsule.jcs_canonicalize(lock_obj).encode("utf-8")
        )
        computed_sha = hashlib.sha256(jcs_bytes).hexdigest()
        assert claimed_sha == computed_sha
        assert execution_capsule.jcs_sha256_hex(lock_obj) == claimed_sha
