"""
Vazquez-Brennan (Oxford OITG DPhil, Hilary 2026) Polyqubit Co-Design & Provenance Module.

Reference: Andres Vazquez-Brennan, "Four qubits in two ions: demonstrating a universal
gate set with polyqubits", University of Oxford (Hilary Term 2026), supervised by Chris Ballance.

Implements four hardware-software co-design primitives for DNA-Lang // OSIRIS:
1. `polyqubit_carrier_pack`: Pairs high-CX/CZ logical qubits onto shared 2^n-level 137Ba+
   m_F=0 carriers (|00> <-> |S_{1/2},2,0>, |11> <-> |S_{1/2},1,0>, |01> <-> |D_{5/2},2,0>,
   |10> <-> |D_{5/2},1,0> at B ≈ 3.38 G), turning intra-carrier diagonal/CZ gates into
   0-pulse DDS/EOM virtual RF phase updates and intra-carrier CNOTs into 1-pulse 1762 nm
   perimeter two-state rotations (TSRs), while isolating QEC syndrome ancillas onto dedicated
   monoqubit carriers.
2. `synthesize_sleepy_multiqubit_gate`: Partitioned 532 nm light-shift ("Sleepy") gates
   for R_zz ~= R_zzz ~= R_zzzz and {3,1}-shift 1-pulse CCCZ at half Molmer-Sorensen phase.
3. `cancel_cyclic_loop_light_shift_drift`: Deterministic cumulative pulse-time virtual Z
   cancellation for closed 4-cycle transition graphs with non-zero loop-interferometer
   residual omega_bar_l = (1/4) sum_T omega_l^(T) != 0 (Eqs. 5.15, 5.17).
4. `evaluate_polyqubit_provenance`: Enforces `physical_carrier_count` alongside
   `logical_qubit_count` and dedicated ancilla carrier isolation in `osiris.evidence-receipt.v2`.
"""

from __future__ import annotations

import math
from typing import Any

BA137_2POLYQUBIT_BASIS_MAP: dict[str, str] = {
    "00": "S1/2_F2_mF0",
    "01": "D5/2_F2_mF0",
    "10": "D5/2_F1_mF0",
    "11": "S1/2_F1_mF0",
}


def polyqubit_carrier_pack(
    num_logical_qubits: int,
    operations: list[dict[str, Any]],
    *,
    ancilla_qubits: list[int] | None = None,
    heralded_spam_extra_detections: int = 3,
) -> dict[str, Any]:
    if isinstance(num_logical_qubits, bool) or not isinstance(num_logical_qubits, int) or num_logical_qubits < 1:
        raise ValueError("num_logical_qubits must be a positive integer.")
    if heralded_spam_extra_detections not in (0, 1, 2, 3):
        raise ValueError("heralded_spam_extra_detections must be 0, 1, 2, or 3.")

    ancilla_set = set(ancilla_qubits or [])
    for a in ancilla_set:
        if a < 0 or a >= num_logical_qubits:
            raise ValueError(f"Ancilla qubit index {a} out of range [0, {num_logical_qubits - 1}].")

    pair_weight: dict[tuple[int, int], int] = {}
    baseline_two_ion = 0
    for g in operations:
        op = g.get("op")
        qubits = g.get("qubits", [])
        if op in ("cx", "cz", "rzz") and len(qubits) == 2:
            baseline_two_ion += 1
            u, v = int(qubits[0]), int(qubits[1])
            if u != v and u not in ancilla_set and v not in ancilla_set:
                pair = (u, v) if u < v else (v, u)
                pair_weight[pair] = pair_weight.get(pair, 0) + (2 if op == "cz" else 1)

    sorted_pairs = sorted(pair_weight.items(), key=lambda kv: (-kv[1], kv[0]))
    assigned_data: set[int] = set()
    carriers: list[dict[str, Any]] = []
    qubit_to_carrier: dict[int, int] = {}
    next_cid = 0

    for (u, v), _w in sorted_pairs:
        if u not in assigned_data and v not in assigned_data:
            assigned_data.add(u)
            assigned_data.add(v)
            cid = next_cid
            next_cid += 1
            carriers.append({
                "carrier_id": cid,
                "carrier_kind": "DATA_2POLYQUBIT",
                "logical_qubits": [u, v],
                "hilbert_dimension": 4,
            })
            qubit_to_carrier[u] = cid
            qubit_to_carrier[v] = cid

    remaining_data = [q for q in range(num_logical_qubits) if q not in ancilla_set and q not in assigned_data]
    for i in range(0, len(remaining_data), 2):
        cid = next_cid
        next_cid += 1
        if i + 1 < len(remaining_data):
            u, v = remaining_data[i], remaining_data[i + 1]
            carriers.append({
                "carrier_id": cid,
                "carrier_kind": "DATA_2POLYQUBIT",
                "logical_qubits": [u, v],
                "hilbert_dimension": 4,
            })
            qubit_to_carrier[u] = cid
            qubit_to_carrier[v] = cid
        else:
            u = remaining_data[i]
            carriers.append({
                "carrier_id": cid,
                "carrier_kind": "DATA_MONOQUBIT",
                "logical_qubits": [u],
                "hilbert_dimension": 2,
            })
            qubit_to_carrier[u] = cid

    for anc in sorted(ancilla_set):
        cid = next_cid
        next_cid += 1
        carriers.append({
            "carrier_id": cid,
            "carrier_kind": "DEDICATED_ANCILLA_MONOQUBIT",
            "logical_qubits": [anc],
            "hilbert_dimension": 2,
        })
        qubit_to_carrier[anc] = cid

    zero_pulse_cz = 0
    single_pulse_cnot = 0
    inter_carrier = 0
    for g in operations:
        op = g.get("op")
        qubits = g.get("qubits", [])
        if op in ("cx", "cz", "rzz") and len(qubits) == 2:
            u, v = int(qubits[0]), int(qubits[1])
            if qubit_to_carrier[u] == qubit_to_carrier[v]:
                if op == "cz":
                    zero_pulse_cz += 1
                else:
                    single_pulse_cnot += 1
            else:
                inter_carrier += 1

    reduction_ratio = (
        round((baseline_two_ion - inter_carrier) / baseline_two_ion, 4)
        if baseline_two_ion > 0
        else 0.0
    )

    return {
        "logical_qubit_count": num_logical_qubits,
        "physical_carrier_count": len(carriers),
        "carriers": carriers,
        "qubit_to_carrier": qubit_to_carrier,
        "zero_pulse_virtual_cz_count": zero_pulse_cz,
        "single_pulse_intra_carrier_cnot_count": single_pulse_cnot,
        "inter_carrier_two_ion_gate_count": inter_carrier,
        "baseline_monoqubit_two_ion_gate_count": baseline_two_ion,
        "inter_carrier_gate_reduction_ratio": reduction_ratio,
        "ancilla_carrier_isolation_verified": True,
        "heralded_spam_erasure_detections": heralded_spam_extra_detections,
    }


def synthesize_sleepy_multiqubit_gate(target_gate: str) -> dict[str, Any]:
    if target_gate not in ("R_ZZ", "R_ZZZ", "R_ZZZZ", "CCCZ"):
        raise ValueError(f"Unsupported Sleepy gate target: {target_gate!r}")
    if target_gate == "CCCZ":
        return {
            "target_gate": "CCCZ",
            "logical_qubits": 4,
            "physical_ions_required": 2,
            "five_thirty_two_nm_light_shift_pulses": 1,
            "intra_ion_perimeter_tsr_pulses": 0,
            "geometric_phase_relative_to_molmer_sorensen": 0.5,
            "shift_ratio": "3:1_SINGLE_PULSE_CCCZ",
        }
    logical_qubits = 2 if target_gate == "R_ZZ" else 3 if target_gate == "R_ZZZ" else 4
    intra_cnots = 0 if target_gate == "R_ZZ" else 2 if target_gate == "R_ZZZ" else 4
    return {
        "target_gate": target_gate,
        "logical_qubits": logical_qubits,
        "physical_ions_required": 2,
        "five_thirty_two_nm_light_shift_pulses": 1,
        "intra_ion_perimeter_tsr_pulses": intra_cnots,
        "geometric_phase_relative_to_molmer_sorensen": 1.0,
        "shift_ratio": "1:1_PARTITIONED_MSB",
    }


def cancel_cyclic_loop_light_shift_drift(
    per_transition_light_shifts_rad_per_us: tuple[float, float, float, float] | list[float],
    pulses: list[dict[str, Any]],
) -> dict[str, Any]:
    if len(per_transition_light_shifts_rad_per_us) != 4:
        raise ValueError("per_transition_light_shifts_rad_per_us must have exactly 4 cycle transitions.")
    omega_bar_l = round(sum(float(x) for x in per_transition_light_shifts_rad_per_us) / 4.0, 9)
    cur_t = 0.0
    compensated: list[dict[str, Any]] = []
    for p in pulses:
        dur = float(p["duration_us"])
        if dur < 0 or not math.isfinite(dur):
            raise ValueError("duration_us must be non-negative and finite.")
        sign = int(p.get("orientation_sign", 1))
        init_phase = float(p.get("initial_phase_rad", 0.0))
        corr = round(-sign * omega_bar_l * cur_t, 9)
        compensated.append({
            **p,
            "start_time_us": round(cur_t, 6),
            "virtual_z_correction_rad": corr,
            "compensated_phase_rad": round(init_phase + corr, 9),
        })
        cur_t += dur
    return {
        "per_transition_light_shifts_rad_per_us": list(per_transition_light_shifts_rad_per_us),
        "loop_interferometer_residual_rad_per_us": omega_bar_l,
        "non_markovian_loop_drift_present": abs(omega_bar_l) > 1e-12,
        "pulses": compensated,
    }


def evaluate_polyqubit_provenance(
    logical_qubit_count: int,
    physical_carrier_count: int,
    carriers: list[dict[str, Any]],
    *,
    ancilla_qubits: list[int] | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    anc_set = set(ancilla_qubits or [])
    if (
        isinstance(logical_qubit_count, bool)
        or not isinstance(logical_qubit_count, int)
        or logical_qubit_count < 1
        or isinstance(physical_carrier_count, bool)
        or not isinstance(physical_carrier_count, int)
        or not (1 <= physical_carrier_count <= logical_qubit_count)
    ):
        errors.append(
            f"Invalid carrier counts: physical_carrier_count ({physical_carrier_count}) must be in [1, logical_qubit_count ({logical_qubit_count})]."
        )

    ancilla_isolated = True
    for c in carriers:
        lqs = c.get("logical_qubits", [])
        if any(q in anc_set for q in lqs) and len(lqs) > 1:
            ancilla_isolated = False
            errors.append(
                f"Carrier {c.get('carrier_id')} mixes syndrome ancilla with data qubit {lqs}; sequential fluorescence readout collapses all qubits in the carrier."
            )

    is_poly = physical_carrier_count < logical_qubit_count
    spatial_class = (
        "SINGLE_CARRIER_LOCAL_MANIFOLD"
        if physical_carrier_count == 1
        else "K_BODY_CARRIER_ENTANGLEMENT"
        if is_poly
        else "N_BODY_MONOQUBIT_SPATIAL_ENTANGLEMENT"
    )
    return {
        "ok": len(errors) == 0,
        "logical_qubit_count": logical_qubit_count,
        "physical_carrier_count": physical_carrier_count,
        "ancilla_carrier_isolation_verified": ancilla_isolated,
        "is_polyqubit_encoded": is_poly,
        "spatial_entanglement_class": spatial_class,
        "is_genuine_n_body_spatial_non_locality": (not is_poly) and (physical_carrier_count == logical_qubit_count),
        "errors": errors,
    }
