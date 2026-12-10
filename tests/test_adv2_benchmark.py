import copy
import json
import math
import re
import stat

import pytest

from adv2 import benchmark as B
from adv2 import check as C
from adv2 import solver as S

FIXTURES = B.REPO_ROOT / "adv2" / "fixtures"
# Closed form for both fixtures: ry(0.8 pi) flips each prepared bit with probability sin^2(0.4 pi).
FIXTURE_P = math.sin(0.4 * math.pi) ** 8
HEADER = 'OPENQASM 2.0;\ninclude "qelib1.inc";\n'
BUDGET = B.Budget(wall_s=120, memory_mb=4096, threads=2)


def _stack(*extra):
    for mod in ("qiskit", "qiskit_aer", "pytket", *extra):
        pytest.importorskip(mod)


def _proposal(*steps):
    return {"schema": B.PROPOSAL_SCHEMA, "proposed_by": "test", "steps": list(steps)}


def _run(text, *steps, budget=BUDGET):
    raw = text if isinstance(text, bytes) else text.encode()
    return B.run_benchmark(raw, "T1", _proposal(*steps) if steps else None, budget)


def _receipt(bitstring="0011", **peak):
    """A hand-made intact receipt, for tests that need no simulator."""
    r = {"schema": B.RECEIPT_SCHEMA, "private": True,
         "circuit_instance": {"portal_problem_id": "T1", "qasm_sha256": "a" * 64, "qasm_bytes": 9, "qubit_count": 4,
                              "parser": "qiskit", "parser_version": "2", "bit_order": "q0_first"},
         "solver_run": {"source": {"commit": "c" * 40, "dirty": True, "source_sha256": "b" * 64},
                        "proposal": B.validate_proposal(B.DEFAULT_PROPOSAL), "backend": "qiskit-aer",
                        "versions": {"qiskit-aer": "0"}, "execution_class": B.EXECUTION_CLASS, "limits": {},
                        "status": "SUCCEEDED", "status_reason": None, "runtime_s": 1.0,
                        "finished_utc": "2026-01-01T00:00:00Z"},
         "steps": [], "check": {"level": "NOT_RUN"}, "core_sha256": "d" * 64, "answer_commitment": "e" * 64,
         "salt": "f" * 64,
         "peak_candidate": dict({"bitstring": bitstring, "bitstring_qiskit": bitstring[::-1], "value": 0.5,
                                 "value_kind": "exact_probability", "result_kind": "exact", "supported_by": ["exact"],
                                 "verification_method": "m", "verification_level": "NOT_RUN"}, **peak)}
    r["receipt_sha256"] = B._sha(B._jcs(r))
    return r


def _approval(r, **kw):
    return dict({"approved_by": "operator", "approved_utc": "2026-01-01T00:00:00Z",
                 "receipt_sha256": r["receipt_sha256"]}, **kw)


# --- proposals ------------------------------------------------------------------------------------------------

def test_default_proposal_is_valid_and_filled_in():
    p = B.validate_proposal(B.DEFAULT_PROPOSAL)
    assert p["steps"][0] == {"method": "exact", "limit": 26}
    assert [s["chi"] for s in p["steps"] if s["method"] == "mps"] == [64, 256]


@pytest.mark.parametrize("bad", [
    None, [], {"steps": []}, _proposal(),
    _proposal({"method": "shell"}), _proposal({"method": ["mps"]}), _proposal("mps"),
    _proposal({"method": "mps", "chi": 10 ** 6}), _proposal({"method": "mps", "chi": True}),
    _proposal({"method": "mps", "chi": "64"}), _proposal({"method": "pauli", "eps": float("nan")}),
    _proposal({"method": "mps", "peak": "0110"}),              # a proposal may not carry an answer
    dict(_proposal({"method": "mps"}), budget={"wall_s": 9e9}),  # or set the budget
    _proposal({"method": "exact"}, {"method": "exact", "limit": 4}),
    _proposal(*[{"method": "mps", "seed": i} for i in range(B.MAX_STEPS + 1)]),
    dict(_proposal({"method": "mps"}), proposed_by="x\ny"),
])
def test_bad_proposals_are_refused(bad):
    with pytest.raises(B.ProposalError):
        B.validate_proposal(bad)


# --- deciding -------------------------------------------------------------------------------------------------

EXACT = {"exact": {"status": "OK", "peak_q0_first": "01", "p_peak": 0.7, "tie": False}}
MPS = {"mps": {"status": "OK", "peak_q0_first": "01", "clear_mode": True, "freq": 0.4, "chi": 8}}


@pytest.mark.parametrize("methods, check, kind, value_kind", [
    (EXACT, {"level": "GLOBAL_PEAK_VERIFIED", "p_candidate": 0.7}, "exact", "exact_probability"),
    (EXACT, {"level": "NOT_RUN"}, "exact", "exact_probability"),
    (EXACT, {"level": "CANDIDATE_REFUTED", "p_candidate": 0.1}, "unresolved", None),
    (MPS, {"level": "CANDIDATE_CHECKED", "p_candidate_estimate": 0.4}, "approximate", "sample_frequency"),
    (MPS, {"level": "GLOBAL_PEAK_VERIFIED", "p_candidate": 0.4}, "exact", "exact_probability"),
    ({}, {"level": "NOT_RUN"}, "unresolved", None),
])
def test_decide(methods, check, kind, value_kind):
    d = B.decide(methods, check)
    assert (d["result_kind"], d["value_kind"], d["verification_level"]) == (kind, value_kind, check["level"])
    assert (d["bitstring"] is None) == (kind == "unresolved")


def test_probability_stays_in_range():
    d = B.decide(EXACT, {"level": "GLOBAL_PEAK_VERIFIED", "p_candidate": 1.0000000000000036})
    assert d["value"] == 1.0  # the table's check constraint is 0..1


# --- what may leave the machine -------------------------------------------------------------------------------

def test_public_summary_needs_a_matching_approval():
    r = _receipt()
    for bad in (None, {}, _approval(r, receipt_sha256="0" * 64), _approval(r, approved_by=" "),
                _approval(r, approved_utc="yesterday"), dict(_approval(r), extra=1)):
        with pytest.raises(B.NotApproved):
            B.public_summary(r, bad)
    assert B.public_summary(r, _approval(r))["answer"] == "withheld"


def test_public_summary_never_contains_the_answer():
    secret = "110100111010001011001110"  # long enough that a chance match is not a worry
    r = _receipt(secret, caveats=[secret])
    out = json.dumps(B.public_summary(r, _approval(r)))
    for form in (secret, secret[::-1], str(int(secret, 2)), r["salt"], r["receipt_sha256"], r["core_sha256"]):
        assert form not in out


def test_edited_receipt_is_refused():
    r = _receipt()
    r["peak_candidate"]["bitstring"] = "1111"
    with pytest.raises(ValueError, match="intact"):
        B.to_rows(r)
    with pytest.raises(ValueError, match="intact"):
        B.public_summary(r, _approval(r))


def test_rows_match_the_proposed_sql():
    sql = (B.REPO_ROOT / "adv2/sql/0001_peaked_benchmark.sql").read_text(encoding="utf-8")
    rows = B.to_rows(_receipt())
    assert set(rows) == {"circuit_instances", "solver_runs", "peak_candidates"}  # no automatic submission row
    for table, row in rows.items():
        body = re.search(rf"create table peaked\.{table} \((.*?)\n\);", sql, re.S).group(1)
        cols = set(re.findall(r"^  ([a-z_0-9]+) +(?:text|integer|bigint|boolean|jsonb|double|timestamptz)", body, re.M))
        assert set(row) <= cols, table
    view = sql[sql.index("create view"):]
    assert not re.search(r"bitstring|\bvalue\b|receipt_sha256,|core_sha256", view)
    assert "publish_approved_at is not null" in view


# --- the independent checker ----------------------------------------------------------------------------------

def test_checker_uses_declaration_order_not_register_name_order():
    _stack()
    p = C.probabilities(HEADER + "qreg z[1];\nqreg a[2];\nx z[0];\n")  # pytket would list a[0], a[1], z[0]
    assert format(int(p.argmax()), "03b") == "100"


def test_checker_refutes_the_reversed_answer():
    _stack()
    text = (FIXTURES / "bit_order_0011.qasm").read_text(encoding="utf-8")
    ok, bad = C.check_candidate(text, "0011"), C.check_candidate(text, "1100")
    assert ok["level"] == "GLOBAL_PEAK_VERIFIED" and ok["p_candidate"] == pytest.approx(FIXTURE_P, abs=1e-12)
    assert bad["level"] == "CANDIDATE_REFUTED" and bad["p_max"] == pytest.approx(FIXTURE_P, abs=1e-12)


def test_checker_does_not_call_a_tie_the_global_peak():
    _stack()
    r = C.check_candidate(HEADER + "qreg q[2];\nh q[0];\n", "00")
    assert (r["level"], r["ties"]) == ("CANDIDATE_CHECKED", 2)


def test_wide_circuit_is_only_candidate_checked():
    _stack()
    n, theta = 70, 0.95
    text = HEADER + f"qreg q[{n}];\n" + "".join(f"ry({theta}*pi) q[{i}];\n" for i in range(n))
    r = C.check_candidate(text, "1" * n, solver_methods=["mps"])
    assert r["level"] == "CANDIDATE_CHECKED" and r["independent"] is False
    assert r["p_candidate_estimate"] == pytest.approx(math.sin(theta * math.pi / 2) ** (2 * n), rel=1e-6)


# --- end to end -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name, peak, qiskit", [("portal_example_0110", "0110", "0110"),
                                                ("bit_order_0011", "0011", "1100")])
def test_milestone_fixture(name, peak, qiskit):
    _stack()
    raw = (FIXTURES / f"{name}.qasm").read_bytes()
    r = _run(raw)
    p = r["peak_candidate"]
    assert (p["bitstring"], p["bitstring_qiskit"], p["bit_order"]) == (peak, qiskit, "q0_first")
    assert (p["result_kind"], p["verification_level"]) == ("exact", "GLOBAL_PEAK_VERIFIED")
    assert p["value"] == pytest.approx(FIXTURE_P, abs=1e-12)
    assert r["solver_run"]["status"] == "SUCCEEDED" and r["solver_run"]["execution_class"] == "CLASSICAL_SIMULATOR"
    assert r["submission"]["submitted"] is False
    again = _run(raw)
    assert again["core_sha256"] == r["core_sha256"] and again["answer_commitment"] != r["answer_commitment"]


def test_approximate_methods_recover_the_bit_order_fixture():
    _stack()
    r = _run((FIXTURES / "bit_order_0011.qasm").read_bytes(), {"method": "mps", "chi": 4, "shots": 400},
             {"method": "mps", "chi": 16, "shots": 400}, {"method": "light_cone"}, {"method": "pauli"})
    p = r["peak_candidate"]
    assert p["solver_verdict"] == "AGREED_CANDIDATE" and p["supported_by"] == ["light_cone", "mps", "pauli"]
    assert p["bitstring"] == "0011"


def test_permuted_measurement_and_original_bytes():
    _stack()
    text = HEADER + "qreg q[2];\ncreg c[2];\nx q[0];\nmeasure q[0] -> c[1];\nmeasure q[1] -> c[0];\n"
    crlf = text.replace("\n", "\r\n").encode()
    r = _run(crlf)
    p = r["peak_candidate"]
    assert (p["bitstring"], p["bitstring_qiskit"], p["bitstring_clbits"]) == ("10", "01", "10")
    assert r["circuit_instance"]["qasm_sha256"] == B._sha(crlf) != B._sha(text.encode())


def test_recovers_adv0_secret_with_and_without_exact():
    _stack("qiskit_ibm_runtime")
    from qiskit import qasm2

    from adv0 import peaked as P
    p = P.build(10, 4, seed=3)
    text = qasm2.dumps(p.qiskit(measure=False))
    for steps in ([], [{"method": "mps", "chi": 64, "shots": 300}]):
        r = _run(text, *steps)["peak_candidate"]
        assert r["bitstring"] == p.secret and r["verification_level"] == "GLOBAL_PEAK_VERIFIED"


def test_qasm3_is_solved_but_not_independently_checked():
    _stack("qiskit_qasm3_import")
    r = _run('OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[3] q;\nx q[2];\nry(0.8*pi) q[0];\n')
    assert r["peak_candidate"]["bitstring"] == "101"
    assert r["peak_candidate"]["verification_level"] == "NOT_RUN"  # pytket reads QASM 2 only


@pytest.mark.parametrize("body", ["qreg q[2];\ncreg c[2];\nmeasure q[0] -> c[0];\nx q[0];\n",
                                  "qreg q[1];\nreset q[0];\n", "not qasm at all", 'include "/etc/hostname";\n'])
def test_unsupported_input_fails_closed_without_quoting_files(body):
    _stack()
    r = _run(HEADER + body)
    assert r["solver_run"]["status"] == "UNSUPPORTED" and r["peak_candidate"]["result_kind"] == "unresolved"
    assert B.to_rows(r)["peak_candidates"]["bitstring"] is None


def test_wall_budget_stops_the_run():
    _stack()
    r = _run((FIXTURES / "bit_order_0011.qasm").read_bytes(), budget=B.Budget(wall_s=0.05))
    assert (r["solver_run"]["status"], r["solver_run"]["status_reason"]) == ("STOPPED_BUDGET", "max_wall_s")
    assert r["peak_candidate"]["bitstring"] is None and r["answer_commitment"] is None
    assert r["solver_run"]["runtime_s"] < 10


def test_memory_budget_turns_the_exact_method_off():
    _stack()
    r = _run(HEADER + "qreg q[26];\n" + "".join(f"ry(0.9*pi) q[{i}];\n" for i in range(26)),
             {"method": "exact"}, budget=B.Budget(wall_s=60, memory_mb=1024, threads=2))
    assert r["steps"][0]["result"]["status"] == "SKIPPED"


def test_cli_keeps_the_answer_private(tmp_path, capsys):
    _stack()
    src, out = FIXTURES / "bit_order_0011.qasm", tmp_path / "receipts"
    args = ["run", str(src), "--problem-id", "T1", "--out", str(out), "--wall-s", "120", "--threads", "2"]
    assert B.main(args) == 0
    shown = capsys.readouterr().out
    assert "withheld" in shown and "1100" not in re.sub(r"\S*private\.json", "", shown)
    (path,) = out.iterdir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(out.stat().st_mode) == 0o700
    r = json.loads(path.read_text(encoding="utf-8"))
    B.verify_receipt(r)
    with pytest.raises(FileExistsError):
        B.write_private(path, r)
    rows = tmp_path / "rows.json"
    assert B.main(["rows", str(path), "--out", str(rows)]) == 0
    assert json.loads(rows.read_text())["peak_candidates"]["bitstring"] == "0011"
    ap = tmp_path / "approval.json"
    ap.write_text(json.dumps(_approval(r, receipt_sha256="0" * 64)))
    assert B.main(["summary", str(path), "--approval", str(ap)]) == 1
    ap.write_text(json.dumps(_approval(r)))
    capsys.readouterr()
    assert B.main(["summary", str(path), "--approval", str(ap)]) == 0
    assert json.loads(capsys.readouterr().out)["verification_level"] == "GLOBAL_PEAK_VERIFIED"
    assert B.main(["run", str(src), "--problem-id", "../x", "--out", str(out)]) == 1


def test_receipt_hash_covers_every_field():
    r = _receipt()
    for key in r:
        if key != "receipt_sha256":
            changed = copy.deepcopy(r)
            changed[key] = "changed"
            with pytest.raises(ValueError):
                B.verify_receipt(changed)
    assert S.CLASSIFICATIONS[0] == "EXACT_PEAK"
