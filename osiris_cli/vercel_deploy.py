"""Governed Vercel deployment for the ``deploy-to-vercel`` skill.

Models propose; policy authorizes; adapters execute.

1. The routed model (skill_router: frontier tier, local Ollama as the offline fallback) may call one
   read-only tool, ``inspect_project``, and must finish with ``submit_deploy_plan`` (or reply with
   the same JSON). Tool calls and the plan are validated by tool_shim/schema_guard; anything else
   ends the run (fail closed).
2. ``validate_plan`` re-checks the plan and applies policy: a production target needs ``--prod``;
   the project must already be linked (``vercel link`` is the operator's own step, so OSIRIS never
   creates or links a Vercel project); the project directory must be inside the workspace.
3. ``commands_for`` builds every argv from fixed templates. No model text ever reaches an argv.
4. ``execute`` is a dry run unless ``--execute`` is given. Then each command goes through
   osiris_cli.exec_kernel: ``vercel`` classifies as MUTATE/ASK, so every step is confirmed at the
   terminal and gets one hash-chained receipt in the exec journal. Credentials are the Vercel CLI's
   own login; OSIRIS never puts a token on an argv.

    python -m osiris_cli.models_cli deploy vercel --project-dir . [--prod] [--execute]
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from osiris_cli.providers.base import Message, ProviderRequest
from osiris_cli.providers.schema_guard import check_schema, parse_json_text, validate
from osiris_cli.providers.tool_shim import ToolSpec
from osiris_cli.providers.unified import Attempt, Target, UnifiedClient, assistant_turn, flavor_of, tool_turn

SKILL = "deploy-to-vercel"
STEP_KINDS = ("pull", "build", "deploy")
FRAMEWORK_DEPENDENCIES = (("next", "nextjs"), ("@remix-run/react", "remix"), ("astro", "astro"),
                          ("nuxt", "nuxtjs"), ("@sveltejs/kit", "sveltekit"), ("gatsby", "gatsby"),
                          ("react-scripts", "create-react-app"), ("vite", "vite"))
LOCKFILES = ("pnpm-lock.yaml", "yarn.lock", "package-lock.json", "bun.lockb", "bun.lock")
MAX_PACKAGE_JSON_BYTES = 1_000_000

PLAN_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["target", "steps", "rationale"],
    "properties": {
        "target": {"enum": ["preview", "production"]},
        "framework": {"type": ["string", "null"], "maxLength": 64},
        "steps": {"type": "array", "minItems": 1, "maxItems": 3, "uniqueItems": True,
                  "items": {"enum": list(STEP_KINDS)}},
        "env_names": {"type": "array", "maxItems": 64,
                      "items": {"type": "string", "pattern": "^[A-Z][A-Z0-9_]{0,63}$"}},
        "rationale": {"type": "string", "minLength": 1, "maxLength": 2000},
    },
}
check_schema(PLAN_SCHEMA)

TOOLS: Tuple[ToolSpec, ...] = (
    ToolSpec("inspect_project",
             "Read-only facts about the project directory: framework (from package.json dependency names), "
             "script names, lockfile, whether vercel.json exists and whether the directory is linked to a "
             "Vercel project. Takes no arguments.",
             {"type": "object", "properties": {}, "additionalProperties": False}),
    ToolSpec("submit_deploy_plan",
             "Submit the deployment plan. steps are chosen from pull, build, deploy, in that order, ending "
             "with deploy. target is preview unless the operator asked for production. env_names lists "
             "environment variable NAMES the project needs (never values).",
             PLAN_SCHEMA),
)

SYSTEM_PROMPT = (
    "You plan a Vercel deployment for OSIRIS. You cannot run commands. Call inspect_project first, then "
    "call submit_deploy_plan exactly once. Use the preview target unless the operator explicitly asked for "
    "production. Never include secret values, tokens or file contents in the plan."
)


class DeployError(RuntimeError):
    pass


def _inside(path: Path, root: Path) -> bool:
    """SafePathGuard for a file about to be read: once symlinks are resolved it must still be inside root."""
    try:
        resolved, base = path.resolve(), root.resolve()
    except (OSError, RuntimeError):  # symlink loop
        return False
    return base in resolved.parents


def inspect_project(project_dir: Path) -> Dict[str, Any]:
    """Facts for planning. Reads package.json only (dependency and script names), and only when it
    resolves inside the project; never reads, lists or opens .env files or anything under .vercel
    besides checking project.json exists."""
    facts: Dict[str, Any] = {"package_json": False, "framework": None, "scripts": [], "vercel_json": False,
                             "linked": (project_dir / ".vercel" / "project.json").is_file(), "lockfile": None}
    pkg = project_dir / "package.json"
    if _inside(pkg, project_dir) and pkg.is_file() and pkg.stat().st_size <= MAX_PACKAGE_JSON_BYTES:
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            facts["package_json"] = True
            deps = set()
            for key in ("dependencies", "devDependencies"):
                if isinstance(data.get(key), dict):
                    deps.update(data[key])
            facts["framework"] = next((name for dep, name in FRAMEWORK_DEPENDENCIES if dep in deps), None)
            if isinstance(data.get("scripts"), dict):
                facts["scripts"] = sorted(str(k) for k in data["scripts"])[:50]
    facts["vercel_json"] = (project_dir / "vercel.json").is_file()
    facts["lockfile"] = next((name for name in LOCKFILES if (project_dir / name).is_file()), None)
    return facts


def resolve_project_dir(project_dir: str, workspace_root: Optional[Path] = None) -> Path:
    """SafePathGuard: the project directory must resolve inside the workspace."""
    root = (workspace_root or Path.cwd()).resolve()
    candidate = Path(project_dir).expanduser().resolve()
    if candidate != root and root not in candidate.parents:
        raise DeployError(f"{candidate} is outside the workspace {root}")
    if not candidate.is_dir():
        raise DeployError(f"{candidate} is not a directory")
    return candidate


def validate_plan(plan: Any, *, allow_production: bool, linked: bool) -> List[str]:
    """Schema violations plus policy refusals. An empty list means the plan may be shown/executed."""
    errors = validate(plan, PLAN_SCHEMA)
    if errors:
        return errors
    steps = list(plan["steps"])
    if steps != [s for s in STEP_KINDS if s in steps]:
        errors.append(f"steps must follow the order {list(STEP_KINDS)}, got {steps}")
    if steps[-1] != "deploy":
        errors.append("the last step must be deploy")
    if "build" in steps and "pull" not in steps:
        errors.append("build needs pull first (vercel build reads the pulled project settings)")
    if plan["target"] == "production" and not allow_production:
        errors.append("a production deployment needs --prod")
    if not linked:
        errors.append("the project is not linked to a Vercel project; run `vercel link` yourself first")
    return errors


def commands_for(plan: Mapping[str, Any]) -> List[Tuple[str, ...]]:
    """argv for each step, from fixed templates (validated plans only)."""
    prod = plan["target"] == "production"
    prod_flag: Tuple[str, ...] = ("--prod",) if prod else ()
    steps = list(plan["steps"])
    out: List[Tuple[str, ...]] = []
    for step in steps:
        if step == "pull":
            out.append(("vercel", "pull", "--yes", f"--environment={'production' if prod else 'preview'}"))
        elif step == "build":
            out.append(("vercel", "build") + prod_flag)
        elif step == "deploy":
            out.append(("vercel", "deploy") + (("--prebuilt",) if "build" in steps else ()) + prod_flag)
        else:  # validate_plan has already refused anything else
            raise DeployError(f"unknown step {step!r}")
    return out


def plan_sha256(plan: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


@dataclass
class PlanResult:
    ok: bool
    plan: Optional[Dict[str, Any]] = None
    target: Optional[Target] = None
    facts: Optional[Dict[str, Any]] = None
    attempts: List[Attempt] = field(default_factory=list)
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    error: str = ""


def plan_deployment(project_dir: Path, *, client: UnifiedClient, targets: Sequence[Target], task: str = "",
                    max_rounds: int = 4) -> PlanResult:
    """Ask the routed model(s) for a plan. Each target gets a fresh conversation; the first target
    that yields a schema-valid plan wins and every failure before it is kept in ``attempts``."""
    result = PlanResult(False)
    request_text = task.strip() or "Deploy this project to a Vercel preview."
    for target in targets:
        flavor = flavor_of(target.provider)
        conversation: List[Message] = [Message("user", request_text)]
        failure = "no plan after the round limit"
        for _ in range(max_rounds):
            reply = client.complete(ProviderRequest(system=SYSTEM_PROMPT, messages=list(conversation),
                                                    max_tokens=1024, temperature=0.0), [target], tools=TOOLS)
            result.attempts.extend(reply.attempts)
            if not reply.ok:
                failure = reply.error
                break
            if not reply.tool_calls:
                try:
                    plan = parse_json_text(reply.content)
                except ValueError:
                    plan = None
                if isinstance(plan, dict) and not validate(plan, PLAN_SCHEMA):
                    result.ok, result.plan, result.target = True, plan, target
                    return result
                failure = "the model neither called submit_deploy_plan nor replied with a valid plan"
                break
            conversation.append(assistant_turn(flavor, reply.content, reply.tool_calls))
            for call in reply.tool_calls:
                result.tool_calls.append({"target": target.to_dict(), **call.to_dict()})
                if call.name == "submit_deploy_plan":
                    result.ok, result.plan, result.target = True, dict(call.arguments), target
                    return result
                facts = inspect_project(project_dir)
                result.facts = facts
                conversation.append(tool_turn(call, facts))
        result.attempts.append(Attempt(target.provider, target.model, False, f"planning failed: {failure}"[:500]))
    result.error = "no target produced a valid deployment plan" if targets else "no model targets to ask"
    return result


def terminal_confirm(prompt: str, _classification: Any = None) -> bool:
    """[y/N] at a real terminal; anything else (no TTY, EOF) declines."""
    if not sys.stdin.isatty():
        return False
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def execute(plan: Mapping[str, Any], project_dir: Path, *, dry_run: bool = True,
            confirm: Optional[Callable[[str, Any], bool]] = None, journal: Any = None,
            timeout_s: float = 900.0) -> List[Dict[str, Any]]:
    """Dry run: the argv list. Otherwise each step through exec_kernel; stops at the first step that
    is declined, denied or fails."""
    commands = commands_for(plan)
    if dry_run:
        return [{"argv": list(argv), "decision": "DRY_RUN", "exit_code": None, "receipt_id": None} for argv in commands]
    from osiris_cli import exec_kernel
    from osiris_cli.exec_policy import CommandRequest
    journal = journal or exec_kernel.ExecJournal()
    results: List[Dict[str, Any]] = []
    for argv in commands:
        res = exec_kernel.run(CommandRequest(argv=tuple(argv), cwd=str(project_dir), origin="skill", skill=SKILL,
                                             root=str(project_dir), timeout_s=timeout_s),
                              confirm or terminal_confirm, journal)
        results.append({"argv": list(argv), "decision": res.decision, "exit_code": res.exit_code,
                        "receipt_id": res.receipt_id, "reasons": list(res.reasons)})
        if res.decision not in ("ALLOW", "ASK_APPROVED") or res.exit_code != 0:
            break
    return results
