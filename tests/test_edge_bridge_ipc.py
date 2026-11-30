"""Tests for OSIRIS Edge Bridge Ed25519 IPC signing, /healthz, /readyz, router, and key sync."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import threading
import time
from pathlib import Path

from osiris_cli.edge_ipc_client import (
    check_bridge_health,
    check_ledger_readiness,
    enroll_edge_key,
    get_public_key_bytes,
    send_osiris_intent,
    sign_payload,
    verify_payload_signature,
)
from osiris_cli.edge_router import OSIRISCommandRouter
from osiris_cli.key_sync import (
    AdbDeviceRecord,
    DualSubstrateKeySync,
    describe_alpha_device,
    find_adb_binary,
    parse_adb_devices_output,
    resolve_alpha_device_identity,
    select_verified_adb_target,
)


class _MockEdgeBridgeState:
    def __init__(self) -> None:
        self.trusted_keys: list[bytes] = []
        self.ledger: list[dict] = []
        self.corrupt_chain = False

    def append_ledger(self, kind: str, payload: dict) -> str:
        prev = self.ledger[-1]["hash"] if self.ledger else "0" * 64
        body = {"kind": kind, "ts": "2026-11-16T00:00:00Z", **payload}
        canon = json.dumps(body, sort_keys=True, separators=(",", ":"))
        h = hashlib.sha256((prev + canon).encode("utf-8")).hexdigest()
        self.ledger.append({"prev": prev, **body, "hash": h})
        return h

    def verify_ledger(self) -> tuple[bool, str]:
        if self.corrupt_chain:
            return False, "tampered"
        prev = "0" * 64
        for row in self.ledger:
            body = {k: v for k, v in row.items() if k not in ("prev", "hash")}
            want = hashlib.sha256((prev + json.dumps(body, sort_keys=True, separators=(",", ":"))).encode()).hexdigest()
            if row["prev"] != prev or row["hash"] != want:
                return False, "hash mismatch"
            prev = row["hash"]
        return True, prev


def _start_mock_server(state: _MockEdgeBridgeState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/healthz":
                body = json.dumps(
                    {
                        "status": "ONLINE",
                        "device_model": "SM-S948U1",
                        "backend": "Snapdragon 8 Elite Test Kernel",
                        "enrolled_keys": len(state.trusted_keys),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/readyz":
                ok, head = state.verify_ledger()
                code = 200 if ok else 503
                body = json.dumps(
                    {
                        "status": "READY" if ok else "CORRUPTED",
                        "chain_valid": ok,
                        "rows": len(state.ledger),
                        "head_hash": head,
                    }
                ).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/v1/keys/enroll":
                obj = json.loads(raw.decode("utf-8"))
                pub = base64.b64decode(obj["public_key_b64"])
                state.trusted_keys.append(pub)
                lh = state.append_ledger("key_enrolled", {"node_id": obj["node_id"]})
                resp = json.dumps(
                    {
                        "status": "ENROLLED",
                        "node_id": obj["node_id"],
                        "fingerprint_sha256": hashlib.sha256(pub).hexdigest(),
                        "ledger_hash": lh,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
            elif self.path == "/v1/chat/completions":
                sig = self.headers.get("X-Signature-Ed25519", "")
                ts = self.headers.get("X-Timestamp", "")
                verified = any(
                    verify_payload_signature(raw, sig, ts, pub)[0] for pub in state.trusted_keys
                )
                if not verified:
                    err = b'{"error":"SIGNATURE_VERIFICATION_FAILED"}'
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                state.append_ledger("ipc_intent", {"bytes": len(raw)})
                sse = b'data: {"status": "ACKNOWLEDGED"}\n\ndata: [DONE]\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(sse)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def test_ed25519_enroll_healthz_readyz_and_signed_sse(tmp_path: Path):
    state = _MockEdgeBridgeState()
    state.append_ledger("boot", {"model": "SM-S948U1"})
    srv = _start_mock_server(state)
    base_url = f"http://127.0.0.1:{srv.server_address[1]}"

    try:
        # 1. Before enrollment, signed intent is rejected (401) because key is not enrolled
        rejected = send_osiris_intent(
            "Unauthorized probe", base_url=base_url, key_dir=tmp_path, stream_stdout=False
        )
        assert not rejected["ok"]
        assert rejected["http_code"] == 401

        # 2. Enroll via router
        assert OSIRISCommandRouter(["bridge", "enroll", "test_node"], base_url=base_url, key_dir=tmp_path).route() == 0
        assert OSIRISCommandRouter(["bridge", "status"], base_url=base_url, key_dir=tmp_path).route() == 0
        assert OSIRISCommandRouter(["bridge", "readyz"], base_url=base_url, key_dir=tmp_path).route() == 0

        # 3. Signed intent succeeds and streams ACKNOWLEDGED
        ok_res = send_osiris_intent(
            "Synthesize routing table", base_url=base_url, key_dir=tmp_path, stream_stdout=False
        )
        assert ok_res["ok"]
        assert ok_res["chunks"][0]["status"] == "ACKNOWLEDGED"

        # 4. Replay drift (> 300s) is rejected by signature verifier
        pub = get_public_key_bytes(tmp_path)
        sig, stale_ts = sign_payload(b"{}", key_dir=tmp_path, timestamp=int(time.time()) - 900)
        valid, reason = verify_payload_signature(b"{}", sig, stale_ts, pub)
        assert not valid and reason == "TIMESTAMP_DRIFT_EXCEEDED"

        # 5. Tampered ledger fails /readyz
        state.corrupt_chain = True
        ready_bad = check_ledger_readiness(base_url=base_url)
        assert ready_bad["status"] == "NOT_READY"
        assert not ready_bad["chain_valid"]

        # 6. DualSubstrateKeySync registers trusted keys & writes receipt
        state.corrupt_chain = False
        syncer = DualSubstrateKeySync(osiris_home=tmp_path, bridge_url=base_url)
        receipt = syncer.sync_via_adb(node_id="node_beta_test")
        assert receipt["edge_bridge_enrollment"]["status"] == "ENROLLED"
        assert (tmp_path / "trusted_edge_keys.json").exists()
        assert (tmp_path / "node_beta_sync_receipt.json").exists()
    finally:
        srv.shutdown()


def test_fold8_device_identity_resolution_and_adb_discovery(tmp_path: Path, monkeypatch):
    # Fold 8 model & codename mapping (informational only; never trust anchor)
    assert resolve_alpha_device_identity("SM-F971U1", "h8q") == (
        "node_alpha_fold8",
        "Node Alpha (Samsung Galaxy Z Fold 8 - SM-F971U1)",
    )
    assert resolve_alpha_device_identity("", "h8quew") == (
        "node_alpha_fold8",
        "Node Alpha (Samsung Galaxy Z Fold 8 - SM-F971U1)",
    )
    # Legacy S26 Ultra mapping preserved
    assert resolve_alpha_device_identity("SM-S948U1", "canoe") == (
        "node_alpha_s26_ultra",
        "Node Alpha (Samsung Galaxy S26 Ultra - SM-S948U1)",
    )
    # Generic device mapping
    nid, label = resolve_alpha_device_identity("Pixel 10 Pro Fold", "mustang")
    assert nid == "node_alpha_pixel_10_pro_fold"
    assert "Pixel 10 Pro Fold" in label
    # Absent / blank device reports OFFLINE / UNKNOWN rather than fabricating Fold 8
    assert resolve_alpha_device_identity("", "") == (
        "node_alpha_unknown",
        "Node Alpha (OFFLINE / UNKNOWN)",
    )

    desc = describe_alpha_device("SM-F971U1", "h8q", physical_serial="RFGLA2L296N")
    assert desc["stable_device_id"] == "android:RFGLA2L296N"
    assert desc["device_class_id"] == "node_alpha_fold8"
    assert desc["trust_model"] == "ed25519_key_binding_only"
    assert describe_alpha_device("", "", physical_serial=None)["stable_device_id"] is None

    # Dynamic ANDROID_SDK_ROOT discovery (without hardcoded /mnt/c/Users/there)
    fake_adb = tmp_path / "platform-tools" / "adb"
    fake_adb.parent.mkdir(parents=True)
    fake_adb.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("osiris_cli.key_sync.shutil.which", lambda _name: None)
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(tmp_path))
    assert find_adb_binary() == str(fake_adb)


def test_adb_target_selection_fail_closed_and_usb_wireless_reconciliation():
    # 1. Absent device -> OFFLINE
    sel_empty = select_verified_adb_target([])
    assert not sel_empty.ok and sel_empty.state == "OFFLINE"

    # 2. Unauthorized device -> UNAUTHORIZED
    unauth = parse_adb_devices_output(
        "List of devices attached\nRFGLA2L296N            unauthorized transport_id:1\n"
    )
    sel_unauth = select_verified_adb_target(unauth)
    assert not sel_unauth.ok and sel_unauth.state == "UNAUTHORIZED"

    # 3. Offline device -> OFFLINE
    offline = parse_adb_devices_output(
        "List of devices attached\nadb-RFGLA2L296N-B5mE2G._adb-tls-connect._tcp offline transport_id:2\n"
    )
    sel_off = select_verified_adb_target(offline)
    assert not sel_off.ok and sel_off.state == "OFFLINE"

    # 4. USB + wireless mDNS belonging to the SAME physical Fold 8 -> reconciled safely (USB preferred)
    dual_same = parse_adb_devices_output(
        "List of devices attached\n"
        "RFGLA2L296N            device product:h8quew model:SM_F971U1 device:h8q transport_id:1\n"
        "adb-RFGLA2L296N-B5mE2G._adb-tls-connect._tcp device product:h8quew model:SM_F971U1 device:h8q transport_id:2\n"
    )
    sel_same = select_verified_adb_target(dual_same)
    assert sel_same.ok and sel_same.state == "ONLINE"
    assert sel_same.serial == "RFGLA2L296N"
    assert sel_same.physical_id == "RFGLA2L296N"
    assert sel_same.transport == "usb"
    assert len(sel_same.reconciled_transports) == 2

    # 5. Two distinct physical devices without explicit selection -> AMBIGUOUS_MULTIPLE_DEVICES
    two_phones = [
        AdbDeviceRecord("RFGLA2L296N", "device", "usb", "RFGLA2L296N", "SM-F971U1", "h8q"),
        AdbDeviceRecord("R5CX999999Z", "device", "usb", "R5CX999999Z", "SM-S948U1", "canoe"),
    ]
    sel_ambig = select_verified_adb_target(two_phones)
    assert not sel_ambig.ok and sel_ambig.state == "AMBIGUOUS_MULTIPLE_DEVICES"

    # 6. Explicit serial selects one of two devices; unknown serial fails closed
    sel_explicit = select_verified_adb_target(two_phones, requested_serial="RFGLA2L296N")
    assert sel_explicit.ok and sel_explicit.serial == "RFGLA2L296N"
    sel_missing = select_verified_adb_target(two_phones, requested_serial="DOES_NOT_EXIST")
    assert not sel_missing.ok and sel_missing.state == "REQUESTED_DEVICE_UNAVAILABLE"

    # 7. Unexpected physical device mismatch fails closed
    sel_wrong = select_verified_adb_target(dual_same, expected_physical_id="R5CX999999Z")
    assert not sel_wrong.ok and sel_wrong.state == "UNEXPECTED_DEVICE"


def test_sync_via_adb_fails_closed_when_offline_or_adb_command_fails(tmp_path: Path, monkeypatch):
    # When no ADB devices are attached and no explicit bridge_url is set, sync fails closed as OFFLINE
    monkeypatch.setattr("osiris_cli.key_sync.find_adb_binary", lambda: "/usr/bin/adb")
    monkeypatch.setattr("osiris_cli.key_sync.discover_adb_devices", lambda _bin: (True, [], None))
    syncer = DualSubstrateKeySync(osiris_home=tmp_path)
    receipt = syncer.sync_via_adb(node_id="node_beta_test")
    assert receipt["status"] == "OFFLINE"
    assert receipt["adb_target_state"] == "OFFLINE"
    assert receipt["stable_device_id"] is None
    assert receipt["target_node"] == "Node Alpha (OFFLINE / UNKNOWN)"
    assert receipt["edge_bridge_enrollment"]["status"] == "SKIPPED_UNVERIFIED_TARGET"

    # When ADB push fails (nonzero exit) and bridge enrollment fails, status is NOT SYNCHRONIZED_AND_VERIFIED
    rec = [AdbDeviceRecord("RFGLA2L296N", "device", "usb", "RFGLA2L296N", "SM-F971U1", "h8q")]
    monkeypatch.setattr("osiris_cli.key_sync.discover_adb_devices", lambda _bin: (True, rec, None))
    monkeypatch.setattr("osiris_cli.key_sync.probe_connected_alpha_device", lambda _bin, serial=None: ("SM-F971U1", "h8q"))

    class _FailProc:
        returncode = 1
        stdout = ""
        stderr = "device disconnected"

    monkeypatch.setattr("osiris_cli.key_sync.subprocess.run", lambda *a, **kw: _FailProc())
    monkeypatch.setattr("osiris_cli.key_sync.enroll_edge_key", lambda **kw: {"status": "ERROR", "error": "offline"})
    receipt2 = syncer.sync_via_adb(node_id="node_beta_test")
    assert receipt2["status"] == "ADB_SYNC_FAILED"
    assert not receipt2["adb_staged_sdcard"]
    assert receipt2["stable_device_id"] == "android:RFGLA2L296N"
