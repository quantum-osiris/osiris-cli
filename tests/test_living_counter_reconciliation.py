"""reconcile_exchange_counter: report the stats/ledger gap, raise only, and only on request."""

import json
import os

from osiris_cli.living import Osiris


def _home(tmp_path, rows, exchanges):
    home = tmp_path / "living"
    home.mkdir()
    with open(home / "exchanges.jsonl", "w", encoding="utf-8") as f:
        for i in range(rows):
            f.write(json.dumps({"t": "2026-01-01T00:00:00", "user": f"u{i}", "reply": f"r{i}"}) + "\n")
    with open(home / "stats.json", "w", encoding="utf-8") as f:
        json.dump({"exchanges": exchanges}, f)
    return str(home)


def _saved(home):
    with open(os.path.join(home, "stats.json"), encoding="utf-8") as f:
        return json.load(f)


def test_reports_the_gap_without_changing_anything(tmp_path):
    home = _home(tmp_path, rows=12, exchanges=5)
    report = Osiris(home=home, background=False).reconcile_exchange_counter()
    assert report == {"stats_exchanges": 5, "ledger_rows": 12, "delta": 7, "applied": False, "after": 5}
    assert _saved(home)["exchanges"] == 5


def test_apply_raises_the_counter_to_the_ledger(tmp_path):
    home = _home(tmp_path, rows=12, exchanges=5)
    report = Osiris(home=home, background=False).reconcile_exchange_counter(apply=True)
    assert report["applied"] is True and report["after"] == 12
    assert _saved(home)["exchanges"] == 12


def test_never_lowers_the_counter(tmp_path):
    home = _home(tmp_path, rows=3, exchanges=9)
    report = Osiris(home=home, background=False).reconcile_exchange_counter(apply=True)
    assert report["delta"] == -6 and report["applied"] is False and report["after"] == 9
    assert _saved(home)["exchanges"] == 9


def test_blank_lines_are_not_exchanges(tmp_path):
    home = _home(tmp_path, rows=4, exchanges=4)
    with open(os.path.join(home, "exchanges.jsonl"), "a", encoding="utf-8") as f:
        f.write("\n\n")
    assert Osiris(home=home, background=False).reconcile_exchange_counter()["ledger_rows"] == 4
