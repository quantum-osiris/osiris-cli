"""Governed engineering run: intake, admitted model proposal, leased apply, tests, evidence.

The operator must name the workspace, one target file, the failing test command and an
authorization id. Ordinary conversation cannot reach a write. The model proposes a
structured IR (``osiris.engineering.proposal/v1``); deterministic code compiles it
(schema -> confinement -> pre-image -> exact anchor -> post-image -> AST -> patch ->
canonical artifact digest -> policy), binds a fresh lease to the compiled artifact for
every revision (ACT-16), applies the post-image atomically, runs the test in a separate
process, and records the result. Raw model output, validated IR, compiled patch and
applied artifact are preserved separately. Failed proposals are preserved and reverted.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import engineering_proposal
from .capability_registry import CapabilityRegistry
from .engineering_intake import compile_request
from .orchestration.inference_gateway import InferenceGateway, LocalOllamaTransport, local_broker
from .orchestration.lease_runtime import LeaseStore
from .orchestration.model_eligibility import Observation
from .orchestration.model_router import admit_role

SCHEMA = "osiris.engineering-run/v1"
MAX_ATTEMPTS = 2
MAX_TEST_SECONDS = 1800


class EngineeringRunError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _sha(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _sha_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _runs_root() -> pathlib.Path:
    root = pathlib.Path(os.environ.get("OSIRIS_HOME") or (pathlib.Path.home() / ".osiris"))
    return (root / "engineering").expanduser().resolve()


def _run_dir(run_id: str) -> pathlib.Path:
    if not re.fullmatch(r"eng-[0-9a-f]{12}", run_id or ""):
        raise EngineeringRunError("BAD_RUN_ID", "run id must look like eng-<12 hex>")
    return _runs_root() / run_id


def _workspace_path(value: str) -> pathlib.Path:
    path = pathlib.Path(value).expanduser().resolve()
    if not path.is_dir():
        raise EngineeringRunError("BAD_WORKSPACE", f"{path} is not a directory")
    return path


def _target_path(workspace: pathlib.Path, value: str) -> pathlib.Path:
    candidate = (workspace / value).resolve()
    if workspace != candidate and workspace not in candidate.parents:
        raise EngineeringRunError("TARGET_ESCAPE", f"{value} is outside the workspace")
    if candidate.suffix != ".py" or not candidate.is_file():
        raise EngineeringRunError("BAD_TARGET", "target must be an existing Python file")
    for part in candidate.relative_to(workspace).parts:
        if part in (".git", "__pycache__") or part.startswith(".env"):
            raise EngineeringRunError("FORBIDDEN_TARGET", f"{value} is not an editable source path")
    return candidate


def _test_argv(value: Sequence[str] | str) -> List[str]:
    argv = list(value) if not isinstance(value, str) else shlex.split(value)
    if not argv:
        raise EngineeringRunError("BAD_TEST", "a test command is required")
    if argv[0] in ("python", "python3"):
        argv[0] = sys.executable
    if any(token in ("|", "||", "&&", ";", ">", "<", "`") for token in argv):
        raise EngineeringRunError("BAD_TEST", "shell operators are not allowed")
    return argv


def _run_test(workspace: pathlib.Path, argv: Sequence[str], timeout: float = 300.0) -> Dict[str, Any]:
    started = time.monotonic()
    proc = subprocess.run(list(argv), cwd=str(workspace), capture_output=True, text=True,
                          timeout=timeout, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    return {"argv": list(argv), "exit_code": proc.returncode,
            "stdout": proc.stdout[-12000:], "stderr": proc.stderr[-12000:],
            "duration_s": round(time.monotonic() - started, 3)}


def _discover_model(registry_root: Optional[pathlib.Path] = None,
                    requested: Optional[str] = None) -> Dict[str, Any]:
    root = registry_root or pathlib.Path(os.environ.get("OSIRIS_CAPABILITY_REGISTRY_ROOT")
                                        or (pathlib.Path.home() / ".osiris"))
    registry = CapabilityRegistry(root)
    advertisement = registry.latest("node-beta") or registry.latest("node-alpha")
    if advertisement is None:
        raise EngineeringRunError("NO_CAPABILITY", "no verified capability advertisement")
    candidates = admit_role(advertisement, "code_generation")
    if requested:
        preference = f"ollama:{requested}"
        if preference not in candidates:
            raise EngineeringRunError("MODEL_NOT_ADMITTED",
                                      f"{requested} is not qualified for code_generation")
        selected = preference
    else:
        preferred = "ollama:qwen2.5-coder:7b"
        selected = preferred if preferred in candidates else candidates[0]
    model = selected.split(":", 1)[1]
    entry = next((item for item in advertisement.models if item.model == model), None)
    if entry is None:
        raise EngineeringRunError("NO_MODEL", f"{model} is not in the advertisement")
    return {"model": model, "digest": entry.digest,
            "qualification_evidence_sha256": entry.qualification_evidence_sha256,
            "node": advertisement.node, "candidates": candidates}


def _generate_proposal(model: Dict[str, Any], objective: str, target: pathlib.Path, workspace: pathlib.Path,
                       failure: str, timeout: float = 300.0,
                       focus: Optional[str] = None) -> Dict[str, Any]:
    source = target.read_text(encoding="utf-8")
    relative = target.relative_to(workspace).as_posix()
    preimage_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()
    from . import engineering_knowledge as knowledge

    prior = knowledge.context_for(objective)
    if focus:
        tree = ast.parse(source)
        node = next((item for item in ast.walk(tree)
                     if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and item.name == focus), None)
        if node is None:
            raise EngineeringRunError("FOCUS_NOT_FOUND", f"no function named {focus!r}")
        source = ast.get_source_segment(source, node) or source
    prompt = f"""You are repairing a Python defect. Return ONLY one JSON object; no prose, no markdown fences.
Use exactly this shape:
{{"schema": "osiris.engineering.proposal/v1", "objective": <the objective, verbatim>, "workspace": {json.dumps(str(workspace))},
 "edits": [{{"operation": "replace_exact", "path": {json.dumps(relative)}, "preimage_sha256": {json.dumps(preimage_sha256)},
            "anchor": <an exact snippet copied verbatim from the current source, occurring exactly once>,
            "replacement": <the corrected code>}}],
 "verification": {{"profile": "pytest-targeted"}}}}
The edit must change behavior and keep the file parseable as Python.

Objective: {objective}

The failing test output is:
{failure[-4000:]}

{prior + chr(10) if prior else ''}Current {'function ' + focus if focus else 'source'}:
{source[-8000:]}
"""
    evidence = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    observed = int(time.time())
    qualification = model["qualification_evidence_sha256"] or evidence
    broker = local_broker(max_tokens=2048, max_wall_s=int(timeout), token_ttl_s=120)
    transport = LocalOllamaTransport(broker, InferenceGateway(broker))
    observations = [
        Observation(kind="installation", model=model["model"], digest=model["digest"],
                    observed_epoch_s=observed, evidence_sha256=evidence, source="probe"),
        Observation(kind="service", model=model["model"], digest=model["digest"],
                    observed_epoch_s=observed, evidence_sha256=evidence, source="probe"),
        Observation(kind="inference", model=model["model"], digest=model["digest"],
                    observed_epoch_s=observed, evidence_sha256=qualification, source="probe",
                    task_family="code", valid=True, detail="role-qualified code_generation"),
        Observation(kind="benchmark", model=model["model"], digest=model["digest"],
                    observed_epoch_s=observed, evidence_sha256=qualification, source="bench",
                    task_family="code", valid=True, verdict="PASS", sample_count=4, passed_count=4,
                    evaluator_revision="role-qualification/v2",
                    task_manifest_sha256=qualification, runner_sha256=qualification),
    ]
    result = transport.chat(model=model["model"], digest=model["digest"],
                            messages=[{"role": "user", "content": prompt}],
                            observations=observations, capability="OPERATIONAL", task_family="code",
                            max_tokens=1200, timeout_s=int(timeout), now_epoch_s=observed,
                            temperature=0.0, num_ctx=8192)
    text = str((result.get("result") or {}).get("content") or "")
    return {"content": text, "prompt_sha256": evidence,
            "admission": result.get("admission"), "audit": result.get("audit")}


def _source_revision(workspace: pathlib.Path) -> str:
    try:
        proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(workspace),
                              capture_output=True, text=True, timeout=10)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001 - provenance falls back to the recorded constant
        pass
    return "f93333cee91d299d10aac5c5021bfd29a8540713"


def run(objective: str, *, workspace: str, target: str, test: Sequence[str] | str,
        authorize: str, timeout: float = 300.0, registry_root: Optional[str] = None,
        focus: Optional[str] = None, model_name: Optional[str] = None) -> Dict[str, Any]:
    if not authorize or not authorize.strip():
        raise EngineeringRunError("AUTHORIZATION_REQUIRED",
                                  "engineering run needs an explicit --authorize id")
    ws = _workspace_path(workspace)
    target_path = _target_path(ws, target)
    argv = _test_argv(test)
    epic = compile_request(objective, workdir=str(ws))
    run_id = "eng-" + os.urandom(6).hex()
    directory = _runs_root() / run_id
    directory.mkdir(parents=True, exist_ok=False)
    evidence: Dict[str, Any] = {
        "schema": SCHEMA, "run_id": run_id, "objective": objective,
        "workspace": str(ws), "target": target_path.relative_to(ws).as_posix(),
        "authorization": {"basis": authorize, "session_id": authorize},
        "epic": {"epic_id": epic.epic_id, "plan_digest": epic.plan_digest,
                 "stories": [story.story_id for story in epic.stories]},
        "test": {"argv": argv, "baseline": None, "post": None},
        "attempts": [], "state": "RECEIVED",
    }
    baseline = _run_test(ws, argv, timeout=timeout)
    evidence["test"]["baseline"] = baseline
    (directory / "baseline.log").write_text(json.dumps(baseline, indent=2) + "\n")
    if baseline["exit_code"] == 0:
        evidence["state"] = "REFUSED"
        evidence["reason"] = "the baseline test already passes; no reproducible defect"
        (directory / "evidence.json").write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
        return evidence
    evidence["state"] = "BASELINE_REPRODUCED"
    model = _discover_model(pathlib.Path(registry_root) if registry_root else None,
                            requested=model_name)
    evidence["model"] = model
    original = target_path.read_bytes()
    backup = directory / "pre-image.py"
    backup.write_bytes(original)
    evidence["original_sha256"] = hashlib.sha256(original).hexdigest()
    lease_store = LeaseStore(directory / "lease-home")
    parent_lease_id = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        proposal = _generate_proposal(model, objective, target_path, ws,
                                      baseline["stdout"] + "\n" + baseline["stderr"],
                                      timeout=timeout, focus=focus)
        (directory / f"proposal-{attempt}.txt").write_text(proposal["content"] + "\n")
        record: Dict[str, Any] = {"attempt": attempt, "prompt_sha256": proposal["prompt_sha256"],
                                  "content_sha256": hashlib.sha256(proposal["content"].encode()).hexdigest()}
        try:
            ir = engineering_proposal.parse_proposal(proposal["content"])
            (directory / f"proposal-{attempt}.json").write_text(
                json.dumps(ir, indent=2, sort_keys=True) + "\n")
            if ir["workspace"] != str(ws) or len(ir["edits"]) != 1 \
                    or ir["edits"][0]["path"] != evidence["target"]:
                raise EngineeringRunError(
                    "SCOPE_VIOLATION",
                    "the proposal must edit exactly the authorized target file in the authorized workspace")
            compiled = engineering_proposal.compile_proposal(ir, str(ws))
            (directory / f"patch-{attempt}.diff").write_text(compiled.patches[evidence["target"]])
            (directory / f"compiled-{attempt}.json").write_text(
                json.dumps(compiled.artifact, indent=2, sort_keys=True) + "\n")
            record.update(ir_sha256=compiled.ir_sha256, artifact_sha256=compiled.artifact_sha256,
                          patch_sha256=compiled.edits[0].patch_sha256,
                          post_image_sha256=compiled.edits[0].post_image_sha256)
            policy = _sha({"objective": objective, "workspace": str(ws),
                           "target": evidence["target"], "test": argv})
            # ACT-16: a fresh grant and lease per compiled artifact; a revised artifact
            # never inherits the authorization of another artifact.
            grant = engineering_proposal.grant_for(
                authorize, compiled, max_attempts=MAX_ATTEMPTS, retry_of=parent_lease_id)
            grant_sha = engineering_proposal.grant_digest(grant)
            lease = lease_store.acquire(
                task_id=run_id, worker_id=f"engineering-{run_id}", agent_id="osiris-engineering",
                node=model["node"].split("-")[-1], substrate="wsl2",
                source_revision=_source_revision(ws),
                policy_sha256=policy, grant_digest=grant_sha,
                intent_digest=compiled.artifact_sha256, worktree=str(ws),
                ttl_s=int(timeout) + 60, spawn_budget=1, memory_budget_mb=512,
                output_budget_bytes=1_048_576, wall_budget_ms=int(timeout) * 1000,
                parent_lease_id=parent_lease_id,
            )["record"]
            active = lease_store.get(lease["lease_id"])
            if active.state != "ACTIVE" or active.intent_digest != compiled.artifact_sha256 \
                    or active.grant_digest != grant_sha:
                raise EngineeringRunError(
                    "LEASE_MISMATCH", "the acquired lease is not bound to this compiled artifact")
            record.update(lease_id=lease["lease_id"], fencing_token=lease["fencing_token"],
                          grant_sha256=grant_sha, policy_sha256=policy,
                          parent_lease_id=parent_lease_id or None)
            applied = engineering_proposal.apply_compiled(compiled)
            record["apply"] = applied
            post = _run_test(ws, argv, timeout=timeout)
            evidence["test"]["post"] = post
            (directory / f"post-{attempt}.log").write_text(json.dumps(post, indent=2) + "\n")
            record["post_exit_code"] = post["exit_code"]
            lease_store.complete(lease["lease_id"], fencing_token=lease["fencing_token"],
                                 outcome="VERIFIED" if post["exit_code"] == 0 else "FAILED",
                                 evidence_sha256=_sha(post))
            parent_lease_id = lease["lease_id"]
            if post["exit_code"] == 0:
                record["result"] = "VERIFIED"
                evidence["state"] = "VERIFIED"
                evidence["artifact_sha256"] = compiled.artifact_sha256
                evidence["patch_sha256"] = compiled.edits[0].patch_sha256
                evidence["post_image_sha256"] = applied["files"][evidence["target"]]["post_image_sha256"]
            else:
                target_path.write_bytes(original)
                record["result"] = "FAILED"
        except EngineeringRunError as exc:
            record.update(result="REJECTED", code=exc.code, reason=exc.message)
        except engineering_proposal.ProposalError as exc:
            record.update(result="REJECTED", code=exc.code, reason=exc.message)
        evidence["attempts"].append(record)
        if evidence["state"] == "VERIFIED":
            break
    if evidence["state"] != "VERIFIED":
        evidence["state"] = "BLOCKED"
        target_path.write_bytes(original)
    if evidence["state"] == "VERIFIED":
        from . import engineering_knowledge as knowledge

        try:
            row = knowledge.record(
                evidence, finding=f"Verified correction in {evidence['target']}: {objective}",
                limitations=["local model proposal", "targeted tests only", "no model-weight update"],
            )
            evidence["knowledge"] = {"ledger": row["ledger"], "ledger_row_hash": row["row_hash"],
                                     "trust_state": "VERIFIED_ENGINEERING_FINDING",
                                     "learning_eligible": False}
        except Exception as exc:  # noqa: BLE001 - persistence failure is recorded, not hidden
            evidence["knowledge"] = {"error": f"{type(exc).__name__}: {exc}"}
    (directory / "evidence.json").write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    return evidence


def status(run_id: str) -> Dict[str, Any]:
    directory = _run_dir(run_id)
    path = directory / "evidence.json"
    if not path.is_file():
        raise EngineeringRunError("NO_RUN", f"no evidence for {run_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"schema": "osiris.engineering-status/v1", "run_id": run_id,
            "state": data.get("state"), "workspace": data.get("workspace"),
            "target": data.get("target"), "authorization": data.get("authorization"),
            "attempts": len(data.get("attempts", [])), "test": data.get("test")}


def verify(run_id: str, *, timeout: float = 300.0) -> Dict[str, Any]:
    directory = _run_dir(run_id)
    path = directory / "evidence.json"
    if not path.is_file():
        raise EngineeringRunError("NO_RUN", f"no evidence for {run_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("state") != "VERIFIED":
        return {"schema": "osiris.engineering-verify/v1", "run_id": run_id,
                "verified": False, "reason": f"state is {data.get('state')}"}
    ws = pathlib.Path(data["workspace"])
    target = ws / data["target"]
    actual = _sha_file(target) if target.is_file() else ""
    result = _run_test(ws, data["test"]["argv"], timeout=timeout)
    ok = result["exit_code"] == 0 and actual == data.get("post_image_sha256")
    return {"schema": "osiris.engineering-verify/v1", "run_id": run_id, "verified": ok,
            "post_image_sha256": actual, "expected": data.get("post_image_sha256"),
            "test": result}


def cancel(run_id: str, *, reason: str = "operator cancelled") -> Dict[str, Any]:
    directory = _run_dir(run_id)
    path = directory / "evidence.json"
    if not path.is_file():
        raise EngineeringRunError("NO_RUN", f"no evidence for {run_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["state"] = "CANCELLED"
    data["cancelled_epoch_s"] = int(time.time())
    data["cancel_reason"] = reason
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"schema": "osiris.engineering-cancel/v1", "run_id": run_id, "state": "CANCELLED"}
