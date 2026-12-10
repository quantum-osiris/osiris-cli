"""S118 P1 evidence-weighted routing: what a bench run records, and the per-run metrics read back from it.

Pinned here:
- the model-call time and Ollama's own durations kept on every attempt;
- peak host RAM, Ollama RSS and GPU memory per task, with unreadable sources recorded as None;
- `protege.run_metrics`, which counts each metric from ledger rows and re-hashes their artifacts.
"""
from __future__ import annotations

import hashlib
import json

import pytest

import osiris_bench
import protege
from osiris_cli import resource_sampler as rs

GOOD = json.dumps({"path": "m.py", "module": "def f():\n    return 1\n", "test": "import m\n"})


# ------------------------------------------------------------------ sampler


def test_the_sampler_keeps_baseline_and_peak_and_records_unreadable_sources_as_none():
    seq = iter([100.0, 300.0, 200.0, 250.0, 120.0, 130.0])

    def broken():
        raise OSError("no such device")

    probes = {"host_ram_used_mib": lambda: next(seq, 120.0), "gpu_mem_used_mib": broken,
              "ollama_rss_mib": lambda: None}
    with rs.ResourceSampler(interval_s=0.01, probes=probes) as s:
        import time
        time.sleep(0.08)
    rep = s.report()
    assert rep["samples"] >= 2
    assert rep["baseline"]["host_ram_used_mib"] == 100.0 and rep["peak"]["host_ram_used_mib"] == 300.0
    assert rep["peak"]["gpu_mem_used_mib"] is None and rep["peak"]["ollama_rss_mib"] is None
    assert "device-wide" in rep["gpu_scope"] and rep["schema"].endswith(".v2")


def _proc(root, pid, comm, ppid, rss):
    d = root / pid
    d.mkdir()
    (d / "comm").write_text(comm + "\n", encoding="utf-8")
    (d / "status").write_text(f"Name:\t{comm}\nPPid:\t{ppid}\nVmRSS:\t{rss} kB\n", encoding="utf-8")


def test_ollama_rss_counts_the_server_and_its_runners_whatever_they_are_called(tmp_path):
    _proc(tmp_path, "9", "snap_launcher.s", "1", 8)               # the server's parent: not Ollama's memory
    _proc(tmp_path, "10", "ollama", "9", 1024)                    # ollama serve
    _proc(tmp_path, "11", "llama-server", "10", 6144)             # the model runner in the 0.40 snap
    _proc(tmp_path, "12", "python3", "1", 4096)                   # unrelated
    _proc(tmp_path, "13", "llama-server", "1", 9999)              # someone else's llama.cpp server
    (tmp_path / "self").mkdir()
    assert rs.ollama_rss_mib(str(tmp_path)) == 7.0
    assert rs.ollama_rss_mib(str(tmp_path / "missing")) is None


def test_no_ollama_server_means_no_ollama_number(tmp_path):
    _proc(tmp_path, "13", "llama-server", "1", 9999)
    assert rs.ollama_rss_mib(str(tmp_path)) is None


def test_no_nvidia_smi_means_no_gpu_number(monkeypatch):
    monkeypatch.setattr(rs.shutil, "which", lambda _name: None)
    assert rs.gpu_mem_used_mib() is None


# ------------------------------------------------------------------ what a run records


def test_each_attempt_keeps_the_model_call_time():
    task = osiris_bench.load_tasks(["claims"])[0]
    r = osiris_bench.run_task(task, k=1, synthesize=lambda *a, **k: "",
                              run=lambda *a: pytest.fail("nothing to run"))
    assert isinstance(r["attempts"][0]["inference_s"], float) and r["attempts"][0]["inference_s"] >= 0


def test_ollama_durations_are_backend_facts():
    assert {"load_duration_ns", "prompt_eval_duration_ns", "eval_duration_ns",
            "total_duration_ns"} <= set(osiris_bench.BACKEND_FACT_KEYS)


def test_resources_are_sampled_for_real_runs_and_on_request(monkeypatch):
    monkeypatch.setattr(rs, "host_ram_used_mib", lambda: 512.0)
    monkeypatch.setattr(rs, "ollama_rss_mib", lambda proc_root="/proc": 64.0)
    monkeypatch.setattr(rs, "gpu_mem_used_mib", lambda timeout=5.0: None)
    tasks = osiris_bench.load_tasks(["claims"])
    fake = lambda t, k, b, m: {"attempts": [], "delivered": False, "false_confidence": 0}  # noqa: E731
    plain, _ = osiris_bench.run_suite(tasks, runner=fake)
    assert "resources" not in plain["claims"]                     # an injected runner is a test double
    sampled, _ = osiris_bench.run_suite(tasks, runner=fake, sample_resources=True)
    peak = sampled["claims"]["resources"]["peak"]
    assert peak == {"host_ram_used_mib": 512.0, "ollama_rss_mib": 64.0, "gpu_mem_used_mib": None}


def test_query_model_keeps_ollamas_durations(monkeypatch):
    otc = pytest.importorskip("osiris_termux_console")

    class Resp:
        def __init__(self, body):
            self._b = json.dumps(body).encode()

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    body = {"response": GOOD, "done_reason": "stop", "eval_count": 40, "prompt_eval_count": 300, "model": "m:1",
            "load_duration": 2_000_000_000, "prompt_eval_duration": 50_000_000, "eval_duration": 900_000_000,
            "total_duration": 3_100_000_000}
    monkeypatch.setattr(otc.urllib.request, "urlopen", lambda req, timeout=None: Resp(body))
    monkeypatch.setattr("osiris_cli.providers.get_active_provider", lambda: (_ for _ in ()).throw(RuntimeError()))
    otc.query_model("p", "m:1", stream=False, fmt={"type": "object"})
    lb = otc._last_backend
    assert (lb["load_duration_ns"], lb["eval_duration_ns"], lb["total_duration_ns"]) == (
        2_000_000_000, 900_000_000, 3_100_000_000)


# ------------------------------------------------------------------ per-run metrics


def _store(bench_dir, text):
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()
    art = bench_dir / "artifacts"
    art.mkdir(exist_ok=True)
    (art / f"{h}.txt").write_text(text, encoding="utf-8")
    return h


def _ledger(bench_dir, *, runner, model="m:1", run_id="bench-X", resources=None, drop_artifact=False,
            schema=rs.SCHEMA):
    prompt = _store(bench_dir, "prompt")
    resp = _store(bench_dir, GOOD)
    mod = _store(bench_dir, "def f():\n    return 1\n")
    test = "import m\n" if drop_artifact else _store(bench_dir, "import m\n")
    if drop_artifact:
        test = hashlib.sha256(test.encode()).hexdigest()           # named, never stored
    facts = {"done_reason": "stop", "prompt_eval_count": 300, "num_ctx": 8192, "total_duration_ns": 2_000_000_000,
             "load_duration_ns": 1_000_000_000}
    att = lambda **kw: {"n": 1, "prompt_sha256": prompt, "response_sha256": resp, "backend_facts": facts,  # noqa: E731
                        "inference_s": 2.0, **kw}
    tasks = [
        ("a", att(own_ok=True, hidden_ok=True, hidden_reason="pass", module_sha256=mod, test_sha256=test), True),
        ("b", att(own_ok=True, hidden_ok=False, hidden_reason="AssertionError", module_sha256=mod,
                  test_sha256=test), False),
        ("c", att(own_ok=False, hidden_ok=False, hidden_reason="placeholder gate: stub", module_sha256=mod,
                  test_sha256=test), False),
        ("d", dict(att(own_ok=False, hidden_ok=False, inference_s=4.0,
                       hidden_reason="no usable proposal (empty or malformed): TRUNCATED_JSON"),
                   backend_facts={**facts, "done_reason": "length", "prompt_eval_count": 410}), False),
        ("e", att(own_ok=False, hidden_ok=False, hidden_reason="sandbox failure", module_sha256=mod,
                  test_sha256=test), False),
    ]
    entries = [{"kind": "bench_run_start", "run_id": run_id, "model": model, "backend": "ollama", "k": 1,
                "runner_sha256": runner, "suite_sha256": protege.current_suite()}]
    for task, a, p1 in tasks:
        result = {"attempts": [a], "pass_at_1": p1, "seconds": 10.0}
        if resources:
            result["resources"] = {"schema": schema, "peak": resources,
                                   "baseline": {k: v / 2 for k, v in resources.items()}}
        entries.append({"kind": "bench_task", "run_id": run_id, "task": task, "result": result})
    entries.append({"kind": "bench_run_end", "run_id": run_id, "status": "complete"})
    return entries


def test_run_metrics_counts_each_outcome_once(tmp_path):
    entries = _ledger(tmp_path, runner=protege.current_runner(),
                      resources={"host_ram_used_mib": 9000.0, "ollama_rss_mib": 5000.0, "gpu_mem_used_mib": 7000.0})
    m = protege.run_metrics(entries, "bench-X", str(tmp_path))
    assert (m["tasks"], m["attempts"], m["pass_at_1"]) == (5, 5, 1)
    assert (m["valid_proposals"], m["parse_failures"], m["gate_rejections"]) == (3, 1, 1)
    assert (m["own_test_passes"], m["hidden_test_passes"], m["false_confidence"]) == (2, 1, 1)
    assert m["sandbox_failures"] == 1 and m["truncated"] == 1
    assert m["hidden_ci95"][0] < 0.2 < m["hidden_ci95"][1]
    assert (m["inference_s_median"], m["ollama_total_s_median"], m["ollama_load_s_max"]) == (2.0, 2.0, 1.0)
    assert (m["prompt_tokens_median"], m["prompt_tokens_max"], m["num_ctx"]) == (300, 410, 8192)
    assert (m["host_ram_peak_mib"], m["ollama_rss_peak_mib"], m["gpu_mem_peak_mib"]) == (9000.0, 5000.0, 7000.0)
    assert (m["host_ram_before_mib"], m["gpu_mem_before_mib"]) == (4500.0, 3500.0)
    assert m["not_recorded"] == [] and m["artifacts_missing_or_altered"] == [] and m["comparable_runner"]
    assert m["notes"] == []


def test_a_v1_sampler_ollama_figure_is_not_reported(tmp_path):
    entries = _ledger(tmp_path, runner=protege.current_runner(), schema="osiris.bench.resources.v1",
                      resources={"host_ram_used_mib": 9000.0, "ollama_rss_mib": 22.7, "gpu_mem_used_mib": 7000.0})
    m = protege.run_metrics(entries, "bench-X", str(tmp_path))
    assert m["ollama_rss_peak_mib"] is None and "ollama_rss_peak_mib" in m["not_recorded"]
    assert (m["host_ram_peak_mib"], m["gpu_mem_peak_mib"]) == (9000.0, 7000.0)
    assert "server process only" in protege.format_metrics([m])


def test_what_a_run_did_not_record_is_named_not_estimated(tmp_path):
    entries = _ledger(tmp_path, runner="0" * 64, drop_artifact=True)
    m = protege.run_metrics(entries, "bench-X", str(tmp_path))
    assert {"host_ram_peak_mib", "ollama_rss_peak_mib", "gpu_mem_peak_mib"} <= set(m["not_recorded"])
    assert m["host_ram_peak_mib"] is None and not m["comparable_runner"]
    assert len(m["artifacts_missing_or_altered"]) == 4 and all("test_sha256" in x for x in
                                                                 m["artifacts_missing_or_altered"])
    text = protege.format_metrics([m])
    assert "not recorded" in text and "4 missing or altered" in text
    assert "runner 00000000 is not comparable with the current runner" in text
    assert "no model is promoted" in text
    table = text.split("\nevidence:")[0].splitlines()
    assert len(table) == len(protege._METRIC_ROWS) and max(len(line) for line in table) <= 100
    with pytest.raises(KeyError):
        protege.run_metrics(entries, "bench-NOPE", str(tmp_path))


def test_default_runs_are_the_latest_finished_comparable_run_per_model(tmp_path):
    ok = protege.current_runner()
    entries = (_ledger(tmp_path, runner=ok, model="a", run_id="bench-1")
               + _ledger(tmp_path, runner=ok, model="a", run_id="bench-2")
               + _ledger(tmp_path, runner="0" * 64, model="b", run_id="bench-3")
               + _ledger(tmp_path, runner=ok, model="c", run_id="bench-4")[:-1])     # never finished
    assert protege.default_metric_runs(entries) == ["bench-2"]
