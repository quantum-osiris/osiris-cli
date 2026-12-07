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
    artifact = sync_root / "deployments" / "node_alpha" / "test.dna"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("organism test {}\n", encoding="utf-8")
    rc_plan, res_plan = run_sync_command(
        [
            "--root",
            str(sync_root),
            "plan",
            "--run-id",
            "run-cli-001",
            "--artifact",
            "deployments/node_alpha/test.dna",
            "--revision",
            "44018a08ec344d04b68452290f0c21d3a5c09dd1",
        ]
    )
    assert rc_plan == 0 and res_plan["dry_run"] is True
    assert res_plan["intent_manifest_hash"].startswith("sha256:")
    import hashlib
    assert res_plan["artifact_sha256"] == "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()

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


def test_quarantine_refuses_credential_names_and_never_overwrites_staged_evidence(tmp_path: Path) -> None:
    sync_root = tmp_path / "sync"
    for name in ("credentials.json", "github_token.txt", ".netrc", "id_ed25519_sk", "client_secret.json"):
        f = tmp_path / name
        f.write_text("x", encoding="utf-8")
        rc, res = run_sync_command(["--root", str(sync_root), "quarantine", "--stage", str(f)])
        assert rc == 2 and res["code"] == "SYS025_SECRET_BLOCKED", name

    key = tmp_path / "id_rsa"
    key.write_text("not really a key", encoding="utf-8")
    disguised = tmp_path / "notes.txt"
    disguised.symlink_to(key)
    rc, res = run_sync_command(["--root", str(sync_root), "quarantine", "--stage", str(disguised)])
    assert rc == 2 and res["code"] == "SYS025_SECRET_BLOCKED"

    first = tmp_path / "a" / "bundle.qasm"
    first.parent.mkdir()
    first.write_text("OPENQASM 3.0;\n", encoding="utf-8")
    assert run_sync_command(["--root", str(sync_root), "quarantine", "--stage", str(first)])[0] == 0
    rc_same, res_same = run_sync_command(["--root", str(sync_root), "quarantine", "--stage", str(first)])
    assert rc_same == 0 and res_same["already_staged"] is True

    other = tmp_path / "b" / "bundle.qasm"
    other.parent.mkdir()
    other.write_text("OPENQASM 2.0;\n", encoding="utf-8")
    rc_clash, res_clash = run_sync_command(["--root", str(sync_root), "quarantine", "--stage", str(other)])
    assert rc_clash == 1 and res_clash["code"] == "QUARANTINE_NAME_COLLISION"
    assert (sync_root / "quarantine" / "bundle.qasm").read_text("utf-8") == "OPENQASM 3.0;\n"


def test_plan_binds_real_bytes_inside_the_sync_root_only(tmp_path: Path) -> None:
    pytest.importorskip("osiris_governance.alpha_beta_sync")
    pytest.importorskip("osiris_governance.alpha_beta_sync_store")
    sync_root = tmp_path / "OSIRIS"
    sync_root.mkdir()
    (tmp_path / "outside.dna").write_text("x", encoding="utf-8")
    base = ["--root", str(sync_root), "plan", "--run-id", "r1", "--revision", "abc123"]

    rc_missing, res_missing = run_sync_command(base + ["--artifact", "deployments/missing.dna"])
    assert rc_missing == 1 and res_missing["code"] == "ARTIFACT_NOT_FOUND"

    rc_out, res_out = run_sync_command(base + ["--artifact", "../outside.dna"])
    assert rc_out == 2 and res_out["code"] == "ARTIFACT_OUTSIDE_SYNC_ROOT"

    with pytest.raises(SystemExit):   # provenance is stated, never defaulted to a stale commit
        run_sync_command(["--root", str(sync_root), "plan", "--run-id", "r2", "--artifact", "x.dna"])
