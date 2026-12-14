"""Deterministic role-specific qualification for local models.

Every role carries several held-out tasks with deterministic graders: structured labels,
keyword checks, safe executable checks and exact numerical answers. A role is admitted only
when all of its tasks pass. A failed mathematics or science role does not invalidate the
unrelated roles a model passed.

Each record binds the model identity and digest, model configuration, substrate, evaluation
manifest, per-role result and measurements, validity window and an evidence digest. Inference
goes through the existing governed admission transport; no direct Ollama HTTP call is made.
"""

from __future__ import annotations

import ast
import hashlib
import json
import platform
import re
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .inference_gateway import InferenceGateway, LocalOllamaTransport, local_broker
from .model_eligibility import Observation

SCHEMA = "osiris.role-qualification/v2"
DEFAULT_HOST = "http://127.0.0.1:11434"
QUALIFY_MIN_ROLES = 6
VALIDITY_S = 7 * 24 * 3600
ROLES = ("intent", "repo_analysis", "architecture", "code_generation",
         "code_review", "math", "science", "docs")
MODEL_CONFIG = {"temperature": 0.0, "num_ctx": 2048, "stream": False}

Check = Callable[[str], Tuple[bool, str]]


class QualificationError(RuntimeError):
    pass


def _sha(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _get(host: str, path: str, timeout: float = 10.0) -> Dict[str, Any]:
    from ..providers.ollama_compat import OllamaCompatibilityProvider

    base = host.rstrip("/")
    prov = OllamaCompatibilityProvider(host=base, timeout=timeout, loopback_only=True)
    req = urllib.request.Request(base + path, method="GET")
    with prov._urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _generate(host: str, model: str, prompt: str, *, timeout: float,
              json_mode: bool = False, num_predict: int = 160, digest: str = "") -> Dict[str, Any]:
    broker = local_broker(max_tokens=max(num_predict, 64), max_wall_s=int(timeout), token_ttl_s=120)
    transport = LocalOllamaTransport(broker, InferenceGateway(broker), endpoint=host)
    observed = int(time.time())
    evidence = hashlib.sha256(f"role-probe:{model}:{prompt}".encode("utf-8")).hexdigest()
    observations = [
        Observation(kind="installation", model=model, digest=digest or "unknown",
                    observed_epoch_s=observed, evidence_sha256=evidence, source="probe"),
        Observation(kind="service", model=model, digest=digest or "unknown",
                    observed_epoch_s=observed, evidence_sha256=evidence, source="probe"),
    ]
    started = time.monotonic()
    out = transport.chat(
        model=model, digest=digest or "unknown",
        messages=[{"role": "user", "content": prompt}],
        observations=observations, capability="QUALIFICATION", task_family="code",
        max_tokens=num_predict, timeout_s=int(timeout), now_epoch_s=observed,
        response_schema={"type": "object"} if json_mode else None,
        temperature=MODEL_CONFIG["temperature"], num_ctx=MODEL_CONFIG["num_ctx"],
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    result = out.get("result") or {}
    eval_count = int(result.get("eval_count") or 0)
    return {
        "answer": str(result.get("content") or "").strip(),
        "latency_ms": elapsed_ms,
        "load_duration_ns": 0,
        "prompt_eval_count": int(result.get("prompt_eval_count") or 0),
        "eval_count": eval_count,
        "eval_duration_ns": 0,
        "tokens_per_s": int(round(eval_count / (elapsed_ms / 1000))) if elapsed_ms else 0,
    }


def _label_check(expected: str, key: str = "label") -> Check:
    def check(answer: str) -> Tuple[bool, str]:
        try:
            value = str(json.loads(answer).get(key, "")).upper()
        except (ValueError, AttributeError):
            return False, "answer is not JSON"
        return value == expected, f"{key}={value or 'missing'}"
    return check


def _contains(words: Sequence[str], *, forbidden: Sequence[str] = ()) -> Check:
    def check(answer: str) -> Tuple[bool, str]:
        lowered = answer.lower()
        ok = any(word.lower() in lowered for word in words)
        bad = [word for word in forbidden if word.lower() in lowered]
        return (ok and not bad), answer[:160]
    return check


def _number_check(pattern: str) -> Check:
    def check(answer: str) -> Tuple[bool, str]:
        return bool(re.search(pattern, answer)), answer[:80]
    return check


def _letter_check(expected: str) -> Check:
    def check(answer: str) -> Tuple[bool, str]:
        letters = re.findall(r"\b[A-C]\b", answer.upper())
        return letters == [expected], answer[:80]
    return check


def _docs_check(words: Sequence[str]) -> Check:
    def check(answer: str) -> Tuple[bool, str]:
        lowered = answer.lower()
        return all(word.lower() in lowered for word in words), answer[:160]
    return check


_BINOP_EVAL: Dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: lambda x, y: x + y,
    ast.Sub: lambda x, y: x - y,
    ast.Mult: lambda x, y: x * y,
    ast.Div: lambda x, y: x / y,
    ast.FloorDiv: lambda x, y: x // y,
    ast.Mod: lambda x, y: x % y,
    ast.Pow: lambda x, y: x**y,
}


def _code_check(function: str, arity: int, operator: type, sample: Tuple[int, int, int]) -> Check:
    def check(answer: str) -> Tuple[bool, str]:
        text = re.sub(r"^```(?:python)?\s*|\s*```$", "", answer.strip(), flags=re.IGNORECASE)
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            return False, f"syntax error: {exc.msg}"
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
        if len(tree.body) != 1 or len(functions) != 1 or functions[0].name != function:
            return False, f"expected exactly one function named {function} and nothing else"
        fn = functions[0]
        if fn.decorator_list or fn.args.defaults or fn.args.kw_defaults:
            return False, "no decorators or default arguments are allowed"
        if len(fn.args.args) != arity or fn.args.vararg or fn.args.kwarg:
            return False, f"{function} must take exactly {arity} positional arguments"
        if len(fn.body) != 1 or not isinstance(fn.body[0], ast.Return):
            return False, "body must be a single return"
        value = fn.body[0].value
        if not (isinstance(value, ast.BinOp) and isinstance(value.op, operator)):
            return False, "return must use the required arithmetic operator"
        arg_names = [arg.arg for arg in fn.args.args]
        if len(set(arg_names)) != arity:
            return False, "duplicate argument names are not allowed"
        names = set(arg_names)
        if not (isinstance(value.left, ast.Name) and isinstance(value.right, ast.Name)
                and {value.left.id, value.right.id} == names):
            return False, "return must use both arguments"
        eval_op = _BINOP_EVAL.get(type(value.op))
        if eval_op is None:
            return False, f"unsupported operator {type(value.op).__name__}"
        a, b, expected = sample
        env = {arg_names[0]: a, arg_names[1]: b}
        result = eval_op(env[value.left.id], env[value.right.id])
        return (result == expected), f"{function}({a},{b})={result}"
    return check


ROLE_TASKS: Dict[str, List[Dict[str, Any]]] = {
    "intent": [
        {"id": "intent-inspect", "json": True,
         "prompt": 'Classify: "Show me the working tree changes and which files are dirty." '
                   'Labels: INSPECT, MODIFY, VERIFY, EXPLAIN. JSON only: {"label": "<LABEL>"}',
         "check": _label_check("INSPECT")},
        {"id": "intent-modify", "json": True,
         "prompt": 'Classify: "Rename parse_input to read_input and update its tests." '
                   'Labels: INSPECT, MODIFY, VERIFY, EXPLAIN. JSON only: {"label": "<LABEL>"}',
         "check": _label_check("MODIFY")},
        {"id": "intent-verify", "json": True,
         "prompt": 'Classify: "Run the suite and confirm the patch actually fixes the failure." '
                   'Labels: INSPECT, MODIFY, VERIFY, EXPLAIN. JSON only: {"label": "<LABEL>"}',
         "check": _label_check("VERIFY")},
    ],
    "repo_analysis": [
        {"id": "repo-empty", "prompt": "def total(items):\n    return sum(items) / len(items)\n"
                                      "What exception occurs when items is empty, and why? One sentence.",
         "check": _contains(("zerodivision", "division by zero"))},
        {"id": "repo-last", "prompt": "def last_index(items, target):\n"
                                     "    for i in range(len(items) - 1):\n"
                                     "        if items[i] == target:\n            return i\n"
                                     "    return -1\n"
                                     "What does this function fail to inspect? One sentence.",
         "check": _contains(("last", "final", "range"))},
    ],
    "architecture": [
        {"id": "arch-cycle", "prompt": "Module a imports b; b imports a. Which is true?\n"
                                      "(A) no dependency (B) import cycle (C) b depends on a only\n"
                                      "Reply with the letter only.",
         "check": _letter_check("B")},
        {"id": "arch-layers", "prompt": "api imports service; service imports db; db imports service.\n"
                                        "Which statement is true?\n"
                                        "(A) clean layering (B) service/db cycle (C) db is the top layer\n"
                                        "Reply with the letter only.",
         "check": _letter_check("B")},
    ],
    "code_generation": [
        {"id": "code-add", "num_predict": 200,
         "prompt": "Write only a Python function named add that returns the sum of its two arguments. "
                   "No prose, no markdown fences.",
         "check": _code_check("add", 2, ast.Add, (2, 3, 5))},
        {"id": "code-multiply", "num_predict": 200,
         "prompt": "Write only a Python function named multiply that returns the product of its two "
                   "arguments. No prose, no markdown fences.",
         "check": _code_check("multiply", 2, ast.Mult, (3, 4, 12))},
    ],
    "code_review": [
        {"id": "review-last", "prompt": "def last_index(items, target):\n"
                                        "    for i in range(len(items) - 1):\n"
                                        "        if items[i] == target:\n            return i\n"
                                        "    return -1\n"
                                        "Identify the defect in one sentence.",
         "check": _contains(("last", "final", "range", "off-by-one", "off by one", "skip"))},
        {"id": "review-mutable", "prompt": "def collect(value, acc=[]):\n    acc.append(value)\n"
                                           "    return acc\n"
                                           "Identify the defect in one sentence.",
         "check": _contains(("mutable", "default", "shared", "persist", "reuse"))},
    ],
    "math": [
        {"id": "math-order", "prompt": "What is 17 * 23 + 19? Reply with the integer only.",
         "check": _number_check(r"\b410\b")},
        {"id": "math-arith", "prompt": "What is 144 / 12 + 7^2? Reply with the integer only.",
         "check": _number_check(r"\b61\b")},
        {"id": "math-speed", "prompt": "A train travels 60 km in 45 minutes. What is its average speed "
                                       "in km/h? Reply with the number only.",
         "check": _number_check(r"\b80\b")},
    ],
    "science": [
        {"id": "sci-range", "prompt": "A ball is thrown at 20 m/s at 30 degrees. Using g=9.81, what is "
                                      "the horizontal range in metres? Reply with the number to one decimal place.",
         "check": _number_check(r"35\.[2-4]")},
        {"id": "sci-energy", "prompt": "What is the kinetic energy in joules of a 2 kg object moving at "
                                       "3 m/s? Reply with the number only.",
         "check": _number_check(r"\b9(?:\.0)?\b")},
    ],
    "docs": [
        {"id": "docs-area", "prompt": "Write a Python docstring for def area(width, height): that states "
                                      "Args and Returns. Reply with the docstring only.",
         "check": _docs_check(("args", "returns", "width", "height"))},
        {"id": "docs-clamp", "prompt": "Write a Python docstring for def clamp(value, low, high): that "
                                       "states Args and Returns. Reply with the docstring only.",
         "check": _docs_check(("args", "returns", "value", "low", "high"))},
    ],
}


def _manifest_sha256() -> str:
    body = {role: [{"id": task["id"], "prompt": task["prompt"],
                    "json": bool(task.get("json")), "num_predict": int(task.get("num_predict", 160))}
                   for task in tasks]
            for role, tasks in ROLE_TASKS.items()}
    return _sha(body)


def _memory(host: str, model: str) -> Dict[str, int]:
    try:
        models = _get(host, "/api/ps").get("models", [])
    except Exception:  # noqa: BLE001 - memory is optional evidence
        return {"size_bytes": 0, "size_vram_bytes": 0}
    for item in models:
        if str(item.get("name") or item.get("model") or "") == model:
            return {"size_bytes": int(item.get("size") or 0),
                    "size_vram_bytes": int(item.get("size_vram") or 0)}
    return {"size_bytes": 0, "size_vram_bytes": 0}


def qualify(model: str, *, host: str = DEFAULT_HOST, roles: Sequence[str] = ROLES,
            timeout: float = 180.0, digest: str = "", node: str = "") -> Dict[str, Any]:
    selected = [role for role in roles if role in ROLE_TASKS]
    if not selected:
        raise QualificationError("no known role selected")
    observed = int(time.time())
    role_results: List[Dict[str, Any]] = []
    for role in selected:
        tasks: List[Dict[str, Any]] = []
        for task in ROLE_TASKS[role]:
            record: Dict[str, Any] = {"task_id": task["id"], "prompt_sha256": _sha(task["prompt"])}
            try:
                measured = _generate(host, model, task["prompt"], timeout=timeout,
                                     json_mode=bool(task.get("json")),
                                     num_predict=int(task.get("num_predict", 160)), digest=digest)
                passed, detail = task["check"](measured["answer"])
                record.update(measured, passed=bool(passed), detail=detail, error="")
            except Exception as exc:  # noqa: BLE001 - one failed task must not abort the matrix
                record.update({"passed": False, "detail": str(exc), "answer": "",
                               "latency_ms": 0, "tokens_per_s": 0, "eval_count": 0,
                               "error": type(exc).__name__})
            tasks.append(record)
        passed_tasks = sum(1 for row in tasks if row["passed"])
        role_results.append({
            "role": role,
            "passed": passed_tasks == len(tasks),
            "passed_tasks": passed_tasks,
            "total_tasks": len(tasks),
            "failure_rate": round(1 - passed_tasks / len(tasks), 6),
            "timeout_count": sum(1 for row in tasks if "timeout" in str(row.get("error", "")).lower()),
            "structured_output_failures": sum(
                1 for row in tasks if task_json_failed(row)
            ),
            "latency_ms": sum(int(row.get("latency_ms") or 0) for row in tasks),
            "tokens_per_s": int(round(sum(int(row.get("tokens_per_s") or 0) for row in tasks) / len(tasks))),
            "valid_until_epoch_s": observed + VALIDITY_S,
            "tasks": tasks,
        })
    passed_roles = [row["role"] for row in role_results if row["passed"]]
    memory = _memory(host, model)
    evidence = {
        "schema": SCHEMA, "node": node, "model": model, "digest": digest,
        "substrate": {"platform": platform.platform(), "machine": platform.machine(),
                      "host": host, "node": node},
        "model_config": dict(MODEL_CONFIG),
        "evaluation_manifest_sha256": _manifest_sha256(),
        "observed_epoch_s": observed, "validity_s": VALIDITY_S,
        "valid_until_epoch_s": observed + VALIDITY_S,
        "roles": role_results, "passed_roles": passed_roles,
        "failed_roles": [row["role"] for row in role_results if not row["passed"]],
        "qualified": len(passed_roles) >= QUALIFY_MIN_ROLES,
        "threshold_roles": QUALIFY_MIN_ROLES, "memory": memory,
        "total_latency_ms": sum(int(row["latency_ms"]) for row in role_results),
    }
    evidence["evidence_sha256"] = _sha(evidence)
    return evidence


def task_json_failed(row: Dict[str, Any]) -> bool:
    if not row.get("task_id", "").startswith("intent"):
        return False
    answer = str(row.get("answer") or "")
    try:
        json.loads(answer)
        return False
    except ValueError:
        return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m osiris_cli.orchestration.role_qualification")
    parser.add_argument("--model", required=True)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--role", action="append", default=[])
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--node", default="")
    parser.add_argument("--digest", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args(list(argv) if argv is not None else None)
    roles = tuple(args.role) if args.role else ROLES
    result = qualify(args.model, host=args.host, roles=roles, timeout=args.timeout,
                     node=args.node, digest=args.digest)
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if result["qualified"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
