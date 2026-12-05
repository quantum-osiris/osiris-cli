"""The council and the trio run on the osiris_cli.runtime workflow engine.

Their own suites (test_council.py, test_governed_trio.py, test_trio_command.py, test_trio_authz.py)
are unchanged and are the behavioural check. These tests pin the workflow shapes and the council's
event sequences as they were before the move (recorded from main at 588d624)."""

from osiris_cli.orchestration import council
from osiris_cli.orchestration.trio import DeveloperOutput, run_trio, trio_workflow

GOOD = {"AURA": "Proposal: compile the Bell organism and simulate it. Risk: none known.",
        "AIDEN": "No receipt is named yet.\nVERDICT: PROCEED",
        "IRIS": "AURA proposes a simulator run; AIDEN wants a receipt. Next: approve the simulator run."}


def model(texts):
    def fn(role, system, prompt):
        out = texts[role]
        if isinstance(out, Exception):
            raise out
        return out if isinstance(out, tuple) else (out, "fake:model")
    return fn


def sequence(result):
    return [(e["actor"], e["event"]) for e in result["events"]]


def test_council_workflow_shape():
    wf = council.council_workflow("/unused/receipts.jsonl")
    shape = wf.describe()
    assert [e["id"] for e in shape["executors"]] == ["AURA", "OSIRIS", "AIDEN", "IRIS"]
    assert shape["start"] == "AURA"
    kinds = [(e["kind"], e["source"]) for e in shape["edges"]]
    assert kinds == [("switch", "AURA"), ("switch", "AIDEN"), ("direct", "IRIS")]
    assert [c["target"] for c in shape["edges"][0]["cases"]] == ["OSIRIS", "AIDEN"]


def test_council_event_sequences_match_the_loop_it_replaced(tmp_path):
    receipts = str(tmp_path / "agents.jsonl")
    ok = council.run_task("Establish a Bell baseline", "ctx text", receipts_path=receipts, model_fn=model(GOOD),
                          claims=["THETA_LOCK: REFUTED"])
    assert sequence(ok) == [("OSIRIS", "TASK_ACCEPTED"), ("AURA", "PROPOSAL"), ("OSIRIS", "FIREWALL_ACCEPT"),
                            ("AIDEN", "REVIEW"), ("OSIRIS", "FIREWALL_ACCEPT"), ("IRIS", "BRIEF"),
                            ("OSIRIS", "FIREWALL_ACCEPT"), ("AIDEN", "VERDICT"),
                            ("OSIRIS", "DECISION_PENDING_HUMAN_APPROVAL"), ("OSIRIS", "RECEIPT_RECORDED")]
    calls = []

    def tracking(role, system, prompt):
        calls.append(role)
        return model(dict(GOOD, AIDEN=RuntimeError("down")))(role, system, prompt)

    failed = council.run_task("Establish a Bell baseline", receipts_path=receipts, model_fn=tracking, claims=[])
    assert calls == ["AURA", "AIDEN"]               # IRIS never runs after AIDEN fails
    assert sequence(failed) == [("OSIRIS", "TASK_ACCEPTED"), ("AURA", "PROPOSAL"), ("OSIRIS", "FIREWALL_ACCEPT"),
                                ("OSIRIS", "MODEL_UNAVAILABLE"), ("OSIRIS", "DECISION_FAILED"),
                                ("OSIRIS", "RECEIPT_RECORDED")]
    mocked = council.run_task("Establish a Bell baseline", receipts_path=receipts,
                              model_fn=model(dict(GOOD, IRIS=("[gemma:mock] deterministic mock response", "ollama"))),
                              claims=[])
    assert sequence(mocked)[-4:] == [("OSIRIS", "FIREWALL_ACCEPT"), ("OSIRIS", "MODEL_UNAVAILABLE"),
                                     ("OSIRIS", "DECISION_FAILED"), ("OSIRIS", "RECEIPT_RECORDED")]


def test_council_writes_no_task_ledger_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_HOME", str(tmp_path / "home"))
    council.run_task("Establish a Bell baseline", receipts_path=str(tmp_path / "a.jsonl"), model_fn=model(GOOD),
                     claims=[])
    assert not (tmp_path / "home" / "tasks").exists()   # its receipts chain is its record, as before


def test_trio_workflow_shape_and_early_exit(tmp_path):
    shape = trio_workflow().describe()
    assert [e["id"] for e in shape["executors"]] == ["baseline", "research", "developer", "critic"]
    assert [(e["source"], e["target"]) for e in shape["edges"]] == [("baseline", "research"),
                                                                     ("research", "developer"),
                                                                     ("developer", "critic")]
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def mean(xs):\n    return sum(xs) / len(xs)\n")
    (repo / "test_calc.py").write_text("from calc import mean\n\ndef test_mean():\n    assert mean([2, 4]) == 3\n")
    called = []
    res = run_trio(str(repo), lambda f, sb: called.append(1) or DeveloperOutput({}, ""), str(tmp_path / "out"),
                   timeout=60)
    assert res.outcome == "NO_DEFECT" and called == [] and res.receipts == []
