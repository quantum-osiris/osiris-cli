"""Offline, deterministic tests for Pillar 3: osiris_cli.architecture.substrate_topology."""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

import payload_gate
from osiris_cli.architecture import _shared
from osiris_cli.architecture import substrate_topology as st
from osiris_cli.key_sync import describe_alpha_device

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeDist:
    def __init__(self, version: str, direct_url: Optional[Dict[str, Any]] = None) -> None:
        self.version = version
        self._direct_url = direct_url

    def read_text(self, filename: str) -> Optional[str]:
        if filename == "direct_url.json" and self._direct_url is not None:
            return json.dumps(self._direct_url)
        return None


class _FakeMetadata:
    class PackageNotFoundError(Exception):
        pass

    def __init__(self, dist: Optional[_FakeDist]) -> None:
        self._dist = dist

    def distribution(self, name: str) -> _FakeDist:
        if self._dist is None or name != "osiris-governance":
            raise self.PackageNotFoundError(name)
        return self._dist


def test_module_python39_parseable_and_zero_stubs() -> None:
    mod_path = REPO_ROOT / "osiris_cli" / "architecture" / "substrate_topology.py"
    src = mod_path.read_text(encoding="utf-8")
    assert "\r" not in src
    ast.parse(src, filename=str(mod_path), feature_version=(3, 9))
    assert payload_gate.check_payload(src) is None


def test_pyproject_pin_reads_real_repo_and_handles_missing_or_mismatch(tmp_path: Path) -> None:
    real_pin = st.pyproject_pin(REPO_ROOT)
    assert real_pin["found"] is True
    assert real_pin["package"] == "osiris-governance"
    assert real_pin["commit"] == st.GOVERNANCE_PIN["commit"]
    assert real_pin["short"] == "91412450"
    assert real_pin["matches_governance_pin"] is True
    assert isinstance(real_pin["line"], int) and real_pin["line"] > 0

    missing_pin = st.pyproject_pin(tmp_path)
    assert missing_pin["found"] is False
    assert missing_pin["matches_governance_pin"] is False

    (tmp_path / "pyproject.toml").write_text(
        'research = [\n'
        '    "osiris-governance @ git+https://example.invalid/gov.git@' + ("a" * 40) + '",\n'
        ']\n',
        encoding="utf-8",
    )
    mismatch = st.pyproject_pin(tmp_path)
    assert mismatch["found"] is True
    assert mismatch["line"] == 2
    assert mismatch["commit"] == "a" * 40
    assert mismatch["matches_governance_pin"] is False


def test_installed_governance_detects_mismatch_missing_and_exact_match() -> None:
    # 1. Not installed
    res_missing = st.installed_governance(
        metadata=_FakeMetadata(None),
        find_spec=lambda _name: None,
    )
    assert res_missing["installed"] is False
    assert res_missing["matches_pin"] is False
    assert res_missing["module_available"] is False
    assert res_missing["store_module_available"] is False
    assert any("not installed" in r for r in res_missing["mismatch_reasons"])

    # 2. Installed at wrong commit 78b1fbe4... without alpha_beta_sync
    wrong_commit = "78b1fbe4" + ("0" * 32)
    dist_old = _FakeDist("0.2.0", {"vcs_info": {"commit_id": wrong_commit}})
    probed_names = []

    def _fake_find_spec_missing(name: str) -> Any:
        probed_names.append(name)
        return None

    res_old = st.installed_governance(
        metadata=_FakeMetadata(dist_old),
        find_spec=_fake_find_spec_missing,
    )
    assert res_old["installed"] is True
    assert res_old["version"] == "0.2.0"
    assert res_old["short"] == "78b1fbe4"
    assert res_old["module_available"] is False
    assert res_old["store_module_available"] is False
    assert res_old["matches_pin"] is False
    assert any("78b1fbe4 != pinned 91412450" in r for r in res_old["mismatch_reasons"])
    assert probed_names == [st.GOVERNANCE_PIN["module"], st.GOVERNANCE_PIN["store_module"]]

    # 3. Exact pinned match with both modules present
    dist_ok = _FakeDist("0.2.0", {"vcs_info": {"commit_id": st.GOVERNANCE_PIN["commit"]}})
    res_ok = st.installed_governance(
        metadata=_FakeMetadata(dist_ok),
        find_spec=lambda _name: object(),
    )
    assert res_ok["installed"] is True
    assert res_ok["matches_pin"] is True
    assert res_ok["module_available"] is True
    assert res_ok["store_module_available"] is True
    assert res_ok["mismatch_reasons"] == []


def test_probe_node_beta_wsl_ram_tiers_and_gpu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       16777216 kB\n"
        "MemFree:         4194304 kB\n"
        "MemAvailable:   12582912 kB\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(st, "_probe_rlimit_as_gib", lambda: None)

    def _ok_gpu(_cmd: Any, timeout: float = 5.0) -> Any:
        assert timeout == 5.0
        return (0, "NVIDIA GeForce RTX 4090, 24564\n", "")

    res = st.probe_node_beta(
        meminfo_path=meminfo,
        runner=_ok_gpu,
        proc_version_text="Linux version 6.6.87.2-microsoft-standard-WSL2",
    )
    assert res["is_wsl"] is True
    assert res["physical_host_ram_gib"]["observable"] is False
    assert res["physical_host_ram_gib"]["value_gib"] is None
    assert "WSL" in res["physical_host_ram_gib"]["source"]
    assert res["host_os_available_ram_gib"]["observable"] is False
    assert res["host_os_available_ram_gib"]["value_gib"] is None
    assert res["wsl_visible_ram_gib"]["observable"] is True
    assert res["wsl_visible_ram_gib"]["value_gib"] == 16.0
    assert res["wsl_visible_ram_gib"]["mem_available_gib"] == 12.0
    assert res["mem_available_gib"] == 12.0
    assert res["osiris_process_budget_gib"]["observable"] is False
    assert res["osiris_process_budget_gib"]["value_gib"] is None
    assert res["gpu_observable"] is True
    assert res["gpu_model"] == "NVIDIA GeForce RTX 4090"
    assert res["gpu_vram_mib"] == 24564

    # Caller-supplied RAM tiers + bare-metal Linux + missing nvidia-smi
    def _missing_gpu(_cmd: Any, timeout: float = 5.0) -> Any:
        raise FileNotFoundError("nvidia-smi")

    res_supplied = st.probe_node_beta(
        meminfo_path=meminfo,
        runner=_missing_gpu,
        physical_host_ram_gib=64.0,
        host_os_available_ram_gib=41.23456,
        process_budget_gib=8.5,
        proc_version_text="Linux version 6.8.0-generic",
    )
    assert res_supplied["is_wsl"] is False
    assert res_supplied["physical_host_ram_gib"] == {
        "value_gib": 64.0,
        "source": "caller_supplied",
        "observable": True,
    }
    assert res_supplied["host_os_available_ram_gib"]["value_gib"] == 41.235
    assert res_supplied["osiris_process_budget_gib"]["value_gib"] == 8.5
    assert res_supplied["gpu_observable"] is False
    assert res_supplied["gpu_model"] is None
    assert res_supplied["gpu_vram_mib"] is None

    # Timeout handling on nvidia-smi
    def _timeout_gpu(cmd: Any, timeout: float = 5.0) -> Any:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    res_timeout = st.probe_node_beta(
        meminfo_path=meminfo,
        runner=_timeout_gpu,
        proc_version_text="Linux version 6.8.0-generic",
    )
    assert res_timeout["is_wsl"] is False
    assert res_timeout["physical_host_ram_gib"]["observable"] is True
    assert res_timeout["physical_host_ram_gib"]["value_gib"] == 16.0
    assert res_timeout["host_os_available_ram_gib"]["value_gib"] == 12.0
    assert res_timeout["gpu_observable"] is False
    assert "timed out" in res_timeout["gpu_source"]

    with pytest.raises(ValueError):
        st.probe_node_beta(meminfo_path=meminfo, runner=_missing_gpu, physical_host_ram_gib=float("nan"))


def test_node_alpha_descriptor_and_stable_device_id() -> None:
    assert st.NODE_ALPHA["model"] == "SM-F971U1"
    assert st.NODE_ALPHA["android_release"] == "17"
    assert st.NODE_ALPHA["sdk"] == 37
    assert st.NODE_ALPHA["runtime"] == "termux"
    assert st.NODE_ALPHA["device_class_id"] == "node_alpha_fold8"
    assert st.NODE_ALPHA["stable_device_id"] is None

    assert st.stable_device_id_for("RFGLA2L296N") == "android:RFGLA2L296N"
    assert st.stable_device_id_for("FOLD8_DEV-01") == "android:FOLD8_DEV-01"

    for bad in ("", "   ", "RFG 123", " RFG123", "RFG:5555", "../etc", "a/b", "abc$def"):
        with pytest.raises(ValueError):
            st.stable_device_id_for(bad)

    # Pure mirror equality with osiris_cli.key_sync.describe_alpha_device
    for model, dev, serial in [
        ("SM-F971U1", "h8q", "RFGLA2L296N"),
        ("SM-S948U1", "canoe", "SER12345"),
        ("", "", None),
    ]:
        assert st.describe_node_alpha(model, dev, serial) == describe_alpha_device(model, dev, serial)


def test_loopback_tunnel_rules_and_validator() -> None:
    ports = {r["port"]: r for r in st.LOOPBACK_TUNNEL_RULES}
    assert set(ports.keys()) == {8022, 8080, 8788, 8790, 8765}
    assert ports[8765]["scope"] == "handset_local_only"
    assert ports[8765]["allowed"] is False

    # Allowed rules
    assert st.validate_tunnel("forward", 8022, "127.0.0.1")[0] is True
    assert st.validate_tunnel("forward", 8080, "127.0.0.1")[0] is True
    assert st.validate_tunnel("reverse", 8788, "127.0.0.1")[0] is True
    assert st.validate_tunnel("reverse", 8790, "127.0.0.1")[0] is True

    # Port 8765 always refused
    for direction in ("forward", "reverse", "none"):
        ok, reason = st.validate_tunnel(direction, 8765, "127.0.0.1")
        assert ok is False
        assert "8765" in reason

    # Non-127.0.0.1 always refused
    for host in ("0.0.0.0", "localhost", "::1", "192.168.1.10"):
        ok, _ = st.validate_tunnel("forward", 8022, host)
        assert ok is False

    # Wrong direction or unlisted port refused
    assert st.validate_tunnel("reverse", 8022, "127.0.0.1")[0] is False
    assert st.validate_tunnel("forward", 8790, "127.0.0.1")[0] is False
    assert st.validate_tunnel("forward", 9999, "127.0.0.1")[0] is False


def test_sync_security_checklist_and_static_audit() -> None:
    assert len(st.SYNC_SECURITY_CHECKLIST) == 9
    assert [item["id"] for item in st.SYNC_SECURITY_CHECKLIST] == [f"S{i}" for i in range(1, 10)]

    audit = st.checklist_audit(REPO_ROOT)
    by_id = {entry["id"]: entry for entry in audit}
    assert set(by_id.keys()) == {f"S{i}" for i in range(1, 10)}

    for sid in ("S1", "S5", "S8", "S9"):
        assert by_id[sid]["in_repo"] is True
        assert by_id[sid]["source_exists"] is True
        assert by_id[sid]["symbol_exists"] is True
        assert by_id[sid]["test_exists"] is True

    for sid in ("S2", "S3", "S4", "S6", "S7"):
        assert by_id[sid]["in_repo"] is False
        assert by_id[sid]["source_path"] == ""
        assert by_id[sid]["external_module"].startswith("osiris_governance.")

    s8_cov = by_id["S8"]["s8_secret_coverage"]
    assert s8_cov["patterns_found"] is True
    assert s8_cov["all_required_filenames_covered"] is True
    assert s8_cov["db_uris_covered"] is False
    assert any("DB URIs" in g for g in s8_cov["gaps"])


def test_topology_nodes_and_substrate_snapshot_rfc8785() -> None:
    nodes = st.topology_nodes(REPO_ROOT)
    node_ids = [n["node_id"] for n in nodes]
    assert len(node_ids) == len(set(node_ids))
    assert "substrate.node_beta" in node_ids
    assert "substrate.node_alpha" in node_ids
    assert "sync.governance_pin" in node_ids
    for port in (8022, 8080, 8788, 8790, 8765):
        assert f"substrate.tunnel.{port}" in node_ids
    for i in range(1, 10):
        assert f"sync.S{i}" in node_ids

    for spec in nodes:
        assert _shared.missing_node_keys(spec) == ()
        assert spec["layer"] in ("SUBSTRATE", "SYNC")

    snap_no_probe = st.substrate_snapshot(REPO_ROOT, probe=False)
    assert snap_no_probe["node_beta"]["probed"] is False
    assert snap_no_probe["installed_governance"]["probed"] is False
    assert _shared.is_hex64(snap_no_probe["snapshot_sha256"])

    body = {k: v for k, v in snap_no_probe.items() if k != "snapshot_sha256"}
    assert _shared.sha256_canonical(body) == snap_no_probe["snapshot_sha256"]

    snap_probed = st.substrate_snapshot(
        REPO_ROOT,
        probe=True,
        runner=lambda _cmd, timeout=5.0: (0, "Fake GPU, 8192\n", ""),
    )
    assert snap_probed["node_beta"]["gpu_model"] == "Fake GPU"
    assert snap_probed["node_beta"]["gpu_vram_mib"] == 8192
    assert _shared.is_hex64(snap_probed["snapshot_sha256"])
