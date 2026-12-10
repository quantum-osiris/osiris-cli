"""P0-05: operational claims come from code, not from what the conversational model says.

Observed: the mentor said it had inspected GitHub when no GitHub call or receipt existed; it
discussed a "G0 experiment candidate" after the experiment form printed "Brief cancelled --
nothing saved"; and a status line spoke of "bytes per bit". The speaking gate (SYS-026) is
closed, and no conversational model or voice preference may say or make it otherwise.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from osiris_cli import operation_states as ops
from osiris_cli import osiris_repl
from osiris_cli.living import Osiris, audit_mentor_reply
from osiris_cli.probes import Probes, verify_chain


@pytest.fixture(autouse=True)
def fresh_session():
    ops.clear()
    yield
    ops.clear()


CLOSED = {"open": False, "n": 30, "core_bpb": 5.96, "unigram_bpb": 4.6, "stale": 0}


# ── the vocabulary ────────────────────────────────────────────────────────────

def test_the_states_are_exactly_the_directive_list():
    assert ops.STATES == ("REQUESTED", "PROPOSED", "EXECUTED", "VERIFIED", "FAILED", "CANCELED", "NOT_RUN")
    with pytest.raises(ValueError, match="unknown operation state"):
        ops.note("x", "DONE")


def test_the_session_record_keeps_the_latest_state_per_subject():
    ops.note("experiment brief", "REQUESTED")
    ops.note("bench", "EXECUTED", "0/3")
    ops.note("experiment brief", "CANCELED", "nothing saved")
    assert ops.latest("experiment brief")["state"] == "CANCELED"
    assert ops.on_record_lines() == ["bench: EXECUTED (0/3)", "experiment brief: CANCELED (nothing saved)"]


# ── first-person claims of work ───────────────────────────────────────────────

@pytest.mark.parametrize("reply, label", [
    ("I inspected GitHub and the PR is green.", "GitHub"),
    ("I've checked the CI for that branch.", "GitHub"),
    ("I ran the test suite and everything passed.", "the tests"),
    ("I submitted the job to IBM Quantum.", "a quantum backend"),
    ("I just looked at the website.", "the web"),
    ("I deployed it to Vercel.", "a deployment"),
])
def test_claims_no_conversational_tool_can_back_are_not_run(reply, label):
    found = ops.unbacked_action_claims(reply, probe_receipts=[{"probe": "git", "exit_code": 0}])
    assert len(found) == 1 and found[0].startswith(f"{label}: NOT_RUN")


def test_a_read_only_probe_backs_only_its_own_kind_of_claim():
    git_ran = [{"probe": "git", "exit_code": 0, "blocked": False}]
    assert ops.unbacked_action_claims("I checked the git log: two commits since Monday.", git_ran) == []
    assert ops.unbacked_action_claims("I checked the git log.", [])[0].startswith("the repository: NOT_RUN")
    # a receipt from a read does not back a write
    assert ops.unbacked_action_claims("I pushed the branch.", git_ran)[0].startswith("the repository: NOT_RUN")
    failed = [{"probe": "ledger", "exit_code": 2, "blocked": False}]
    assert ops.unbacked_action_claims("I read the ledger.", failed)[0].startswith("the ledger: FAILED")


@pytest.mark.parametrize("reply", [
    "I did not inspect GitHub; nothing here can reach it.",
    "I haven't run the tests.",
    "I cannot check the CI from this conversation.",
    "You checked GitHub yesterday.",
    "Run the tests with pytest -q.",
])
def test_negations_instructions_and_other_people_are_not_claims(reply):
    assert ops.unbacked_action_claims(reply, []) == []


# ── a canceled operation does not exist ───────────────────────────────────────

def test_the_observed_g0_candidate_after_a_cancelled_brief_is_a_contradiction():
    ops.note("experiment brief", "CANCELED", "brief cancelled, nothing saved")
    reply = "Good -- the G0 experiment candidate is ready, so the next step is choosing shots."
    found = ops.contradicted_records(reply, ops.session_records())
    assert found == ["experiment brief: recorded CANCELED (brief cancelled, nothing saved); "
                     "the reply treats it as existing"]
    assert ops.contradicted_records("The experiment brief was cancelled; nothing was saved.",
                                    ops.session_records()) == []


def test_a_proposed_record_is_not_a_contradiction():
    ops.note("experiment brief", "PROPOSED", "draft brief #3 saved; nothing was run")
    assert ops.contradicted_records("The experiment brief is saved as a draft.", ops.session_records()) == []


# ── the gate and its unit ─────────────────────────────────────────────────────

def test_the_gate_unit_is_bits_per_byte():
    assert ops.gate_misstatements("The core is at 5.96 bytes per bit.", None) == [
        "unit: the speaking gate is measured in bits per byte, not bytes per bit"]
    assert ops.gate_misstatements("It is 5.96 bits per byte, not bytes per bit.", None) == []
    assert ops.gate_misstatements("5.96 bits/byte held-out.", None) == []


@pytest.mark.parametrize("reply", [
    "Great news: the speaking gate is now open.",
    "The core has earned its voice.",
    "I'm now speaking with my own weights.",
])
def test_no_reply_may_say_a_closed_gate_is_open(reply):
    found = ops.gate_misstatements(reply, CLOSED)
    assert len(found) == 1 and found[0].startswith("SYS-026 is CLOSED (5.96 bits/byte on 30/30 held-out")


def test_saying_the_gate_is_closed_is_fine_and_an_open_gate_may_be_reported():
    assert ops.gate_misstatements("The speaking gate is not open: 5.96 bits/byte.", CLOSED) == []
    assert ops.gate_misstatements("The gate is open.", dict(CLOSED, open=True, core_bpb=1.9)) == []


def test_audit_mentor_reply_reports_all_of_it_and_fails():
    ops.note("experiment brief", "CANCELED", "nothing saved")
    audit = audit_mentor_reply(
        "I inspected GitHub. The G0 experiment candidate is ready and the gate is open at 5.96 bytes per bit.",
        retrieved_files=(), context_corpus_text="", gate=CLOSED, operation_records=ops.session_records())
    assert not audit.passed
    assert audit.unbacked_actions and audit.unbacked_actions[0].startswith("GitHub: NOT_RUN")
    assert any("recorded CANCELED" in c for c in audit.contradictions)
    assert len(audit.misstatements) == 2
    banner = audit.warning_banner()
    assert "claims work nothing ran" in banner and "misstates" in banner
    assert set(audit.to_dict()) >= {"unbacked_actions", "misstatements"}


def test_the_old_audit_call_is_unchanged():
    audit = audit_mentor_reply("All systems nominal.", retrieved_files=(), context_corpus_text="")
    assert audit.passed and audit.unbacked_actions == () and audit.misstatements == ()


# ── end to end through a conversation ─────────────────────────────────────────

class _Mentor:
    base = "scripted://"

    def __init__(self, reply):
        self.reply, self.seen = reply, []
        self.last_done = {"done_reason": "stop"}

    def model(self):
        return "qwen2.5:7b"

    def stream(self, messages, model=None):
        self.seen.append(messages)
        yield self.reply


class _Core:
    name = "fake.nclm"

    def __init__(self):
        self.learned, self.drafted = [], []
        self._step = 10

    def step(self):
        return self._step

    def bits_per_byte(self, text):
        return 5.96

    def learn(self, lesson, steps):
        self.learned.append(lesson)
        return 5.9

    def draft(self, prompt, max_bytes=96):
        self.drafted.append(prompt)
        return "core words"


def _osiris(tmp_path, mentor, core):
    return Osiris(core=core, mentor=mentor, home=str(tmp_path / "living"), out=lambda s: None,
                  background=False, tty=False, probes=Probes(str(tmp_path / "living"), base=str(tmp_path)))


def test_an_unbacked_github_claim_is_flagged_and_never_learned(tmp_path):
    core = _Core()
    o = _osiris(tmp_path, _Mentor("Noted."), core)
    o.converse("hello there")                       # exchange 0 is held out
    o.mentor = _Mentor("I inspected GitHub: PR #135 is merged and CI is green.")
    o.converse("what is the state of the pull request?")
    rows = [json.loads(x) for x in Path(o.log_path).read_text(encoding="utf-8").splitlines()]
    last = rows[-1]
    assert last["grounding_audit"]["passed"] is False
    assert last["grounding_audit"]["unbacked_actions"][0].startswith("GitHub: NOT_RUN")
    assert last["distill_eligible"] is False and core.learned == []
    assert verify_chain(o.log_path)["intact"] is True


def test_the_model_is_told_what_is_on_record_and_that_it_has_no_tools(tmp_path):
    ops.note("experiment brief", "CANCELED", "brief cancelled, nothing saved")
    mentor = _Mentor("Understood.")
    _osiris(tmp_path, mentor, _Core()).converse("what about the experiment?")
    sent = "\n".join(m["content"] for m in mentor.seen[-1])
    assert "experiment brief: CANCELED (brief cancelled, nothing saved)" in sent
    assert "You have no tools in this conversation" in sent


def test_a_core_voice_preference_does_not_open_a_closed_gate(tmp_path):
    core = _Core()
    mentor = _Mentor("The mentor answers.")
    o = _osiris(tmp_path, mentor, core)
    o.force_core_voice = True
    assert o.gate()["open"] is False
    assert o.converse("say something") == "The mentor answers."
    assert core.drafted == [] and mentor.seen


# ── the REPL commands that touch the core ─────────────────────────────────────

class _Living:
    def __init__(self, gate):
        self._gate = gate
        self.core = _Core()
        self.mentor = type("M", (), {"model": lambda self: "qwen2.5:7b", "set_model": lambda self, m: None})()

    def gate(self):
        return self._gate

    gate_note = staticmethod(Osiris.gate_note)


def _dispatch(monkeypatch, capsys, living, line):
    monkeypatch.setattr(osiris_repl, "get_living", lambda: living)
    osiris_repl.dispatch_command(osiris_repl.OsirisReplState(), line)
    return capsys.readouterr().out


def test_voice_core_with_a_closed_gate_is_a_preference_not_a_bypass(monkeypatch, capsys):
    living = _Living(CLOSED)
    out = _dispatch(monkeypatch, capsys, living, "/voice core")
    assert "Active voice set to living core" not in out
    assert "gate closed: 5.96 bits/byte on 30/30 held-out" in out and "until the gate opens" in out
    out = _dispatch(monkeypatch, capsys, living, "/voice")
    assert "core preferred" in out and "qwen2.5:7b" in out


def test_core_sample_with_a_closed_gate_is_labelled_a_sample(monkeypatch, capsys):
    out = _dispatch(monkeypatch, capsys, _Living(CLOSED), "/core hi")
    assert "own weights" not in out and "core sample only, not OSIRIS speaking" in out


def test_core_with_an_open_gate_is_the_core_speaking(monkeypatch, capsys):
    out = _dispatch(monkeypatch, capsys, _Living(dict(CLOSED, open=True, core_bpb=1.9)), "/core hi")
    assert "voice: OSIRIS core (fake.nclm, own weights)" in out


# ── the experiment form records what it did ───────────────────────────────────

def test_a_cancelled_experiment_brief_is_recorded_canceled(monkeypatch, capsys):
    otc = pytest.importorskip("osiris_termux_console")
    monkeypatch.setattr(otc, "_ask", lambda prompt: "0")
    otc._experiment("")
    assert "Brief cancelled -- nothing saved" in capsys.readouterr().out
    assert ops.latest("experiment brief")["state"] == "CANCELED"
