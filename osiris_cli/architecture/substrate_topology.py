"""Substrate topology, loopback tunnel rules, governance pin audit, and S1-S9 sync checklist (Pillar 3).

Provides deterministic, offline-safe introspection of:
  1. Governance package pin (`pyproject.toml`) vs. runtime-installed `osiris-governance` metadata
     and submodule availability (`importlib.metadata` + `importlib.util.find_spec`; never imports
     target modules to probe them).
  2. Node Beta workstation/WSL2 four-tier RAM model + optional `nvidia-smi` GPU probe with
     injectable paths and subprocess runner (no `shell=True`, 5 s timeout).
  3. Node Alpha handset descriptor separating `stable_device_id` (`android:<serial>`) from
     informational `device_class_id` (`node_alpha_fold8`).
  4. Loopback-only (`127.0.0.1`) ADB forward/reverse tunnel allowlist, always refusing port 8765.
  5. Sync security checklist S1-S9 with static AST symbol verification and honest S8 secret/DB-URI
     coverage auditing.
  6. Architecture `NodeSpec` emission (`topology_nodes`) and RFC 8785-canonicalizable snapshots
     (`substrate_snapshot`).
"""

from __future__ import annotations

import ast
import fnmatch
import importlib.metadata as _importlib_metadata
import importlib.util as _importlib_util
import json
import math
import os
import platform
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

try:
    import resource as _resource
except ImportError:  # pragma: no cover - non-POSIX platforms
    _resource = None  # type: ignore[assignment]

from ._shared import node_spec, sha256_canonical

# ── 1. Governance Pin & Installed Package Detection ──────────────────────────

GOVERNANCE_PIN: Dict[str, str] = {
    "package": "osiris-governance",
    "commit": "91412450699f7d632382fa9b335a2fac8b540187",
    "short": "91412450",
    "module": "osiris_governance.alpha_beta_sync",
    "store_module": "osiris_governance.alpha_beta_sync_store",
    "protocol": "osiris.sync.v1",
}

_PYPROJECT_GOV_RE = re.compile(
    r"""osiris-governance\s*@\s*[^"'\s]+@([0-9a-fA-F]{40})"""
)
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def pyproject_pin(repo_root: Union[str, Path]) -> Dict[str, Any]:
    """Dynamically parse `pyproject.toml` for the pinned `osiris-governance` commit."""
    root = Path(repo_root).resolve()
    pyproject_path = root / "pyproject.toml"
    if not pyproject_path.is_file():
        return {
            "found": False,
            "source_path": "pyproject.toml",
            "line": None,
            "package": GOVERNANCE_PIN["package"],
            "commit": None,
            "short": None,
            "matches_governance_pin": False,
            "raw_spec": None,
        }

    text = pyproject_path.read_text(encoding="utf-8")
    for idx, line in enumerate(text.splitlines(), start=1):
        match = _PYPROJECT_GOV_RE.search(line)
        if match:
            commit = match.group(1).lower()
            return {
                "found": True,
                "source_path": "pyproject.toml",
                "line": idx,
                "package": GOVERNANCE_PIN["package"],
                "commit": commit,
                "short": commit[:8],
                "matches_governance_pin": commit == GOVERNANCE_PIN["commit"],
                "raw_spec": line.strip(),
            }

    return {
        "found": False,
        "source_path": "pyproject.toml",
        "line": None,
        "package": GOVERNANCE_PIN["package"],
        "commit": None,
        "short": None,
        "matches_governance_pin": False,
        "raw_spec": None,
    }


def _safe_find_spec(find_spec_fn: Callable[[str], Any], module_name: str) -> bool:
    try:
        return find_spec_fn(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError, AttributeError):
        return False


def _extract_direct_url_commit(dist: Any) -> Optional[str]:
    read_text = getattr(dist, "read_text", None)
    if not callable(read_text):
        return None
    try:
        raw = read_text("direct_url.json")
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, Mapping):
        return None
    vcs_info = data.get("vcs_info")
    if not isinstance(vcs_info, Mapping):
        return None
    commit = vcs_info.get("commit_id")
    if isinstance(commit, str) and _HEX40_RE.match(commit.lower()):
        return commit.lower()
    return None


def installed_governance(
    metadata: Any = None,
    find_spec: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Inspect installed `osiris-governance` dist-info and module specs without importing it."""
    meta_mod = metadata if metadata is not None else _importlib_metadata
    spec_fn = find_spec if find_spec is not None else _importlib_util.find_spec
    pkg = GOVERNANCE_PIN["package"]
    pinned_commit = GOVERNANCE_PIN["commit"]
    pinned_short = GOVERNANCE_PIN["short"]

    not_found_exc = getattr(meta_mod, "PackageNotFoundError", _importlib_metadata.PackageNotFoundError)
    dist = None
    try:
        dist = meta_mod.distribution(pkg)
    except not_found_exc:
        dist = None
    except Exception:  # noqa: BLE001
        dist = None

    module_available = _safe_find_spec(spec_fn, GOVERNANCE_PIN["module"])
    store_available = _safe_find_spec(spec_fn, GOVERNANCE_PIN["store_module"])

    reasons: List[str] = []
    if dist is None:
        reasons.append(f"package {pkg} is not installed in active Python environment")
        version: Optional[str] = None
        commit: Optional[str] = None
    else:
        version = str(getattr(dist, "version", "") or "") or None
        commit = _extract_direct_url_commit(dist)
        if commit is None:
            reasons.append("direct_url.json vcs_info.commit_id not present in installed dist-info")
        elif commit != pinned_commit:
            reasons.append(f"installed commit {commit[:8]} != pinned {pinned_short}")

    if not module_available:
        reasons.append(f"missing module {GOVERNANCE_PIN['module']}")
    if not store_available:
        reasons.append(f"missing store module {GOVERNANCE_PIN['store_module']}")

    matches_pin = (
        dist is not None
        and commit == pinned_commit
        and module_available
        and store_available
    )

    return {
        "installed": dist is not None,
        "package": pkg,
        "version": version,
        "commit": commit,
        "short": commit[:8] if commit else None,
        "pinned_commit": pinned_commit,
        "pinned_short": pinned_short,
        "module_available": module_available,
        "store_module_available": store_available,
        "matches_pin": matches_pin,
        "mismatch_reasons": reasons,
    }


# ── 2. Node Beta Probe (4-Tier RAM + GPU + WSL Detection) ────────────────────

def _round3(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError(f"non-finite float not permitted in RFC 8785 payload: {value!r}")
    return round(float(value), 3)


def _finite_optional(value: Optional[float], name: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number or None")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be a non-negative finite number")
    return _round3(fval)


def _parse_meminfo_kib(text: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if not parts:
            continue
        try:
            out[key.strip()] = int(parts[0])
        except ValueError:
            continue
    return out


def _detect_is_wsl(
    proc_version_path: Union[str, Path] = "/proc/version",
    proc_version_text: Optional[str] = None,
) -> bool:
    if proc_version_text is not None:
        low = proc_version_text.lower()
        return ("microsoft" in low) or ("wsl" in low)
    try:
        p = Path(proc_version_path)
        if not p.is_file():
            return False
        low = p.read_text(encoding="utf-8", errors="ignore").lower()
        return ("microsoft" in low) or ("wsl" in low)
    except OSError:
        return False


def _probe_rlimit_as_gib() -> Optional[float]:
    if _resource is None:
        return None
    try:
        soft, _hard = _resource.getrlimit(_resource.RLIMIT_AS)
    except (OSError, ValueError, AttributeError):
        return None
    if soft in (_resource.RLIM_INFINITY, -1) or soft <= 0:
        return None
    return _round3(soft / float(1024 ** 3))


def _default_nvidia_smi_runner(cmd: Sequence[str], timeout: float = 5.0) -> Tuple[int, str, str]:
    proc = subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        shell=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _invoke_runner(
    runner: Callable[..., Any],
    cmd: Sequence[str],
    timeout: float = 5.0,
) -> Tuple[int, str, str]:
    try:
        res = runner(list(cmd), timeout=timeout)
    except TypeError:
        res = runner(list(cmd))

    if isinstance(res, tuple):
        if len(res) == 3:
            return int(res[0]), str(res[1] or ""), str(res[2] or "")
        if len(res) == 2:
            return int(res[0]), str(res[1] or ""), ""
    if hasattr(res, "returncode"):
        return int(res.returncode), str(getattr(res, "stdout", "") or ""), str(getattr(res, "stderr", "") or "")
    raise TypeError(f"unsupported runner return value: {type(res).__name__}")


def _probe_gpu(runner: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    cmd = [
        "nvidia-smi",
        "--query-gpu=name,memory.total",
        "--format=csv,noheader,nounits",
    ]
    exec_fn = runner if runner is not None else _default_nvidia_smi_runner
    try:
        rc, stdout, stderr = _invoke_runner(exec_fn, cmd, timeout=5.0)
    except FileNotFoundError:
        return {
            "gpu_observable": False,
            "gpu_model": None,
            "gpu_vram_mib": None,
            "gpu_source": "unobservable: nvidia-smi binary not found",
        }
    except subprocess.TimeoutExpired:
        return {
            "gpu_observable": False,
            "gpu_model": None,
            "gpu_vram_mib": None,
            "gpu_source": "unobservable: nvidia-smi timed out after 5s",
        }
    except OSError as exc:
        return {
            "gpu_observable": False,
            "gpu_model": None,
            "gpu_vram_mib": None,
            "gpu_source": f"unobservable: nvidia-smi error ({type(exc).__name__})",
        }

    if rc != 0:
        detail = stderr.strip().splitlines()[0] if stderr.strip() else f"exit code {rc}"
        return {
            "gpu_observable": False,
            "gpu_model": None,
            "gpu_vram_mib": None,
            "gpu_source": f"unobservable: nvidia-smi failed ({detail})",
        }

    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return {
            "gpu_observable": False,
            "gpu_model": None,
            "gpu_vram_mib": None,
            "gpu_source": "unobservable: nvidia-smi returned empty output",
        }

    parts = [p.strip() for p in lines[0].split(",")]
    if len(parts) < 2 or not parts[0]:
        return {
            "gpu_observable": False,
            "gpu_model": None,
            "gpu_vram_mib": None,
            "gpu_source": "unobservable: unexpected nvidia-smi csv format",
        }

    model = parts[0]
    try:
        vram_val = float(parts[1])
        if not math.isfinite(vram_val) or vram_val < 0:
            raise ValueError("non-finite vram")
        vram_mib: Union[int, float] = int(vram_val) if vram_val.is_integer() else _round3(vram_val)
    except ValueError:
        return {
            "gpu_observable": False,
            "gpu_model": model,
            "gpu_vram_mib": None,
            "gpu_source": "unobservable: non-numeric memory.total from nvidia-smi",
        }

    return {
        "gpu_observable": True,
        "gpu_model": model,
        "gpu_vram_mib": vram_mib,
        "gpu_source": "nvidia-smi",
    }


def probe_node_beta(
    meminfo_path: Union[str, Path] = "/proc/meminfo",
    runner: Optional[Callable[..., Any]] = None,
    physical_host_ram_gib: Optional[float] = None,
    host_os_available_ram_gib: Optional[float] = None,
    process_budget_gib: Optional[float] = None,
    proc_version_path: Union[str, Path] = "/proc/version",
    proc_version_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Probe Node Beta 4-tier RAM model, WSL guest detection, and GPU via `nvidia-smi`."""
    phys_supplied = _finite_optional(physical_host_ram_gib, "physical_host_ram_gib")
    host_avail_supplied = _finite_optional(host_os_available_ram_gib, "host_os_available_ram_gib")
    proc_budget_supplied = _finite_optional(process_budget_gib, "process_budget_gib")

    is_wsl = _detect_is_wsl(proc_version_path=proc_version_path, proc_version_text=proc_version_text)

    mem_total_gib: Optional[float] = None
    mem_avail_gib: Optional[float] = None
    meminfo_err: Optional[str] = None
    mem_path = Path(meminfo_path)
    try:
        mem_text = mem_path.read_text(encoding="utf-8", errors="ignore")
        parsed = _parse_meminfo_kib(mem_text)
        if "MemTotal" in parsed:
            mem_total_gib = _round3(parsed["MemTotal"] / float(1024 * 1024))
        if "MemAvailable" in parsed:
            mem_avail_gib = _round3(parsed["MemAvailable"] / float(1024 * 1024))
    except OSError as exc:
        meminfo_err = type(exc).__name__

    # Tier 1: Physical host RAM
    if phys_supplied is not None:
        tier_physical: Dict[str, Any] = {
            "value_gib": phys_supplied,
            "source": "caller_supplied",
            "observable": True,
        }
    elif is_wsl:
        tier_physical = {
            "value_gib": None,
            "source": (
                "unobservable_from_wsl_guest: physical host RAM is hidden from inside WSL; "
                "pass physical_host_ram_gib explicitly"
            ),
            "observable": False,
        }
    elif mem_total_gib is not None:
        tier_physical = {
            "value_gib": mem_total_gib,
            "source": f"{mem_path.as_posix()}:MemTotal",
            "observable": True,
        }
    else:
        tier_physical = {
            "value_gib": None,
            "source": f"unobservable: {mem_path.as_posix()} unreadable ({meminfo_err or 'missing MemTotal'})",
            "observable": False,
        }

    # Tier 2: Host OS available RAM
    if host_avail_supplied is not None:
        tier_host_avail: Dict[str, Any] = {
            "value_gib": host_avail_supplied,
            "source": "caller_supplied",
            "observable": True,
        }
    elif is_wsl:
        tier_host_avail = {
            "value_gib": None,
            "source": (
                "unobservable_from_wsl_guest: Windows host OS available RAM is hidden from inside WSL; "
                "pass host_os_available_ram_gib explicitly"
            ),
            "observable": False,
        }
    elif mem_avail_gib is not None:
        tier_host_avail = {
            "value_gib": mem_avail_gib,
            "source": f"{mem_path.as_posix()}:MemAvailable",
            "observable": True,
        }
    else:
        tier_host_avail = {
            "value_gib": None,
            "source": f"unobservable: {mem_path.as_posix()} unreadable ({meminfo_err or 'missing MemAvailable'})",
            "observable": False,
        }

    # Tier 3: WSL / Linux guest visible RAM (MemTotal + MemAvailable)
    if mem_total_gib is not None:
        tier_wsl_visible: Dict[str, Any] = {
            "value_gib": mem_total_gib,
            "mem_available_gib": mem_avail_gib,
            "source": f"{mem_path.as_posix()}:MemTotal",
            "observable": True,
        }
    else:
        tier_wsl_visible = {
            "value_gib": None,
            "mem_available_gib": mem_avail_gib,
            "source": f"unobservable: {mem_path.as_posix()} unreadable ({meminfo_err or 'missing MemTotal'})",
            "observable": False,
        }

    # Tier 4: OSIRIS process RAM budget
    if proc_budget_supplied is not None:
        tier_proc_budget: Dict[str, Any] = {
            "value_gib": proc_budget_supplied,
            "source": "caller_supplied",
            "observable": True,
        }
    else:
        rlimit_gib = _probe_rlimit_as_gib()
        if rlimit_gib is not None:
            tier_proc_budget = {
                "value_gib": rlimit_gib,
                "source": "rlimit_as",
                "observable": True,
            }
        else:
            tier_proc_budget = {
                "value_gib": None,
                "source": (
                    "unbounded: RLIMIT_AS is RLIM_INFINITY and osiris_hardware_mesh.py "
                    "defines no process RAM cap"
                ),
                "observable": False,
            }

    gpu_info = _probe_gpu(runner=runner)

    return {
        "probed": True,
        "arch": platform.machine().lower(),
        "cpu_cores": int(os.cpu_count() or 1),
        "is_wsl": is_wsl,
        "physical_host_ram_gib": tier_physical,
        "host_os_available_ram_gib": tier_host_avail,
        "wsl_visible_ram_gib": tier_wsl_visible,
        "osiris_process_budget_gib": tier_proc_budget,
        "mem_available_gib": mem_avail_gib,
        "gpu_observable": gpu_info["gpu_observable"],
        "gpu_model": gpu_info["gpu_model"],
        "gpu_vram_mib": gpu_info["gpu_vram_mib"],
        "gpu_source": gpu_info["gpu_source"],
    }


# ── 3. Node Alpha Descriptor & Stable Physical Device ID ─────────────────────

NODE_ALPHA: Dict[str, Any] = {
    "model": "SM-F971U1",
    "android_release": "17",
    "sdk": 37,
    "runtime": "termux",
    "device_class_id": "node_alpha_fold8",
    "stable_device_id": None,
    "trust_model": "ed25519_key_binding_only",
}


def stable_device_id_for(serial: str) -> str:
    """Build canonical `android:<serial>` stable physical device ID, rejecting malformed serials."""
    if not isinstance(serial, str) or not serial:
        raise ValueError("device serial must be a non-empty string")
    if serial != serial.strip() or any(ch.isspace() for ch in serial):
        raise ValueError(f"device serial must not contain whitespace: {serial!r}")
    if ".." in serial or not _SERIAL_RE.fullmatch(serial):
        raise ValueError(f"device serial contains unsupported characters: {serial!r}")
    return f"android:{serial}"


def describe_node_alpha(
    model: str = "SM-F971U1",
    device: str = "",
    physical_serial: Optional[str] = None,
) -> Dict[str, Any]:
    """Pure mirror of `osiris_cli.key_sync.describe_alpha_device` (no cryptography import)."""
    m = (model or "").strip()
    d = (device or "").strip()
    m_up = m.upper()
    d_low = d.lower()
    if m_up.startswith("SM-F971") or d_low.startswith("h8q"):
        class_id = "node_alpha_fold8"
        label = f"Node Alpha (Samsung Galaxy Z Fold 8 - {m or 'SM-F971U1'})"
    elif m_up.startswith("SM-S948") or d_low.startswith("canoe"):
        class_id = "node_alpha_s26_ultra"
        label = f"Node Alpha (Samsung Galaxy S26 Ultra - {m or 'SM-S948U1'})"
    elif m or d:
        raw = re.sub(r"[^a-z0-9]+", "_", (m or d).lower()).strip("_") or "unknown"
        lbl = f"{m} / {d}" if (m and d and m.lower() != d.lower()) else (m or d)
        class_id = f"node_alpha_{raw}"
        label = f"Node Alpha ({lbl})"
    else:
        class_id = "node_alpha_unknown"
        label = "Node Alpha (OFFLINE / UNKNOWN)"

    stable_id = stable_device_id_for(physical_serial) if physical_serial is not None else None
    return {
        "stable_device_id": stable_id,
        "device_class_id": class_id,
        "display_label": label,
        "trust_model": "ed25519_key_binding_only",
    }


# ── 4. Loopback Tunnel Rules & Validator ─────────────────────────────────────

LOOPBACK_TUNNEL_RULES: Tuple[Dict[str, Any], ...] = (
    {
        "direction": "forward",
        "port": 8022,
        "host": "127.0.0.1",
        "service": "Termux sshd",
        "scope": "adb_forward_loopback",
        "allowed": True,
        "source_path": "osiris_cli/sync_bridge.py",
        "symbol": "DualNodeSyncBridge.check_ssh_listener",
    },
    {
        "direction": "forward",
        "port": 8080,
        "host": "127.0.0.1",
        "service": "Node Alpha edge bridge",
        "scope": "adb_forward_loopback",
        "allowed": True,
        "source_path": "osiris_cli/edge_provisioner.py",
        "symbol": "discover_edge_topology",
    },
    {
        "direction": "reverse",
        "port": 8788,
        "host": "127.0.0.1",
        "service": "OSIRIS capsule bridge",
        "scope": "adb_reverse_loopback",
        "allowed": True,
        "source_path": "osiris_cli/execution_capsule.py",
        "symbol": "dispatch_capsule_cli",
    },
    {
        "direction": "reverse",
        "port": 8790,
        "host": "127.0.0.1",
        "service": "OSIRIS mobile CLI worker",
        "scope": "adb_reverse_loopback",
        "allowed": True,
        "source_path": "osiris_cli/mobile_cli_worker.py",
        "symbol": "create_server",
    },
    {
        "direction": "none",
        "port": 8765,
        "host": "127.0.0.1",
        "service": "OSIRIS IDE API",
        "scope": "handset_local_only",
        "allowed": False,
        "source_path": "osiris_cli/ide_api.py",
        "symbol": "serve",
    },
)


def validate_tunnel(direction: str, port: int, host: str = "127.0.0.1") -> Tuple[bool, str]:
    """Validate an ADB tunnel request against `LOOPBACK_TUNNEL_RULES` (127.0.0.1 only, 8765 refused)."""
    if host != "127.0.0.1":
        return False, f"refused non-loopback host {host!r}; only 127.0.0.1 is permitted"
    if isinstance(port, bool) or not isinstance(port, int):
        return False, f"refused invalid port {port!r}; integer port required"
    if port == 8765:
        return False, "refused port 8765: OSIRIS IDE API is handset_local_only and must never be tunneled"
    if direction not in ("forward", "reverse"):
        return False, f"refused direction {direction!r}; must be 'forward' or 'reverse'"

    for rule in LOOPBACK_TUNNEL_RULES:
        if rule["port"] == port:
            if not rule["allowed"]:
                return False, f"refused port {port}: scope={rule['scope']} is disallowed"
            if rule["direction"] != direction:
                return (
                    False,
                    f"refused {direction} on port {port}: only {rule['direction']} is allowed for {rule['service']}",
                )
            return True, f"allowed {direction} loopback tunnel on 127.0.0.1:{port} ({rule['service']})"

    return False, f"refused unlisted port {port}; not present in LOOPBACK_TUNNEL_RULES"


# ── 5. Sync Security Checklist (S1..S9) & Static Audit ───────────────────────

SYNC_SECURITY_CHECKLIST: Tuple[Dict[str, Any], ...] = (
    {
        "id": "S1",
        "title": "Truthful key security level",
        "requirement": (
            "Report Android KeyInfo.getSecurityLevel() honestly; software-backed "
            "APP_PRIVATE_SOFTWARE_ED25519 keys must always assert hardware_backed=false."
        ),
        "source_path": "osiris_cli/vaultmind_gate.py",
        "symbol": "KeyStorageAttestation",
        "test_path": "tests/test_vaultmind_pqc_pipeline.py",
        "external_module": "",
    },
    {
        "id": "S2",
        "title": "Mutual authentication",
        "requirement": (
            "Require mutual cryptographic peer authentication between Node Alpha and Node Beta "
            "for osiris.sync.v1 transfers."
        ),
        "source_path": "",
        "symbol": "",
        "test_path": "",
        "external_module": "osiris_governance.alpha_beta_sync",
    },
    {
        "id": "S3",
        "title": "Chain-tip replay defense",
        "requirement": (
            "Bind osiris.sync.v1 sync envelopes to the verified ledger chain tip so replayed "
            "or truncated sequences fail closed."
        ),
        "source_path": "",
        "symbol": "",
        "test_path": "",
        "external_module": "osiris_governance.alpha_beta_sync",
    },
    {
        "id": "S4",
        "title": "Decimal-string timestamp_ns / monotonic_nonce",
        "requirement": (
            "Encode high-precision timestamp_ns and monotonic_nonce as decimal strings "
            "to preserve IEEE-754 / RFC 8785 integer precision across substrates."
        ),
        "source_path": "",
        "symbol": "",
        "test_path": "",
        "external_module": "osiris_governance.alpha_beta_sync",
    },
    {
        "id": "S5",
        "title": "Conflict quarantine",
        "requirement": (
            "Isolate inconclusive or conflicting sync/promotion candidates in a fail-closed "
            "quarantine queue requiring explicit human operator resolution."
        ),
        "source_path": "osiris_cli/quarantine.py",
        "symbol": "QuarantineQueue",
        "test_path": "tests/test_wave2_capabilities.py",
        "external_module": "",
    },
    {
        "id": "S6",
        "title": "Quarantine prefix staging ($OSIRIS_HOME/.quarantine/<sha256_prefix>/)",
        "requirement": (
            "Stage incoming cross-substrate bundles under $OSIRIS_HOME/.quarantine/<sha256_prefix>/ "
            "before manifest and AST inspection."
        ),
        "source_path": "",
        "symbol": "",
        "test_path": "",
        "external_module": "osiris_governance.alpha_beta_sync_store",
    },
    {
        "id": "S7",
        "title": "Cert-preserving rollback",
        "requirement": (
            "Support rollback to a prior verified revision without stripping or invalidating "
            "enrolled node certificates and key bindings."
        ),
        "source_path": "",
        "symbol": "",
        "test_path": "",
        "external_module": "osiris_governance.alpha_beta_sync",
    },
    {
        "id": "S8",
        "title": "Default-deny secret exclusion",
        "requirement": (
            "Refuse reading, hashing, or staging secret-matching files (.env*, *apikey*.json, "
            "*.pem, *.key) and database connection URIs."
        ),
        "source_path": "osiris_cli/sync/cli.py",
        "symbol": "FORBIDDEN_SECRET_PATTERNS",
        "test_path": "tests/test_sync_cli.py",
        "external_module": "",
    },
    {
        "id": "S9",
        "title": "Pre-promotion RFC 8785 + SYS-025 AST check",
        "requirement": (
            "Require RFC 8785 canonical digest verification and SYS-025 fail-closed AST / "
            "placeholder rejection before promoting cross-node payloads."
        ),
        "source_path": "payload_gate.py",
        "symbol": "check_payload",
        "test_path": "tests/test_production_synth_and_r0_r4.py",
        "external_module": "",
    },
)

_S8_REQUIRED_FILENAMES: Tuple[Tuple[str, str], ...] = (
    (".env*", ".env"),
    (".env.*", ".env.local"),
    ("*apikey*.json", "my_apikey_prod.json"),
    ("*.pem", "node_key.pem"),
    ("*.key", "private.key"),
)
_S8_DB_URI_SAMPLES: Tuple[str, ...] = (
    "postgres://user:pass@host/db",
    "postgresql://user:pass@host/db",
    "mysql://user:pass@host/db",
    "mongodb://user:pass@host/db",
    "redis://:pass@host:6379/0",
)


def _ast_symbol_exists(file_path: Path, symbol: str) -> bool:
    if not file_path.is_file() or not symbol:
        return False
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except (OSError, SyntaxError):
        return False

    parts = symbol.split(".")
    body: Sequence[ast.stmt] = tree.body
    for depth, part in enumerate(parts):
        found_node = None
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == part:
                found_node = node
                break
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == part:
                        found_node = node
                        break
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == part:
                    found_node = node
                    break
            if found_node is not None:
                break
        if found_node is None:
            return False
        if depth < len(parts) - 1:
            if isinstance(found_node, ast.ClassDef):
                body = found_node.body
            else:
                return False
    return True


def _extract_string_tuple_constant(file_path: Path, const_name: str) -> Optional[Tuple[str, ...]]:
    if not file_path.is_file():
        return None
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except (OSError, SyntaxError):
        return None
    for node in tree.body:
        val_node = None
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == const_name:
                    val_node = node.value
                    break
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == const_name:
                val_node = node.value
        if val_node is not None and isinstance(val_node, (ast.Tuple, ast.List, ast.Set)):
            items: List[str] = []
            for elt in val_node.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    items.append(elt.value)
            return tuple(items)
    return None


def _audit_s8_patterns(repo_root: Path) -> Dict[str, Any]:
    cli_path = repo_root / "osiris_cli" / "sync" / "cli.py"
    patterns = _extract_string_tuple_constant(cli_path, "FORBIDDEN_SECRET_PATTERNS")
    if patterns is None:
        return {
            "patterns_found": False,
            "pattern_count": 0,
            "required_patterns": {label: False for label, _ in _S8_REQUIRED_FILENAMES},
            "all_required_filenames_covered": False,
            "db_uris_covered": False,
            "gaps": ["FORBIDDEN_SECRET_PATTERNS not found in osiris_cli/sync/cli.py"],
        }

    low_patterns = tuple(p.lower() for p in patterns)
    coverage: Dict[str, bool] = {}
    gaps: List[str] = []
    for label, sample in _S8_REQUIRED_FILENAMES:
        matched = any(fnmatch.fnmatchcase(sample.lower(), pat) for pat in low_patterns)
        coverage[label] = matched
        if not matched:
            gaps.append(f"FORBIDDEN_SECRET_PATTERNS does not cover {label} (sample {sample!r})")

    db_uri_covered = all(
        any(fnmatch.fnmatchcase(uri.lower(), pat) for pat in low_patterns)
        for uri in _S8_DB_URI_SAMPLES
    )
    if not db_uri_covered:
        gaps.append(
            "FORBIDDEN_SECRET_PATTERNS matches filenames only and does not screen DB URIs "
            "(postgres://, postgresql://, mysql://, mongodb://, redis://)"
        )

    return {
        "patterns_found": True,
        "pattern_count": len(patterns),
        "required_patterns": coverage,
        "all_required_filenames_covered": all(coverage.values()),
        "db_uris_covered": db_uri_covered,
        "gaps": gaps,
    }


def checklist_audit(repo_root: Union[str, Path]) -> List[Dict[str, Any]]:
    """Statically audit S1-S9 symbol presence in `repo_root` plus S8 secret/DB-URI coverage."""
    root = Path(repo_root).resolve()
    results: List[Dict[str, Any]] = []
    for item in SYNC_SECURITY_CHECKLIST:
        src = str(item.get("source_path") or "")
        sym = str(item.get("symbol") or "")
        test_path = str(item.get("test_path") or "")
        ext_mod = str(item.get("external_module") or "")

        if src:
            src_file = root / src
            source_exists = src_file.is_file()
            symbol_exists = _ast_symbol_exists(src_file, sym) if (source_exists and sym) else False
        else:
            source_exists = False
            symbol_exists = False

        test_exists = bool(test_path) and (root / test_path).is_file()

        entry: Dict[str, Any] = {
            "id": item["id"],
            "title": item["title"],
            "in_repo": bool(src),
            "source_path": src,
            "symbol": sym,
            "external_module": ext_mod,
            "source_exists": source_exists,
            "symbol_exists": symbol_exists,
            "test_path": test_path,
            "test_exists": test_exists,
        }
        if item["id"] == "S8":
            entry["s8_secret_coverage"] = _audit_s8_patterns(root)
        results.append(entry)
    return results


# ── 6. Architecture NodeSpecs & Substrate Snapshot ───────────────────────────

_TUNNEL_TESTS: Dict[int, str] = {
    8022: "tests/test_github_and_sync_bridges.py",
    8080: "tests/test_edge_provisioning_and_e0_e3.py",
    8788: "tests/test_rc1_rfc8785_and_capsule.py",
    8790: "tests/test_mobile_cli_worker.py",
    8765: "tests/test_ide_api.py",
}


def topology_nodes(repo_root: Union[str, Path]) -> List[Dict[str, Any]]:
    """Emit Pillar-3 architecture `NodeSpec` dicts (SUBSTRATE + SYNC + governance pin)."""
    pin_info = pyproject_pin(repo_root)
    nodes: List[Dict[str, Any]] = [
        node_spec(
            node_id="substrate.node_beta",
            layer="SUBSTRATE",
            title="Node Beta workstation / WSL2 4-tier RAM and GPU substrate",
            source_path="osiris_hardware_mesh.py",
            symbol="HardwareMeshDetector.detect",
            test_path="tests/test_arch_substrate_topology.py",
            substrate_role="workstation_beta",
        ),
        node_spec(
            node_id="substrate.node_alpha",
            layer="SUBSTRATE",
            title="Node Alpha handset descriptor (SM-F971U1 / Termux, separate stable_device_id)",
            source_path="osiris_cli/key_sync.py",
            symbol="describe_alpha_device",
            test_path="tests/test_arch_substrate_topology.py",
            substrate_role="mobile_edge_alpha",
            device_class_id=NODE_ALPHA["device_class_id"],
        ),
    ]

    for rule in LOOPBACK_TUNNEL_RULES:
        port = rule["port"]
        nodes.append(
            node_spec(
                node_id=f"substrate.tunnel.{port}",
                layer="SUBSTRATE",
                title=f"Loopback tunnel {rule['direction']} 127.0.0.1:{port} ({rule['service']})",
                source_path=rule["source_path"],
                symbol=rule["symbol"],
                test_path=_TUNNEL_TESTS.get(port, ""),
                direction=rule["direction"],
                port=port,
                host=rule["host"],
                scope=rule["scope"],
                allowed=rule["allowed"],
            )
        )

    nodes.append(
        node_spec(
            node_id="sync.governance_pin",
            layer="SYNC",
            title=f"osiris-governance pin ({GOVERNANCE_PIN['short']}) for {GOVERNANCE_PIN['protocol']}",
            source_path="osiris_cli/sync/cli.py",
            symbol="run_sync_command",
            test_path="tests/test_sync_cli.py",
            governance_pin=dict(GOVERNANCE_PIN),
            pyproject_pin=pin_info,
        )
    )

    for item in SYNC_SECURITY_CHECKLIST:
        extra: Dict[str, Any] = {
            "checklist_id": item["id"],
            "requirement": item["requirement"],
        }
        if item.get("external_module"):
            extra["external_module"] = item["external_module"]
        nodes.append(
            node_spec(
                node_id=f"sync.{item['id']}",
                layer="SYNC",
                title=f"{item['id']}: {item['title']}",
                source_path=item["source_path"],
                symbol=item["symbol"],
                test_path=item["test_path"],
                **extra,
            )
        )

    return nodes


def substrate_snapshot(
    repo_root: Union[str, Path],
    probe: bool = True,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Build an RFC 8785-serializable snapshot of substrate topology, governance pin, and S1-S9 audit."""
    root = Path(repo_root).resolve()
    body: Dict[str, Any] = {
        "governance_pin": dict(GOVERNANCE_PIN),
        "pyproject_pin": pyproject_pin(root),
        "installed_governance": (
            installed_governance()
            if probe
            else {"probed": False, "reason": "probe=False"}
        ),
        "node_beta": (
            probe_node_beta(runner=runner)
            if probe
            else {"probed": False, "reason": "probe=False"}
        ),
        "node_alpha": dict(NODE_ALPHA),
        "loopback_tunnels": [dict(rule) for rule in LOOPBACK_TUNNEL_RULES],
        "sync_security_checklist": [dict(item) for item in SYNC_SECURITY_CHECKLIST],
        "checklist_audit": checklist_audit(root),
    }
    snap = dict(body)
    snap["snapshot_sha256"] = sha256_canonical(body)
    return snap
