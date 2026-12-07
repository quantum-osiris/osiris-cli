"""Unit & integration tests for `osiris sync` CLI surface (`osiris_cli/sync/cli.py`)."""

from __future__ import annotations

from pathlib import Path
import pytest

from osiris_cli.sync.cli import parse_adb_devices_output, run_sync_command


def test_discover_parses_dual_usb_and_wireless_tls_endpoints(tmp_path: Path) -> None:
    sample = (
        "List of devices attached\n"
        "RFGLA2L296N            device product:h8quew model:SM_F971U1 device:h8q transport_id:1\n"
        "adb-RFGLA2L296N-B5mE2G._adb-tls-connect._tcp device product:h8quew model:SM_F971U1 transport_id:2\n"
    )
    parsed = parse_adb_devices_output(sample)
    assert len(parsed) == 2
    assert parsed[0]["transport"] == "adb-usb"
    assert parsed[1]["transport"] == "adb-wireless-tls"

    rc, res = run_sync_command(
        ["--root", str(tmp_path), "discover"],
        adb_runner=lambda _cmd: (0, sample),
    )
    assert rc == 0 and res["ok"] is True
    assert res["online_count"] == 2
    assert res["preferred_endpoint"] == "RFGLA2L296N"
    assert res["preferred_transport"] == "adb-usb"


def test_quarantine_blocks_sys025_secret_filenames_and_stages_clean_bundles(tmp_path: Path) -> None:
    secret_candidate = tmp_path / "apikey - Copy.json"
    secret_candidate.write_text("{}", encoding="utf-8")
    rc_bad, res_bad = run_sync_command(
        ["--root", str(tmp_path / "sync"), "quarantine", "--stage", str(secret_candidate)]
    )
    assert rc_bad == 2
    assert res_bad["code"] == "SYS025_SECRET_BLOCKED"

    clean_bundle = tmp_path / "bell_circuit.qasm"
    clean_bundle.write_text("OPENQASM 3.0;\nqubit[2] q;\n", encoding="utf-8")
    rc_ok, res_ok = run_sync_command(
        ["--root", str(tmp_path / "sync"), "quarantine", "--stage", str(clean_bundle)]
    )
    assert rc_ok == 0 and res_ok["ok"] is True
    assert res_ok["artifact_sha256"].startswith("sha256:")


def test_plan_verify_and_reconcile_with_durable_governance_store(tmp_path: Path) -> None:
    gov_sync = pytest.importorskip("osiris_governance.alpha_beta_sync")
    gov_store = pytest.importorskip("osiris_governance.alpha_beta_sync_store")

    sync_root = tmp_path / "OSIRIS"
    rc_plan, res_plan = run_sync_command(
        [
            "--root",
            str(sync_root),
            "plan",
            "--run-id",
            "run-cli-001",
            "--artifact",
            "deployments/node_alpha/test.dna",
        ]
    )
    assert rc_plan == 0 and res_plan["dry_run"] is True
    assert res_plan["intent_manifest_hash"].startswith("sha256:")

    # Record a real intent + queued offline receipt and test `osiris sync reconcile` & `verify`
    ledger_store = gov_store.DurableSyncLedgerStore(sync_root / "manifests" / "sync_ledger.jsonl")
    art_sha = "sha256:" + ("7" * 64)
    _, intent_hash = ledger_store.record_intent(
        run_id="run-cli-002",
        source_node=gov_sync.NODE_BETA,
        target_node=gov_sync.NODE_ALPHA,
        data_class=gov_sync.DataClass.SOURCE_CODE_DNALANG,
        artifact_path="deployments/node_alpha/test2.dna",
        artifact_sha256=art_sha,
        source_revision="44018a08ec344d04b68452290f0c21d3a5c09dd1",
        build_id="b-cli-002",
        transport=gov_sync.TransportKind.ADB_USB,
        operation=gov_sync.SyncOperation.DEPLOY,
        timestamp_utc="2026-12-07T12:20:00Z",
        expected_result="OK",
    )
    q_store = gov_store.DurableAlphaQueueStore(sync_root / "receipts" / "alpha_offline_queue.jsonl")
    q_store.enqueue_receipt(
        gov_sync.LocalAlphaReceipt(
            run_id="run-cli-002",
            intent_manifest_hash=intent_hash,
            artifact_sha256=art_sha,
            exit_status=0,
            actual_result="OK",
            device_observation_hash="sha256:" + ("8" * 64),
            log_hash="sha256:" + ("9" * 64),
            executed_at_utc="2026-12-07T12:21:00Z",
        )
    )

    rc_rec, res_rec = run_sync_command(["--root", str(sync_root), "reconcile"])
    assert rc_rec == 0 and res_rec["reconciled_count"] == 1 and res_rec["ledger_entries"] == 2

    rc_ver, res_ver = run_sync_command(["--root", str(sync_root), "verify"])
    assert rc_ver == 0 and res_ver["entry_count"] == 2
