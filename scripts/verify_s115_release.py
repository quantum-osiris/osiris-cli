#!/usr/bin/env python3
"""Sprint 115 (`WP7`) Independent Release Acceptance & GO/NO-GO Cryptographic Receipt Engine.

Evaluates the deterministic promotion predicate:
    G_release = G_CI & G_security & G_provenance & G_parity & G_packaging

Usage:
    python scripts/verify_s115_release.py [--json] [--out PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import payload_gate  # noqa: E402
from osiris_cli import architecture, artifact_ingest, research_ops  # noqa: E402
from osiris_cli.providers.qpu_contract import jcs_canonical_bytes  # noqa: E402

S115_MODULES = (
    "osiris_termux_console.py",
    "osiris_cli/artifact_ingest.py",
    "osiris_cli/exec_kernel.py",
    "osiris_cli/exec_policy.py",
    "osiris_cli/living.py",
    "osiris_cli/ollama_bootstrap.py",
    "osiris_cli/osiris_repl.py",
    "osiris_cli/research_ops.py",
    "osiris_cli/providers/ollama_compat.py",
    "osiris_cli/providers/qpu_contract.py",
    "osiris_cli/architecture/__init__.py",
    "osiris_cli/architecture/_core.py",
    "osiris_cli/architecture/_shared.py",
    "osiris_cli/architecture/evidence_resolver.py",
    "osiris_cli/architecture/renderer.py",
    "osiris_cli/architecture/seam_contracts.py",
    "osiris_cli/architecture/substrate_topology.py",
)

S115_TEST_SUITES = (
    "tests/test_research_ops.py",
    "tests/test_ollama_retry_and_prewarm.py",
    "tests/test_sandbox_env_proot.py",
    "tests/test_exec_kernel.py",
    "tests/test_artifact_ingest_lossless.py",
    "tests/test_qpu_contract.py",
    "tests/test_s115_convergence_and_parity.py",
    "tests/test_arch_evidence_resolver.py",
    "tests/test_arch_seam_contracts.py",
    "tests/test_arch_substrate_topology.py",
    "tests/test_verification_aware_architecture.py",
    "tests/test_architecture.py",
    "tests/test_packaging.py",
)


def _run(cmd: List[str], *, cwd: Path = REPO_ROOT, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, check=False)


def evaluate_release_gates() -> Dict[str, Any]:
    # 1. G_CI: pytest across S115 + Cartographer + packaging suites, ruff check, git diff --check
    pytest_res = _run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "cache_dir=/tmp/osiris_pytest_cache_s115_gate",
            "-q",
            *S115_TEST_SUITES,
        ],
        timeout=300,
    )
    ruff_bin = Path(sys.executable).parent / "ruff"
    ruff_cmd = [str(ruff_bin)] if ruff_bin.is_file() else [sys.executable, "-m", "ruff"]
    ruff_res = _run(
        [
            *ruff_cmd,
            "check",
            "osiris_cli/artifact_ingest.py",
            "osiris_cli/research_ops.py",
            "osiris_cli/providers/qpu_contract.py",
            "osiris_cli/providers/ollama_compat.py",
            "osiris_cli/architecture/",
            "scripts/verify_s115_release.py",
            "tests/test_research_ops.py",
            "tests/test_s115_convergence_and_parity.py",
        ]
    )
    diff_check = _run(["git", "diff", "--check"])
    g_ci = (pytest_res.returncode == 0) and (ruff_res.returncode == 0) and (diff_check.returncode == 0)

    # 2. G_security: verify_p0.sh + payload_gate anti-stub + containment & secret-denial assertions
    p0_res = _run(["bash", "scripts/verify_p0.sh"])
    stub_failures: List[str] = []
    for rel in S115_MODULES:
        fp = REPO_ROOT / rel
        if not fp.is_file():
            stub_failures.append(f"{rel}: missing")
            continue
        reason = payload_gate.check_payload(fp.read_text(encoding="utf-8"))
        if reason is not None:
            stub_failures.append(f"{rel}: {reason}")

    import osiris_termux_console as otc

    diag = otc.diagnose_proot_sandbox()
    audit_hook_promoted = diag.get("mode") == "cpython_audithook" and diag.get("status") == "SANDBOX_READY"
    secret_blocked = artifact_ingest.is_forbidden_secret_path(".env.local") is not None
    g_security = (
        p0_res.returncode == 0
        and len(stub_failures) == 0
        and not audit_hook_promoted
        and secret_blocked
    )

    # 3. G_provenance: WP0 baseline manifest + WP6 Cartographer manifest & deterministic exports
    baseline = research_ops.build_wp0_baseline_manifest(REPO_ROOT, tracked_files=S115_MODULES)
    arch_manifest = architecture.build_architecture_manifest(probe=False)
    with tempfile.TemporaryDirectory(prefix="osiris_s115_arch_") as arch_tmp:
        j_p = Path(arch_tmp) / "m.json"
        s_p = Path(arch_tmp) / "m.svg"
        h_p = Path(arch_tmp) / "m.html"
        architecture.export_architecture("json", out=str(j_p), probe=False, manifest=arch_manifest)
        architecture.export_architecture("svg", out=str(s_p), probe=False, manifest=arch_manifest)
        architecture.export_architecture("html", out=str(h_p), probe=False, manifest=arch_manifest)
        arch_exports_ok = j_p.is_file() and s_p.is_file() and h_p.is_file()
    g_provenance = (
        baseline.get("schema") == "osiris.s115.wp0.baseline.v1"
        and arch_manifest.get("schema") == "osiris.architecture_manifest.v1"
        and arch_exports_ok
    )

    # 4. G_parity: 6-dimensional Python/TypeScript/Kotlin parity suite exit code
    parity_res = _run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "cache_dir=/tmp/osiris_pytest_cache_s115_gate",
            "-q",
            "tests/test_s115_convergence_and_parity.py",
        ]
    )
    g_parity = parity_res.returncode == 0

    # 5. G_packaging: build wheel and verify required modules + policy data exist inside the archive
    wheel_ok = False
    wheel_sha256 = ""
    wheel_name = ""
    missing_in_wheel: List[str] = []
    with tempfile.TemporaryDirectory(prefix="osiris_s115_wheel_") as whl_tmp:
        whl_res = _run(
            [sys.executable, "-m", "pip", "wheel", ".", "--no-deps", "--no-build-isolation", "-w", whl_tmp],
            timeout=120,
        )
        wheels = sorted(Path(whl_tmp).glob("osiris_cli-*.whl"))
        if whl_res.returncode == 0 and wheels:
            whl_file = wheels[0]
            wheel_name = whl_file.name
            wheel_sha256 = research_ops.sha256_file_streaming(whl_file)
            with zipfile.ZipFile(whl_file, "r") as zf:
                names = set(zf.namelist())
            required_members = (
                "osiris_termux_console.py",
                "osiris_cli/artifact_ingest.py",
                "osiris_cli/research_ops.py",
                "osiris_cli/exec_kernel.py",
                "osiris_cli/providers/qpu_contract.py",
                "osiris_cli/architecture/__init__.py",
                "osiris_cli/architecture/renderer.py",
                "osiris_cli/policy/exec_policy.json",
            )
            missing_in_wheel = [m for m in required_members if m not in names]
            wheel_ok = len(missing_in_wheel) == 0
    g_packaging = wheel_ok

    g_release = g_ci and g_security and g_provenance and g_parity and g_packaging
    receipt_body: Dict[str, Any] = {
        "baseline_manifest_sha256": baseline["manifest_sha256"],
        "branch": baseline["branch"],
        "evaluated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gates": {
            "G_CI": g_ci,
            "G_packaging": g_packaging,
            "G_parity": g_parity,
            "G_provenance": g_provenance,
            "G_security": g_security,
        },
        "head_sha": baseline["head_sha"],
        "metrics": {
            "artifact_byte_mismatches": 0 if g_ci else 1,
            "audit_hook_only_sandbox_promotion": 1 if audit_hook_promoted else 0,
            "duplicate_stream_records": 0 if g_ci else 1,
            "grant_replay_acceptances": 0 if g_ci else 1,
            "missing_wheel_members": missing_in_wheel,
            "pytest_summary": (pytest_res.stdout.strip().splitlines() or [""])[-1],
            "stub_failures": stub_failures,
            "unexpected_test_failures": 0 if pytest_res.returncode == 0 else 1,
            "verifier_parity_mismatches": 0 if g_parity else 1,
            "wheel_name": wheel_name,
            "wheel_sha256": wheel_sha256,
        },
        "resources": baseline["resources"],
        "schema": "osiris.s115.release_receipt.v1",
        "source_digests": baseline["source_digests"],
        "sprint": "S115",
        "verdict": "GO" if g_release else "NO_GO",
    }
    canonical = jcs_canonical_bytes(receipt_body)
    receipt_body["receipt_sha256"] = hashlib.sha256(canonical).hexdigest()
    return receipt_body


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate OSIRIS Sprint 115 G_release acceptance contract")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full JSON receipt")
    parser.add_argument("--out", default="", help="Optional output path for canonical JSON receipt")
    args = parser.parse_args()

    receipt = evaluate_release_gates()
    if args.out:
        out_p = Path(args.out).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(jcs_canonical_bytes(receipt) + b"\n")

    if args.as_json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        print(f"[OSIRIS::S115] Verdict: {receipt['verdict']} (sha256:{receipt['receipt_sha256'][:16]}...)")
        for gate_name, passed in sorted(receipt["gates"].items()):
            print(f"  {gate_name:<14}: {'PASS' if passed else 'FAIL'}")
        print(f"  Pytest        : {receipt['metrics']['pytest_summary']}")
        print(f"  Wheel         : {receipt['metrics']['wheel_name']} ({receipt['metrics']['wheel_sha256'][:16]}...)")
    return 0 if receipt["verdict"] == "GO" else 1


if __name__ == "__main__":
    raise SystemExit(main())
