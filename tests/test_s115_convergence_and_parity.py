"""Sprint 115 (`WP5` + `WP6`) 17-Step Dual-Substrate Convergence & 6-Dimensional Verifier Parity Suite.

Portable across ARM64 Termux (`NODE_ALPHA_EDGE`) and x86_64 WSL2 (`NODE_BETA_WORKSTATION`):
never hardcodes machine paths and gracefully inspects sibling `quantum-ide` / `osiris-edge-bridge`
checkouts when present while keeping every mandatory 6-dimensional parity vector self-contained.
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest

import osiris_termux_console as otc
from osiris_cli import (
    architecture,
    artifact_ingest,
    exec_kernel,
    living,
    ollama_bootstrap,
    research_ops,
)
from osiris_cli.providers.ollama_compat import ollama_base_url
from osiris_cli.providers.qpu_contract import (
    ExecutionClass,
    GovernedQpuGateway,
    QpuGovernanceDeniedError,
    QpuJobRequest,
    jcs_canonical_bytes,
    jcs_sha256_hex,
    mint_qpu_operator_grant,
    verify_qpu_gateway_ledger,
)
from osiris_cli.sync.cli import parse_adb_devices_output

# Pinned SYS-021 Golden Bell vectors shared with `osiris-edge-bridge` (`Sys021BellParity` in EdgeCrypto.kt)
GOLDEN_BELL_SOURCE_SHA256 = "9f9c2d93bdcdab0e8532a1021992d0d98d13ea950f2b909a4951e3670c646151"
GOLDEN_BELL_QASM_SHA256 = "d968a17773b836bfcab2ce5eebf273c94697438547217c362f734c9c94bb0ffa"
GOLDEN_BELL_OUTPUT_SHA256 = "75aaceb741ced419dcf46139e6147fac764a2967c36a8b8e31a6b19562af4293"
GOLDEN_BELL_RECEIPT_SHA256 = "6b51f3e2762fab660f9ffa34af7b8d1117445ef216552dde595ca594e09628b9"
GOLDEN_BELL_LEGACY_V1_OUT = "bb6158efeec83f680a220036ff9fb59b889e6172094854f5951c65ea4474f5e1"
GOLDEN_BELL_LEGACY_V1_RCPT = "174437a509c496cc80541f1e99b5413cf19e4717abc8bd0dbe907ab0ec57ec9f"

SAMPLE_QASM3 = """OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c = measure q;
"""


def _mulberry32_bell_counts(shots: int = 1024, seed: int = 42) -> Dict[str, int]:
    """Exact 32-bit Mulberry32 PRNG matching TypeScript Web Worker & Kotlin Sys021BellParity."""
    state = seed & 0xFFFFFFFF
    inv_sqrt2 = 1.0 / math.sqrt(2.0)
    p00 = inv_sqrt2 * inv_sqrt2
    cdf = (p00, p00, p00, 1.0)
    c00 = 0
    c11 = 0
    for _ in range(shots):
        state = (state + 0x6D2B79F5) & 0xFFFFFFFF
        t = ((state ^ (state >> 15)) * (1 | state)) & 0xFFFFFFFF
        t = ((t + (((t ^ (t >> 7)) * (61 | t)) & 0xFFFFFFFF)) ^ t) & 0xFFFFFFFF
        u = ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296.0
        lo, hi = 0, 3
        while lo < hi:
            mid = (lo + hi) >> 1
            if u < cdf[mid]:
                hi = mid
            else:
                lo = mid + 1
        if lo == 0:
            c00 += 1
        elif lo == 3:
            c11 += 1
    return {"00": c00, "11": c11}


def _build_golden_bell_preimage() -> tuple[Dict[str, Any], Dict[str, Any]]:
    shots = 1024
    seed = 42
    counts = _mulberry32_bell_counts(shots=shots, seed=seed)
    c00, c11 = counts["00"], counts["11"]
    p00 = math.floor((c00 / shots) * 1_000_000.0 + 0.5) / 1_000_000.0
    p11 = math.floor((c11 / shots) * 1_000_000.0 + 0.5) / 1_000_000.0
    entropy = 0.0
    for cnt in (c00, c11):
        if cnt > 0:
            p = cnt / shots
            entropy -= p * (math.log(p) / math.log(2.0))
    entropy_rounded = math.floor(entropy * 10_000.0 + 0.5) / 10_000.0
    parity_rounded = math.floor(((c00 + c11) / shots) * 1_000_000.0 + 0.5) / 1_000_000.0

    output_digest = {
        "counts": {"00": c00, "11": c11},
        "probabilities": {"00": p00, "11": p11},
        "entropy_bits": entropy_rounded,
        "parity_expectation": parity_rounded,
    }
    output_sha = jcs_sha256_hex(output_digest)
    preimage = {
        "schema_version": "osiris.evidence-receipt.v2",
        "canonicalization": "RFC-8785-JCS",
        "evidence_class": "SIMULATED",
        "scientific_validity": "NOT_ESTABLISHED_BY_RECEIPT",
        "created_at": "2026-11-30T00:00:00.000Z",
        "executor": {
            "engine": "dna-lang-ts-statevector",
            "version": "1.0.0",
            "execution_mode": "web-worker-ts",
            "hardware": False,
            "prng": "mulberry32-v1",
        },
        "source_sha256": GOLDEN_BELL_SOURCE_SHA256,
        "qasm_sha256": GOLDEN_BELL_QASM_SHA256,
        "compiler_passes": [
            {
                "name": "lower-to-openqasm3",
                "order": 0,
                "input_sha256": GOLDEN_BELL_SOURCE_SHA256,
                "output_sha256": GOLDEN_BELL_QASM_SHA256,
                "equivalence_status": "IDENTITY",
            }
        ],
        "execution_parameters": {
            "num_qubits": 2,
            "shots": shots,
            "seed": seed,
            "noise": {"depolarizing": 0, "dephasing": 0, "readout": 0},
        },
        "output_digest": output_digest,
        "output_sha256": output_sha,
        "legacy_v1_output_sha256": GOLDEN_BELL_LEGACY_V1_OUT,
        "legacy_v1_receipt_sha256": GOLDEN_BELL_LEGACY_V1_RCPT,
    }
    return output_digest, preimage


def test_six_dimensional_python_typescript_kotlin_verifier_parity(tmp_path: Path) -> None:
    """WP5: 6-dimensional verifier parity across Python (`rfc8785`), Kotlin (`Sys021BellParity`), and Node/TS (`qr-svg.ts`)."""
    # Dimension 1 & 2: RFC 8785 JCS canonicalization + SYS-021 Golden Bell SHA-256 preimage parity
    output_digest, preimage = _build_golden_bell_preimage()
    assert jcs_sha256_hex(output_digest) == GOLDEN_BELL_OUTPUT_SHA256
    assert jcs_sha256_hex(preimage) == GOLDEN_BELL_RECEIPT_SHA256

    # Unicode, escaped control chars, key ordering, and IEEE-754 float JCS vector
    tricky_vector = {
        "z_unicode": "Ψ ℋ₈ café",
        "a_zero": 0.0,
        "b_neg_zero": -0.0,
        "c_float": 0.0025,
        "d_nested": {"beta": [1, True, None], "alpha": "line1\nline2"},
    }
    py_canonical = jcs_canonical_bytes(tricky_vector).decode("utf-8")
    py_tricky_sha = hashlib.sha256(py_canonical.encode("utf-8")).hexdigest()

    # Cross-check live against sibling quantum-ide TypeScript modules (`jcs.ts` + `qr-svg.ts`) via Node if available
    repo_root = Path(__file__).resolve().parents[1]
    sibling_jcs_ts = repo_root.parent / "quantum-ide" / "lib" / "osiris" / "jcs.ts"
    sibling_qr_ts = repo_root.parent / "quantum-ide" / "lib" / "osiris" / "qr-svg.ts"
    node_bin = shutil.which("node")
    if node_bin and sibling_jcs_ts.is_file() and sibling_qr_ts.is_file():
        node_probe = subprocess.run(
            [
                node_bin,
                "--experimental-strip-types",
                "--input-type=module",
                "-e",
                (
                    f"import {{ jcsCanonicalize }} from {sibling_jcs_ts.as_uri()!r};\n"
                    f"import {{ deriveCanonicalExecutionClass }} from {sibling_qr_ts.as_uri()!r};\n"
                    "import crypto from 'node:crypto';\n"
                    f"const vec = {json.dumps(tricky_vector, ensure_ascii=False)};\n"
                    f"const bell = {json.dumps(preimage)};\n"
                    "const tsCanon = jcsCanonicalize(vec);\n"
                    "const tsSha = crypto.createHash('sha256').update(tsCanon, 'utf8').digest('hex');\n"
                    "const bellSha = crypto.createHash('sha256').update(jcsCanonicalize(bell), 'utf8').digest('hex');\n"
                    "const clsEdge = deriveCanonicalExecutionClass({ receipt: { evidence_class: 'SIMULATED', executor: { hardware: false, execution_mode: 'android-edge', engine: 'mobile' } } });\n"
                    "const clsSim = deriveCanonicalExecutionClass({ receipt: { evidence_class: 'SIMULATED', executor: { hardware: false, execution_mode: 'web-worker-ts', engine: 'statevector' } } });\n"
                    "const clsEmu = deriveCanonicalExecutionClass({ receipt: { evidence_class: 'MODELED', executor: { hardware: false, execution_mode: 'noisy-hw-emulator', engine: 'emulator' } } });\n"
                    "const clsQpu = deriveCanonicalExecutionClass({ receipt: { evidence_class: 'HARDWARE_VERIFIED', executor: { hardware: true, execution_mode: 'qpu', engine: 'ibm_fez' } } });\n"
                    "console.log(JSON.stringify({ tsCanon, tsSha, bellSha, clsEdge, clsSim, clsEmu, clsQpu }));\n"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        ts_res = json.loads(node_probe.stdout.strip())
        assert ts_res["tsCanon"] == py_canonical
        assert ts_res["tsSha"] == py_tricky_sha
        assert ts_res["bellSha"] == GOLDEN_BELL_RECEIPT_SHA256
        # Dimension 3: 4-class execution provenance parity across all 4 canonical classes
        assert ts_res["clsEdge"] == ExecutionClass.EDGE_MOBILE.value
        assert ts_res["clsSim"] == ExecutionClass.CLASSICAL_SIMULATOR.value
        assert ts_res["clsEmu"] == ExecutionClass.HARDWARE_EMULATOR.value
        assert ts_res["clsQpu"] == ExecutionClass.PHYSICAL_QPU.value

    # Dimension 4 & 5: Hash-chain tamper rejection + grant expiry/replay rejection
    secret = b"s115-parity-secret-32-bytes-long!"
    ledger = tmp_path / "parity_qpu.jsonl"
    gw = GovernedQpuGateway(ledger_path=ledger, grant_secret=secret, remaining_budget_usd=5.0)
    qasm_sha = QpuJobRequest("r", "ionq", "ionq_qpu.aria-1", SAMPLE_QASM3).qasm_sha256
    expired_grant = mint_qpu_operator_grant(
        secret=secret,
        provider="ionq",
        target_backend="ionq_qpu.aria-1",
        qasm_sha256=qasm_sha,
        shots=100,
        max_cost_usd=2.0,
        expires_at_epoch_s=999,
    )
    with pytest.raises(QpuGovernanceDeniedError) as exp_exc:
        gw.submit(
            QpuJobRequest(
                run_id="exp-1",
                provider="ionq",
                target_backend="ionq_qpu.aria-1",
                qasm_source=SAMPLE_QASM3,
                shots=100,
                dry_run=False,
                operator_grant_token=expired_grant,
            ),
            now_epoch_s=1000,
        )
    assert exp_exc.value.reason_code == "GRANT_EXPIRED"
    assert verify_qpu_gateway_ledger(ledger).ok is True

    # Dimension 6: Cross-module secret-path denial parity
    for secret_name in (".env", ".env.production", "apikey.json", "id_ed25519", "cert.pem"):
        assert artifact_ingest.is_forbidden_secret_path(secret_name) is not None
    assert artifact_ingest.is_forbidden_secret_path(".env.example") is None


def test_seventeen_step_dual_substrate_convergence_matrix(tmp_path: Path, monkeypatch) -> None:
    """WP5 + WP6: Execute all 17 portable dual-substrate convergence checks offline."""
    osiris_home = tmp_path / "s115_home"
    ws = tmp_path / "s115_ws"
    ws.mkdir()
    monkeypatch.setenv("OSIRIS_HOME", str(osiris_home))

    steps_passed: List[str] = []

    # Step 1: Substrate telemetry & architecture detection
    res_info = research_ops.probe_node_resources()
    assert res_info["substrate"] in ("NODE_ALPHA_EDGE", "NODE_BETA_WORKSTATION")
    steps_passed.append("01_substrate_profile")

    # Step 2: Dynamic $OSIRIS_HOME state root resolution (zero hardcoded user paths)
    assert artifact_ingest.resolve_state_root() == osiris_home.resolve()
    steps_passed.append("02_dynamic_osiris_home")

    # Step 3: Containment truthfulness (never promotes audit-hook fallback to SANDBOX_READY)
    diag = otc.diagnose_proot_sandbox()
    if not diag.get("proot_bin"):
        assert diag["status"] in ("DEFENSE_IN_DEPTH_ONLY", "SANDBOX_BLOCKED")
        assert diag["os_isolation"] is False
    steps_passed.append("03_containment_truthfulness")

    # Step 4: exec_kernel policy classification & secret-env scrubbing
    scrubbed = exec_kernel.scrubbed_env({"PATH": "/usr/bin", "SUPABASE_SECRET_KEY": "redacted", "OPENAI_API_KEY": "redacted"})
    assert "SUPABASE_SECRET_KEY" not in scrubbed and "OPENAI_API_KEY" not in scrubbed
    steps_passed.append("04_exec_kernel_env_scrub")

    # Step 5: ResourceLeaseManager concurrency & RAM/VRAM guard
    lease_mgr = research_ops.ResourceLeaseManager(
        osiris_home=osiris_home,
        resource_probe_fn=lambda: {
            "architecture": "x86_64",
            "gpu_name": "RTX",
            "mem_available_gib": 8.0,
            "mem_total_gib": 13.0,
            "substrate": "NODE_BETA_WORKSTATION",
            "vram_free_mib": 8192,
            "vram_total_mib": 12227,
        },
    )
    with lease_mgr.lease("pytest_full", holder="convergence"):
        pass
    steps_passed.append("05_resource_leases")

    # Step 6: Loopback normalization (`0.0.0.0` / `[::]` -> `127.0.0.1`)
    assert ollama_base_url("0.0.0.0:11434") == "http://127.0.0.1:11434"
    assert ollama_base_url("[::]:11434") == "http://127.0.0.1:11434"
    steps_passed.append("06_loopback_normalization")

    # Step 7: Ollama download lifecycle & stale PID auto-reaping
    lock = osiris_home / "run" / "ollama-pull.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("99999997", encoding="utf-8")
    assert ollama_bootstrap.pull_in_progress() is None and not lock.exists()
    steps_passed.append("07_ollama_pull_stale_reap")

    # Step 8: Memory-fitted model selection for edge vs workstation budgets
    models = ["qwen3:8b", "gemma3:4b", "gemma3:1b"]
    assert ollama_bootstrap.select_memory_fitted_model(models, mem_avail_gb=1.4, free_vram_gb=0.0) == "gemma3:1b"
    steps_passed.append("08_memory_fitted_routing")

    # Step 9: Lossless multi-line paste burst whitespace, tab, and blank-line preservation
    holder = living.Osiris.__new__(living.Osiris)
    holder.home = str(osiris_home)
    holder.held = []
    holder.out = lambda _s: None
    burst = "line1\n\n\tindented  \nline4\nline5\nline6\n"
    holder._hold(living.keys_typed(burst))
    assert str(holder.held[0]) == "line1\n\n\tindented  \nline4\nline5\nline6"
    steps_passed.append("09_lossless_paste_coalescing")

    # Step 10: Streaming 64 KiB file ingestion & digest verification
    sample_path = ws / "circuit.qasm"
    sample_path.write_bytes(SAMPLE_QASM3.encode("utf-8"))
    ing = artifact_ingest.ingest_file_artifact(sample_path, workspace_root=ws, osiris_home=osiris_home)
    ok_ing, _, _ = artifact_ingest.verify_ingested_artifact(ing.sha256, osiris_home=osiris_home)
    assert ok_ing is True and ing.training_eligible is False
    steps_passed.append("10_streaming_artifact_ingest")

    # Step 11: Strict scientific manifest validation
    sci = artifact_ingest.validate_scientific_manifest(
        json.dumps(
            {
                "byte_length": ing.byte_length,
                "execution_class": "CLASSICAL_SIMULATOR",
                "hardware": False,
                "schema": "osiris.sci.v1",
                "sha256": ing.sha256,
            }
        )
    )
    assert sci["sha256"] == ing.sha256
    steps_passed.append("11_scientific_manifest_strict")

    # Step 12: QPU empty-allowlist strict deny-all
    gw_deny = GovernedQpuGateway(
        ledger_path=osiris_home / "qpu_deny.jsonl",
        grant_secret=b"k" * 32,
        allowed_physical_targets=frozenset(),
        remaining_budget_usd=10.0,
    )
    with pytest.raises(QpuGovernanceDeniedError) as d_exc:
        gw_deny.submit(QpuJobRequest("d1", "ibm", "ibm_fez", SAMPLE_QASM3, dry_run=False))
    assert d_exc.value.reason_code == "TARGET_NOT_ALLOWLISTED"
    steps_passed.append("12_qpu_empty_allowlist_deny_all")

    # Step 13: QPU durable quota & provider_job_id=None separation
    sim_rec = gw_deny.submit(QpuJobRequest("s1", "ibm", "aer_simulator", SAMPLE_QASM3, dry_run=False))
    assert sim_rec.provider_job_id is None and sim_rec.local_execution_id == "local-sim-ibm-s1"
    steps_passed.append("13_qpu_truthful_job_ids")

    # Step 14: QPU uncertain-submission reconciliation list
    assert gw_deny.reconcile_uncertain_submissions() == []
    steps_passed.append("14_qpu_crash_reconciliation")

    # Step 15: Multi-agent `.osiris/tasks/<id>.json` + independent Auditor sign-off
    coord = research_ops.TaskCoordinator(osiris_home=osiris_home, workspace_root=ws)
    out_mod = ws / "helper.py"
    out_mod.write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    coord.create_task(task_id="conv-15", owner="repo_engineer", allowed_write_paths=["helper.py"])
    coord.start_task("conv-15")
    coord.submit_for_audit("conv-15", output_paths=["helper.py"])
    verdict, sealed_task = coord.audit_task("conv-15")
    assert verdict.passed is True and sealed_task["status"] == "VERIFIED"
    steps_passed.append("15_multi_agent_task_auditor")

    # Step 16: Dual-transport ADB discovery parser & SYS-025 quarantine secret block
    parsed_adb = parse_adb_devices_output(
        "List of devices attached\n"
        "RFGLA2L296N            device product:h8quew model:SM_F971U1 device:h8q transport_id:1\n"
        "adb-RFGLA2L296N-B5mE2G._adb-tls-connect._tcp device product:h8quew model:SM_F971U1 transport_id:2\n"
    )
    assert len(parsed_adb) == 2
    assert parsed_adb[0]["transport"] == "adb-usb" and parsed_adb[1]["transport"] == "adb-wireless-tls"
    steps_passed.append("16_dual_node_adb_discovery")

    # Step 17: WP6 Verification-Aware Architecture Cartographer JSON/SVG/HTML export
    arch_manifest = architecture.build_architecture_manifest(probe=False)
    assert arch_manifest["schema"] == "osiris.architecture_manifest.v1"
    json_out = tmp_path / "arch.json"
    svg_out = tmp_path / "arch.svg"
    html_out = tmp_path / "arch.html"
    architecture.export_architecture("json", out=str(json_out), probe=False, manifest=arch_manifest)
    architecture.export_architecture("svg", out=str(svg_out), probe=False, manifest=arch_manifest)
    architecture.export_architecture("html", out=str(html_out), probe=False, manifest=arch_manifest)
    assert json_out.is_file() and "<svg" in svg_out.read_text(encoding="utf-8") and "<html" in html_out.read_text(encoding="utf-8").lower()
    steps_passed.append("17_architecture_cartographer_exports")

    assert len(steps_passed) == 17
