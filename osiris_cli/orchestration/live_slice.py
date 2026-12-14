"""End-to-end local slice: tags -> admission -> qualification -> benchmark -> operational -> graph.

This is the smallest real path through the new authority boundary. It uses only the local
Ollama service, one model at a time, no downloads and no cloud. It writes one artifact under
``artifacts/live-slice/``; it does not modify source or the canonical ledgers.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import subprocess
import time
import urllib.request
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..engineering_intake import compile_request
from ..task_graph import TaskGraphEngine
from .inference_gateway import (
    InferenceGateway,
    LocalOllamaTransport,
    local_broker,
)
from .lease_runtime import LeaseStore
from .model_eligibility import Observation

SCHEMA = "osiris.live-slice/v1"
ENDPOINT = "http://127.0.0.1:11434"
PREFERRED = ("llama3.2:3b", "gemma3:1b", "qwen2.5-coder:7b", "qwen3:8b")
BENCH_PROMPTS = (
    {"id": "b1", "text": "Reply with exactly the single word READY.", "expect": "READY"},
    {"id": "b2", "text": "What is 17 + 25? Reply with the integer only.", "expect": "42"},
    {"id": "b3", "text": "List the three words alpha beta gamma. Reply with the three words separated by spaces.",
     "expect": "alpha beta gamma"},
)
RUNNER_SHA256 = hashlib.sha256(b"live-slice-runner/1").hexdigest()


def _sha(value: Any) -> str:
    from ..exec_kernel import canon

    return hashlib.sha256(canon(value).encode("utf-8")).hexdigest()


def _source_revision() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=5, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN"
    return out if re.fullmatch(r"[0-9a-f]{40}", out) else "UNKNOWN"


def _policy_grant_digest(graph_id: str, node: Mapping[str, Any]) -> str:
    """Digest of the policy decision that authorized an ALLOW node (not a signed grant)."""
    return _sha({"kind": "policy-allow", "graph_id": graph_id, "node_id": node["node_id"],
                 "policy_sha256": node["policy_sha256"], "decision": node["policy_decision"]})


def _approval_grant_digest(node: Mapping[str, Any], session_id: str) -> str:
    """Digest of the operator approval and the session grant it minted."""
    grant = node.get("grant") or {}
    return _sha({"kind": "operator-approval", "node_id": node["node_id"],
                 "action_digest": node["approved_action_digest"],
                 "policy_sha256": node["policy_sha256"],
                 "grant_id": grant.get("grant_id", ""), "session_id": session_id})


def _tags(endpoint: str = ENDPOINT) -> Dict[str, Any]:
    from ..providers.ollama_compat import OllamaCompatibilityProvider

    prov = OllamaCompatibilityProvider(host=endpoint, timeout=5.0, loopback_only=True)
    req = urllib.request.Request(endpoint + "/api/tags", method="GET")
    with prov._urlopen(req, timeout=5.0) as response:
        return json.loads(response.read().decode("utf-8"))


def _choose_model(tags: Mapping[str, Any]) -> Dict[str, Any]:
    models = [m for m in tags.get("models", []) if isinstance(m, Mapping) and m.get("name")]
    by_name = {str(m["name"]): m for m in models}
    for name in PREFERRED:
        if name in by_name:
            return dict(by_name[name])
    for model in models:
        caps = model.get("capabilities") or []
        size = int(model.get("size") or 0)
        if "completion" in caps and 0 < size < 6_000_000_000:
            return dict(model)
    raise RuntimeError("no completion-capable local model under 6 GB is installed")


def _observation(kind: str, model: str, digest: str, at: int, evidence: str,
                 **kw: Any) -> Observation:
    data = dict(kind=kind, model=model, digest=digest, observed_epoch_s=at,
                evidence_sha256=evidence, source="probe")
    data.update(kw)
    return Observation(**data)


def _norm(text: str) -> str:
    return " ".join(str(text).strip().replace(".", "").split()).lower()


def run(model_name: Optional[str] = None, *, out_dir: Optional[pathlib.Path] = None,
        timeout_s: int = 180, max_tokens: int = 64) -> Dict[str, Any]:
    now = int(time.time())
    tags = _tags()
    model = _choose_model(tags) if not model_name else next(
        (dict(m) for m in tags.get("models", []) if m.get("name") == model_name), None)
    if model is None:
        raise RuntimeError(f"{model_name!r} is not installed locally")
    name, digest = str(model["name"]), str(model["digest"])
    installation = _observation("installation", name, digest, now, _sha(model))
    service = _observation("service", name, digest, now, _sha({"model": name, "tags": True}))
    broker = local_broker(max_tokens=256, max_wall_s=timeout_s, token_ttl_s=120)
    gateway = InferenceGateway(broker)
    transport = LocalOllamaTransport(broker, gateway)

    qualification = transport.chat(
        model=name, digest=digest,
        messages=[{"role": "user", "content": "Reply with exactly the single word READY."}],
        observations=[installation, service], capability="QUALIFICATION",
        max_tokens=16, timeout_s=timeout_s, now_epoch_s=now,
    )
    q_text = str((qualification.get("result") or {}).get("content") or "")
    qualification_ok = _norm(q_text) == "ready"
    inference = _observation("inference", name, digest, now, _sha(qualification),
                             valid=qualification_ok, detail="qualification probe")

    manifest_sha = _sha(list(BENCH_PROMPTS))
    bench_results: List[Dict[str, Any]] = []
    for prompt in BENCH_PROMPTS:
        out = transport.chat(
            model=name, digest=digest,
            messages=[{"role": "user", "content": prompt["text"]}],
            observations=[installation, service, inference], capability="BENCHMARK",
            max_tokens=max_tokens, timeout_s=timeout_s, manifest_sha256=manifest_sha,
            now_epoch_s=now,
        )
        text = str((out.get("result") or {}).get("content") or "")
        bench_results.append({"id": prompt["id"], "expected": prompt["expect"],
                              "answer": text,
                              "ok": out.get("ok") is True and _norm(text) == _norm(prompt["expect"])})
    passed = sum(1 for row in bench_results if row["ok"])
    verdict = "PASS" if passed == len(bench_results) and qualification_ok else (
        "INCONCLUSIVE" if passed > 0 else "FAIL")
    benchmark = _observation(
        "benchmark", name, digest, now, _sha(bench_results), source="bench",
        task_family="code", verdict=verdict, evaluator_revision="live-slice/1",
        task_manifest_sha256=manifest_sha, runner_sha256=RUNNER_SHA256,
        sample_count=len(bench_results), passed_count=passed,
    )
    operational = transport.chat(
        model=name, digest=digest,
        messages=[{"role": "user", "content":
                   "You are an engineering planner. In one sentence, name the first read-only check "
                   "to run before changing a repository."}],
        observations=[installation, service, inference, benchmark], capability="OPERATIONAL",
        max_tokens=96, timeout_s=timeout_s, now_epoch_s=now,
    ) if verdict == "PASS" else {"ok": False, "error": f"benchmark verdict {verdict}"}

    root = (pathlib.Path(out_dir or pathlib.Path("artifacts") / "live-slice") / str(now)).resolve()
    root.mkdir(parents=True, exist_ok=True)

    council_out: Dict[str, Any] = {"decision": "SKIPPED", "chain_valid": None}
    if verdict == "PASS":
        from .council import run_task as council_run
        from .council import task_receipts as council_receipts

        def admitted_fn(role: str, system: str, prompt: str):
            out = transport.chat(
                model=name, digest=digest,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                observations=[installation, service, inference, benchmark],
                capability="OPERATIONAL", max_tokens=256, timeout_s=timeout_s, now_epoch_s=now,
            )
            text = str((out.get("result") or {}).get("content") or "")
            return text, f"ollama:{name}", {
                "runtime": "ollama", "requested_model": name, "resolved_model": name,
                "resolved_digest": digest, "left_device": False, "attempts": [],
                "status": "ANSWERED", "admission": out.get("admission"),
            }

        council_path = root / "council.jsonl"
        council_out = council_run(
            "Plan a read-only repository inspection before any source change.",
            receipts_path=str(council_path), model_fn=admitted_fn, claims=[],
        )
        council_out = {"decision": council_out.get("decision"),
                       "executed": (council_out.get("authority") or {}).get("executed"),
                       "chain_valid": council_receipts(str(council_path)).get("chain_valid"),
                       "receipt_hash": (council_receipts(str(council_path)).get("rows") or [{}])[-1].get("hash")}

    root = (pathlib.Path(out_dir or pathlib.Path("artifacts") / "live-slice") / str(now)).resolve()
    root.mkdir(parents=True, exist_ok=True)
    eng = TaskGraphEngine(
        graphs_dir=root / "graphs", receipts_path=root / "receipts.jsonl",
        exec_journal_path=root / "exec.jsonl", artifacts_dir=root / "artifacts",
        default_workdir=str(pathlib.Path.cwd()), require_leases=True,
    )
    source_revision = _source_revision()
    epic = compile_request(
        "Inspect the repository state before a change. The check must be read-only.",
        workdir=str(pathlib.Path.cwd()),
    )
    created = eng.create_graph(
        objective=epic.objective,
        nodes=[{
            "node_id": "node-1", "kind": "run_command",
            "argv": ["git", "status", "--short"],
            "acceptance_criteria": ["exit_code_zero"],
        }],
        workdir=str(pathlib.Path.cwd()), origin="model",
    )
    read_node = created["graph"]["nodes"][0]
    store = LeaseStore(root / "lease-home")
    lease = store.acquire(
        task_id=created["graph"]["graph_id"], worker_id="live-slice", agent_id="osiris-live-slice",
        node="beta", substrate="wsl2", source_revision=source_revision,
        policy_sha256=read_node["policy_sha256"],
        grant_digest=_policy_grant_digest(created["graph"]["graph_id"], read_node),
        intent_digest=read_node["action_digest"],
        worktree=str(pathlib.Path.cwd()), ttl_s=300, now_epoch_s=now,
    )["record"]
    execution = eng.execute_node(
        created["graph"]["graph_id"], "node-1", lease_store=store,
        lease_id=lease["lease_id"], fencing_token=lease["fencing_token"], now_epoch_s=now,
    )
    receipts = eng.receipts.rows(graph_id=created["graph"]["graph_id"], limit=100)

    workspace = (root / "workspace").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    write_graph = eng.create_graph(
        objective="write a sandbox hello script",
        nodes=[{
            "node_id": "node-1", "kind": "write_file", "target_path": "hello.py",
            "content": "print('hello from the governed slice')\n",
            "acceptance_criteria": ["file_exists:hello.py", "non_empty_output"],
        }],
        workdir=str(workspace), origin="model",
    )
    write_node = write_graph["graph"]["nodes"][0]
    eng.approve_node(
        write_graph["graph"]["graph_id"], "node-1",
        action_digest=write_node["action_digest"], actor_origin="human",
        session_id="live-slice-operator",
    )
    write_node = eng.get_graph(write_graph["graph"]["graph_id"])["graph"]["nodes"][0]
    write_lease = store.acquire(
        task_id=write_graph["graph"]["graph_id"], worker_id="live-slice-writer",
        agent_id="osiris-live-slice", node="beta", substrate="wsl2",
        source_revision=source_revision,
        policy_sha256=write_node["policy_sha256"],
        grant_digest=_approval_grant_digest(write_node, "live-slice-operator"),
        intent_digest=write_node["action_digest"],
        worktree=str(workspace), ttl_s=300, now_epoch_s=now,
    )["record"]
    write_execution = eng.execute_node(
        write_graph["graph"]["graph_id"], "node-1", lease_store=store,
        lease_id=write_lease["lease_id"], fencing_token=write_lease["fencing_token"],
        now_epoch_s=now,
    )
    write_receipts = eng.receipts.rows(graph_id=write_graph["graph"]["graph_id"], limit=100)

    summary = {
        "schema": SCHEMA, "model": name, "digest": digest, "endpoint": ENDPOINT,
        "qualification": {"ok": qualification_ok, "answer": q_text,
                          "admission": qualification.get("admission")},
        "benchmark": {"verdict": verdict, "passed": passed, "total": len(bench_results),
                      "tasks": bench_results, "manifest_sha256": manifest_sha},
        "operational": {"ok": bool(operational.get("ok")),
                        "answer": (operational.get("result") or {}).get("content"),
                        "error": operational.get("error")},
        "council": council_out,
        "authorization": {
            "council_authority": "NONE",
            "council_role": "advisory proposal disposition; it cannot authorize or execute a task graph",
            "read_node": {"basis": f"exec policy {read_node['policy_decision']} ({read_node['tier']})",
                          "policy_sha256": read_node["policy_sha256"],
                          "action_digest": read_node["action_digest"],
                          "grant_digest": lease["grant_digest"]},
            "write_node": {"basis": "human session approval (live-slice-operator)",
                           "policy_sha256": write_node["policy_sha256"],
                           "action_digest": write_node["action_digest"],
                           "approved_action_digest": write_node.get("approved_action_digest"),
                           "grant_digest": write_lease["grant_digest"]},
            "source_revision": source_revision,
        },
        "task_graph": {"graph_id": created["graph"]["graph_id"],
                       "node_state": execution["node"]["state"],
                       "chain_valid": execution["chain_valid"],
                       "lease_id": lease["lease_id"], "fencing_token": lease["fencing_token"],
                       "receipts": [{"version": row["body"].get("receipt_version"),
                                     "state": row["body"]["task"]["state_after"],
                                     "lease": row["body"].get("lease")} for row in receipts]},
        "sandbox_write": {
            "graph_id": write_graph["graph"]["graph_id"],
            "node_state": write_execution["node"]["state"],
            "chain_valid": write_execution["chain_valid"],
            "lease_id": write_lease["lease_id"], "fencing_token": write_lease["fencing_token"],
            "file": str(workspace / "hello.py"),
            "bytes": (workspace / "hello.py").stat().st_size if (workspace / "hello.py").is_file() else 0,
            "receipts": [{"version": row["body"].get("receipt_version"),
                          "state": row["body"]["task"]["state_after"],
                          "lease": row["body"].get("lease")} for row in write_receipts],
        },
        "policy": {"cloud_allowed": False, "downloads": False, "promotion": False},
    }
    summary["artifact"] = str(root / "summary.json")
    (root / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                                       encoding="utf-8")
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="python -m osiris_cli.orchestration.live_slice")
    parser.add_argument("--model", default=None)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        out = run(args.model, out_dir=pathlib.Path(args.out) if args.out else None,
                  timeout_s=args.timeout)
    except Exception as exc:  # noqa: BLE001 - the CLI reports the failure, no retry
        print(f"LIVE_SLICE_FAILED {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
