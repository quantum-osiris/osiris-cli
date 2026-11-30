#!/usr/bin/env python3
"""
OSIRIS Dual-Substrate Key & Ledger Synchronization Utility
==========================================================
Automates secure exchange of Ed25519 IPC public keys and SHA-256 ledger digests
between Node Alpha (Samsung Galaxy Z Fold 8 / S26 Ultra / Termux / Edge Bridge) and
Node Beta (WSL Workstation) over ADB or SSH (:8022).
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
import glob
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .edge_ipc_client import (
    enroll_edge_key,
    get_public_key_bytes,
    public_key_fingerprint,
)

_MDNS_SERIAL_RE = re.compile(r"^adb-([A-Za-z0-9]+)-[A-Za-z0-9]+\._adb-tls-(?:connect|pairing)\._tcp$")


@dataclass(frozen=True)
class AdbDeviceRecord:
    serial: str
    state: str
    transport: str  # "usb" | "wireless_mdns" | "wireless_ip"
    physical_id: str
    model: str = ""
    device_codename: str = ""


@dataclass(frozen=True)
class AdbTargetSelection:
    ok: bool
    state: str  # ONLINE | OFFLINE | UNAUTHORIZED | AMBIGUOUS_MULTIPLE_DEVICES | REQUESTED_DEVICE_UNAVAILABLE | UNEXPECTED_DEVICE | ADB_NOT_INSTALLED | ADB_ERROR
    serial: Optional[str] = None
    physical_id: Optional[str] = None
    transport: Optional[str] = None
    reconciled_transports: Tuple[str, ...] = ()
    devices: Tuple[AdbDeviceRecord, ...] = ()
    error: Optional[str] = None


def find_adb_binary() -> Optional[str]:
    for cand in ("adb", "adb.exe"):
        found = shutil.which(cand)
        if found:
            return found

    for env_key in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        sdk_root = os.environ.get(env_key, "").strip()
        if sdk_root:
            for name in ("adb", "adb.exe"):
                p = pathlib.Path(sdk_root) / "platform-tools" / name
                if p.is_file():
                    return str(p)

    win_sdk = pathlib.Path.home() / "AppData/Local/Android/Sdk/platform-tools/adb.exe"
    if win_sdk.is_file():
        return str(win_sdk)

    # WSL2 -> Windows interop discovery (WinGet Google.PlatformTools + Android SDK)
    wsl_patterns = (
        "/mnt/c/Users/*/AppData/Local/Microsoft/WinGet/Packages/Google.PlatformTools_*/platform-tools/adb.exe",
        "/mnt/c/Users/*/AppData/Local/Microsoft/WinGet/Links/adb.exe",
        "/mnt/c/Users/*/AppData/Local/Android/Sdk/platform-tools/adb.exe",
    )
    for pattern in wsl_patterns:
        for match in sorted(glob.glob(pattern)):
            if os.path.isfile(match):
                return match
    return None


_REMOTE_PATH = re.compile(r"^[A-Za-z0-9_./~-]+$")
Runner = Callable[..., Any]


def assert_safe_remote_path(path: str) -> str:
    """Reject shell metacharacters and parent traversal in a remote path."""
    if not isinstance(path, str) or not _REMOTE_PATH.fullmatch(path) or ".." in path.split("/"):
        raise ValueError(f"unsafe remote path {path!r}")
    return path


def _adb_prefix(adb_bin: str, serial: Optional[str]) -> List[str]:
    """ADB argv prefix pinned to a verified serial when one is known."""
    return [adb_bin, "-s", serial] if serial else [adb_bin]


def adb_alpha_probe_commands(
    adb_bin: str, local_helper: pathlib.Path, remote_dir: str, serial: Optional[str] = None,
) -> List[List[str]]:
    """Push the versioned helper and run it by path. No ``python -c`` and no shell string."""
    from osiris_cli.substrate_guard import probe_alpha_state

    remote_dir = assert_safe_remote_path(remote_dir).rstrip("/")
    remote = assert_safe_remote_path(remote_dir + "/alpha_state_v1.py")
    plan = probe_alpha_state(interpreter="python3", helper=local_helper)
    if plan["shell"] or any(";" in part or "\n" in part or part == "-c" for part in plan["argv"]):
        raise ValueError("refusing an inline alpha probe")
    return [
        [*_adb_prefix(adb_bin, serial), "push", str(local_helper), remote],
        [*_adb_prefix(adb_bin, serial), "exec-out", "python3", remote],
    ]


def ssh_alpha_probe_commands(
    host: str, port: int, user: Optional[str], local_helper: pathlib.Path, remote_dir: str,
) -> List[List[str]]:
    from osiris_cli.substrate_guard import probe_alpha_state

    remote_dir = assert_safe_remote_path(remote_dir).rstrip("/")
    remote = assert_safe_remote_path(remote_dir + "/alpha_state_v1.py")
    plan = probe_alpha_state(interpreter="python3", helper=local_helper)
    if plan["shell"] or any(part == "-c" for part in plan["argv"]):
        raise ValueError("refusing an inline alpha probe")
    target = f"{user}@{host}" if user else host
    destination = f"{target}:{remote}"
    return [
        ["scp", "-o", "BatchMode=yes", "-P", str(port), str(local_helper), destination],
        ["ssh", "-o", "BatchMode=yes", "-p", str(port), target, "python3", remote],
    ]


def adb_ledger_pull_command(
    adb_bin: str, remote_ledger: str, staging: pathlib.Path, live_ledger: pathlib.Path, serial: Optional[str] = None,
) -> List[str]:
    remote_ledger = assert_safe_remote_path(remote_ledger)
    if staging.resolve() == live_ledger.resolve():
        raise ValueError("refusing to pull a remote ledger onto the live ledger path")
    return [*_adb_prefix(adb_bin, serial), "pull", remote_ledger, str(staging)]


def ssh_ledger_pull_command(
    host: str, port: int, user: Optional[str], remote_ledger: str, staging: pathlib.Path, live_ledger: pathlib.Path,
) -> List[str]:
    remote_ledger = assert_safe_remote_path(remote_ledger)
    if staging.resolve() == live_ledger.resolve():
        raise ValueError("refusing to pull a remote ledger onto the live ledger path")
    target = f"{user}@{host}" if user else host
    return ["scp", "-o", "BatchMode=yes", "-P", str(port), f"{target}:{remote_ledger}", str(staging)]


def accept_remote_evidence(local_ledger: pathlib.Path, payload: bytes) -> str:
    """Parse a pulled ledger and accept it only through the ancestry check."""
    from osiris_cli.substrate_guard import apply_return_chain

    text = payload.decode("utf-8")
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    return apply_return_chain(local_ledger, rows)


def _run_checked(runner: Runner, argv: Sequence[str]) -> Any:
    joined = " ".join(argv)
    if "python -c" in joined or "python3 -c" in joined or ";" in joined:
        raise ValueError("refusing a shell-quoted remote command")
    return runner(list(argv), capture_output=True, text=True, timeout=10, check=False)


def _classify_adb_transport(serial: str) -> Tuple[str, str]:
    m = _MDNS_SERIAL_RE.match(serial)
    if m:
        return "wireless_mdns", m.group(1)
    if ":" in serial:
        return "wireless_ip", serial
    return "usb", serial


def parse_adb_devices_output(raw_stdout: str) -> List[AdbDeviceRecord]:
    """Parse `adb devices -l` output into structured records with physical-id hints."""
    records: List[AdbDeviceRecord] = []
    for raw_line in (raw_stdout or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1].lower()
        transport, phys = _classify_adb_transport(serial)
        model = ""
        codename = ""
        for tok in parts[2:]:
            if tok.startswith("model:"):
                model = tok.split(":", 1)[1].replace("_", "-")
            elif tok.startswith("device:"):
                codename = tok.split(":", 1)[1]
        records.append(
            AdbDeviceRecord(
                serial=serial,
                state=state,
                transport=transport,
                physical_id=phys,
                model=model,
                device_codename=codename,
            )
        )
    return records


def _query_ro_serialno(adb_bin: str, serial: str, timeout: float = 4.0, runner: Optional[Runner] = None) -> Optional[str]:
    try:
        res = (runner or subprocess.run)(
            [adb_bin, "-s", serial, "shell", "getprop", "ro.serialno"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode == 0:
            val = res.stdout.strip()
            if val:
                return val
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def discover_adb_devices(
    adb_bin: Optional[str], timeout: float = 6.0, runner: Optional[Runner] = None,
) -> Tuple[bool, List[AdbDeviceRecord], Optional[str]]:
    """Run `adb devices -l` and reconcile wireless IP serials to physical `ro.serialno` when online."""
    if not adb_bin:
        return False, [], "ADB_NOT_INSTALLED"
    try:
        res = (runner or subprocess.run)(
            [adb_bin, "devices", "-l"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, [], f"ADB_EXEC_FAILED: {exc}"
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "adb devices failed").strip()
        return False, [], f"ADB_EXIT_{res.returncode}: {err}"

    records = parse_adb_devices_output(res.stdout)
    reconciled: List[AdbDeviceRecord] = []
    for rec in records:
        phys = rec.physical_id
        if rec.state == "device" and rec.transport == "wireless_ip":
            hw = _query_ro_serialno(adb_bin, rec.serial, runner=runner)
            if hw:
                phys = hw
        reconciled.append(
            AdbDeviceRecord(
                serial=rec.serial,
                state=rec.state,
                transport=rec.transport,
                physical_id=phys,
                model=rec.model,
                device_codename=rec.device_codename,
            )
        )
    return True, reconciled, None


def select_verified_adb_target(
    records: Sequence[AdbDeviceRecord],
    *,
    requested_serial: Optional[str] = None,
    expected_physical_id: Optional[str] = None,
) -> AdbTargetSelection:
    """Fail-closed ADB target selection with USB/wireless reconciliation for the same physical device.

    - 0 devices -> OFFLINE
    - Only unauthorized / offline devices -> UNAUTHORIZED / OFFLINE
    - Multiple distinct physical devices without explicit selection -> AMBIGUOUS_MULTIPLE_DEVICES
    - USB + wireless transports belonging to the SAME physical phone -> reconciled safely (USB preferred)
    """
    recs = tuple(records)
    if not recs:
        return AdbTargetSelection(ok=False, state="OFFLINE", devices=recs, error="NO_ADB_DEVICE_CONNECTED")

    if requested_serial:
        exact = [r for r in recs if r.serial == requested_serial or r.physical_id == requested_serial]
        if not exact:
            return AdbTargetSelection(
                ok=False,
                state="REQUESTED_DEVICE_UNAVAILABLE",
                devices=recs,
                error=f"Requested ADB device {requested_serial!r} not found",
            )
        online_exact = [r for r in exact if r.state == "device"]
        if not online_exact:
            st = "UNAUTHORIZED" if any(r.state == "unauthorized" for r in exact) else "OFFLINE"
            return AdbTargetSelection(
                ok=False,
                state=st,
                devices=recs,
                error=f"Requested ADB device {requested_serial!r} is {exact[0].state}",
            )
        chosen = sorted(online_exact, key=lambda r: (0 if r.transport == "usb" else 1, r.serial))[0]
        if expected_physical_id and chosen.physical_id != expected_physical_id:
            return AdbTargetSelection(
                ok=False,
                state="UNEXPECTED_DEVICE",
                devices=recs,
                error=f"Expected physical device {expected_physical_id!r}, got {chosen.physical_id!r}",
            )
        same_phys = tuple(r.serial for r in recs if r.physical_id == chosen.physical_id)
        return AdbTargetSelection(
            ok=True,
            state="ONLINE",
            serial=chosen.serial,
            physical_id=chosen.physical_id,
            transport=chosen.transport,
            reconciled_transports=same_phys,
            devices=recs,
        )

    online = [r for r in recs if r.state == "device"]
    if not online:
        if any(r.state == "unauthorized" for r in recs):
            return AdbTargetSelection(
                ok=False,
                state="UNAUTHORIZED",
                devices=recs,
                error="Connected ADB device(s) are unauthorized; approve debugging prompt on device",
            )
        return AdbTargetSelection(
            ok=False,
            state="OFFLINE",
            devices=recs,
            error="Connected ADB device(s) are offline",
        )

    by_physical: Dict[str, List[AdbDeviceRecord]] = {}
    for r in online:
        by_physical.setdefault(r.physical_id, []).append(r)

    if expected_physical_id:
        if expected_physical_id not in by_physical:
            found = sorted(by_physical.keys())
            return AdbTargetSelection(
                ok=False,
                state="UNEXPECTED_DEVICE",
                devices=recs,
                error=f"Expected bound physical device {expected_physical_id!r}; online={found}",
            )
        group = by_physical[expected_physical_id]
        chosen = sorted(group, key=lambda r: (0 if r.transport == "usb" else 1, r.serial))[0]
        same_phys = tuple(r.serial for r in recs if r.physical_id == chosen.physical_id)
        return AdbTargetSelection(
            ok=True,
            state="ONLINE",
            serial=chosen.serial,
            physical_id=chosen.physical_id,
            transport=chosen.transport,
            reconciled_transports=same_phys,
            devices=recs,
        )

    if len(by_physical) > 1:
        found = ", ".join(sorted(by_physical.keys()))
        return AdbTargetSelection(
            ok=False,
            state="AMBIGUOUS_MULTIPLE_DEVICES",
            devices=recs,
            error=f"Multiple distinct physical ADB devices online ({found}); pass --serial or bind a target",
        )

    phys_id, group = next(iter(by_physical.items()))
    chosen = sorted(group, key=lambda r: (0 if r.transport == "usb" else 1, r.serial))[0]
    same_phys = tuple(r.serial for r in recs if r.physical_id == phys_id)
    return AdbTargetSelection(
        ok=True,
        state="ONLINE",
        serial=chosen.serial,
        physical_id=phys_id,
        transport=chosen.transport,
        reconciled_transports=same_phys,
        devices=recs,
    )


def resolve_alpha_device_identity(model: str = "", device: str = "") -> Tuple[str, str]:
    """Map Android ro.product.model / ro.product.device to (device_class_id, display_label).

    Informational only: model/codename never establish cryptographic trust.
    Returns unknown/offline markers when no device metadata is available.
    """
    m = (model or "").strip()
    d = (device or "").strip()
    m_up = m.upper()
    d_low = d.lower()
    if m_up.startswith("SM-F971") or d_low.startswith("h8q"):
        return "node_alpha_fold8", f"Node Alpha (Samsung Galaxy Z Fold 8 - {m or 'SM-F971U1'})"
    if m_up.startswith("SM-S948") or d_low.startswith("canoe"):
        return "node_alpha_s26_ultra", f"Node Alpha (Samsung Galaxy S26 Ultra - {m or 'SM-S948U1'})"
    if m or d:
        raw = re.sub(r"[^a-z0-9]+", "_", (m or d).lower()).strip("_") or "unknown"
        label = f"{m} / {d}" if (m and d and m.lower() != d.lower()) else (m or d)
        return f"node_alpha_{raw}", f"Node Alpha ({label})"
    return "node_alpha_unknown", "Node Alpha (OFFLINE / UNKNOWN)"


def describe_alpha_device(
    model: str = "",
    device: str = "",
    physical_serial: Optional[str] = None,
) -> Dict[str, Any]:
    """Separate stable physical device ID from informational device class and human label."""
    class_id, label = resolve_alpha_device_identity(model, device)
    return {
        "stable_device_id": f"android:{physical_serial}" if physical_serial else None,
        "device_class_id": class_id,
        "display_label": label,
        "trust_model": "ed25519_key_binding_only",
    }


def _first_online_adb_serial(adb_bin: Optional[str], timeout: float = 6.0) -> Optional[str]:
    """Return a single verified online ADB serial (reconciling USB/wireless), or None if absent/ambiguous."""
    ok, records, _ = discover_adb_devices(adb_bin, timeout=timeout)
    if not ok:
        return None
    sel = select_verified_adb_target(records)
    return sel.serial if sel.ok else None


def probe_connected_alpha_device(
    adb_bin: Optional[str],
    serial: Optional[str] = None,
    runner: Optional[Runner] = None,
) -> Tuple[str, str]:
    """Best-effort read-only probe of connected Node Alpha model and codename via verified ADB serial."""
    if not adb_bin:
        return "", ""
    target_serial = serial or _first_online_adb_serial(adb_bin)
    if not target_serial:
        return "", ""
    prefix = [adb_bin, "-s", target_serial]
    run = runner or subprocess.run
    try:
        m = run(
            [*prefix, "shell", "getprop", "ro.product.model"],
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
        )
        d = run(
            [*prefix, "shell", "getprop", "ro.product.device"],
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
        )
        model = m.stdout.strip() if m.returncode == 0 else ""
        device = d.stdout.strip() if d.returncode == 0 else ""
        return model, device
    except (OSError, subprocess.SubprocessError):
        return "", ""


def compute_sha256(file_path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            digest.update(chunk)
    return digest.hexdigest()


class DualSubstrateKeySync:
    def __init__(
        self,
        osiris_home: Optional[pathlib.Path] = None,
        bridge_url: Optional[str] = None,
    ) -> None:
        self.osiris_home = pathlib.Path(osiris_home) if osiris_home else (pathlib.Path.home() / ".osiris")
        self.osiris_home.mkdir(parents=True, exist_ok=True)
        self.pub_key_path = self.osiris_home / "ed25519_public.pub"
        self.ledger_path = self.osiris_home / "living" / "exchanges.jsonl"
        self.trusted_keys_path = self.osiris_home / "trusted_edge_keys.json"
        self.receipt_path = self.osiris_home / "node_beta_sync_receipt.json"
        self.bridge_url = bridge_url

    def ensure_and_verify_local_assets(self) -> Tuple[bytes, str, str]:
        pub_bytes = get_public_key_bytes(self.osiris_home)
        pub_hash = compute_sha256(self.pub_key_path)
        ledger_hash = compute_sha256(self.ledger_path) if self.ledger_path.exists() else "N/A_NO_LEDGER"
        return pub_bytes, pub_hash, ledger_hash

    def register_trusted_key(self, node_id: str, pub_bytes: bytes) -> Dict[str, Any]:
        if len(pub_bytes) != 32:
            raise ValueError(f"Expected 32-byte raw Ed25519 public key, got {len(pub_bytes)} bytes")
        fp = public_key_fingerprint(pub_bytes)
        entry = {
            "node_id": node_id,
            "key_type": "Ed25519",
            "public_key_b64": base64.b64encode(pub_bytes).decode("ascii"),
            "fingerprint_sha256": fp,
            "registered_timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "AUTHORIZED",
        }
        existing = []
        if self.trusted_keys_path.exists():
            try:
                loaded = json.loads(self.trusted_keys_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    existing = [k for k in loaded if k.get("fingerprint_sha256") != fp]
            except json.JSONDecodeError:
                existing = []
        existing.append(entry)
        self.trusted_keys_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        return entry

    def _pull_remote_ledger(
        self,
        pull_argv: List[str],
        runner: Runner,
    ) -> str:
        from osiris_cli.substrate_guard import SubstrateGuardError

        staging = self.osiris_home / "incoming" / "exchanges.jsonl"
        staging.parent.mkdir(parents=True, exist_ok=True)
        if staging.resolve() == self.ledger_path.resolve():
            return "rejected:pull destination is the live ledger"
        result = _run_checked(runner, pull_argv)
        if getattr(result, "returncode", 1) != 0 or not staging.is_file():
            return "not_pulled"
        try:
            return accept_remote_evidence(self.ledger_path, staging.read_bytes())
        except (OSError, UnicodeError, json.JSONDecodeError, SubstrateGuardError, ValueError) as exc:
            reason = getattr(exc, "reason", str(exc))
            return f"rejected:{reason}"

    def sync_via_adb(
        self,
        node_id: str = "node_beta_wsl_workstation",
        runner: Optional[Runner] = None,
        remote_dir: str = ".osiris",
        *,
        serial: Optional[str] = None,
        expected_physical_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        pub_bytes, pub_hash, ledger_hash = self.ensure_and_verify_local_assets()
        self.register_trusted_key(node_id, pub_bytes)

        adb_bin = find_adb_binary()
        adb_pushed = False
        adb_forwarded = False
        pulled_alpha_fp: Optional[str] = None
        adb_error: Optional[str] = None

        transport = runner or subprocess.run
        alpha_probe: Dict[str, Any] = {"status": "not_run"}
        evidence_chain = "not_pulled"
        if not adb_bin:
            selection = AdbTargetSelection(ok=False, state="ADB_NOT_INSTALLED", error="ADB_NOT_INSTALLED")
        else:
            if runner is None:
                ok_disc, records, disc_err = discover_adb_devices(adb_bin)
            else:
                ok_disc, records, disc_err = discover_adb_devices(adb_bin, runner=transport)
            if not ok_disc:
                selection = AdbTargetSelection(ok=False, state="ADB_ERROR", error=disc_err)
            else:
                selection = select_verified_adb_target(
                    records,
                    requested_serial=serial,
                    expected_physical_id=expected_physical_id,
                )

        detected_model, detected_device = "", ""
        if selection.ok and adb_bin and selection.serial:
            if runner is None:
                detected_model, detected_device = probe_connected_alpha_device(adb_bin, serial=selection.serial)
            else:
                detected_model, detected_device = probe_connected_alpha_device(
                    adb_bin, serial=selection.serial, runner=transport,
                )
            adb_cmd = [adb_bin, "-s", selection.serial]
            fwd8080 = transport([*adb_cmd, "forward", "tcp:8080", "tcp:8080"], capture_output=True, text=True, check=False)
            fwd8022 = transport([*adb_cmd, "forward", "tcp:8022", "tcp:8022"], capture_output=True, text=True, check=False)
            adb_forwarded = (fwd8080.returncode == 0 and fwd8022.returncode == 0)
            mkdir_res = transport([*adb_cmd, "shell", "mkdir", "-p", "/sdcard/crsm"], capture_output=True, text=True, check=False)

            # Convert WSL path to Windows path if running under WSL interop
            is_wsl = os.path.exists("/proc/version") and "microsoft" in pathlib.Path("/proc/version").read_text(errors="ignore").lower()
            push_src = str(self.pub_key_path)
            if (adb_bin.endswith(".exe") or is_wsl) and shutil.which("wslpath"):
                wp = subprocess.run(["wslpath", "-w", push_src], capture_output=True, text=True, check=False)
                if wp.returncode == 0 and wp.stdout.strip():
                    push_src = wp.stdout.strip()

            if mkdir_res.returncode == 0:
                push_res = transport(
                    [*adb_cmd, "push", push_src, "/sdcard/crsm/node_beta_ed25519.pub"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                adb_pushed = (push_res.returncode == 0)
                if not adb_pushed:
                    adb_error = (push_res.stderr or push_res.stdout or "adb push failed").strip()
            else:
                adb_error = (mkdir_res.stderr or mkdir_res.stdout or "adb shell mkdir failed").strip()

            # Pull Node Alpha's Termux public key if already exported to /sdcard/crsm/node_alpha_ed25519.pub
            alpha_tmp = self.osiris_home / "node_alpha_ed25519.pub"
            pull_dst = str(alpha_tmp)
            if (adb_bin.endswith(".exe") or is_wsl) and shutil.which("wslpath"):
                wp = subprocess.run(["wslpath", "-w", pull_dst], capture_output=True, text=True, check=False)
                if wp.returncode == 0 and wp.stdout.strip():
                    pull_dst = wp.stdout.strip()
            pull_res = transport(
                [*adb_cmd, "pull", "/sdcard/crsm/node_alpha_ed25519.pub", pull_dst],
                capture_output=True,
                text=True,
                check=False,
            )
            dev_desc = describe_alpha_device(detected_model, detected_device, physical_serial=selection.physical_id)
            if pull_res.returncode == 0 and alpha_tmp.exists() and len(alpha_tmp.read_bytes()) == 32:
                reg = self.register_trusted_key(dev_desc["device_class_id"], alpha_tmp.read_bytes())
                pulled_alpha_fp = reg["fingerprint_sha256"]

            helper = pathlib.Path(__file__).resolve().parent / "remote_helpers" / "alpha_state_v1.py"
            push_cmd, probe_cmd = adb_alpha_probe_commands(adb_bin, helper, remote_dir, serial=selection.serial)
            push_helper = _run_checked(transport, push_cmd)
            probe_res = _run_checked(transport, probe_cmd) if getattr(push_helper, "returncode", 1) == 0 else None
            alpha_probe = {
                "status": "ok" if probe_res is not None and probe_res.returncode == 0 else "failed",
                "argv": probe_cmd,
            }
            staging = self.osiris_home / "incoming" / "exchanges.jsonl"
            pull_cmd = adb_ledger_pull_command(
                adb_bin, remote_dir.rstrip("/") + "/living/exchanges.jsonl", staging, self.ledger_path,
                serial=selection.serial,
            )
            evidence_chain = self._pull_remote_ledger(pull_cmd, transport)
        else:
            adb_error = selection.error
            dev_desc = describe_alpha_device("", "", physical_serial=None)

        # Enroll against explicit bridge_url (e.g. local test/mock or already-forwarded bridge) or verified ADB target.
        if selection.ok or self.bridge_url:
            enroll_res = enroll_edge_key(
                node_id=node_id,
                base_url=self.bridge_url,
                key_dir=self.osiris_home,
            )
        else:
            enroll_res = {
                "status": "SKIPPED_UNVERIFIED_TARGET",
                "reason": selection.state,
                "error": selection.error,
            }

        adb_ok = selection.ok and adb_forwarded and adb_pushed
        bridge_enrolled = enroll_res.get("status") == "ENROLLED"
        if adb_ok or (bridge_enrolled and (selection.ok or bool(self.bridge_url))):
            sync_status = "SYNCHRONIZED_AND_VERIFIED"
        elif not selection.ok:
            sync_status = selection.state
        else:
            sync_status = "ADB_SYNC_FAILED"

        receipt = {
            "sync_timestamp": datetime.now(timezone.utc).isoformat(),
            "transport": "ADB_PORT_FORWARD_AND_STORAGE",
            "source_node": node_id,
            "target_node": dev_desc["display_label"],
            "device_class_id": dev_desc["device_class_id"],
            "stable_device_id": dev_desc["stable_device_id"],
            "trust_model": dev_desc["trust_model"],
            "adb_target_state": selection.state,
            "adb_selected_serial": selection.serial,
            "adb_transport": selection.transport,
            "reconciled_transports": list(selection.reconciled_transports),
            "adb_forwarded": adb_forwarded,
            "adb_staged_sdcard": adb_pushed,
            "adb_error": adb_error,
            "public_key_sha256": pub_hash,
            "ledger_sha256": ledger_hash,
            "node_alpha_key_fingerprint": pulled_alpha_fp,
            "alpha_probe": alpha_probe,
            "evidence_chain": evidence_chain,
            "edge_bridge_enrollment": enroll_res,
            "status": sync_status,
        }
        self.receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        return receipt

    def sync_via_ssh(
        self,
        host: str = "127.0.0.1",
        port: int = 8022,
        user: Optional[str] = None,
        dest_dir: str = "~/.osiris/",
        runner: Optional[Runner] = None,
        remote_dir: str = ".osiris",
    ) -> Dict[str, Any]:
        _, pub_hash, ledger_hash = self.ensure_and_verify_local_assets()
        target = f"{user}@{host}:{dest_dir}" if user else f"{host}:{dest_dir}"
        scp_cmd = ["scp", "-o", "BatchMode=yes", "-P", str(port), str(self.pub_key_path), target]
        transport = runner or subprocess.run
        res = transport(scp_cmd, capture_output=True, text=True, timeout=10, check=False)
        ok = res.returncode == 0
        alpha_probe: Dict[str, Any] = {"status": "not_run"}
        evidence_chain = "not_pulled"
        if ok:
            helper = pathlib.Path(__file__).resolve().parent / "remote_helpers" / "alpha_state_v1.py"
            commands = ssh_alpha_probe_commands(host, port, user, helper, remote_dir)
            for command in commands[:-1]:
                _run_checked(transport, command)
            probe_res = _run_checked(transport, commands[-1])
            alpha_probe = {"status": "ok" if probe_res.returncode == 0 else "failed", "argv": commands[-1]}
            staging = self.osiris_home / "incoming" / "exchanges.jsonl"
            pull_cmd = ssh_ledger_pull_command(
                host, port, user, remote_dir.rstrip("/") + "/living/exchanges.jsonl", staging, self.ledger_path,
            )
            evidence_chain = self._pull_remote_ledger(pull_cmd, transport)
        receipt = {
            "sync_timestamp": datetime.now(timezone.utc).isoformat(),
            "transport": "SCP_SSH",
            "target": target,
            "public_key_sha256": pub_hash,
            "ledger_sha256": ledger_hash,
            "alpha_probe": alpha_probe,
            "evidence_chain": evidence_chain,
            "status": "SYNCHRONIZED_AND_VERIFIED" if ok else "SSH_TRANSPORT_FAILED",
            "error": None if ok else (res.stderr or "").strip(),
        }
        self.receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        return receipt


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="OSIRIS Dual-Substrate Ed25519 Key Sync")
    parser.add_argument("--mode", choices=["adb", "ssh"], default="adb")
    parser.add_argument("--node-id", default="node_beta_wsl_workstation")
    parser.add_argument("--serial", default=None, help="Explicit ADB serial or physical device ID")
    parser.add_argument("--expected-serial", default=None, help="Fail closed unless physical device serial matches")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8022)
    parser.add_argument("--user", default=None)
    args = parser.parse_args(argv)

    syncer = DualSubstrateKeySync()
    if args.mode == "adb":
        receipt = syncer.sync_via_adb(
            node_id=args.node_id,
            serial=args.serial,
            expected_physical_id=args.expected_serial,
        )
    else:
        receipt = syncer.sync_via_ssh(host=args.host, port=args.port, user=args.user)

    print(json.dumps(receipt, indent=2))
    return 0 if receipt["status"] == "SYNCHRONIZED_AND_VERIFIED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
