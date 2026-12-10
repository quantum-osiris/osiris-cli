"""P0-04: every bench attempt keeps the reply and the backend's report on it.

The 2026-12-09 qwen2.5-coder:7b run (bench-20261209T054229Z-1dbaae) recorded "no usable
proposal (empty or malformed)" for claims and gaps and kept only the prompts, so the failures
could not be attributed. These tests pin the evidence now kept, and pin that the suite and the
way tasks are posed did not change (suite 125a27de6d2f stays the historical baseline).
"""
import hashlib
import json

import pytest

import osiris_bench
import structured_proposal
from structured_proposal import diagnose

#: sha256 of the prompts that run recorded (~/.osiris/bench/artifacts/<sha>.txt on Node Beta).
RECORDED_PROMPTS = {
    "backlog": "3300b83eae6246aabb425d4faa14b12703bf12ed55d1f901090a6e17a3deb799",
    "claims": "9ea1b5e591368091049d8f9e868ffbe8c364d75e86d588d0937b850181ec76fe",
    "gaps": "4c1a613b2a4d19dd24370cd007ce5b558b7be49a5eaa8eff80791b12394f3239",
}

GOOD = json.dumps({"path": "m.py", "module": "def f():\n    return 1\n", "test": "import m\n"})


def test_suite_is_still_the_frozen_baseline():
    assert osiris_bench.suite_sha256().startswith("125a27de6d2f")


@pytest.mark.parametrize("task_id", sorted(RECORDED_PROMPTS))
def test_tasks_are_posed_byte_for_byte_as_in_the_recorded_run(task_id):
    task = osiris_bench.load_tasks([task_id])[0]
    prompt = osiris_bench.prompt_for(task)
    assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == RECORDED_PROMPTS[task_id]


@pytest.mark.parametrize("raw, code", [
    ("", "EMPTY_RESPONSE"),
    (None, "EMPTY_RESPONSE"),
    ("   \n", "EMPTY_RESPONSE"),
    (GOOD, "OK"),
    ("```json\n" + GOOD + "\n```", "OK"),
    ('{"path": "m.py", "module": "def f():\\n    return', "TRUNCATED_JSON"),
    ('{"path": "m.py", "module": "x"} trailing', "INVALID_JSON:Extra data"),
    ('["m.py", "x", "y"]', "NOT_AN_OBJECT"),
    ('{"path": "m.py", "module": "x"}', "MISSING_FIELD:test"),
    ('{"path": "m.py", "module": "x", "test": 3}', "NOT_A_STRING:test"),
    ('{"path": "m.py", "module": "x", "test": "  "}', "EMPTY_FIELD:test"),
    ('<WRITE_FILE path="m.py">x</WRITE_FILE>', "TAGS_INCOMPLETE"),
])
def test_diagnose_names_the_shape_of_a_reply(raw, code):
    assert diagnose(raw) == code
    assert (structured_proposal.parse_proposal(raw) is not None) == (code == "OK")


def _run(raw):
    task = osiris_bench.load_tasks(["claims"])[0]
    return osiris_bench.run_task(task, k=1, synthesize=lambda *a, **k: raw,
                                 run=lambda *a: pytest.fail("nothing to run"))


def test_a_malformed_reply_is_kept_and_its_shape_recorded():
    raw = '{"path": "claims.py", "module": "def check_claim(t, e):\\n    return []\\n", "test": ""}'
    result = _run(raw)
    row = result["attempts"][0]
    assert row["hidden_ok"] is False and "module_sha256" not in row
    assert row["response_shape"] == "EMPTY_FIELD:test"
    assert row["hidden_reason"] == "no usable proposal (empty or malformed): EMPTY_FIELD:test"
    assert result["_texts"][row["response_sha256"]] == raw
    assert row["backend_facts"] == {"name": "injected"}


def test_an_empty_reply_is_kept_too():
    row = _run("")["attempts"][0]
    assert row["response_shape"] == "EMPTY_RESPONSE"
    assert row["response_sha256"] == hashlib.sha256(b"").hexdigest()


def test_backend_facts_come_from_the_console_report():
    class Console:
        _last_backend = {"name": "ollama", "model": "qwen2.5-coder:7b", "error": None, "done_reason": "length",
                         "eval_count": 2048, "prompt_eval_count": 410, "num_predict": 2048, "num_ctx": 8192,
                         "compact_retry": False, "think": None, "unrelated": "x"}

    facts = osiris_bench._backend_facts(Console)
    assert facts["done_reason"] == "length" and facts["eval_count"] == 2048 and "unrelated" not in facts
    assert set(facts) == set(osiris_bench.BACKEND_FACT_KEYS)


def test_the_hidden_reason_keeps_the_exception_line_when_a_note_follows_it():
    out = ("Traceback (most recent call last):\n  File \"t.py\", line 3\n"
           "TypeError: Object of type set is not JSON serializable\nwhen serializing list item 2\n")
    assert osiris_bench._tail(out) == ("TypeError: Object of type set is not JSON serializable "
                                       "[when serializing list item 2]")
    assert osiris_bench._tail("E   AssertionError: a long gap must come out whole\n") == \
        "E   AssertionError: a long gap must come out whole"
    assert osiris_bench._tail("x\nKeyError: -1\n") == "KeyError: -1"
    assert osiris_bench._tail("SANDBOX_TIMEOUT\n") == "sandbox failure"


class _Resp:
    def __init__(self, body):
        self._b = json.dumps(body).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_structured_calls_ask_ollama_for_the_answer_without_thinking(monkeypatch):
    otc = pytest.importorskip("osiris_termux_console")
    sent = []

    def urlopen(req, timeout=None):
        body = json.loads(req.data.decode())
        sent.append(body)
        return _Resp({"response": GOOD, "done_reason": "stop", "eval_count": 40, "prompt_eval_count": 300,
                      "model": body["model"]})

    monkeypatch.setattr(otc.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("osiris_cli.providers.get_active_provider", lambda: (_ for _ in ()).throw(RuntimeError()))
    assert otc.query_model("p", "qwen3:8b", stream=False, fmt={"type": "object"}) == GOOD
    assert sent[-1]["think"] is False and otc._last_backend["think"] is False
    otc.query_model("p", "qwen3:8b", stream=False)         # unstructured calls are unchanged
    assert "think" not in sent[-1] and otc._last_backend["think"] is None
