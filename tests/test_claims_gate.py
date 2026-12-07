"""SYS-024 artifact firewall for commit messages and reports (ported from osiris-v630-gaps ACC-05)."""
import pytest

from osiris_cli.claims_gate import (ClaimsFirewallViolation, enforce, main, scan_text,
                                   strip_commit_comments)



@pytest.mark.parametrize("text,constant", [
    ("We confirm theta_lock = 51.843 deg as the resonance angle.", "THETA_LOCK"),
    ("Lambda_Phi = 2.176435e-8 s^-1 is the universal memory constant.", "LAMBDA_PHI"),
    ("Λ_Φ = 2.176435×10⁻⁸ s⁻¹", "LAMBDA_PHI"),
    ("F_max = 0.97871 bounds Bell fidelity.", "F_MAX"),
    ("ENTROPY_SUPPRESSION_Z29 observed on hardware.", "ENTROPY_SUPPRESSION_Z29"),
    ("Total: 740,000 shots across four backends.", "SHOTS_740K"),
    ("| theta_lock | 51.843 | validated |", "THETA_LOCK"),
    ("51.843 is not a coincidence.", "THETA_LOCK"),                       # negation is not retraction
    ("theta_lock = 51.843 is the lock angle, no doubt about it.", "THETA_LOCK"),
])
def test_affirmative_mentions_fail_closed(text, constant):
    hits = scan_text(text)
    assert [h.constant_id for h in hits] == [constant]
    with pytest.raises(ClaimsFirewallViolation):
        enforce(text)


@pytest.mark.parametrize("text", [
    "RETRACTED: theta_lock = 51.843 deg showed no resonance (z = -1.0).",
    "Erratum v5.3.1: the 0.97871 bound is refuted by published Bell fidelities.",
    "Lambda_Phi (2.176435e-8) is NOT_MEASURED; it is the Planck mass relabelled.",
    "ENTROPY_SUPPRESSION_Z29 is an ARTIFACT of the analysis window.",
    "The earlier 740,000 shots total was withdrawn.",
    "The reconciled Heron r2 ledger totals 2,326,528 shots.",
    "CORRELATED-NOISE-01 returned a null outcome; see the v5.3.1 errata.",
    "Angle 151.8431 and value 0.978712 are unrelated numbers.",
])
def test_retractions_and_unrelated_text_pass(text):
    assert scan_text(text) == []
    enforce(text)


def test_marker_must_be_in_the_same_sentence():
    text = "This was retracted. The resonance angle is 51.843 deg."
    assert [h.line_no for h in scan_text(text)] == [1]


def test_lowercase_artifact_is_not_a_verdict():
    assert scan_text("The build artifact pins theta = 51.843.")


def test_commit_msg_mode_ignores_git_comments_and_verbose_diff(tmp_path):
    msg = ("fix: reconcile ledger to 2,326,528 shots\n"
           "# Please enter the commit message\n"
           "# ------------------------ >8 ------------------------\n"
           "+THETA_LOCK = 51.843\n")
    assert scan_text(strip_commit_comments(msg)) == []
    p = tmp_path / "COMMIT_EDITMSG"
    p.write_text(msg, encoding="utf-8")
    assert main(["--commit-msg", str(p)]) == 0
    assert main([str(p)]) == 1   # without --commit-msg the diff line is scanned


def test_cli_usage_error():
    assert main([]) == 2


def test_commit_msg_hook_runs_the_gate(tmp_path):
    """The shipped hook blocks an affirmative retracted constant and passes a clean message."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    hook = repo / ".githooks" / "commit-msg"
    env = dict(os.environ, OSIRIS_HOOK_PYTHON=sys.executable)
    bad = tmp_path / "bad"
    bad.write_text("feat: theta_lock = 51.843 is the lock angle\n", encoding="utf-8")
    good = tmp_path / "good"
    good.write_text("fix: hold unbracketed pastes as one message\n", encoding="utf-8")
    assert subprocess.run(["sh", str(hook), str(bad)], env=env, capture_output=True).returncode == 1
    assert subprocess.run(["sh", str(hook), str(good)], env=env, capture_output=True).returncode == 0
