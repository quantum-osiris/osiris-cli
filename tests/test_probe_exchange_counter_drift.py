"""The /check ledger probe reports exchange-counter drift, read-only.

stats.json['exchanges'] is a lazily-saved per-process counter; exchanges.jsonl is the
append-only record. The probe must surface a mismatch without ever writing stats.json,
because a live console owns that file.
"""

import json

from osiris_cli.probes import Probes, probe_ledger


def _living(tmp_path, rows, counter):
    home = tmp_path / "living"
    home.mkdir()
    with open(home / "exchanges.jsonl", "w", encoding="utf-8") as f:
        for i in range(rows):
            f.write(json.dumps({"index": i}) + "\n")
    if counter is not None:
        with open(home / "stats.json", "w", encoding="utf-8") as f:
            json.dump({"exchanges": counter}, f)
    return home


def test_matched_counter_reports_ok(tmp_path):
    home = _living(tmp_path, rows=4, counter=4)
    assert "Exchange Counter: OK (4 ledger rows = stats.json)" in Probes(str(home)).ledger()["out"]


def test_mismatch_reports_the_delta_and_the_offline_fix_without_writing(tmp_path):
    home = _living(tmp_path, rows=12, counter=5)
    before = (home / "stats.json").read_text(encoding="utf-8")
    out = Probes(str(home)).ledger()["out"]
    assert "Exchange Counter: DRIFT (12 ledger rows vs 5 in stats.json, delta +7)" in out
    assert "reconcile_exchange_counter(apply=True)" in out
    assert (home / "stats.json").read_text(encoding="utf-8") == before


def test_no_files_reports_nothing(tmp_path):
    home = tmp_path / "living"
    home.mkdir()
    assert "Exchange Counter" not in Probes(str(home)).ledger()["out"]


def test_missing_stats_reports_unavailable(tmp_path):
    home = _living(tmp_path, rows=3, counter=None)
    assert "Exchange Counter: unavailable" in Probes(str(home)).ledger()["out"]


def test_probe_ledger_function_reports_the_same_drift(tmp_path):
    _living(tmp_path, rows=9, counter=2)
    receipt = probe_ledger(tmp_path)
    assert "Exchange Counter: DRIFT (9 ledger rows vs 2 in stats.json, delta +7)" in receipt.summary
