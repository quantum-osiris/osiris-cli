"""S117 WP-09 / S118: the research lifecycle extends TaskCoordinator envelopes, the task receipt chain and
SYS-021/024/025, and holds under adversarial use before it is given physical execution authority.

Signatures here are real. ed25519 keys are made with ssh-keygen and enrolled in temporary allowed_signers files.
The owner signs grant.json and checkpoints, and a reviewer signs reviews and audits. `grants.authorize` verifies
each grant and consumes it in a temporary authorization ledger.

`ProviderRecords` stands in for trusted evidence adapters: provider calibration snapshots, provider job records,
an independent timestamp authority, and a compilation service. The test controls those records and the request
does not. That is the property a real adapter must have.
"""
from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from osiris_cli import grants
from osiris_cli import research_lifecycle as RL
from osiris_cli.research_lifecycle import (
    AUDIT_NAMESPACE,
    CHECKPOINT_NAMESPACE,
    POLICY_VERSION,
    REVIEW_NAMESPACE,
    Authority,
    EvidenceVerdict,
    GrantPresentation,
    LifecycleError,
    ResearchLifecycle,
    TransitionRequest,
    document_bytes,
    document_sha256,
)

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs OpenSSH ssh-keygen")

REPO = Path(__file__).resolve().parents[1]
NOW = 1_797_000_000.0
OP = Authority("operator", "osiris-operator", "ctx-operator")
RUNNER = Authority("deterministic_code", "execute_and_harvest.py", "ctx-runner")
ANALYSIS = Authority("deterministic_code", "analyze.py", "ctx-analysis")
AUDITOR = Authority("auditor", "auditor-1", "ctx-audit")
MODEL = Authority("model", "qwen2.5-coder:7b", "ctx-model")

PREREG = "# Preregistration\nH1: delta > 0 at alpha 0.025.\n"
REVIEW = {"verdict": "PASS", "reviewer": {"kind": "human", "id": "reviewer-1", "context_id": "ctx-reviewer"}}
BUNDLE = {"circuits": ["np01.qasm"], "shots": 64}
COMPILED = "OPENQASM 2.0; // compiled\n"
SOURCES = {"run.py": "def total_shots(pubs, shots):\n    return len(pubs) * shots\n"}
COMPILATION = {"schema": "osiris.dnalang_tket_receipt/1", "ok": True, "compiler": "pytket 2.18.5",
               "input_sha256": document_sha256(BUNDLE), "output_sha256": document_sha256(COMPILED),
               "parity": {"max_abs_deviation": 2.5e-15}}
ANALYSIS_DOC = "delta = 0.1 over 64 shots"
REPORT = {"verdict": "recomputed; agrees", "auditor": {"id": "auditor-1"}}


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Crash(BaseException):
    """A process death at this exact point: nothing after it runs, no except clause sees it."""


class ProviderRecords:
    def __init__(self) -> None:
        self.calibrations: dict = {}
        self.jobs: dict = {}
        self.stamps: dict = {}
        self.compiles: dict = {}

    def calibration(self, doc, ctx):
        rec = self.calibrations.get(doc.get("snapshot_id")) if isinstance(doc, dict) else None
        return EvidenceVerdict(True, "provider snapshot", rec) if rec else EvidenceVerdict(False, "no such snapshot")

    def provider_execution(self, doc, ctx):
        ids = doc.get("provider_job_ids") or []
        recs = [self.jobs.get(j) for j in ids]
        if not recs or any(r is None for r in recs):
            return EvidenceVerdict(False, "job not found at the provider")
        return EvidenceVerdict(True, "provider job records", {**recs[0], "provider_job_ids": list(ids)})

    def preregistration_timestamp(self, doc, ctx):
        rec = self.stamps.get(doc.get("record")) if isinstance(doc, dict) else None
        return EvidenceVerdict(True, "timestamp authority", rec) if rec else EvidenceVerdict(False, "no such record")

    def compilation(self, doc, ctx):
        rec = self.compiles.get(doc.get("output_sha256"))
        return EvidenceVerdict(True, "compilation service", rec) if rec else EvidenceVerdict(False, "not compiled here")

    def adapters(self):
        return {k: getattr(self, k) for k in ("calibration", "provider_execution", "preregistration_timestamp",
                                               "compilation")}


def keygen(tmp: Path, name: str) -> tuple[Path, str]:
    key = tmp / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)], check=True)
    kind, blob = (tmp / f"{name}.pub").read_text().split()[:2]
    return key, f"{kind} {blob}"


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.clock = Clock(NOW)
        self.owner, owner_pub = keygen(tmp, "owner")
        self.reviewer, reviewer_pub = keygen(tmp, "reviewer")
        self.stranger, _ = keygen(tmp, "stranger")
        self.operator_signers = tmp / "allowed_signers"
        self.operator_signers.write_text(
            f'owner namespaces="osiris-grant,{CHECKPOINT_NAMESPACE}" {owner_pub}\n')
        self.reviewer_signers = tmp / "research_reviewers"
        self.reviewer_signers.write_text(
            f'reviewer-1 namespaces="{REVIEW_NAMESPACE},{AUDIT_NAMESPACE}" {reviewer_pub}\n'
            f'auditor-1 namespaces="{AUDIT_NAMESPACE}" {reviewer_pub}\n'
            f'operator-as-reviewer namespaces="{REVIEW_NAMESPACE}" {owner_pub}\n')
        self.provider = ProviderRecords()
        self.home = tmp / "osiris_home"
        self.provider.compiles[COMPILATION["output_sha256"]] = {
            "input_sha256": COMPILATION["input_sha256"], "output_sha256": COMPILATION["output_sha256"]}
        self.lc = self.lifecycle()
        self._n = 0

    def authorizer(self, *a, **k):
        return grants.authorize(*a, allowed_signers=str(self.operator_signers), now=self.clock.t,
                                clock=lambda: (True, "test clock"), **k)

    def lifecycle(self, *, adapters: bool = True, **kw) -> ResearchLifecycle:
        args = dict(osiris_home=self.home, authorizer=self.authorizer, clock=self.clock,
                    evidence_adapters=self.provider.adapters() if adapters else None,
                    operator_allowed_signers=str(self.operator_signers),
                    reviewer_allowed_signers=str(self.reviewer_signers))
        args.update(kw)
        return ResearchLifecycle(**args)

    def sign(self, key: Path, namespace: str, data: bytes) -> str:
        self._n += 1
        path = self.tmp / f"doc{self._n}"
        path.write_bytes(data)
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", namespace, str(path)],
                       check=True, capture_output=True)
        return Path(str(path) + ".sig").read_text()

    def grant(self, item: str, *, expires_s: int = 900, digest: str | None = None, name: str | None = None,
              lc: ResearchLifecycle | None = None) -> GrantPresentation:
        path = self.tmp / (name or f"grant-{item}-{self._n}.json")
        self._n += 1
        payload = digest or (lc or self.lc).authorization_digest(item)
        path.write_bytes(grants.draft(payload, "research.execute:" + item, expires_s, now=self.clock.t - 60))
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(self.owner), "-n", "osiris-grant", str(path)],
                       check=True, capture_output=True)
        return GrantPresentation(str(path))

    def signed_review(self, review=REVIEW, key=None):
        return self.sign(key or self.reviewer, REVIEW_NAMESPACE, document_bytes(review))

    def calibration(self, snapshot="cal-1", age_s=3600, backend="ibm_kingston", claimed=None):
        self.provider.calibrations[snapshot] = {"backend": backend, "captured_utc": iso(self.clock.t - age_s)}
        return {"backend": backend, "snapshot_id": snapshot, "captured_utc": claimed or iso(self.clock.t - age_s)}

    def stamp(self, record="ts-1", sha=None, observed=None):
        self.provider.stamps[record] = {"sha256": sha or document_sha256(PREREG),
                                        "observed_utc": iso(observed if observed is not None else NOW - 7200)}
        return {"service": "test-timestamp-authority", "record": record}

    def job(self, job_id="job-1", bundle=None, backend="ibm_kingston", submitted=None):
        self.provider.jobs[job_id] = {"bundle_sha256": bundle or document_sha256(BUNDLE), "backend": backend,
                                      "submitted_utc": iso(submitted if submitted is not None else self.clock.t)}
        return job_id


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


@pytest.fixture
def env(w):
    return w.lc, w.clock, w


def step(lc, item, to, authority, evidence="STATIC_RECORD", docs=None, grant=None, reason="", hashes=None,
         from_state=None, envelope_sha=None, policy=POLICY_VERSION, signatures=None, prereg=True):
    e = lc.load(item)
    docs = dict(docs or {})
    h = {k: document_sha256(v) for k, v in docs.items()}
    h.update(hashes or {})
    if prereg and e["research_lifecycle"].get("preregistration_sha256") and "preregistration" not in h:
        h["preregistration"] = e["research_lifecycle"]["preregistration_sha256"]
    return lc.transition(TransitionRequest(item, from_state or e["research_lifecycle"]["state"], to, authority, policy,
                                           envelope_sha or e["envelope_sha256"], evidence, h, docs, grant, reason,
                                           signatures or {}))


def to_g1(lc, item, target="simulator"):
    lc.create_item(item, title=f"{item} study", execution_target=target, authority=OP)
    assert step(lc, item, "G0_DESIGN", OP, docs={"intake_card": f"intake {item}"})
    assert step(lc, item, "G1_INDEPENDENT_REVIEW", OP, docs={"preregistration": PREREG})


def stage_docs(**over):
    docs = {"preregistration": PREREG, "review_response": REVIEW, "staged_bundle": BUNDLE,
            "staged_sources": SOURCES, "compilation_receipt": COMPILATION}
    docs.update(over)
    return docs


def to_g2(lc, item, target="simulator", w=None):
    to_g1(lc, item, target)
    sigs = {"review_response": w.signed_review()} if w is not None else None
    d = step(lc, item, "G2_STAGED", OP, docs=stage_docs(), signatures=sigs)
    assert d, d.codes


def g3_docs(w, **over):
    docs = {"staged_bundle": BUNDLE, "calibration": w.calibration(), "preregistration_timestamp": w.stamp()}
    docs.update(over)
    return docs


def to_executing_hw(w, item):
    lc = w.lc
    to_g2(lc, item, "hardware", w)
    d = step(lc, item, "G3_AUTHORIZED", OP, docs=g3_docs(w), grant=w.grant(item))
    assert d, d.codes
    d = step(lc, item, "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE, "calibration": w.calibration()})
    assert d, d.codes


def simulator_to_analyzed(w, item, lc=None):
    lc = lc or w.lc
    to_g2(lc, item)
    assert step(lc, item, "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant(item, lc=lc))
    assert step(lc, item, "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE})
    assert step(lc, item, "HARVESTED", RUNNER, "SIMULATED", docs={"raw_results": {"counts": {"0": 64}}})
    assert step(lc, item, "ANALYZED", ANALYSIS, "COMPUTED", docs={"analysis": ANALYSIS_DOC})


def consumed(lc, scope=None):
    try:
        with open(lc.auth_ledger, encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh if x.strip()]
    except FileNotFoundError:
        return []
    return [r for r in rows if r["kind"] == grants.CONSUMED and (scope is None or r["payload"]["scope"] == scope)]


# ============================================================================================ the lifecycle

def test_a_simulator_item_runs_the_whole_lifecycle_with_receipts(env):
    lc, clock, w = env
    simulator_to_analyzed(w, "S1")
    assert step(lc, "S1", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": "recomputed; agrees"})
    assert step(lc, "S1", "CLAIMS_FIREWALL", RUNNER,
                docs={"claims_text": "Simulated delta 0.1; no hardware claim.", "analysis": ANALYSIS_DOC})
    final = step(lc, "S1", "ARCHIVED", OP, docs={"archive_manifest": {"files": ["analysis.json"]}})
    assert final and final.envelope["status"] == "AUDITOR_REVIEW"       # envelope VERIFIED stays with audit_task
    v = lc.verify_item("S1")
    assert v["ok"] and v["state"] == "ARCHIVED" and v["transitions"] == 11, v
    assert v["authority_assurance"] == {"ASSERTED": 10, "SIGNED": 1} and v["authenticity"].startswith("UNANCHORED")
    ok, n, err = lc.receipts.verify()
    assert ok and n == 12, err                                          # 11 transitions + the authorization INTENT
    g = [r for r in lc._rows("S1", "TRANSITIONED") if (r["body"]["grant"] or {}).get("kind") == "SYS021_GRANT"][0]["body"]
    assert g["grant"]["consumption"] == "CONSUMED" and g["refs"]["authorization_ledger_hash"] == consumed(lc)[-1]["hash"]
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
    d = step(lc, "V1", "G1_INDEPENDENT_REVIEW", OP, docs={"preregistration": PREREG}, policy="research-lifecycle/1")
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


def test_a_grant_is_used_once_and_a_refusal_does_not_burn_it(env):
    lc, clock, w = env
    to_g2(lc, "H1", "hardware", w)
    grant = w.grant("H1")
    d = step(lc, "H1", "G3_AUTHORIZED", OP, docs=g3_docs(w, calibration=w.calibration("old", 3 * 86400)), grant=grant)
    assert any(c.startswith("STALE_CALIBRATION") for c in d.codes)
    assert consumed(lc) == []                                                   # refused before SYS-021 ran
    assert step(lc, "H1", "G3_AUTHORIZED", OP, docs=g3_docs(w), grant=grant)   # the same grant still works
    assert len(consumed(lc)) == 1
    to_g2(lc, "H2", "hardware", w)
    d = step(lc, "H2", "G3_AUTHORIZED", OP, docs=g3_docs(w), grant=grant)
    assert d.codes == ("GRANT_REPLAY",)
    d = step(lc, "H2", "G3_AUTHORIZED", OP, docs=g3_docs(w), grant=w.grant("H1", digest=lc.authorization_digest("H2")))
    assert any(c.startswith("GRANT_REFUSED") for c in d.codes)                  # scope is bound to the item
    assert "GRANT_REQUIRED" in step(lc, "H2", "G3_AUTHORIZED", OP, docs=g3_docs(w)).codes


def test_a_hardware_item_harvests_only_with_provider_attested_jobs(env):
    lc, clock, w = env
    to_executing_hw(w, "X1")
    d = step(lc, "X1", "HARVESTED", RUNNER, "SIMULATED", docs={"raw_results": {"counts": {"0": 64}}})
    assert {"SIMULATOR_CANNOT_SATISFY_HARDWARE", "HARDWARE_JOB_IDS_MISSING"} <= set(d.codes)
    clock.t += 60
    raw = {"provider_job_ids": [w.job()], "counts": {"0": 64}}
    d = step(lc, "X1", "HARVESTED", RUNNER, "HARDWARE_ATTESTED", docs={"raw_results": raw})
    assert d and d.receipt["body"]["hardware"] is True
    assert d.receipt["body"]["verification"]["evidence_assurance"]["provider_execution"] == "AUTHENTICATED"


def test_a_simulator_item_cannot_claim_hardware(env):
    lc, _, w = env
    to_g2(lc, "Y1")
    assert step(lc, "Y1", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("Y1"))
    assert step(lc, "Y1", "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE})
    d = step(lc, "Y1", "HARVESTED", RUNNER, "HARDWARE_ATTESTED", docs={"raw_results": {"provider_job_ids": ["j"]}})
    assert "HARDWARE_CLAIM_FOR_SIMULATOR_TARGET" in d.codes


def test_verification_needs_an_independent_auditor_and_claims_pass_sys024(env):
    lc, _, w = env
    simulator_to_analyzed(w, "A1")
    self_audit = Authority("auditor", "analyze.py", "ctx-other")
    assert "AUDITOR_NOT_INDEPENDENT" in step(lc, "A1", "VERIFIED", self_audit, "COMPUTED",
                                             docs={"verification_report": "r"}).codes
    assert step(lc, "A1", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": "r"})
    d = step(lc, "A1", "CLAIMS_FIREWALL", RUNNER,
             docs={"claims_text": "We confirm theta_lock = 51.843 deg.", "analysis": ANALYSIS_DOC})
    assert any(c.startswith("SYS024_CLAIMS_FIREWALL_HIT:THETA_LOCK") for c in d.codes)
    assert step(lc, "A1", "CLAIMS_FIREWALL", RUNNER,
                docs={"claims_text": "theta_lock = 51.843 deg was refuted and is not used.", "analysis": ANALYSIS_DOC})


def test_a_hand_edited_envelope_is_detected(env):
    lc, _, _ = env
    to_g1(lc, "T1")
    e = lc.load("T1")
    e["research_lifecycle"]["state"] = "VERIFIED"                    # resealed: the seal alone cannot catch this
    lc.coord._write_task_unlocked(e)
    d = step(lc, "T1", "CLAIMS_FIREWALL", RUNNER, docs={"claims_text": "x"})
    assert "RECEIPT_CHAIN_MISMATCH" in d.codes
    v = lc.verify_item("T1")
    assert not v["ok"] and "ENVELOPE_DISAGREES:state" in v["problems"]


def test_a_block_after_authorization_resumes_only_by_restaging(env):
    lc, _, w = env
    to_g2(lc, "B1")
    assert step(lc, "B1", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("B1"))
    assert "REASON_REQUIRED" in step(lc, "B1", "BLOCKED", OP).codes
    assert step(lc, "B1", "BLOCKED", OP, reason="backend maintenance")
    assert any(c.startswith("TRANSITION_NOT_ALLOWED") for c in step(lc, "B1", "G3_AUTHORIZED", OP).codes)
    assert step(lc, "B1", "G2_STAGED", OP)                          # a new grant is needed to go on
    assert lc.verify_item("B1")["ok"]


def test_an_authorization_expires_before_execution(env):
    lc, clock, w = env
    to_g2(lc, "E1")
    assert step(lc, "E1", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("E1", expires_s=86400))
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
    lc, _, _ = env
    to_g1(lc, "C1")
    before = lc.receipts.path.read_bytes()
    assert RL.main(["verify", "C1", "--osiris-home", str(lc.coord.state_root)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "G1_INDEPENDENT_REVIEW" and out["authenticity"].startswith("UNANCHORED")
    assert lc.receipts.path.read_bytes() == before


# ============================================================================================ S118 adversarial
# Each section is one item of the S118 review list. Before this hardening (WP-09 at 020ce246), ten of the
# eleven probes in these sections succeeded against the lifecycle.

# -- caller-controlled authority ids and context ids

@pytest.mark.parametrize("bad", ["reviewer-1@ctx-reviewer", "two words", "", "x" * 200, "-leading-dash"])
def test_authority_ids_cannot_spoof_an_origin(bad):
    with pytest.raises(ValueError):
        Authority("operator", bad, "ctx")
    with pytest.raises(ValueError):
        Authority("operator", "op", bad)


def test_declared_authority_is_recorded_as_asserted_and_only_the_grant_as_signed(env):
    lc, _, w = env
    to_g2(lc, "AU1")
    d = step(lc, "AU1", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("AU1"))
    assert d.receipt["body"]["verification"]["authority_assurance"].startswith("SIGNED:SHA256:")
    impostor = Authority("operator", "qwen2.5-coder-7b", "ctx-model")   # a model can type "operator" ...
    d = step(lc, "AU1", "BLOCKED", impostor, reason="model says so")
    assert d and d.receipt["body"]["verification"]["authority_assurance"] == "ASSERTED"   # ... and is labelled so
    assert lc.verify_item("AU1")["authority_assurance"] == {"ASSERTED": 5, "SIGNED": 1}


# -- fabricated review documents

def test_a_hardware_review_must_be_signed_by_an_enrolled_independent_reviewer(env):
    lc, _, w = env
    to_g1(lc, "RV1", "hardware")
    unsigned = step(lc, "RV1", "G2_STAGED", OP, docs=stage_docs())
    assert "REVIEW_UNAUTHENTICATED:no OpenSSH signature was supplied" in unsigned.codes
    stranger = step(lc, "RV1", "G2_STAGED", OP, docs=stage_docs(),
                    signatures={"review_response": w.signed_review(key=w.stranger)})
    assert any(c.startswith("REVIEW_UNAUTHENTICATED:signature refused") for c in stranger.codes)
    altered = {**REVIEW, "notes": "edited after signing"}
    d = step(lc, "RV1", "G2_STAGED", OP, docs=stage_docs(review_response=altered),
             signatures={"review_response": w.signed_review()})
    assert any(c.startswith("REVIEW_UNAUTHENTICATED") for c in d.codes)
    as_operator = {**REVIEW, "reviewer": {"kind": "human", "id": "operator-as-reviewer", "context_id": "ctx-r2"}}
    d = step(lc, "RV1", "G2_STAGED", OP, docs=stage_docs(review_response=as_operator),
             signatures={"review_response": w.signed_review(as_operator, key=w.owner)})
    assert "REVIEWER_IS_OPERATOR_KEY" in d.codes                       # enrolled, but it is the operator's own key
    owner_claim = {**REVIEW, "reviewer": {"kind": "human", "id": "owner", "context_id": "ctx-r3"}}
    d = step(lc, "RV1", "G2_STAGED", OP, docs=stage_docs(review_response=owner_claim),
             signatures={"review_response": w.signed_review(owner_claim, key=w.owner)})
    assert any("operator's principal" in c for c in d.codes)
    d = step(lc, "RV1", "G2_STAGED", OP, docs=stage_docs(), signatures={"review_response": w.signed_review()})
    assert d, d.codes
    lcb = lc.load("RV1")["research_lifecycle"]
    assert lcb["review_assurance"] == "AUTHENTICATED" and lcb["reviewer_fingerprint"].startswith("SHA256:")


def test_a_simulator_review_without_a_signature_is_accepted_but_labelled_asserted(env):
    lc, _, _ = env
    to_g2(lc, "RV2")
    assert lc.load("RV2")["research_lifecycle"]["review_assurance"] == "ASSERTED"


def test_a_signature_must_belong_to_a_supplied_document(env):
    lc, _, w = env
    to_g1(lc, "RV3")
    d = step(lc, "RV3", "G2_STAGED", OP, docs=stage_docs(), signatures={"something_else": w.signed_review()})
    assert "SIGNATURE_WITHOUT_DOCUMENT:something_else" in d.codes


# -- compilation receipts that contain only ok=true and a schema

def test_a_compilation_receipt_must_bind_the_bundle_and_name_its_output_and_compiler(env):
    lc, _, _ = env
    to_g1(lc, "CO1")
    d = step(lc, "CO1", "G2_STAGED", OP, docs=stage_docs(compilation_receipt={"schema": "x", "ok": True}))
    assert {"COMPILATION_NOT_BOUND_TO_BUNDLE", "COMPILATION_OUTPUT_DIGEST_MISSING",
            "COMPILATION_COMPILER_MISSING"} <= set(d.codes)
    other = {**COMPILATION, "input_sha256": document_sha256({"circuits": ["other.qasm"]})}
    assert "COMPILATION_NOT_BOUND_TO_BUNDLE" in step(lc, "CO1", "G2_STAGED", OP,
                                                     docs=stage_docs(compilation_receipt=other)).codes


def test_a_hardware_compilation_must_be_verified_by_a_trusted_adapter(env):
    lc, _, w = env
    to_g1(lc, "CO2", "hardware")
    forged = {**COMPILATION, "output_sha256": document_sha256("never compiled")}
    d = step(lc, "CO2", "G2_STAGED", OP, docs=stage_docs(compilation_receipt=forged),
             signatures={"review_response": w.signed_review()})
    assert "COMPILATION_UNVERIFIED:not compiled here" in d.codes


# -- fabricated provider job ids classified as HARDWARE_ATTESTED

def test_a_fabricated_provider_job_id_is_not_hardware_evidence(env):
    lc, clock, w = env
    to_executing_hw(w, "J1")
    d = step(lc, "J1", "HARVESTED", RUNNER, "HARDWARE_ATTESTED",
             docs={"raw_results": {"provider_job_ids": ["d0abc123"], "counts": {"0": 64}}})
    assert "PROVIDER_EXECUTION_UNVERIFIED:job not found at the provider" in d.codes
    assert not any(r["body"]["hardware"] for r in lc._rows("J1", "TRANSITIONED"))


def test_provider_records_must_match_the_bundle_backend_and_authorization_window(env):
    lc, clock, w = env
    to_executing_hw(w, "J2")
    authorized = lc.load("J2")["research_lifecycle"]["authorized_at_ms"] / 1000
    cases = [
        (w.job("other-bundle", bundle=document_sha256({"x": 1})), "PROVIDER_BUNDLE_DIFFERS"),
        (w.job("other-backend", backend="ibm_fez"), "PROVIDER_BACKEND_DIFFERS"),
        (w.job("too-early", submitted=authorized - 600), "PROVIDER_SUBMISSION_OUTSIDE_AUTHORIZATION"),
        (w.job("too-late", submitted=authorized + 7 * 86400), "PROVIDER_SUBMISSION_OUTSIDE_AUTHORIZATION"),
    ]
    for job_id, code in cases:
        d = step(lc, "J2", "HARVESTED", RUNNER, "HARDWARE_ATTESTED", docs={"raw_results": {"provider_job_ids": [job_id]}})
        assert code in d.codes, (job_id, d.codes)


def test_without_a_trusted_provider_adapter_hardware_cannot_be_attested(w):
    lc = w.lifecycle(adapters=False)
    to_g1(lc, "J3", "hardware")
    d = step(lc, "J3", "G2_STAGED", OP, docs=stage_docs(), signatures={"review_response": w.signed_review()})
    assert "COMPILATION_UNVERIFIED:no trusted adapter" in d.codes       # the shipped default stops here


# -- calibration timestamps not bound to trusted provider evidence

def test_a_caller_cannot_freshen_calibration_by_writing_a_timestamp(env):
    lc, clock, w = env
    to_g2(lc, "CA1", "hardware", w)
    stale = w.calibration("cal-stale", age_s=3 * 86400, claimed=iso(clock.t - 60))    # claims 1 minute old
    d = step(lc, "CA1", "G3_AUTHORIZED", OP, docs=g3_docs(w, calibration=stale), grant=w.grant("CA1"))
    assert any(c.startswith("STALE_CALIBRATION:259200s") for c in d.codes)
    unknown = {"backend": "ibm_kingston", "snapshot_id": "never-taken", "captured_utc": iso(clock.t)}
    d = step(lc, "CA1", "G3_AUTHORIZED", OP, docs=g3_docs(w, calibration=unknown), grant=w.grant("CA1"))
    assert "CALIBRATION_UNVERIFIED:no such snapshot" in d.codes
    assert consumed(lc) == []


def test_the_execution_calibration_must_be_for_the_authorized_backend(env):
    lc, clock, w = env
    to_g2(lc, "CA2", "hardware", w)
    assert step(lc, "CA2", "G3_AUTHORIZED", OP, docs=g3_docs(w), grant=w.grant("CA2"))
    d = step(lc, "CA2", "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE,
                                                    "calibration": w.calibration("fez", backend="ibm_fez")})
    assert "CALIBRATION_BACKEND_CHANGED" in d.codes


# -- grant expiry between authorization and execution

def test_execution_cannot_start_after_the_grant_expired(env):
    lc, clock, w = env
    to_g2(lc, "GE1")
    assert step(lc, "GE1", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("GE1", expires_s=120))
    clock.t += 300                                   # inside the 1 h execution window, after the 2 min grant
    d = step(lc, "GE1", "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE})
    assert any(c.startswith("GRANT_EXPIRED_BEFORE_EXECUTION") for c in d.codes)


def test_a_clock_that_runs_backwards_does_not_extend_an_authorization(env):
    lc, clock, w = env
    to_g2(lc, "GE2")
    assert step(lc, "GE2", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("GE2"))
    clock.t -= 3600
    assert "CLOCK_REGRESSION" in step(lc, "GE2", "EXECUTING", RUNNER, docs={"staged_bundle": BUNDLE}).codes


# -- crash consistency between grant consumption, receipt append and envelope persistence

def _crash_on(monkeypatch, obj, name, when=lambda *a, **k: True):
    real = getattr(obj, name)

    def wrapper(*a, **k):
        if when(*a, **k):
            raise Crash(name)
        return real(*a, **k)
    monkeypatch.setattr(obj, name, wrapper)
    return real


def test_a_crash_after_the_receipt_rolls_forward(env, monkeypatch):
    lc, _, _ = env
    lc.create_item("CR1", title="c", execution_target="simulator", authority=OP)
    _crash_on(monkeypatch, lc.coord, "_write_task_unlocked")
    with pytest.raises(Crash):
        step(lc, "CR1", "G0_DESIGN", OP, docs={"intake_card": "i"})
    monkeypatch.undo()
    assert "RECOVERY_REQUIRED:envelope behind receipts" in step(lc, "CR1", "G0_DESIGN", OP,
                                                                docs={"intake_card": "i"}).codes
    assert lc.recover_item("CR1", authority=OP)["actions"] == ["ROLLED_FORWARD:1"]
    assert lc.load("CR1")["research_lifecycle"]["state"] == "G0_DESIGN"
    assert step(lc, "CR1", "G1_INDEPENDENT_REVIEW", OP, docs={"preregistration": PREREG})
    assert lc.verify_item("CR1")["ok"]


def test_a_crash_before_the_grant_is_consumed_aborts_and_keeps_the_grant(env, monkeypatch):
    lc, _, w = env
    to_g2(lc, "CR2")
    grant = w.grant("CR2")
    monkeypatch.setattr(lc, "authorizer", lambda *a, **k: (_ for _ in ()).throw(Crash("before consumption")))
    with pytest.raises(Crash):
        step(lc, "CR2", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=grant)
    monkeypatch.undo()
    assert "RECOVERY_REQUIRED:interrupted authorization" in step(lc, "CR2", "G3_AUTHORIZED", OP,
                                                                 docs={"staged_bundle": BUNDLE}, grant=grant).codes
    assert not lc.verify_item("CR2")["ok"]
    assert lc.recover_item("CR2", authority=OP)["actions"] == ["ABORTED_INTENT"]
    assert consumed(lc) == []
    assert step(lc, "CR2", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=grant)   # the grant still works
    assert lc.verify_item("CR2")["ok"]


def test_a_crash_after_the_grant_is_consumed_completes_the_authorization(env, monkeypatch):
    lc, _, w = env
    to_g2(lc, "CR3")
    grant = w.grant("CR3")
    _crash_on(monkeypatch, lc.receipts, "append",
              when=lambda body: (body.get("grant") or {}).get("consumption") == "CONSUMED")
    with pytest.raises(Crash):
        step(lc, "CR3", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=grant)
    monkeypatch.undo()
    assert len(consumed(lc)) == 1                                       # SYS-021 consumed it; no receipt yet
    v = lc.verify_item("CR3")
    assert "RECOVERY_REQUIRED:interrupted authorization" in v["problems"]
    assert lc.recover_item("CR3", authority=OP)["actions"] == ["COMPLETED_AUTHORIZATION"]
    lcb = lc.load("CR3")["research_lifecycle"]
    assert lcb["state"] == "G3_AUTHORIZED" and lcb["grant_expires_at"]
    v = lc.verify_item("CR3")
    assert v["ok"], v
    to_g2(lc, "CR3b")
    assert step(lc, "CR3b", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=grant).codes == ("GRANT_REPLAY",)


def test_a_crash_between_envelope_and_intake_is_adopted_by_the_same_request(env, monkeypatch):
    lc, _, _ = env
    _crash_on(monkeypatch, lc.receipts, "append")
    with pytest.raises(Crash):
        lc.create_item("CR4", title="c4", execution_target="simulator", authority=OP)
    monkeypatch.undo()
    with pytest.raises(LifecycleError):
        lc.create_item("CR4", title="a different item", execution_target="simulator", authority=OP)
    lc.create_item("CR4", title="c4", execution_target="simulator", authority=OP)
    assert lc.verify_item("CR4")["ok"]


# -- concurrent transitions and duplicate execution

CHILD = r'''
import functools, json, os, sys, time
spec = json.loads(sys.argv[1])
sys.path.insert(0, spec["repo"])
from osiris_cli import grants
from osiris_cli.research_lifecycle import Authority, GrantPresentation, ResearchLifecycle, TransitionRequest
lc = ResearchLifecycle(osiris_home=spec["home"], clock=lambda: spec["now"],
                       authorizer=functools.partial(grants.authorize, allowed_signers=spec["signers"],
                                                    now=spec["now"], clock=lambda: (True, "t")),
                       operator_allowed_signers=spec["signers"])
r = spec["req"]
req = TransitionRequest(r["item"], r["from"], r["to"], Authority(*r["authority"]), r["policy"], r["sha"],
                        "STATIC_RECORD", r["hashes"], r["docs"],
                        GrantPresentation(spec["grant"]) if spec.get("grant") else None)
print("ready", flush=True)
while not os.path.exists(spec["go"]):
    time.sleep(0.002)
d = lc.transition(req)
print(json.dumps({"ok": d.ok, "codes": list(d.codes)}), flush=True)
'''


def _race(w, item, to, docs, grants_for=None, n=4):
    e = w.lc.load(item)
    h = {k: document_sha256(v) for k, v in docs.items()}
    pre = e["research_lifecycle"].get("preregistration_sha256")
    if pre:
        h.setdefault("preregistration", pre)
    go = w.tmp / f"go-{item}"
    procs = []
    for i in range(n):
        spec = {"repo": str(REPO), "home": str(w.home), "now": w.clock.t, "signers": str(w.operator_signers),
                "go": str(go), "grant": grants_for[i] if grants_for else None,
                "req": {"item": item, "from": e["research_lifecycle"]["state"], "to": to,
                        "authority": ["operator", "osiris-operator", "ctx-operator"], "policy": POLICY_VERSION,
                        "sha": e["envelope_sha256"], "hashes": h, "docs": docs}}
        p = subprocess.Popen([sys.executable, "-c", CHILD, json.dumps(spec)], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "OSIRIS_HOME": str(w.home)})
        procs.append(p)
    for p in procs:
        assert p.stdout.readline().strip() == "ready"
    go.write_text("go")
    results = []
    for p in procs:
        out, _ = p.communicate(timeout=120)
        results.append(json.loads(out.strip().splitlines()[-1]))
    return results


def test_racing_processes_make_exactly_one_transition(w):
    lc = w.lc
    lc.create_item("RC1", title="r", execution_target="simulator", authority=OP)
    assert step(lc, "RC1", "G0_DESIGN", OP, docs={"intake_card": "i"})
    results = _race(w, "RC1", "G1_INDEPENDENT_REVIEW", {"preregistration": PREREG})
    assert sum(r["ok"] for r in results) == 1, results
    assert all("STALE_INPUT_STATE" in r["codes"] for r in results if not r["ok"])
    assert len(lc._rows("RC1", "TRANSITIONED")) == 3 and lc.verify_item("RC1")["ok"]


def test_two_valid_grants_racing_authorize_one_execution_and_burn_one_grant(w):
    lc = w.lc
    to_g2(lc, "RC2")
    grant_paths = [w.grant("RC2").grant_path for _ in range(3)]
    results = _race(w, "RC2", "G3_AUTHORIZED", {"staged_bundle": BUNDLE}, grants_for=grant_paths, n=3)
    assert sum(r["ok"] for r in results) == 1, results
    assert len(consumed(lc, "research.execute:RC2")) == 1               # the losers' grants were never consumed
    assert lc.verify_item("RC2")["ok"]


# -- receipt-chain truncation and recomputed self-hashes

def _sign_checkpoint(w, lc, item):
    st = lc.checkpoint_statement(item)
    return {"statement": st, "signature": w.sign(w.owner, CHECKPOINT_NAMESPACE, document_bytes(st))}


def _reseal_to(lc, item, n_transitions):
    e = lc.load(item)
    trans = lc._rows(item, "TRANSITIONED")[:n_transitions]
    e["research_lifecycle"] = lc._replay(trans)
    lc.coord._write_task_unlocked(e)


def test_tail_truncation_with_a_resealed_envelope_is_caught_only_by_a_signed_checkpoint(env):
    lc, _, w = env
    simulator_to_analyzed(w, "TR1")
    assert step(lc, "TR1", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": "r"})
    cp = _sign_checkpoint(w, lc, "TR1")
    assert lc.verify_item("TR1", checkpoints=[cp])["authenticity"].startswith("ANCHORED")
    lines = lc.receipts.path.read_text().splitlines()
    lc.receipts.path.write_text("\n".join(lines[:-1]) + "\n")           # drop the VERIFIED receipt ...
    _reseal_to(lc, "TR1", 9)                                             # ... and make the envelope agree
    v = lc.verify_item("TR1")
    assert v["ok"] and v["authenticity"].startswith("UNANCHORED")       # honest: this alone cannot see it
    v = lc.verify_item("TR1", checkpoints=[cp])
    assert not v["ok"] and any(p.startswith("CHECKPOINT_NOT_IN_CHAIN") for p in v["problems"])


def test_a_rewritten_and_rehashed_chain_fails_the_signed_checkpoint(env):
    from osiris_cli.exec_kernel import _GENESIS, _link_hash
    lc, _, w = env
    to_g1(lc, "TR2")
    cp = _sign_checkpoint(w, lc, "TR2")
    rows = [json.loads(x) for x in lc.receipts.path.read_text().splitlines() if x.strip()]
    rows[1]["body"]["reason"] = "rewritten history"
    prev = _GENESIS
    for row in rows:                                                     # recompute every self-hash
        row["prev"], row["hash"] = prev, _link_hash(prev, row["body"])
        prev = row["hash"]
    lc.receipts.path.write_text("".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in rows))
    _reseal_to(lc, "TR2", 3)
    assert lc.receipts.verify()[0]                                       # the unkeyed chain verifies again
    v = lc.verify_item("TR2", checkpoints=[cp])
    assert not v["ok"] and any(p.startswith("CHECKPOINT_NOT_IN_CHAIN") for p in v["problems"])
    forged = {"statement": lc.checkpoint_statement("TR2"), "signature": cp["signature"]}
    assert "CHECKPOINT_SIGNATURE_INVALID" in lc.verify_item("TR2", checkpoints=[forged])["problems"]


def test_truncating_an_authorization_receipt_is_caught_by_the_sys021_ledger(env):
    lc, _, w = env
    to_g2(lc, "TR3")
    assert step(lc, "TR3", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("TR3"))
    lines = lc.receipts.path.read_text().splitlines()
    lc.receipts.path.write_text("\n".join(lines[:-2]) + "\n")           # drop the INTENT and the authorization
    _reseal_to(lc, "TR3", 4)
    v = lc.verify_item("TR3")
    assert not v["ok"] and any(p.startswith("CONSUMPTION_WITHOUT_RECEIPT") for p in v["problems"])


def test_nothing_is_appended_to_a_broken_chain(env):
    lc, _, _ = env
    to_g1(lc, "TR4")
    lines = lc.receipts.path.read_text().splitlines()
    lc.receipts.path.write_text("\n".join(lines[:1] + ["not json"] + lines[1:]) + "\n")
    before = lc.receipts.path.read_bytes()
    d = step(lc, "TR4", "CANCELED", OP)
    assert not d and d.receipt is None and d.codes[0].startswith("RECEIPT_CHAIN_BROKEN")
    with open(lc.receipts.path, "a") as fh:
        fh.write("torn tail")
    d = step(lc, "TR4", "CANCELED", OP)                                  # a refusal, not an exception
    assert not d and d.codes[0].startswith("RECEIPT_CHAIN_BROKEN")
    assert lc.receipts.path.read_bytes() == before + b"torn tail"
    with pytest.raises(LifecycleError):
        lc.propose("TR4", model_id="m", context_id="c", proposal="p")


# -- preregistration hash omission and independently observable timestamps

def test_every_forward_step_after_g1_must_carry_the_frozen_preregistration(env):
    lc, _, w = env
    to_g2(lc, "PR1")
    d = step(lc, "PR1", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("PR1"), prereg=False)
    assert "PREREGISTRATION_OMITTED" in d.codes
    assert step(lc, "PR1", "BLOCKED", OP, reason="stopping never needs it", prereg=False)


def test_the_frozen_preregistration_hash_must_be_of_a_document(env):
    lc, _, _ = env
    lc.create_item("PR2", title="p", execution_target="simulator", authority=OP)
    assert step(lc, "PR2", "G0_DESIGN", OP, docs={"intake_card": "i"})
    d = step(lc, "PR2", "G1_INDEPENDENT_REVIEW", OP, hashes={"preregistration": document_sha256(PREREG)})
    assert "DOCUMENT_REQUIRED:preregistration" in d.codes


@pytest.mark.parametrize("stamp, code", [
    (None, "DOCUMENT_REQUIRED:preregistration_timestamp"),
    ({"record": "unknown"}, "PREREGISTRATION_TIMESTAMP_UNVERIFIED:no such record"),
    ("other-sha", "PREREGISTRATION_TIMESTAMP_MISMATCH"),
    ("future", "PREREGISTRATION_TIMESTAMP_FROM_FUTURE"),
])
def test_hardware_authorization_needs_an_independent_preregistration_timestamp(env, stamp, code):
    lc, clock, w = env
    to_g2(lc, "PR3", "hardware", w)
    docs = g3_docs(w)
    if stamp is None:
        docs.pop("preregistration_timestamp")
    elif stamp == "other-sha":
        docs["preregistration_timestamp"] = w.stamp("ts-x", sha=document_sha256("another plan"))
    elif stamp == "future":
        docs["preregistration_timestamp"] = w.stamp("ts-f", observed=clock.t + 3600)
    else:
        docs["preregistration_timestamp"] = stamp
    assert code in step(lc, "PR3", "G3_AUTHORIZED", OP, docs=docs, grant=w.grant("PR3")).codes


# -- the authorization digest binds the reviewed context

def test_a_grant_over_the_bundle_alone_no_longer_authorizes(env):
    lc, _, w = env
    to_g2(lc, "AD1")
    d = step(lc, "AD1", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE},
             grant=w.grant("AD1", digest=document_sha256(BUNDLE)))
    assert any(c.startswith("GRANT_REFUSED") and "bound to payload" in c for c in d.codes)
    digest = lc.authorization_digest("AD1")
    d = step(lc, "AD1", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("AD1"))
    assert d and d.receipt["body"]["grant"]["payload_digest"] == digest


def test_the_consumption_lands_in_the_lifecycles_ledger_whatever_the_authorizer_says(w):
    elsewhere = w.tmp / "elsewhere.jsonl"
    lc = w.lifecycle(authorizer=functools.partial(w.authorizer, ledger_path=str(elsewhere)))
    to_g2(lc, "AD2")
    assert step(lc, "AD2", "G3_AUTHORIZED", OP, docs={"staged_bundle": BUNDLE}, grant=w.grant("AD2", lc=lc))
    assert not elsewhere.exists() and len(consumed(lc)) == 1


# -- Claims Firewall coverage beyond the historical constants

@pytest.mark.parametrize("claim, code", [
    ("We demonstrate quantum advantage.", "QUANTUM_ADVANTAGE"),
    ("This is the first-ever measurement of its kind.", "NOVELTY"),
    ("The effect is robust.", "CERTAINTY"),
    ("The two arms are equivalent.", "EQUIVALENCE_FROM_NONSIGNIFICANCE"),
    ("Measured on ibm_kingston.", "HARDWARE_CLAIM_FOR_SIMULATOR"),
    ("The delta was 0.25.", "NUMBER_NOT_IN_ANALYSIS:0.25"),
])
def test_the_claims_firewall_catches_overclaims_and_unmeasured_numbers(env, claim, code):
    lc, _, w = env
    simulator_to_analyzed(w, "CF1")
    assert step(lc, "CF1", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": "r"})
    d = step(lc, "CF1", "CLAIMS_FIREWALL", RUNNER, docs={"claims_text": claim, "analysis": ANALYSIS_DOC})
    assert f"SYS024_CLAIMS_FIREWALL_HIT:{code}:line1" in d.codes


def test_the_claims_are_checked_against_the_frozen_analysis(env):
    lc, _, w = env
    simulator_to_analyzed(w, "CF2")
    assert step(lc, "CF2", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": "r"})
    d = step(lc, "CF2", "CLAIMS_FIREWALL", RUNNER,
             docs={"claims_text": "The delta was 0.25.", "analysis": "delta = 0.25 (edited after analysis)"})
    assert "ANALYSIS_CHANGED" in d.codes


# -- hardware audit

def test_a_hardware_audit_must_be_signed_by_an_enrolled_auditor(env):
    lc, clock, w = env
    to_executing_hw(w, "HA1")
    clock.t += 60
    assert step(lc, "HA1", "HARVESTED", RUNNER, "HARDWARE_ATTESTED",
                docs={"raw_results": {"provider_job_ids": [w.job("ha1")]}})
    assert step(lc, "HA1", "ANALYZED", ANALYSIS, "COMPUTED", docs={"analysis": ANALYSIS_DOC})
    d = step(lc, "HA1", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": REPORT})
    assert "AUDIT_UNAUTHENTICATED:no OpenSSH signature was supplied" in d.codes
    d = step(lc, "HA1", "VERIFIED", AUDITOR, "COMPUTED", docs={"verification_report": REPORT},
             signatures={"verification_report": w.sign(w.reviewer, AUDIT_NAMESPACE, document_bytes(REPORT))})
    assert d, d.codes
    v = lc.verify_item("HA1")
    assert v["ok"], v
    assert {v["evidence_assurance"][k] for k in ("review", "compilation", "calibration", "preregistration_timestamp",
                                                  "provider_execution", "audit")} == {"AUTHENTICATED"}


def test_adapters_are_limited_to_the_declared_evidence_kinds(w):
    with pytest.raises(ValueError):
        w.lifecycle(evidence_adapters={"vibes": lambda d, c: EvidenceVerdict(True, "trust me")})


def test_an_adapter_that_raises_refuses(env):
    lc, _, w = env
    lc.adapters["compilation"] = lambda d, c: 1 / 0
    to_g1(lc, "AR1", "hardware")
    d = step(lc, "AR1", "G2_STAGED", OP, docs=stage_docs(), signatures={"review_response": w.signed_review()})
    assert "COMPILATION_UNVERIFIED:adapter raised ZeroDivisionError" in d.codes


def test_no_hardcoded_wall_clock_is_needed(env):
    lc, clock, _ = env
    clock.t = time.time()
    lc.create_item("WC1", title="w", execution_target="simulator", authority=OP)
    assert lc.verify_item("WC1")["ok"]
