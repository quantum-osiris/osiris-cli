"""S117 WP-09: the research lifecycle extends TaskCoordinator envelopes, the task receipt chain and SYS-021/024/025.

Grants here are real: an ed25519 key made with ssh-keygen, enrolled in a temporary allowed_signers file, signs
grant.json, and `grants.authorize` verifies it and consumes it in a temporary authorization ledger.
"""
from __future__ import annotations

import functools
import json
import shutil
import subprocess

import pytest

from osiris_cli import grants
from osiris_cli.research_lifecycle import (
    POLICY_VERSION,
    Authority,
    GrantPresentation,
    ResearchLifecycle,
    TransitionRequest,
    document_sha256,
)

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs OpenSSH ssh-keygen")

NOW = 1_797_000_000.0
OP = Authority("operator", "osiris-operator", "ctx-operator")
RUNNER = Authority("deterministic_code", "execute_and_harvest.py", "ctx-runner")
ANALYSIS = Authority("deterministic_code", "analyze.py", "ctx-analysis")
AUDITOR = Authority("auditor", "auditor-1", "ctx-audit")
MODEL = Authority("model", "qwen2.5-coder:7b", "ctx-model")

PREREG = "# Preregistration\nH1: delta > 0 at alpha 0.025.\n"
REVIEW = {"verdict": "PASS", "reviewer": {"kind": "human", "id": "reviewer-1", "context_id": "ctx-reviewer"}}
BUNDLE = {"circuits": ["np01.qasm"], "shots": 64}
SOURCES = {"run.py": "def total_shots(pubs, shots):\n    return len(pubs) * shots\n"}
COMPILATION = {"schema": "osiris.dnalang_tket_receipt/1", "ok": True, "parity": {"max_abs_deviation": 2.5e-15}}


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def env(tmp_path):
    key = tmp_path / "owner"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "owner", "-f", str(key)], check=True)
    kind, blob = (tmp_path / "owner.pub").read_text().split()[:2]
    signers = tmp_path / "allowed_signers"
    signers.write_text(f'owner namespaces="osiris-grant" {kind} {blob}\n')
    clock = Clock(NOW)
    home = tmp_path / "osiris_home"
    auth_ledger = home / "authorization_ledger.jsonl"
    authorizer = functools.partial(grants.authorize, allowed_signers=str(signers), ledger_path=str(auth_ledger),
                                   now=NOW, clock=lambda: (True, "test clock"))
    lc = ResearchLifecycle(osiris_home=home, authorizer=authorizer, clock=clock)

    def make_grant(item, name="grant.json"):
        path = tmp_path / name
        path.write_bytes(grants.draft(document_sha256(BUNDLE), "research.execute:" + item, 900, now=NOW - 60))
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", "osiris-grant", str(path)],
                       check=True, capture_output=True)
        return GrantPresentation(str(path))

    return lc, clock, make_grant


def step(lc, item, to, authority, evidence="STATIC_RECORD", docs=None, grant=None, reason="", hashes=None,
         from_state=None, envelope_sha=None, policy=POLICY_VERSION):
    e = lc.load(item)
    docs = dict(docs or {})
    h = {k: document_sha256(v) for k, v in docs.items()}
    h.update(hashes or {})
    return lc.transition(TransitionRequest(item, from_state or e["research_lifecycle"]["state"], to, authority, policy,
                                           envelope_sha or e["envelope_sha256"], evidence, h, docs, grant, reason))


def to_g1(lc, item, target="simulator"):
    lc.create_item(item, title=f"{item} study", execution_target=target, authority=OP)
    assert step(lc, item, "G0_DESIGN", OP, docs={"intake_card": f"intake {item}"})
    assert step(lc, item, "G1_INDEPENDENT_REVIEW", OP, docs={"preregistration": PREREG})


def stage_docs(**over):
    docs = {"preregistration": PREREG, "review_response": REVIEW, "staged_bundle": BUNDLE,
            "staged_sources": SOURCES, "compilation_receipt": COMPILATION}
    docs.update(over)
    return docs


def to_g2(lc, item, target="simulator"):
    to_g1(lc, item, target)
    assert step(lc, item, "G2_STAGED", OP, docs=stage_docs())


def fresh_calibration(clock, age_s=3600):
    from datetime import datetime, timezone
    return {"backend": "ibm_kingston",
            "captured_utc": datetime.fromtimestamp(clock.t - age_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def test_a_simulator_item_runs_the_whole_lifecycle_with_receipts(env):
    lc, clock, make_grant = env
    to_g2(lc, "S1")
    d = step(lc, "S1", "G3_AUTHORIZED", OP, docs={"preregistration": PREREG, "staged_bundle": BUNDLE},
             grant=make_grant("S1"))
    assert d, d.codes
    g = d.receipt["body"]["grant"]
    assert g["kind"] == "SYS021_GRANT" and g["consumption"] == "CONSUMED"
    consumed = [json.loads(x) for x in open(lc.auth_ledger, encoding="utf-8") if x.strip()][-1]
    assert consumed["kind"] == grants.CONSUMED and d.receipt["body"]["refs"]["authorization_ledger_hash"] == \
        consumed["hash"]
    assert step(lc, "S1", "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE})
    assert step(lc, "S1", "HARVESTED", RUNNER, "SIMULATED", docs={"raw_results": {"counts": {"00": 32, "11": 32}}})
    assert step(lc, "S1", "ANALYZED", ANALYSIS, "COMPUTED", docs={"preregistration": PREREG, "analysis": "d=0.1"})
    assert step(lc, "S1", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": "recomputed; agrees"})
    assert step(lc, "S1", "CLAIMS_FIREWALL", RUNNER, docs={"claims_text": "Simulated delta 0.1; no hardware claim."})
    final = step(lc, "S1", "ARCHIVED", OP, docs={"archive_manifest": {"files": ["analysis.json"]}})
    assert final and final.envelope["status"] == "AUDITOR_REVIEW"       # envelope VERIFIED stays with audit_task
    v = lc.verify_item("S1")
    assert v["ok"] and v["state"] == "ARCHIVED" and v["transitions"] == 11, v
    ok, n, err = lc.receipts.verify()
    assert ok and n == 11, err
    assert all(r["body"]["grant"] for r in lc._rows("S1", "TRANSITIONED")[1:])   # every transition names its grant


def test_a_model_never_changes_state_and_its_proposal_is_recorded(env):
    lc, _, _ = env
    to_g1(lc, "M1")
    d = step(lc, "M1", "G2_STAGED", MODEL, docs=stage_docs())
    assert not d and "MODEL_CANNOT_TRANSITION" in d.codes
    row = lc.propose("M1", model_id="qwen2.5-coder:7b", context_id="ctx-model", proposal="stage it now",
                     suggested_to_state="G2_STAGED")
    assert row["body"]["evidence_class"] == "PREVIEW" and row["body"]["verification"]["outcome"] == "PROPOSAL"
    assert row["body"]["task"]["state_before"] == row["body"]["task"]["state_after"] == "G1_INDEPENDENT_REVIEW"
    assert lc.load("M1")["research_lifecycle"]["state"] == "G1_INDEPENDENT_REVIEW" and lc.verify_item("M1")["ok"]


def test_input_state_and_policy_version_are_verified(env):
    lc, _, _ = env
    lc.create_item("V1", title="v", execution_target="simulator", authority=OP)
    stale = lc.load("V1")["envelope_sha256"]
    assert step(lc, "V1", "G0_DESIGN", OP, docs={"intake_card": "x"})
    d = step(lc, "V1", "G1_INDEPENDENT_REVIEW", OP, docs={"preregistration": PREREG}, envelope_sha=stale)
    assert "STALE_INPUT_STATE" in d.codes
    d = step(lc, "V1", "G1_INDEPENDENT_REVIEW", OP, docs={"preregistration": PREREG}, from_state="INTAKE")
    assert any(c.startswith("FROM_STATE_MISMATCH") for c in d.codes)
    d = step(lc, "V1", "G1_INDEPENDENT_REVIEW", OP, docs={"preregistration": PREREG}, policy="research-lifecycle/0")
    assert any(c.startswith("POLICY_VERSION_MISMATCH") for c in d.codes)
    assert [r["body"]["verification"]["outcome"] for r in lc._rows("V1")].count("REFUSED") == 3


def test_unauthorized_promotion_is_refused(env):
    lc, _, _ = env
    lc.create_item("U1", title="u", execution_target="simulator", authority=OP)
    assert "AUTHORITY_NOT_PERMITTED:deterministic_code" in step(lc, "U1", "G0_DESIGN", RUNNER,
                                                                docs={"intake_card": "x"}).codes
    assert any(c.startswith("TRANSITION_NOT_ALLOWED") for c in step(lc, "U1", "G2_STAGED", OP).codes)
    assert "ARTIFACT_MISSING:intake_card" in step(lc, "U1", "G0_DESIGN", OP).codes
    d = step(lc, "U1", "G0_DESIGN", OP, docs={"intake_card": "x"}, hashes={"intake_card": "0" * 64})
    assert "DOCUMENT_HASH_MISMATCH:intake_card" in d.codes
    assert "EVIDENCE_CLASS_NOT_PERMITTED:HARDWARE_ATTESTED" in step(lc, "U1", "G0_DESIGN", OP, "HARDWARE_ATTESTED",
                                                                    docs={"intake_card": "x"}).codes


def test_the_preregistration_is_frozen_at_g1(env):
    lc, _, _ = env
    to_g1(lc, "P1")
    d = step(lc, "P1", "G2_STAGED", OP, docs=stage_docs(preregistration=PREREG + "H2 added later.\n"))
    assert "PREREGISTRATION_MUTATED" in d.codes


@pytest.mark.parametrize("over, code", [
    ({"review_response": {**REVIEW, "reviewer": {"kind": "human", "id": "me", "context_id": "ctx-operator"}}},
     "REVIEW_NOT_INDEPENDENT"),
    ({"review_response": {**REVIEW, "verdict": "FAIL"}}, "REVIEW_NOT_PASS"),
    ({"review_response": {**REVIEW, "reviewer": {"kind": "model", "id": "m", "context_id": "ctx-x"}}},
     "REVIEWER_KIND_INVALID:model"),
    ({"review_response": {**REVIEW, "reviewer": {"kind": "independent_agent", "id": "a", "context_id": "ctx-y"}}},
     "AGENT_REVIEW_WITHOUT_EXECUTABLE_ARTIFACTS"),
    ({"compilation_receipt": {**COMPILATION, "ok": False}}, "INVALID_COMPILATION_EVIDENCE"),
    ({"compilation_receipt": {"ok": True}}, "INVALID_COMPILATION_EVIDENCE"),
    ({"staged_sources": {"run.py": "def run():\n    pass\n"}}, "SYS025_PAYLOAD_REJECTED:run.py"),
])
def test_staging_requires_independent_review_valid_compilation_and_sys025(env, over, code):
    lc, _, _ = env
    to_g1(lc, "R1")
    assert code in step(lc, "R1", "G2_STAGED", OP, docs=stage_docs(**over)).codes


def consumed_count(lc):
    try:
        with open(lc.auth_ledger, encoding="utf-8") as fh:
            return sum(json.loads(x)["kind"] == grants.CONSUMED for x in fh if x.strip())
    except FileNotFoundError:
        return 0


def test_a_grant_is_used_once_and_a_refusal_does_not_burn_it(env):
    lc, clock, make_grant = env
    to_g2(lc, "H1", target="hardware")
    grant = make_grant("H1")
    docs = {"preregistration": PREREG, "staged_bundle": BUNDLE, "calibration": fresh_calibration(clock, 3 * 86400)}
    d = step(lc, "H1", "G3_AUTHORIZED", OP, docs=docs, grant=grant)
    assert any(c.startswith("STALE_CALIBRATION") for c in d.codes)
    assert consumed_count(lc) == 0                                              # refused before SYS-021 ran
    docs["calibration"] = fresh_calibration(clock)
    assert step(lc, "H1", "G3_AUTHORIZED", OP, docs=docs, grant=grant)          # the same grant still works
    assert consumed_count(lc) == 1
    to_g2(lc, "H2", target="hardware")
    d = step(lc, "H2", "G3_AUTHORIZED", OP, docs=docs, grant=grant)
    assert d.codes == ("GRANT_REPLAY",)
    d = step(lc, "H2", "G3_AUTHORIZED", OP, docs=docs, grant=make_grant("H1", name="other.json"))
    assert any(c.startswith("GRANT_REFUSED") for c in d.codes)                   # scope is bound to the item
    assert "GRANT_REQUIRED" in step(lc, "H2", "G3_AUTHORIZED", OP, docs=docs).codes


def test_simulator_results_cannot_satisfy_a_hardware_item(env):
    lc, clock, make_grant = env
    to_g2(lc, "X1", target="hardware")
    cal = fresh_calibration(clock)
    assert step(lc, "X1", "G3_AUTHORIZED", OP, docs={"preregistration": PREREG, "staged_bundle": BUNDLE,
                                                      "calibration": cal}, grant=make_grant("X1"))
    assert step(lc, "X1", "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE, "calibration": cal})
    d = step(lc, "X1", "HARVESTED", RUNNER, "SIMULATED", docs={"raw_results": {"counts": {"0": 64}}})
    assert {"SIMULATOR_CANNOT_SATISFY_HARDWARE", "HARDWARE_JOB_IDS_MISSING"} <= set(d.codes)
    d = step(lc, "X1", "HARVESTED", RUNNER, "HARDWARE_ATTESTED",
             docs={"raw_results": {"provider_job_ids": ["d0abc123"], "counts": {"0": 64}}})
    assert d and d.receipt["body"]["hardware"] is True


def test_a_simulator_item_cannot_claim_hardware(env):
    lc, _, make_grant = env
    to_g2(lc, "Y1")
    assert step(lc, "Y1", "G3_AUTHORIZED", OP, docs={"preregistration": PREREG, "staged_bundle": BUNDLE},
                grant=make_grant("Y1"))
    assert step(lc, "Y1", "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE})
    d = step(lc, "Y1", "HARVESTED", RUNNER, "HARDWARE_ATTESTED", docs={"raw_results": {"provider_job_ids": ["j"]}})
    assert "HARDWARE_CLAIM_FOR_SIMULATOR_TARGET" in d.codes


def _to_analyzed(lc, make_grant, item):
    to_g2(lc, item)
    assert step(lc, item, "G3_AUTHORIZED", OP, docs={"preregistration": PREREG, "staged_bundle": BUNDLE},
                grant=make_grant(item))
    assert step(lc, item, "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE})
    assert step(lc, item, "HARVESTED", RUNNER, "SIMULATED", docs={"raw_results": {"counts": {"0": 64}}})
    assert step(lc, item, "ANALYZED", ANALYSIS, "COMPUTED", docs={"preregistration": PREREG, "analysis": "a"})


def test_verification_needs_an_independent_auditor_and_claims_pass_sys024(env):
    lc, _, make_grant = env
    _to_analyzed(lc, make_grant, "A1")
    self_audit = Authority("auditor", "analyze.py", "ctx-other")
    assert "AUDITOR_NOT_INDEPENDENT" in step(lc, "A1", "VERIFIED", self_audit, "COMPUTED",
                                             docs={"verification_report": "r"}).codes
    assert step(lc, "A1", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": "r"})
    d = step(lc, "A1", "CLAIMS_FIREWALL", RUNNER, docs={"claims_text": "We confirm theta_lock = 51.843 deg."})
    assert any(c.startswith("SYS024_CLAIMS_FIREWALL_HIT:THETA_LOCK") for c in d.codes)
    assert step(lc, "A1", "CLAIMS_FIREWALL", RUNNER,
                docs={"claims_text": "theta_lock = 51.843 deg was refuted and is not used."})


def test_a_hand_edited_envelope_is_detected(env):
    lc, _, _ = env
    to_g1(lc, "T1")
    e = lc.load("T1")
    e["research_lifecycle"]["state"] = "VERIFIED"                    # resealed: the seal alone cannot catch this
    lc.coord._write_task_unlocked(e)
    d = step(lc, "T1", "CLAIMS_FIREWALL", RUNNER, docs={"claims_text": "x"})
    assert "RECEIPT_CHAIN_MISMATCH" in d.codes
    v = lc.verify_item("T1")
    assert not v["ok"] and any(p.startswith("ENVELOPE_STATE_DISAGREES") for p in v["problems"])


def test_a_block_after_authorization_resumes_only_by_restaging(env):
    lc, _, make_grant = env
    to_g2(lc, "B1")
    assert step(lc, "B1", "G3_AUTHORIZED", OP, docs={"preregistration": PREREG, "staged_bundle": BUNDLE},
                grant=make_grant("B1"))
    assert "REASON_REQUIRED" in step(lc, "B1", "BLOCKED", OP).codes
    assert step(lc, "B1", "BLOCKED", OP, reason="backend maintenance")
    assert any(c.startswith("TRANSITION_NOT_ALLOWED") for c in step(lc, "B1", "G3_AUTHORIZED", OP).codes)
    assert step(lc, "B1", "G2_STAGED", OP)                          # a new grant is needed to go on
    assert lc.verify_item("B1")["ok"]


def test_an_authorization_expires_before_execution(env):
    lc, clock, make_grant = env
    to_g2(lc, "E1")
    assert step(lc, "E1", "G3_AUTHORIZED", OP, docs={"preregistration": PREREG, "staged_bundle": BUNDLE},
                grant=make_grant("E1"))
    clock.t += 2 * 3600
    d = step(lc, "E1", "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE})
    assert any(c.startswith("AUTHORIZATION_EXPIRED") for c in d.codes)
    assert step(lc, "E1", "EXPIRED", RUNNER)
    assert step(lc, "E1", "ARCHIVED", OP, docs={"archive_manifest": {"reason": "expired"}})
    assert lc.verify_item("E1")["ok"]


def test_receipts_are_float_free_and_the_chain_verifies(env):
    lc, _, _ = env
    to_g1(lc, "F1")
    step(lc, "F1", "G2_STAGED", MODEL, docs=stage_docs())               # one refusal, carrying a float in a document
    ok, n, err = lc.receipts.verify()
    assert ok, err
    text = lc.receipts.path.read_text(encoding="utf-8")
    assert "2.5e-15" not in text and n == 4


def test_cli_verify_is_read_only_and_reports(env, capsys):
    from osiris_cli import research_lifecycle as RL
    lc, _, _ = env
    to_g1(lc, "C1")
    before = lc.receipts.path.read_bytes()
    assert RL.main(["verify", "C1", "--osiris-home", str(lc.coord.state_root)]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "G1_INDEPENDENT_REVIEW"
    assert lc.receipts.path.read_bytes() == before
