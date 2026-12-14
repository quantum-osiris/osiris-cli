"""Ratchet: no new module in the governed core may carry a refuted CRSM constant.

The SYS-024 register (``osiris_cli/claims.py``) marks the historical constants
(theta_lock, Phi = 0.7734, the tau-phase, Lambda_Phi, chi_pc) as not legit.
Guards, detectors and refutation text are allowed to contain the values; a new
module that starts using them as live defaults must fail this test.
"""
from __future__ import annotations

import re
from pathlib import Path

from osiris_cli import claims

PKG = Path(__file__).resolve().parents[1] / "osiris_cli"

# module -> why the literals are expected there
ALLOWED = {
    "claims.py": "the register itself",
    "claims_gate.py": "SYS-024 commit-msg gate",
    "claim_provenance.py": "SYS-024 provenance patterns",
    "mobile_cli_worker.py": "SYS-024 deny-list for worker payloads",
    "plan_gates.py": "G-11 plan gate",
    "physics_model.py": "SYS-024 model-claim patterns",
    "research_ops.py": "refutation-aware research scanner",
    "osiris_repl.py": "display lines print each value next to its register verdict",
    "dnalang/edge_organism.py": "compile-time rejection of refuted constants",
    "orchestration_departments.py": "refutation text",
    "crsm_protocol_z8.py": "null-hypothesis sweep: theta is a tested value, not a lock",
    "s26_cartographer.py": "docstring: zero refuted numerology",
    "evolution_engine.py": "test-vector strings for the SYS-024 filter",
    "living.py": "honest-assessment text",
}

LITERAL = re.compile(r"51\.843|2\.176435e-0?8|0\.97871|0\.7734|46\.98")

HISTORICAL = ("THETA_LOCK", "PHI_THRESHOLD", "K8_REVIVAL", "LAMBDA_PHI", "TAU_PHASE")


def test_register_still_marks_the_historical_constants_not_legit():
    by_id = {c.id: c for c in claims.REGISTER}
    for claim_id in HISTORICAL:
        assert claim_id in by_id, f"{claim_id} vanished from the SYS-024 register"
        assert by_id[claim_id].standing() != "legit", (
            f"{claim_id} is now marked {by_id[claim_id].verdict}; a return to 'legit' "
            "needs new reviewed evidence, not a test edit"
        )


def test_no_new_module_carries_a_refuted_constant():
    offenders = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        if rel in ALLOWED:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if LITERAL.search(line):
                offenders.append(f"{rel}:{lineno}: {line.strip()[:120]}")
    assert offenders == [], (
        "new refuted-constant literal(s) in the governed core; put the value behind a "
        "SYS-024 guard, or add the module to ALLOWED with a reason:\n"
        + "\n".join(offenders)
    )
