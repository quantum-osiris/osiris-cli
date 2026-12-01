"""Tests for CRSM-11D Informational Thermodynamics & Protocol Z.8 Recursive QEC Engine."""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from osiris_cli import crsm_protocol_z8 as crsm
from osiris_cli import models_cli


def test_forensic_register_preserves_refuted_and_artifact_dispositions():
    by_id = {item["id"]: item for item in crsm.FORENSIC_CRSM_ARTIFACTS}
    assert by_id["PHI_CRITICAL_7_69"]["disposition"] == "ARTIFACT"
    assert by_id["THETA_LOCK_51_843"]["disposition"] == "REFUTED"
    assert by_id["TRIADIC_EFFICIENCY_5701587"]["disposition"] == "NOT_MEASURED"
    assert by_id["WARNING_NEGENTROPIC_GAIN"]["disposition"] == "SUPPORTED"
    assert by_id["PROTOCOL_Z8_RECURSIVE_QEC"]["disposition"] == "SUPPORTED"


def test_density_matrix_validation_entropy_and_coherence():
    # Pure |+> state has S(rho) = 0 bits and relative entropy of coherence Lambda(rho) = 1.0 bit
    ket_plus = np.array([1.0, 1.0], dtype=complex) / math.sqrt(2.0)
    rho_plus = np.outer(ket_plus, ket_plus.conj())
    chk = crsm.validate_density_matrix(rho_plus)
    assert chk["valid"] is True
    assert abs(crsm.von_neumann_entropy_bits(rho_plus) - 0.0) < 1e-9
    assert abs(crsm.relative_entropy_of_coherence_bits(rho_plus) - 1.0) < 1e-9

    # Maximally mixed state I/2 has S(rho) = 1.0 bit and Lambda(rho) = 0.0 bits
    rho_mixed = 0.5 * np.eye(2, dtype=complex)
    assert abs(crsm.von_neumann_entropy_bits(rho_mixed) - 1.0) < 1e-9
    assert abs(crsm.relative_entropy_of_coherence_bits(rho_mixed) - 0.0) < 1e-9

    # Invalid non-PSD matrix is rejected
    bad_rho = np.array([[1.2, 0.0], [0.0, -0.2]], dtype=complex)
    assert crsm.validate_density_matrix(bad_rho)["valid"] is False


def test_protocol_z8_analytical_and_cptp_bit_flip_baseline():
    # At p = 0.10, single-cycle p_L = 3p^2 - 2p^3 = 0.0280
    assert abs(crsm.analytical_rep3_logical_error(0.10) - 0.0280) < 1e-12

    res = crsm.run_protocol_z8_experiment(p_error=0.10, cycles=3, noise_model="bit_flip")
    base = res["analytical_baseline"]
    assert abs(base["single_cycle_logical_error_3p2_minus_2p3"] - 0.0280) < 1e-6
    assert abs(base["unencoded_survival_probability"] - 0.7290) < 1e-6
    assert abs(base["encoded_survival_probability"] - 0.918330) < 1e-5

    # Verify arbitrary superposition preservation vs trivial |0> reset decoy
    ver = res["verification"]
    assert ver["density_matrix_check"]["valid"] is True
    assert ver["encoded_logical_fidelity"] > ver["unencoded_control_fidelity"]
    assert ver["arbitrary_state_preserved"] is True
    assert ver["trivial_reset_rejected"] is True
    assert abs(ver["trivial_zero_reset_decoy_fidelity"] - 0.5) < 1e-6

    # Verify 11D state vector and Second Law thermodynamic conservation
    state = res["crsm_11d_state"]
    assert state["R_cycles"] == 3
    assert state["Xi_bits"] > 0.0
    thermo = res["thermodynamic_audit"]
    assert thermo["second_law_satisfied"] is True
    assert thermo["second_law_violated"] is False
    assert thermo["total_entropy_production_sigma_bits"] >= 0.0


@pytest.mark.parametrize("noise_model", ["bit_flip", "phase_flip", "depolarizing", "amplitude_damping", "coherent_rotation"])
def test_protocol_z8_supports_all_noise_models(noise_model):
    res = crsm.run_protocol_z8_experiment(p_error=0.05, cycles=2, noise_model=noise_model, coherent_error_rad=0.2)
    assert res["verification"]["density_matrix_check"]["valid"] is True
    assert res["thermodynamic_audit"]["second_law_satisfied"] is True
    assert len(res["stages"]) == 10


def test_phase_conjugate_ablation_and_hypotheses_h1_to_h6():
    sweep = crsm.run_phase_conjugate_ablation_sweep(coherent_drift_deg=28.0, stochastic_p=0.10)
    assert sweep["best_coherent_cancellation_angle_deg"] == 28.0
    assert abs(sweep["best_coherent_fidelity"] - 1.0) < 1e-6
    assert sweep["theta_51_843_improves_stochastic_noise"] is False
    assert sweep["theta_51_843_universal_resonance_disposition"] == "REFUTED"

    report = crsm.evaluate_crsm_hypotheses()
    by_h = {h["id"]: h["disposition"] for h in report["hypotheses"]}
    assert by_h == {
        "H1": "SUPPORTED",
        "H2": "SUPPORTED",
        "H3": "SUPPORTED",
        "H4": "REFUTED",
        "H5": "SUPPORTED",
        "H6": "SUPPORTED",
    }


def test_cli_experiment_and_research_crsm_subcommands(capsys):
    assert models_cli.main(["experiment", "crsm", "--p-error", "0.10", "--cycles", "3", "--json"]) == 0
    exp_out = json.loads(capsys.readouterr().out)
    assert exp_out["schema"] == "osiris.crsm-protocol-z8.v1"
    assert exp_out["thermodynamic_audit"]["second_law_satisfied"] is True

    assert models_cli.main(["research", "crsm", "--json"]) == 0
    res_out = json.loads(capsys.readouterr().out)
    assert res_out["schema"] == "osiris.crsm-frontier-report.v1"
    assert len(res_out["hypotheses"]) == 6
