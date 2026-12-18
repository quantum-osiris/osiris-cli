"""OSIRIS IDE API v1: a loopback-only HTTP service the OSIRIS console talks to.

    python -m osiris_cli.ide_api --port 8765 --console-dir <quantum-ide>/public/osiris-console

Contract: docs/api/osiris-ide-api-v1.json (every response is validated against it in tests).

Exposure rules, all enforced here:
  * binds to 127.0.0.1 / ::1 only; any other address is refused at startup;
  * every /api/ request must carry X-OSIRIS-Token, a per-process secret written only to
    $OSIRIS_HOME/ide_session.token (default ~/.osiris/; mode 0600, and startup fails if the file would be
    readable by anyone else). It never appears in logs or responses, including the console page:
    static files are served without a token, and on Android every app shares the loopback interface,
    so the console asks the operator to paste the token from that file;
  * the Host header must be the loopback address the server is bound to (DNS-rebinding defence);
    a present Origin header must match it;
  * POST bodies must be application/json and at most 256 KiB;
  * the two /code run routes that change state (resume, approve) additionally refuse any peer that is
    not a loopback address, and approval must echo the run's current payload digest; the grant is
    signed by the operator's existing local key (osiris_cli.pqc_enclave), never created here;
  * there is deliberately no endpoint that executes a GitHub write. The console can only propose and
    dry-run; execution needs the owner's SYS-021 grant at a terminal (osiris_cli.github_gateway).
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
from urllib.parse import urlparse

API_VERSION = "1.9.0"
MAX_BODY = 256 * 1024
TOKEN_HEADER = "X-OSIRIS-Token"
HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
CONTRACT_PATH = os.path.join(REPO_ROOT, "docs", "api", "osiris-ide-api-v1.json")
STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json"}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class ApiError(Exception):
    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind, self.message = status, kind, message


def _git(path: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, timeout=10, check=False,
                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    return r.stdout.strip() if r.returncode == 0 else ""


def local_repo_status(path: str) -> Dict[str, Any]:
    if not os.path.isdir(os.path.join(path, ".git")):
        return {"name": os.path.basename(path), "path": path, "present": False}
    head = _git(path, "rev-parse", "HEAD")
    branch = _git(path, "branch", "--show-current")
    dirty = bool(_git(path, "status", "--porcelain", "--untracked-files=no"))
    ahead = _git(path, "rev-list", "--count", "main..HEAD") if branch != "main" else "0"
    push = _git(path, "remote", "get-url", "--push", "origin")
    return {"name": os.path.basename(path), "path": path, "present": True, "branch": branch, "head": head[:12],
            "dirty": dirty, "commits_ahead_of_main": int(ahead) if ahead.isdigit() else None,
            "push_enabled": bool(push) and "DISABLED" not in push,
            "last_commit": _git(path, "log", "-1", "--format=%s")[:120]}


class Backend:
    """The service logic behind the HTTP layer. Tests call it directly as well as over HTTP."""

    def __init__(self, *, gateway_factory: Callable[[], Any], slice_receipts: str, examples_dir: str,
                 workspace_dirs: Tuple[str, ...] = (), slice_runner: Optional[Callable[..., Dict[str, Any]]] = None,
                 agent_receipts: Optional[str] = None, agent_model_fn: Optional[Callable[..., Any]] = None,
                 store_factory: Optional[Callable[[], Any]] = None,
                 editor_store_factory: Optional[Callable[[], Any]] = None,
                 assist_route_fn: Optional[Callable[..., Any]] = None,
                 code_runs_dir: Optional[str] = None, code_receipts: Optional[str] = None,
                 task_graphs_dir: Optional[str] = None, task_receipts: Optional[str] = None,
                 exec_journal: Optional[str] = None, task_artifacts_dir: Optional[str] = None,
                 task_workdir: Optional[str] = None,
                 eligibility_fn: Optional[Callable[[bool], Mapping[str, Any]]] = None,
                 lease_state_root: Optional[str] = None):
        from osiris_cli import code_runs as _code_runs
        from osiris_cli import code_task as _code_task
        self.code_runs_dir = code_runs_dir or _code_runs.DEFAULT_DIR
        self.code_receipts = code_receipts or _code_task.DEFAULT_RECEIPTS
        self._editor_store_factory = editor_store_factory
        self._assist_route_fn = assist_route_fn
        self._eligibility_fn = eligibility_fn
        self._gateway_factory = gateway_factory
        self._gateway = None
        self._store_factory = store_factory
        self.slice_receipts = slice_receipts
        self.examples_dir = examples_dir
        self.workspace_dirs = workspace_dirs
        self._slice_runner = slice_runner
        base_dir = os.path.dirname(os.path.abspath(slice_receipts))
        self.agent_receipts = agent_receipts or os.path.join(base_dir, "agent_receipts.jsonl")
        self.task_graphs_dir = task_graphs_dir or os.path.join(base_dir, "task_graphs")
        self.task_receipts = task_receipts or os.path.join(base_dir, "task_receipts.jsonl")
        self.exec_journal = exec_journal or os.path.join(base_dir, "exec_journal.jsonl")
        self.task_artifacts_dir = task_artifacts_dir or os.path.join(base_dir, "task_runs")
        self.task_workdir = task_workdir or (workspace_dirs[0] if workspace_dirs and os.path.isdir(workspace_dirs[0]) else REPO_ROOT)
        self.lease_state_root = lease_state_root or os.path.join(base_dir, "lease_state")
        self._task_engine = None
        self._lease_store = None
        self._agent_model_fn = agent_model_fn
        self._agent_lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def _get_store(self):
        from osiris_cli.workspace_store import StoreError, WorkspaceStore
        try:
            return self._store_factory() if self._store_factory is not None else WorkspaceStore()
        except StoreError as e:
            raise self._store_api_error(e)

    @staticmethod
    def _store_api_error(e: Any) -> ApiError:
        status = (400 if e.code == "INVALID_INPUT"
                  else 404 if e.code == "NOT_FOUND"
                  else 503 if e.code in ("NOT_CONFIGURED", "BAD_CONFIG", "WRONG_PROJECT")
                  else 502)
        return ApiError(status, f"STORE_{e.code}", str(e))

    @property
    def gateway(self):
        with self._lock:
            if self._gateway is None:
                self._gateway = self._gateway_factory()
            return self._gateway

    def _cached(self, key: str, ttl: float, fn: Callable[[], Any]) -> Any:
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        value = fn()
        self._cache[key] = (time.monotonic(), value)
        return value

    # ── endpoints ──
    def meta(self) -> Dict[str, Any]:
        contract_sha = None
        if os.path.isfile(CONTRACT_PATH):
            import hashlib
            contract_sha = "sha256:" + hashlib.sha256(open(CONTRACT_PATH, "rb").read()).hexdigest()
        return {"api_version": API_VERSION, "service": "osiris-ide-api", "contract_sha256": contract_sha,
                "evidence_labels": ["IMPLEMENTED", "TESTED", "SIMULATED", "MEASURED", "REPRODUCED", "HYPOTHESIS",
                                    "REFUTED"],
                "github_writes_via_api": False}

    def workspace(self) -> Dict[str, Any]:
        from osiris_cli.github_gateway import GatewayError
        try:
            gw = self.gateway
            github = gw.status()
            repos = self._cached("ecosystem", 60.0, lambda: gw.ecosystem()["repositories"]) \
                if github.get("identity_matches") else []
        except GatewayError as e:
            github, repos = {"authenticated": False, "login": None, "identity_matches": False, "error": e.kind,
                             "reason": e.message}, []
        return {"github": github, "repositories": repos,
                "local": [local_repo_status(p) for p in self.workspace_dirs]}

    def examples(self) -> Dict[str, Any]:
        out = []
        if os.path.isdir(self.examples_dir):
            for name in sorted(os.listdir(self.examples_dir)):
                if name.endswith(".dna"):
                    with open(os.path.join(self.examples_dir, name), encoding="utf-8") as fh:
                        out.append({"name": name, "source": fh.read()})
        return {"examples": out}

    def compile(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli.vertical_slice import SliceInputError, compile_source
        src = body.get("source")
        try:
            res = compile_source(src)
        except SliceInputError as e:
            raise ApiError(400, "INVALID_INPUT", str(e))
        return {k: v for k, v in res.items() if not k.startswith("_")}

    def run_slice(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli.vertical_slice import SliceInputError, run_slice
        runner = self._slice_runner or run_slice
        try:
            return runner(body.get("source"), shots=body.get("shots", 2000), seed=body.get("seed", 1234),
                          receipts_path=self.slice_receipts)
        except SliceInputError as e:
            raise ApiError(400, "INVALID_INPUT", str(e))

    def organism(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from organism_sim.cli import load_spec
        from organism_sim.noise import Environment
        from organism_sim.organism import Organism
        ticks, seed, burst = body.get("ticks", 200), body.get("seed", 0), body.get("burst_prob", 0.05)
        if isinstance(ticks, bool) or not isinstance(ticks, int) or not 1 <= ticks <= 5000:
            raise ApiError(400, "INVALID_INPUT", "ticks must be an integer in [1, 5000]")
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**31:
            raise ApiError(400, "INVALID_INPUT", "seed must be an integer in [0, 2^31)")
        if isinstance(burst, bool) or not isinstance(burst, (int, float)) or not 0.0 <= burst <= 1.0:
            raise ApiError(400, "INVALID_INPUT", "burst_prob must be a number in [0, 1]")
        spec = load_spec(None)
        env = Environment(n_genes=len(spec.genome), seed=seed, noise_floor=spec.triggers.noise_floor,
                          burst_prob=float(burst))
        org = Organism(spec, env=env, seed=seed)
        series = []
        for _ in range(ticks):
            rec = org.step()
            st = rec.state if isinstance(rec.state, dict) else vars(rec.state)
            series.append({"tick": rec.tick, "coherence": st.get("coherence"), "noise_rate": st.get("noise_rate"),
                           "entropy_bits": st.get("entropy_bits"), "events": list(rec.events or [])[:4]})
        summary = org.summary().to_dict()
        return {"evidence_class": "SIMULATED", "engine": "organism_sim.Organism (spec ALPHA)", "ticks": ticks,
                "seed": seed, "burst_prob": float(burst), "summary": summary, "series": series}

    def receipts(self) -> Dict[str, Any]:
        from osiris_cli.trio_authz import Receipts
        rows = []
        valid = True
        if os.path.isfile(self.slice_receipts):
            valid = Receipts.verify(self.slice_receipts)
            with open(self.slice_receipts, encoding="utf-8") as fh:
                rows = [json.loads(ln) for ln in fh if ln.strip()]
        try:
            gh = self.gateway.receipts()
        except Exception as e:  # receipts must still render if GitHub is unavailable
            gh = {"path": None, "chain_valid": None, "count": 0, "rows": [], "error": str(e)}
        return {"slice": {"path": self.slice_receipts, "chain_valid": valid, "count": len(rows), "rows": rows[-50:]},
                "github": gh}

    def propose(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_governance.canonical import strict_parse_json
        from osiris_governance.github_policy import WRITE_CAPABILITIES

        from osiris_cli.github_gateway import OPERATIONS, GatewayError
        op, repo, args = body.get("op"), body.get("repo"), body.get("args") or {}
        if not isinstance(args, dict):
            raise ApiError(400, "INVALID_INPUT", "args must be an object")
        try:
            gw = self.gateway
            proposal = gw.propose(op, repo, **args)
            decision = gw.decide(proposal)
            out = {"proposal": strict_parse_json(proposal), "decision": decision.to_dict(),
                   "is_write": OPERATIONS[op]["cap"] in WRITE_CAPABILITIES}
            if out["is_write"]:
                res = gw.execute(proposal, dry_run=True)
                out["dry_run"] = {k: res[k] for k in ("status", "plan", "reasons") if k in res}
                out["execution"] = ("not available through the API: run osiris_cli.github_gateway at a terminal "
                                    "with the owner's SYS-021 grant")
            return out
        except GatewayError as e:
            raise ApiError(400 if e.kind in ("INVALID_ARGUMENT", "OPERATION_NOT_ALLOWLISTED") else 502, e.kind, e.message)

    def claims(self) -> Dict[str, Any]:
        from osiris_cli import claims
        return {"source": "osiris_cli.claims.REGISTER", "count": len(claims.REGISTER),
                "claims": [{"id": c.id, "statement": c.statement, "standing": c.standing(), "verdict": c.verdict,
                            "finding": c.finding[:600], "testable": c.testable[:300],
                            "evidence": [{"kind": k, "ref": r, "note": n} for k, r, n in c.evidence]}
                           for c in claims.REGISTER]}

    def agent_task(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """OSIRIS runs AURA, AIDEN and IRIS on one objective and records the decision. Nothing is executed.
        When ``project_id`` is provided, the resulting disposition and receipt hash are persisted to Supabase."""
        from osiris_cli.orchestration import council
        from osiris_cli.workspace_store import StoreError, WorkspaceStore
        project_id = body.get("project_id")
        task_id = body.get("task_id")
        store = None
        if project_id is not None:
            try:
                WorkspaceStore._uuid(project_id)
                if task_id is not None:
                    WorkspaceStore._uuid(task_id)
            except StoreError as e:
                raise self._store_api_error(e)
            store = self._get_store()
        allow_cloud = body.get("allow_cloud", False)
        elig: Optional[Mapping[str, Any]] = None
        if isinstance(allow_cloud, bool) and (self._agent_model_fn is None or self._eligibility_fn is not None):
            from osiris_cli.orchestration import model_router
            try:
                elig = (
                    self._eligibility_fn(allow_cloud)
                    if self._eligibility_fn is not None
                    else model_router.discover_eligibility_context(
                        cloud_allowed=allow_cloud, task_family="code"
                    )
                )
            except model_router.EligibilityContextError:
                elig = None
        with self._agent_lock:  # one task at a time: the receipt chain is appended in order
            try:
                result = council.run_task(body.get("objective"), body.get("context"),
                                          receipts_path=self.agent_receipts, model_fn=self._agent_model_fn,
                                          allow_cloud=allow_cloud, eligibility=elig)
            except council.CouncilError as e:
                raise ApiError(400, "INVALID_INPUT", str(e))
            except council.ReceiptError as e:
                raise ApiError(500, "RECEIPT_NOT_WRITTEN", str(e))
            if store is not None:
                try:
                    saved = store.record_disposition(project_id, result, task_id=task_id)
                except StoreError as e:
                    raise self._store_api_error(e)
                result = {**result, "saved_disposition": saved}
            return result

    # ── governed /code runs (read-only; written by python -m osiris_cli.code_task) ──
    @staticmethod
    def _home_label(path: Optional[str]) -> Optional[str]:
        if not path:
            return None
        home = os.path.expanduser("~")
        real = os.path.realpath(path)
        return "~" + real[len(home):] if real == home or real.startswith(home + os.sep) else os.path.basename(real)

    def _code_store(self):
        from osiris_cli.code_runs import RunStore
        if not os.path.isdir(self.code_runs_dir):
            return None
        return RunStore(self.code_runs_dir)

    def code_runs(self) -> Dict[str, Any]:
        """Newest-first list of code-task runs. Never includes file contents, diffs or command output."""
        from osiris_cli.code_runs import RunError
        store = self._code_store()
        if store is None:
            return {"available": True, "count": 0, "runs": [], "runs_dir": self._home_label(self.code_runs_dir)}
        rows = []
        for name in os.listdir(store.dir):
            if not name.endswith(".json"):
                continue
            try:
                run = store.load(name[:-5])
            except (RunError, ValueError, OSError):
                continue
            v = run.get("verification") or {}
            hist = run.get("history") or []
            rows.append({
                "run_id": run["run_id"], "state": run["state"],
                "created_at": run.get("created_at"), "updated_at": hist[-1]["ts"] if hist else run.get("created_at"),
                "root": self._home_label(run.get("root")),
                "task_excerpt": (run.get("task") or "")[:200],
                "model": (run.get("model") or {}).get("resolved"),
                "critic": (run.get("critic") or {}).get("verdict"),
                "firewall": (run.get("firewall") or {}).get("verdict"),
                "verification": v.get("decision"), "exit_code": v.get("exit_code"),
                "files_changed": [a["path"] for a in run.get("applied", []) if a.get("decision") == "GRANTED"],
                "last_reason": hist[-1].get("reason", "")[:300] if hist else "",
                # run_id is random and updated_at has 1 s resolution; file mtime
                # (rewritten atomically on every state change) breaks same-second ties.
                "_mtime": os.path.getmtime(os.path.join(store.dir, name)),
            })
        rows.sort(key=lambda r: (r["updated_at"] or "", r["_mtime"], r["run_id"]), reverse=True)
        for r in rows:
            r.pop("_mtime", None)
        return {"available": True, "count": len(rows), "runs": rows[:200],
                "runs_dir": self._home_label(self.code_runs_dir)}

    def _receipts_allowed(self, path: Optional[str]) -> bool:
        if not path:
            return False
        real = os.path.realpath(path)
        allowed = {os.path.realpath(self.code_receipts)}
        osiris_home = os.path.realpath(os.path.join(os.path.expanduser("~"), ".osiris"))
        return real in allowed or real.startswith(osiris_home + os.sep)

    def code_run(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """One run: lifecycle, critic, diffs (capped), verification and its receipts with a chain check."""
        from osiris_cli.code_runs import RunError
        from osiris_cli.code_task import summarize
        from osiris_cli.trio_authz import Receipts
        run_id = body.get("run_id")
        if not isinstance(run_id, str) or not re.fullmatch(r"code-[0-9a-f]{12}", run_id):
            raise ApiError(400, "BAD_RUN_ID", "run_id must look like code-<12 hex>")
        store = self._code_store()
        if store is None:
            raise ApiError(404, "NO_RUN", f"no run {run_id}")
        try:
            run = store.load(run_id)
        except RunError:
            raise ApiError(404, "NO_RUN", f"no run {run_id}")
        s = summarize(run)
        s["root"] = self._home_label(run.get("root"))
        if isinstance(s.get("task_run"), dict) and isinstance(s["task_run"].get("ledger"), str):
            s["task_run"] = dict(s["task_run"], ledger=self._home_label(s["task_run"]["ledger"]))
        s.pop("source", None)
        s["source"] = {k: (run.get("source") or {}).get(k) for k in ("git_head", "git_dirty")}
        budget = 20_000
        diffs = []
        for p in run.get("proposals") or []:
            d = p.get("diff") or ""
            diffs.append({"path": p["rel_path"], "diff": d[:budget], "truncated": len(d) > budget,
                          "before_sha256": p.get("before_sha256"), "after_sha256": p.get("after_sha256")})
            budget = max(0, budget - len(d))
        s["diffs"] = diffs
        for section in ("verification", "baseline"):  # baseline: the fail-before run
            if isinstance(s.get(section), dict):
                home = os.path.expanduser("~")
                v = {k: x for k, x in s[section].items() if k != "argv"}
                for k in ("command", "output_tail"):
                    if isinstance(v.get(k), str):
                        v[k] = v[k].replace(home + os.sep, "~" + os.sep)
                s[section] = v
        rpath = run.get("receipts_path")
        receipts: Dict[str, Any] = {"available": False, "chain_valid": None, "rows": []}
        if self._receipts_allowed(rpath) and os.path.isfile(rpath):
            rows = []
            with open(rpath, encoding="utf-8") as fh:
                for ln in fh:
                    if not ln.strip():
                        continue
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    if (r.get("payload") or {}).get("run_id") == run_id:
                        rows.append({k: r.get(k) for k in ("kind", "hash", "prev", "ts")})
            receipts = {"available": True, "chain_valid": Receipts.verify(rpath), "rows": rows,
                        "path": self._home_label(rpath)}
        elif rpath:
            receipts["reason"] = "receipt file is outside the configured locations"
        s["receipts"] = receipts
        from osiris_cli.code_runs import TERMINAL
        s["resumable"] = run["state"] not in TERMINAL
        s["approval"] = self._approval_view(run)
        return s

    @classmethod
    def _approval_view(cls, run: Dict[str, Any]) -> Dict[str, Any]:
        """What the browser must show and echo back to approve this run's staged writes."""
        from osiris_cli.code_task import pending_approval
        from osiris_cli.pqc_enclave import GrantVerificationError
        try:
            pending = pending_approval(run)
        except (GrantVerificationError, KeyError, TypeError, ValueError) as e:
            return {"required": False, "payload_sha256": None, "files": [], "accept": None,
                    "reason": f"staged proposals are not approvable: {type(e).__name__}"}
        if pending is None:
            return {"required": False, "payload_sha256": None, "files": [], "accept": None}
        home = os.path.expanduser("~")
        accept = pending["accept"]
        if isinstance(accept, str):
            accept = accept.replace(home + os.sep, "~" + os.sep)
        return {"required": True, "payload_sha256": pending["payload_sha256"], "files": pending["files"],
                "accept": accept}

    def _code_resume(self, body: Dict[str, Any], approve: bool) -> Dict[str, Any]:
        from osiris_cli import code_task
        from osiris_cli.code_runs import RunError
        from osiris_cli.pqc_enclave import GrantVerificationError, KeySetupRequired
        run_id = body.get("run_id")
        if not isinstance(run_id, str) or not re.fullmatch(r"code-[0-9a-f]{12}", run_id):
            raise ApiError(400, "BAD_RUN_ID", "run_id must look like code-<12 hex>")
        digest = None
        if approve:
            digest = body.get("payload_sha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ApiError(400, "BAD_DIGEST", "payload_sha256 must be the 64-hex digest from POST /api/v1/code/run")
        store = self._code_store()
        if store is None:
            raise ApiError(404, "NO_RUN", f"no run {run_id}")
        try:
            store.load(run_id)
        except RunError:
            raise ApiError(404, "NO_RUN", f"no run {run_id}")
        home = os.path.expanduser("~")
        try:
            code_task.resume_from_channel(run_id, store=store, channel="ide-api", approve_payload_sha256=digest)
        except code_task.ApprovalRequired as e:
            raise ApiError(409, "APPROVAL_REQUIRED", f"{e}; review it and use POST /api/v1/code/run/approve")
        except code_task.ApprovalMismatch as e:
            raise ApiError(409, "APPROVAL_DIGEST_MISMATCH", str(e))
        except code_task.NothingToApprove as e:
            raise ApiError(409, "NOTHING_TO_APPROVE", str(e))
        except KeySetupRequired as e:
            raise ApiError(409, "SIGNING_KEY_REQUIRED", str(e).replace(home + os.sep, "~" + os.sep))
        except GrantVerificationError as e:
            raise ApiError(409, "PROPOSALS_NOT_APPROVABLE", str(e))
        except RunError as e:
            raise ApiError(409, "RUN_NOT_RESUMABLE", str(e))
        return self.code_run({"run_id": run_id})

    def code_run_resume(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Continue a run from its last committed state, as ``code_task --resume`` does, but never answer
        a pending write approval: that is ``code_run_approve``."""
        return self._code_resume(body, approve=False)

    def code_run_approve(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Approve the run's staged writes and continue it. The operator's local key signs the same grant
        the terminal prompt would, bound to the payload digest the browser echoes back."""
        return self._code_resume(body, approve=True)

    def agent_tasks(self) -> Dict[str, Any]:
        from osiris_cli.orchestration import council
        return council.task_receipts(self.agent_receipts)

    def store_status(self) -> Dict[str, Any]:
        from osiris_cli.workspace_store import PROJECT_REF, StoreError, store_status
        if self._store_factory is not None:
            try:
                self._store_factory()
                return {"configured": True, "project_ref": PROJECT_REF, "reason": None}
            except StoreError as e:
                return {"configured": False, "project_ref": PROJECT_REF, "reason": e.code}
        return store_status()

    def store_projects(self) -> Dict[str, Any]:
        from osiris_cli.workspace_store import StoreError
        try:
            return {"projects": self._get_store().projects()}
        except StoreError as e:
            raise self._store_api_error(e)

    def store_create_project(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli.workspace_store import StoreError
        try:
            return {"project": self._get_store().create_project(body.get("name"), body.get("description", ""))}
        except StoreError as e:
            raise self._store_api_error(e)

    def store_project_detail(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli.workspace_store import StoreError
        try:
            return {"project": self._get_store().project(body.get("project_id"))}
        except StoreError as e:
            raise self._store_api_error(e)

    def store_tasks(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli.workspace_store import StoreError
        store = self._get_store()
        try:
            if body.get("task_id") is not None:
                return {"task": store.update_task(body.get("task_id"), status=body.get("status"), title=body.get("title"))}
            return {"task": store.create_task(body.get("project_id"), body.get("title"), status=body.get("status", "todo"))}
        except StoreError as e:
            raise self._store_api_error(e)

    # ── DNA-Lang editor (API 1.3.0): compiler identity, sign-in, a user's project files, bound runs ──
    def dnalang_info(self) -> Dict[str, Any]:
        """What this service can actually do for the editor. Versions come from the imported packages."""
        from osiris_cli import vertical_slice as vs
        from osiris_cli.editor_store import MAX_FILE_BYTES
        return {"compiler": {"name": "dnalang", "version": vs._versions()["dnalang"]},
                "versions": vs._versions(),
                "operations": {"parse": True, "check": True, "compile": True, "simulate": True,
                               "evolve": False, "hardware": False},
                "simulator": {"backend": "qiskit_aer.AerSimulator (noiseless, optimization_level=0)", "label": "SIMULATED",
                              "limits": {"qubits": vs.MAX_QUBITS, "operations": vs.MAX_OPS, "depth": vs.MAX_DEPTH,
                                         "shots": vs.MAX_SHOTS, "source_bytes": vs.MAX_SOURCE_BYTES}},
                "hardware": {"available": False,
                             "reason": "this API has no route that submits to a quantum processor"},
                "queue": {"supported": False, "cancel_supported": False,
                          "reason": "a run is one synchronous request; nothing is queued and nothing can be cancelled"},
                "files": {**(self._editor_status()), "max_file_bytes": MAX_FILE_BYTES}}

    def _editor_status(self) -> Dict[str, Any]:
        from osiris_cli.editor_store import target_status
        from osiris_cli.workspace_store import StoreError
        if self._editor_store_factory is not None:
            try:
                return {"configured": True, "target": self._editor_store_factory().target, "reason": None}
            except StoreError as e:
                return {"configured": False, "target": None, "reason": e.code}
        return target_status()

    def _editor(self):
        from osiris_cli.editor_store import EditorStore
        from osiris_cli.workspace_store import StoreError
        try:
            return self._editor_store_factory() if self._editor_store_factory is not None else EditorStore()
        except StoreError as e:
            raise self._editor_error(e)

    @staticmethod
    def _editor_error(e: Any) -> ApiError:
        status = {"INVALID_INPUT": 400, "CODE_REJECTED": 400, "UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
                  "PATH_EXISTS": 409, "CONFLICT": 409, "TOO_LARGE": 413, "RATE_LIMITED": 429,
                  "NOT_CONFIGURED": 503, "BAD_CONFIG": 503, "WRONG_PROJECT": 503, "UNAVAILABLE": 503}.get(e.code, 502)
        return ApiError(status, f"EDITOR_{e.code}", str(e))

    def _editor_call(self, fn: Callable[[Any], Dict[str, Any]]) -> Dict[str, Any]:
        from osiris_cli.workspace_store import StoreError
        store = self._editor()
        try:
            return fn(store)
        except StoreError as e:
            raise self._editor_error(e)

    def auth_request_code(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: s.request_code(body.get("email")))

    def auth_verify(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: {"session": s.verify_code(body.get("email"), body.get("code"))})

    def auth_refresh(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: {"session": s.refresh(body.get("refresh_token"))})

    def auth_user(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: {"user": s.user(body.get("user_token")), "target": s.target})

    def auth_signout(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: s.sign_out(body.get("user_token")))

    def files_projects(self, body: Dict[str, Any]) -> Dict[str, Any]:
        tok = body.get("user_token")
        if body.get("name") is not None:
            return self._editor_call(lambda s: {"project": s.create_project(tok, body.get("name"))})
        return self._editor_call(lambda s: {"projects": s.projects(tok)})

    def files_list(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: {"files": s.files(body.get("user_token"), body.get("project_id"))})

    def files_open(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: {"file": s.file(body.get("user_token"), body.get("file_id"))})

    def files_create(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: {"file": s.create_file(body.get("user_token"), body.get("project_id"),
                                                                  body.get("path"), body.get("content", ""))})

    def files_save(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: s.save_file(body.get("user_token"), body.get("file_id"),
                                                       body.get("base_revision"), body.get("content")))

    def files_rename(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: s.rename_file(body.get("user_token"), body.get("file_id"),
                                                         body.get("base_revision"), body.get("path")))

    def files_delete(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._editor_call(lambda s: s.delete_file(body.get("user_token"), body.get("file_id")))

    def files_run(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Simulate one stored revision of a file the caller can read. The source is read from the store
        with the caller's token, never taken from the request, so the result is bound to that revision."""
        from osiris_cli.vertical_slice import SliceInputError, run_slice
        revision = body.get("revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise ApiError(400, "INVALID_INPUT", "revision must be a positive integer")
        row = self._editor_call(lambda s: s.file(body.get("user_token"), body.get("file_id")))
        if row["revision"] != revision:
            return {"status": "REVISION_MISMATCH", "requested_revision": revision,
                    "current": {"revision": row["revision"], "content_sha256": row["content_sha256"]},
                    "executed": False}
        binding = {"project_id": row["project_id"], "file_id": row["id"], "path": row["path"],
                   "revision": row["revision"], "content_sha256": "sha256:" + row["content_sha256"]}
        runner = self._slice_runner or run_slice
        try:
            result = runner(row["content"], shots=body.get("shots", 2000), seed=body.get("seed", 1234),
                            receipts_path=self.slice_receipts, binding=binding)
        except SliceInputError as e:
            raise ApiError(400, "INVALID_INPUT", str(e))
        return {**result, "executed": result.get("status") in ("COMPLETED", "FAILED")}

    def notebook_run(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Simulate one DNA-Lang cell of one stored notebook revision (API 1.4.0). As with files_run, the
        notebook is read from the store with the caller's token; no source text is taken from the request.
        The receipt's binding names the notebook file, its revision and digest, the cell id and the
        digest of that cell's source."""
        from osiris_cli import notebook_format as nbf
        from osiris_cli.vertical_slice import SliceInputError, run_slice
        revision, cell_id = body.get("revision"), body.get("cell_id")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise ApiError(400, "INVALID_INPUT", "revision must be a positive integer")
        if not isinstance(cell_id, str) or not cell_id:
            raise ApiError(400, "INVALID_INPUT", "cell_id is required")
        row = self._editor_call(lambda s: s.file(body.get("user_token"), body.get("file_id")))
        if row["revision"] != revision:
            return {"status": "REVISION_MISMATCH", "requested_revision": revision,
                    "current": {"revision": row["revision"], "content_sha256": row["content_sha256"]},
                    "executed": False}
        try:
            nb = nbf.parse(row["content"])
        except nbf.NotebookFormatError as e:
            raise ApiError(400, "NOTEBOOK_INVALID", str(e))
        try:
            c = nbf.cell(nb, cell_id)
        except KeyError:
            raise ApiError(404, "NOTEBOOK_CELL_NOT_FOUND", f"revision {revision} has no cell {cell_id!r}")
        if c["type"] not in nbf.EXECUTABLE:
            raise ApiError(400, "NOTEBOOK_CELL_NOT_EXECUTABLE", f"cell {cell_id!r} is {c['type']}; only DNA-Lang cells run")
        binding = {"project_id": row["project_id"], "file_id": row["id"], "path": row["path"],
                   "revision": row["revision"], "content_sha256": "sha256:" + row["content_sha256"],
                   "notebook_format": f"{nbf.FORMAT}/{nbf.VERSION}", "cell_id": c["id"],
                   "cell_source_sha256": nbf.source_sha256(c["source"])}
        runner = self._slice_runner or run_slice
        try:
            result = runner(c["source"], shots=body.get("shots", 2000), seed=body.get("seed", 1234),
                            receipts_path=self.slice_receipts, binding=binding)
        except SliceInputError as e:
            raise ApiError(400, "INVALID_INPUT", str(e))
        return {**result, "executed": result.get("status") in ("COMPLETED", "FAILED")}

    def files_runs(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Receipted runs of one file, read from the local receipt chain. The caller must be able to read the file."""
        from osiris_cli.trio_authz import Receipts
        row = self._editor_call(lambda s: s.file(body.get("user_token"), body.get("file_id")))
        runs, valid = [], None
        if os.path.isfile(self.slice_receipts):
            valid = Receipts.verify(self.slice_receipts)
            with open(self.slice_receipts, encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    r = json.loads(line)
                    p = r.get("payload") or {}
                    if (p.get("source_binding") or {}).get("file_id") == row["id"]:
                        runs.append({"run_id": p.get("run_id"), "kind": r.get("kind"), "ts": r.get("ts"),
                                     "receipt_hash": r.get("hash"), "source_binding": p.get("source_binding"),
                                     "source_sha256": p.get("source_sha256"), "circuit_sha256": p.get("circuit_sha256"),
                                     "shots": p.get("shots"), "seed": p.get("seed"), "counts": p.get("counts"),
                                     "evidence_class": p.get("evidence_class"), "versions": p.get("versions"),
                                     "failed_stage": p.get("failed_stage")})
        return {"file_id": row["id"], "chain_valid": valid, "runs": runs[-50:]}

    def assist(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli import editor_assist
        try:
            from osiris_cli.vertical_slice import compile_source
            elig = self._eligibility_fn(body.get("allow_cloud") is True) if self._eligibility_fn is not None else None
            return editor_assist.assist(body, route_fn=self._assist_route_fn,
                                        compile_fn=lambda src: on_qiskit_thread(lambda: compile_source(src)),
                                        eligibility=elig)
        except editor_assist.AssistError as e:
            raise ApiError(400, "INVALID_INPUT", str(e))

    def experiments(self) -> Dict[str, Any]:
        rows = self.receipts()["slice"]
        runs = [{"run_id": r["payload"].get("run_id"), "kind": r["kind"], "ts": r["ts"], "hash": r["hash"],
                 "circuit_sha256": r["payload"].get("circuit_sha256"), "shots": r["payload"].get("shots"),
                 "evidence_class": r["payload"].get("evidence_class"),
                 "claim_category": r["payload"].get("claim_category"), "tvd": r["payload"].get("tvd"),
                 "failed_stage": r["payload"].get("failed_stage")} for r in rows["rows"]]
        return {"chain_valid": rows["chain_valid"], "runs": runs}

    # ── Phase C: DAG task graph & server-owned state machine (API 1.7.0) ──
    @property
    def task_engine(self):
        with self._lock:
            if self._task_engine is None:
                from osiris_cli.task_graph import TaskGraphEngine
                self._task_engine = TaskGraphEngine(
                    graphs_dir=self.task_graphs_dir,
                    receipts_path=self.task_receipts,
                    exec_journal_path=self.exec_journal,
                    artifacts_dir=self.task_artifacts_dir,
                    default_workdir=self.task_workdir,
                    slice_runner=self._slice_runner,
                    require_leases=True,
                )
            return self._task_engine

    @property
    def lease_store(self):
        with self._lock:
            if self._lease_store is None:
                from osiris_cli.orchestration.lease_runtime import LeaseStore
                self._lease_store = LeaseStore(self.lease_state_root)
            return self._lease_store

    def _task_call(self, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        from osiris_cli.orchestration.lease_contract import LeaseError
        from osiris_cli.task_graph import TaskGraphError
        try:
            return fn()
        except TaskGraphError as e:
            raise ApiError(e.status, e.code, e.message)
        except LeaseError as e:
            raise ApiError(409, f"FENCING_{e.code}", e.message)

    def tasks_graphs(self) -> Dict[str, Any]:
        return self._task_call(lambda: self.task_engine.list_graphs())

    def tasks_graph_create(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._task_call(
            lambda: self.task_engine.create_graph(
                objective=body.get("objective", ""),
                nodes=body.get("nodes") or [],
                workdir=body.get("workdir"),
                origin=str(body.get("origin") or "model"),
                max_nodes=body.get("max_nodes", 20),
                token_budget=body.get("token_budget", 16384),
                walltime_ms=body.get("walltime_ms", 300_000),
                client_request_id=body.get("client_request_id"),
            )
        )

    def tasks_graph_get(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._task_call(lambda: self.task_engine.get_graph(body.get("graph_id", "")))

    def tasks_node_approve(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._task_call(
            lambda: self.task_engine.approve_node(
                body.get("graph_id", ""),
                body.get("node_id", ""),
                action_digest=body.get("action_digest", ""),
                actor_origin=str(body.get("actor_origin") or "human"),
                session_id=body.get("session_id"),
                client_request_id=body.get("client_request_id"),
            )
        )

    def tasks_node_execute(self, body: Dict[str, Any]) -> Dict[str, Any]:
        import hashlib

        def _run_fenced() -> Dict[str, Any]:
            graph_id = body.get("graph_id", "")
            node_id = body.get("node_id", "")
            client_request_id = body.get("client_request_id")
            graph = self.task_engine.load_graph(graph_id)
            node = self.task_engine._find_node(graph, node_id)
            if (
                client_request_id and client_request_id in (graph.get("processed_requests") or {})
            ) or node.get("state") != "AUTHORIZED":
                return self.task_engine.execute_node(
                    graph_id, node_id, client_request_id=client_request_id
                )

            rev = _git(graph["workdir"], "rev-parse", "HEAD")
            source_rev = rev if re.fullmatch(r"[0-9a-f]{40}", rev or "") else "UNKNOWN"
            pol_sha = str(node.get("policy_sha256") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", pol_sha):
                pol_sha = "0" * 64
            grant_id = str((node.get("grant") or {}).get("grant_id") or "ALLOW")
            grant_digest = hashlib.sha256(grant_id.encode("utf-8")).hexdigest()
            intent_digest = str(node.get("action_digest") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", intent_digest):
                intent_digest = hashlib.sha256(intent_digest.encode("utf-8")).hexdigest()
            ttl_s = max(60, int((graph.get("budgets") or {}).get("walltime_ms", 300_000)) // 1000)
            substrate = "termux" if os.environ.get("TERMUX_VERSION") else "wsl2"
            acquired = self.lease_store.acquire(
                task_id=f"{graph_id}:{node_id}",
                worker_id=f"ide-api-{os.getpid()}-{secrets.token_hex(4)}",
                agent_id="osiris-ide-api",
                node="beta",
                substrate=substrate,
                source_revision=source_rev,
                policy_sha256=pol_sha,
                grant_digest=grant_digest,
                intent_digest=intent_digest,
                worktree=os.path.realpath(graph["workdir"]),
                ttl_s=ttl_s,
            )["record"]
            res = self.task_engine.execute_node(
                graph_id,
                node_id,
                client_request_id=client_request_id,
                lease_store=self.lease_store,
                lease_id=acquired["lease_id"],
                fencing_token=acquired["fencing_token"],
            )
            final_state = (res.get("node") or {}).get("state")
            if final_state in ("VERIFIED", "FAILED"):
                outcome = "VERIFIED" if final_state == "VERIFIED" else "FAILED"
                ev_sha = str(
                    (res.get("node") or {}).get("artifact_sha256")
                    or ((res.get("node") or {}).get("receipt_hashes") or ["0" * 64])[-1]
                )
                if not re.fullmatch(r"[0-9a-f]{64}", ev_sha):
                    ev_sha = hashlib.sha256(ev_sha.encode("utf-8")).hexdigest()
                with contextlib.suppress(Exception):
                    self.lease_store.complete(
                        acquired["lease_id"],
                        fencing_token=acquired["fencing_token"],
                        outcome=outcome,
                        evidence_sha256=ev_sha,
                    )
            return res

        return self._task_call(_run_fenced)

    def tasks_node_cancel(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._task_call(
            lambda: self.task_engine.cancel_node(
                body.get("graph_id", ""),
                body.get("node_id"),
                session_id=body.get("session_id"),
                reason=str(body.get("reason") or "cancelled by operator"),
                client_request_id=body.get("client_request_id"),
            )
        )

    def tasks_events(self) -> Dict[str, Any]:
        return self._task_call(lambda: self.task_engine.events())

    # ── API 1.8.0: multi-provider model discovery, policy routing, read-only Zenodo ──
    def models(self) -> Dict[str, Any]:
        from osiris_cli.providers import policy_router as pr
        disc = pr.discover()
        return {"providers": [{"provider": n, **i} for n, i in sorted(disc.providers.items())],
                "models": [{"provider": m.provider, "model": m.model_id, "family": m.family,
                            "placement": m.placement, "chat": m.chat} for m in disc.models]}

    def route_explain(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli.providers import policy_router as pr
        try:
            policy = pr.Policy(body.get("policy"))
        except ValueError:
            raise ApiError(400, "INVALID_INPUT", f"policy must be one of {[p.value for p in pr.Policy]}")
        privacy = body.get("privacy", "normal")
        if privacy not in ("normal", "restricted"):
            raise ApiError(400, "INVALID_INPUT", "privacy must be 'normal' or 'restricted'")
        return pr.route(policy, pr.discover(), task=str(body.get("task", "")), allow_cloud=bool(body.get("allow_cloud")),
                        privacy=privacy, requested_model=body.get("model"))

    def zenodo_search(self, body: Dict[str, Any]) -> Dict[str, Any]:
        from osiris_cli import zenodo_client
        query = body.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ApiError(400, "INVALID_INPUT", "query must be a non-empty string")
        try:
            hits = zenodo_client.search(query, int(body.get("size", 10)))
        except OSError as e:
            raise ApiError(502, "UPSTREAM_UNAVAILABLE", f"Zenodo unreachable: {type(e).__name__}")
        return {"read_only": True, "hits": hits}


ROUTES = {
    ("GET", "/api/v1/meta"): "meta",
    ("GET", "/api/v1/workspace"): "workspace",
    ("GET", "/api/v1/examples"): "examples",
    ("POST", "/api/v1/dnalang/compile"): "compile",
    ("POST", "/api/v1/slice/run"): "run_slice",
    ("POST", "/api/v1/organism/run"): "organism",
    ("GET", "/api/v1/governance/receipts"): "receipts",
    ("POST", "/api/v1/governance/github/propose"): "propose",
    ("GET", "/api/v1/research/claims"): "claims",
    ("GET", "/api/v1/research/experiments"): "experiments",
    ("POST", "/api/v1/agents/task"): "agent_task",
    ("GET", "/api/v1/agents/tasks"): "agent_tasks",
    ("GET", "/api/v1/code/runs"): "code_runs",
    ("POST", "/api/v1/code/run"): "code_run",
    ("POST", "/api/v1/code/run/resume"): "code_run_resume",
    ("POST", "/api/v1/code/run/approve"): "code_run_approve",
    ("GET", "/api/v1/store/status"): "store_status",
    ("GET", "/api/v1/store/projects"): "store_projects",
    ("POST", "/api/v1/store/projects"): "store_create_project",
    ("POST", "/api/v1/store/project"): "store_project_detail",
    ("POST", "/api/v1/store/tasks"): "store_tasks",
    ("GET", "/api/v1/dnalang/info"): "dnalang_info",
    ("POST", "/api/v1/auth/request-code"): "auth_request_code",
    ("POST", "/api/v1/auth/verify"): "auth_verify",
    ("POST", "/api/v1/auth/refresh"): "auth_refresh",
    ("POST", "/api/v1/auth/user"): "auth_user",
    ("POST", "/api/v1/auth/signout"): "auth_signout",
    ("POST", "/api/v1/files/projects"): "files_projects",
    ("POST", "/api/v1/files/list"): "files_list",
    ("POST", "/api/v1/files/open"): "files_open",
    ("POST", "/api/v1/files/create"): "files_create",
    ("POST", "/api/v1/files/save"): "files_save",
    ("POST", "/api/v1/files/delete"): "files_delete",
    ("POST", "/api/v1/files/rename"): "files_rename",
    ("POST", "/api/v1/files/run"): "files_run",
    ("POST", "/api/v1/files/runs"): "files_runs",
    ("POST", "/api/v1/notebook/run"): "notebook_run",
    ("POST", "/api/v1/assist"): "assist",
    ("GET", "/api/v1/tasks/graphs"): "tasks_graphs",
    ("POST", "/api/v1/tasks/graph"): "tasks_graph_create",
    ("POST", "/api/v1/tasks/graph/get"): "tasks_graph_get",
    ("POST", "/api/v1/tasks/node/approve"): "tasks_node_approve",
    ("POST", "/api/v1/tasks/node/run"): "tasks_node_execute",
    ("POST", "/api/v1/tasks/node/cancel"): "tasks_node_cancel",
    ("GET", "/api/v1/tasks/events"): "tasks_events",
    ("GET", "/api/v1/models"): "models",
    ("POST", "/api/v1/route/explain"): "route_explain",
    ("POST", "/api/v1/zenodo/search"): "zenodo_search",
}


# F-34: every route that reaches Qiskit/Aer runs on one long-lived thread with a bounded backlog
# (osiris_cli/qiskit_worker.py explains the crash and the policy).
# assist is not listed: only its compile step runs on the worker (Backend.assist), so a slow model
# cannot hold up simulations. dnalang_info is listed because it imports qiskit/qiskit_aer.
# Routes that change a run on disk: served only to a loopback peer, whatever address the server is bound to.
LOOPBACK_PEER_OPERATIONS = frozenset({"code_run_resume", "code_run_approve"})
QISKIT_OPERATIONS = frozenset({"compile", "run_slice", "organism", "files_run", "notebook_run", "dnalang_info"})
QISKIT_WORKER = None


_WORKER_LOCK = threading.Lock()


def qiskit_worker():
    global QISKIT_WORKER
    with _WORKER_LOCK:
        if QISKIT_WORKER is None:
            from osiris_cli.qiskit_worker import QiskitWorker
            QISKIT_WORKER = QiskitWorker()
        return QISKIT_WORKER


def on_qiskit_thread(call):
    """Run `call` on the shared Qiskit thread; an overfull backlog is a 503, never an unbounded wait."""
    from osiris_cli.qiskit_worker import Busy
    try:
        return qiskit_worker().submit(call)
    except Busy as e:
        raise ApiError(503, "SIMULATOR_BUSY", str(e))


def _is_loopback_peer(client_address: Any) -> bool:
    try:
        addr = ipaddress.ip_address(str(client_address[0]).split("%", 1)[0])
    except (ValueError, IndexError, TypeError):
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool((mapped or addr).is_loopback)


def make_handler(backend: Backend, token: str, console_dir: Optional[str], allowed_hosts: Tuple[str, ...]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "osiris-ide-api/" + API_VERSION
        sys_version = ""

        def log_message(self, fmt, *args):  # never log headers (they carry the token)
            sys.stderr.write("[ide-api] %s %s\n" % (self.command, self.path.split("?")[0]))

        def _send(self, status: int, payload: bytes, ctype: str, extra: Optional[Dict[str, str]] = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, status: int, obj: Any):
            self._send(status, json.dumps(obj, default=str).encode(), "application/json")

        def _error(self, e: ApiError):
            self._json(e.status, {"error": {"kind": e.kind, "message": e.message}, "api_version": API_VERSION})

        def _check_origin(self):
            host = (self.headers.get("Host") or "").lower()
            if host not in allowed_hosts:
                raise ApiError(421, "HOST_REJECTED", "Host header is not this loopback service")
            origin = self.headers.get("Origin")
            if origin is not None and urlparse(origin).netloc.lower() not in allowed_hosts:
                raise ApiError(403, "ORIGIN_REJECTED", "cross-origin requests are refused")

        def _dispatch(self, method: str):
            path = self.path.split("?", 1)[0]
            try:
                self._check_origin()
                if not path.startswith("/api/"):
                    if method != "GET":
                        raise ApiError(405, "METHOD_NOT_ALLOWED", "static files are GET only")
                    return self._static(path)
                provided_token = (
                    self.headers.get(TOKEN_HEADER)
                    or self.headers.get("X-Session-Token")
                    or (
                        self.headers.get("Authorization", "")[7:].strip()
                        if self.headers.get("Authorization", "").lower().startswith("bearer ")
                        else ""
                    )
                )
                if not hmac.compare_digest(provided_token.encode("utf-8"), token.encode("utf-8")):
                    raise ApiError(
                        401,
                        "TOKEN_REQUIRED",
                        f"missing or wrong {TOKEN_HEADER}, X-Session-Token, or Authorization Bearer credential",
                    )
                name = ROUTES.get((method, path))
                path_params: Dict[str, Any] = {}
                if name is None:
                    m_graph = re.fullmatch(r"/api/v1/tasks/graph/(graph-[0-9a-f]{12})", path)
                    m_approve = re.fullmatch(r"/api/v1/tasks/node/([A-Za-z0-9_.-]{1,64})/approve", path)
                    if method == "GET" and m_graph:
                        name = "tasks_graph_get"
                        path_params["graph_id"] = m_graph.group(1)
                    elif method == "POST" and m_approve:
                        name = "tasks_node_approve"
                        path_params["node_id"] = m_approve.group(1)
                if name is None:
                    raise ApiError(404 if not any(p == path for _, p in ROUTES) else 405, "NO_ROUTE",
                                   f"{method} {path} is not part of API v1")
                if name in LOOPBACK_PEER_OPERATIONS and not _is_loopback_peer(self.client_address):
                    raise ApiError(403, "LOOPBACK_ONLY", f"{path} is served only to this machine")
                body: Dict[str, Any] = {}
                if method == "POST":
                    if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
                        raise ApiError(415, "JSON_REQUIRED", "POST bodies must be application/json")
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > MAX_BODY:
                        raise ApiError(413, "BODY_TOO_LARGE", f"body exceeds {MAX_BODY} bytes")
                    try:
                        body = json.loads(self.rfile.read(n) or b"{}")
                    except json.JSONDecodeError:
                        raise ApiError(400, "BAD_JSON", "body is not valid JSON")
                    if not isinstance(body, dict):
                        raise ApiError(400, "BAD_JSON", "body must be a JSON object")
                if path_params:
                    body = {**body, **path_params}
                fn = getattr(backend, name)
                call = (lambda: fn(body)) if (method == "POST" or path_params) else fn
                result = on_qiskit_thread(call) if name in QISKIT_OPERATIONS else call()
                self._json(200, {"api_version": API_VERSION, **result})
            except ApiError as e:
                self._error(e)
            except Exception as e:  # never leak a traceback to the client
                sys.stderr.write(f"[ide-api] internal error on {path}: {type(e).__name__}: {e}\n")
                self._error(ApiError(500, "INTERNAL", f"{type(e).__name__}"))

        def _static(self, path: str):
            if not console_dir:
                return self._send(200, b"OSIRIS IDE API v1 is running. Start with --console-dir to serve the console.",
                                  "text/plain; charset=utf-8")
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            full = os.path.realpath(os.path.join(console_dir, rel))
            if not full.startswith(os.path.realpath(console_dir) + os.sep) or not os.path.isfile(full):
                raise ApiError(404, "NOT_FOUND", "no such file")
            ext = os.path.splitext(full)[1]
            if ext not in STATIC_TYPES:
                raise ApiError(404, "NOT_FOUND", "unsupported file type")
            # Static files are served without a token (the console loads before the operator pastes one),
            # so nothing secret is ever added to them.
            data = open(full, "rb").read()
            self._send(200, data, STATIC_TYPES[ext])

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._error(ApiError(405, "METHOD_NOT_ALLOWED", "not allowed"))

        do_DELETE = do_PATCH = do_PUT

    return Handler


def default_token_file() -> str:
    """``$OSIRIS_HOME/ide_session.token``; ``$OSIRIS_HOME`` falls back to ``~/.osiris`` (AGENTS.md section 3)."""
    home = (os.environ.get("OSIRIS_HOME") or "").strip()
    root = Path(home).expanduser() if home else Path.home() / ".osiris"
    return str(root.resolve() / "ide_session.token")


def _write_private_token(path: str, token: str) -> None:
    """Write the session token so only this user can read it, or raise PermissionError.

    This file is the only place the console's operator can get the token from, so it must stay private.
    Some filesystems accept the 0600 request and ignore it (Android shared storage, a Windows drive under
    WSL). The new file is therefore checked before the token is written into it. Native Windows has no
    mode bits to check, and it is not one of the AGENTS.md section 3 substrates.
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
    tmp = f"{path}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # O_EXCL: never reuse or follow a planted file
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            st = os.fstat(fh.fileno())
            if os.name == "posix" and (st.st_mode & 0o077 or st.st_uid != os.getuid()):
                raise PermissionError(
                    f"refusing to start: the session token file {path} would be readable by other users or apps "
                    f"(the filesystem reports mode {stat.S_IMODE(st.st_mode):04o}); "
                    f"point OSIRIS_HOME or --token-file at a private directory")
            fh.write(token)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def serve(backend: Backend, *, host: str = "127.0.0.1", port: int = 8765, console_dir: Optional[str] = None,
          token: Optional[str] = None, token_file: Optional[str] = None) -> Tuple[ThreadingHTTPServer, str]:
    """Create (not start) the server. Refuses any non-loopback bind address."""
    venv_bin = os.path.dirname(os.path.abspath(sys.executable))
    cur_path = os.environ.get("PATH", "")
    if venv_bin and venv_bin not in cur_path.split(os.pathsep):
        os.environ["PATH"] = f"{venv_bin}{os.pathsep}{cur_path}" if cur_path else venv_bin
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError(f"refusing to bind {host}: the OSIRIS IDE API is loopback-only")
    token = token or secrets.token_urlsafe(32)
    if token_file:
        _write_private_token(token_file, token)
    httpd = ThreadingHTTPServer((host, port), None)
    bound_port = httpd.server_address[1]
    hostpart = f"[{host}]" if ":" in host else host
    allowed = (f"{hostpart}:{bound_port}", f"localhost:{bound_port}")
    httpd.RequestHandlerClass = make_handler(backend, token, console_dir, allowed)
    return httpd, token


def default_backend(examples_dir: Optional[str] = None, workspace_dirs: Tuple[str, ...] = (),
                    slice_receipts: Optional[str] = None, github_receipts: Optional[str] = None,
                    agent_receipts: Optional[str] = None, code_runs_dir: Optional[str] = None,
                    code_receipts: Optional[str] = None) -> Backend:
    from osiris_cli.github_gateway import DEFAULT_RECEIPTS_PATH, GitHubGateway
    from osiris_cli.vertical_slice import DEFAULT_RECEIPTS_PATH as SLICE_DEFAULT
    if examples_dir is None:
        try:
            import dnalang
            examples_dir = os.path.join(os.path.dirname(os.path.dirname(dnalang.__file__)), "examples")
        except ImportError:
            examples_dir = ""
    return Backend(gateway_factory=lambda: GitHubGateway(receipts_path=github_receipts or DEFAULT_RECEIPTS_PATH),
                   slice_receipts=slice_receipts or SLICE_DEFAULT, examples_dir=examples_dir,
                   workspace_dirs=workspace_dirs, agent_receipts=agent_receipts,
                   code_runs_dir=code_runs_dir, code_receipts=code_receipts)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m osiris_cli.ide_api", description=__doc__.split("\n")[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--console-dir", default=os.environ.get("OSIRIS_CONSOLE_DIR"))
    ap.add_argument("--examples-dir")
    ap.add_argument("--workspace", action="append", default=[], help="local git checkout to report (repeatable)")
    ap.add_argument("--slice-receipts")
    ap.add_argument("--github-receipts")
    ap.add_argument("--agent-receipts", help="receipt chain for AURA/AIDEN/IRIS tasks (default: beside --slice-receipts)")
    ap.add_argument("--code-runs-dir", help="governed /code run records (default ~/.osiris/code/runs)")
    ap.add_argument("--code-receipts", help="receipt chain for /code runs (default ~/.osiris/code/receipts.jsonl)")
    ap.add_argument("--token-file", default=default_token_file(),
                    help="where the session token is written, readable by this user only "
                         "(default $OSIRIS_HOME/ide_session.token, $OSIRIS_HOME defaulting to ~/.osiris)")
    a = ap.parse_args(argv)
    if not a.token_file:
        ap.error("--token-file must name a file: it is the only place the console's session token can come from")
    backend = default_backend(a.examples_dir, tuple(a.workspace), a.slice_receipts, a.github_receipts,
                              a.agent_receipts, a.code_runs_dir, a.code_receipts)
    try:
        httpd, _ = serve(backend, host=a.host, port=a.port, console_dir=a.console_dir, token_file=a.token_file)
    except PermissionError as e:
        print(f"[ide-api] {e}", file=sys.stderr, flush=True)
        return 2
    print(f"OSIRIS IDE API v{API_VERSION} on http://{a.host}:{httpd.server_address[1]}/  "
          f"(paste the session token from {a.token_file} into the console)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if QISKIT_WORKER is not None:      # admitted runs finish and write their receipts
            QISKIT_WORKER.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
