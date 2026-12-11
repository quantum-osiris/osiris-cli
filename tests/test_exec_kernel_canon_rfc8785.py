"""exec_kernel.canon is RFC 8785 (JCS) and keeps every recorded journal hash valid.

The journal's hash chain is write-once: changing how a body is serialized would invalidate
every entry already on disk. These tests pin the new serializer to the old byte output for
the values the journal admits, and pin one exact vector.
"""

import json
import sys

import pytest
import rfc8785

from osiris_cli.exec_kernel import ExecJournal, canon

GOLDEN = [
    {},
    {"kind": "decision", "seq": 1, "ok": True, "none": None},
    {"argv": ["ls", "-la", "/home/osiris"], "tier": "READ", "exit_code": 0},
    {"text": "h\u00e9llo \u2028 tab\there newline\n", "nested": {"z": 1, "a": [1, 2, 3]}},
    {"ctrl": "\u0001\u001f", "quote": "a\"b\\c/d"},
    {"big_but_safe": 2 ** 53 - 1, "neg": -(2 ** 53 - 1)},
]


def _legacy_canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


@pytest.mark.parametrize("value", GOLDEN)
def test_canon_is_rfc8785(value):
    assert canon(value) == rfc8785.dumps(value).decode("utf-8")


@pytest.mark.parametrize("value", GOLDEN)
def test_canon_matches_the_previous_serializer(value):
    # Byte equality with the old json.dumps form is what keeps existing hashes valid.
    assert canon(value) == _legacy_canon(value)


def test_exact_golden_vector():
    assert canon({"b": True, "a": [1, "é"]}) == '{"a":[1,"é"],"b":true}'


def test_floats_are_still_rejected():
    for value in ({"x": 1.5}, [0.0], {"nested": [{"deep": 2.5}]}):
        with pytest.raises(ValueError):
            canon(value)


def test_integer_outside_the_json_domain_is_refused():
    with pytest.raises(Exception) as exc:
        canon({"n": 10 ** 20})
    assert "safe integer" in str(exc.value)


def test_falls_back_when_rfc8785_is_blocked(monkeypatch):
    # The offline paper regeneration deliberately blocks optional packages; canon must still work
    # and produce the same bytes. A None entry in sys.modules makes `import rfc8785` raise ImportError.
    monkeypatch.setitem(sys.modules, "rfc8785", None)
    value = {"b": True, "a": [1, "é"], "n": None, "s": "x\ty"}
    assert canon(value) == _legacy_canon(value)


def test_journal_chain_round_trips(tmp_path):
    journal = ExecJournal(tmp_path / "exec_journal.jsonl")
    journal.append({"kind": "decision", "decision": "ALLOW", "n": 1})
    journal.append({"kind": "decision", "decision": "DENY", "text": "é", "nested": [1, {"a": 2}]})
    ok, count, error = journal.verify()
    assert (ok, count, error) == (True, 2, "")
