"""Bring the local Ollama mentor up when the OSIRIS console starts.

`ensure_ollama()` is called once from `boot_repl()`:

1. If the configured Ollama endpoint answers, nothing is started.
2. If it is a loopback endpoint and does not answer, `ollama serve` is launched detached
   (its output goes to ``$OSIRIS_HOME/logs/ollama-serve.log``) and polled for a few seconds.
3. Installed and missing models are reported. **Model downloads never happen automatically.**
   A missing model is named, with the exact operator command that would fetch it; the console
   still starts and stays usable, including when Ollama is absent.
4. Every start prints one status line (installed N/M, an operator-authorized pull already in
   flight, last failures), so a re-exec after /update says what is going on.

Model-acquisition invariant for this module (SYS-025 boundary):

    MODEL_DISCOVERY       permitted
    INSTALLED_MODEL_LOAD  permitted
    LOCAL_INFERENCE       permitted
    MODEL_DOWNLOAD        denied without explicit operator authorization
    MODEL_UPDATE          denied without explicit operator authorization
    MODEL_REMOVAL         denied without explicit operator authorization

Authorization is an explicit attended command, never a default and never the mere presence of
an environment variable. The only path that may download is::

    python -m osiris_cli.ollama_bootstrap --pull --authorize-download <model>...

which asks for confirmation on a terminal and refuses models outside ``OSIRIS_OLLAMA_MODELS``
when that allowlist is set. ``OSIRIS_OLLAMA_AUTOPULL`` can no longer enable boot-time pulls;
``=0`` remains valid and is now redundant.

Environment:
    OSIRIS_OLLAMA            endpoint (default http://localhost:11434)
    OSIRIS_OLLAMA_AUTOSTART  0 disables starting `ollama serve`
    OSIRIS_OLLAMA_AUTOPULL   accepted for compatibility; automatic pulls are disabled
    OSIRIS_OLLAMA_MODELS     installed-model set and acquisition allowlist

Nothing here runs under pytest, and a remote endpoint is never started or pulled into.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

# Sized for a 12 GB GPU / ~13 GB WSL host: every model here runs locally. Larger tags such as
# nemotron:70b (43 GB) are left out on purpose; add them through OSIRIS_OLLAMA_MODELS.
DEFAULT_MODELS: tuple[str, ...] = (
    "gemma3:1b",
    "gemma3:4b",
    "qwen2.5-coder:7b",
    "qwen3:8b",
    "mistral:7b",
    "nemotron-mini:4b",
    "llama3.2:3b",
    "codestral:22b",
)

# Approximate download size in GB (~= resident memory when loaded). Used only to fit the
# default set to the device and to pull smallest-first.
MODEL_SIZE_GB: dict[str, float] = {
    "gemma3:1b": 0.8,
    "llama3.2:3b": 2.0,
    "nemotron-mini:4b": 2.7,
    "gemma3:4b": 3.3,
    "mistral:7b": 4.4,
    "qwen2.5-coder:7b": 4.7,
    "qwen3:8b": 5.2,
    "codestral:22b": 12.6,
}
_DISK_RESERVE_GB = 2.0

_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _base() -> str:
    return os.environ.get("OSIRIS_OLLAMA", "http://localhost:11434").rstrip("/")


def _home() -> Path:
    raw = os.environ.get("OSIRIS_HOME")
    return (Path(raw).expanduser() if raw else Path.home() / ".osiris").resolve()


def _enabled(name: str) -> bool:
    return os.environ.get(name, "1").strip().lower() not in ("0", "false", "no", "off")


def desired_models() -> List[str]:
    raw = os.environ.get("OSIRIS_OLLAMA_MODELS")
    if raw is not None:
        return [m.strip() for m in raw.split(",") if m.strip()]
    return list(DEFAULT_MODELS)


AUTHORIZATION_TOKEN = "operator-attended"


class ModelAcquisitionDenied(PermissionError):
    """A model download was attempted without an explicit operator-authorized request."""


def acquisition_denial(models: Sequence[str]) -> Optional[str]:
    """Why `models` may not be acquired, or None when they respect the allowlist.

    `OSIRIS_OLLAMA_MODELS`, when set, is an allowlist as well as a status list: a model
    outside it is refused even for an attended request. An empty or malformed list
    therefore denies everything rather than allowing everything.
    """
    if not models:
        return "no models requested"
    raw = os.environ.get("OSIRIS_OLLAMA_MODELS")
    if raw is None:
        return None
    allowed = [m.strip() for m in raw.split(",") if m.strip()]
    extra = [m for m in models if m not in allowed]
    if extra:
        return (f"{', '.join(extra)} outside OSIRIS_OLLAMA_MODELS "
                f"({', '.join(allowed) or 'empty'})")
    return None


def require_acquisition_authorization(models: Sequence[str], *,
                                     authorization: Optional[str]) -> None:
    """Fail closed unless the caller is the explicit attended CLI path.

    There is no environment variable that satisfies this on its own. Boot code and
    library callers pass no token and are always denied.
    """
    if authorization != AUTHORIZATION_TOKEN:
        raise ModelAcquisitionDenied(
            "model acquisition requires an explicit operator request; run "
            "`python -m osiris_cli.ollama_bootstrap --pull --authorize-download <model>` "
            "from an attended terminal"
        )
    denial = acquisition_denial(models)
    if denial:
        raise ModelAcquisitionDenied(denial)


def _ram_gb() -> Optional[float]:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _vram_gb() -> float:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return 0.0
    try:
        out = subprocess.run([exe, "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=3).stdout
        return sum(float(x) for x in out.split()) / 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def _ram_available_gb() -> Optional[float]:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass
    return _ram_gb()


def _free_vram_gb() -> float:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return 0.0
    try:
        out = subprocess.run(
            [exe, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
        return sum(float(x) for x in out.split()) / 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def memory_budget_gb() -> Optional[float]:
    """Usable model memory: 85% of RAM plus GPU memory; None when RAM is unknown."""
    ram = _ram_gb()
    return None if ram is None else 0.85 * ram + _vram_gb()


def select_memory_fitted_model(
    installed: Sequence[str],
    *,
    preferred_order: Sequence[str] = (
        "qwen3:8b",
        "qwen2.5-coder:7b",
        "mistral:7b",
        "gemma3:4b",
        "nemotron-mini:4b",
        "llama3.2:3b",
        "gemma3:1b",
    ),
    mem_avail_gb: Optional[float] = None,
    free_vram_gb: Optional[float] = None,
    sizes: Optional[Dict[str, float]] = None,
) -> Optional[str]:
    """Select the highest-priority installed model whose weights fit live free RAM + VRAM."""
    if not installed:
        return None
    size_table = MODEL_SIZE_GB if sizes is None else sizes
    ram_free = _ram_available_gb() if mem_avail_gb is None else mem_avail_gb
    vram_free = _free_vram_gb() if free_vram_gb is None else free_vram_gb
    usable_gb = None if ram_free is None else max(0.0, 0.85 * float(ram_free) + float(vram_free))

    norm_installed = {name if ":" in name else f"{name}:latest": name for name in installed}
    ordered_candidates: List[str] = []
    for pref in preferred_order:
        key = pref if ":" in pref else f"{pref}:latest"
        if key in norm_installed and norm_installed[key] not in ordered_candidates:
            ordered_candidates.append(norm_installed[key])
    for name in installed:
        if name not in ordered_candidates:
            ordered_candidates.append(name)

    for candidate in ordered_candidates:
        est_size = size_table.get(candidate)
        if est_size is None or usable_gb is None or est_size <= usable_gb:
            return candidate
    return None


def _models_dir() -> Path:
    raw = os.environ.get("OLLAMA_MODELS")
    d = Path(raw).expanduser() if raw else Path.home() / ".ollama"
    while not d.exists() and d != d.parent:
        d = d.parent
    return d


def free_disk_gb() -> Optional[float]:
    try:
        return shutil.disk_usage(_models_dir()).free / 1024 ** 3
    except OSError:
        return None


def plan_pull(missing: Sequence[str], mem_gb: Optional[float], disk_gb: Optional[float],
              sizes: Optional[dict] = None) -> tuple[List[str], List[str]]:
    """Order `missing` smallest-first and drop what does not fit. Returns (pull, skipped notes)."""
    sizes = MODEL_SIZE_GB if sizes is None else sizes
    pull: List[str] = []
    skipped: List[str] = []
    room = None if disk_gb is None else disk_gb - _DISK_RESERVE_GB
    for m in sorted(missing, key=lambda m: sizes.get(m, 0.0)):
        size = sizes.get(m)
        if size is not None and mem_gb is not None and size > mem_gb:
            skipped.append(f"{m} (~{size:g} GB > {mem_gb:.1f} GB memory)")
            continue
        if size is not None and room is not None:
            if size > room:
                skipped.append(f"{m} (~{size:g} GB > {max(room, 0):.1f} GB free disk)")
                continue
            room -= size
        pull.append(m)
    return pull, skipped


def is_loopback(base: str) -> bool:
    host = urllib.parse.urlparse(base).hostname or ""
    return host in _LOOPBACK


def reachable(base: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(base + "/api/version", timeout=timeout) as r:
            return isinstance(json.load(r), dict)
    except (OSError, ValueError):
        return False


def installed_models(base: str, timeout: float = 3.0) -> Optional[List[str]]:
    """Installed model names, or None when the listing cannot be read."""
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=timeout) as r:
            models = json.load(r).get("models", [])
        return [m["name"] for m in models if isinstance(m.get("name"), str)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def missing_models(wanted: Sequence[str], have: Sequence[str]) -> List[str]:
    """Models in `wanted` not present in `have`; a bare name matches its `:latest` tag."""
    norm = {h if ":" in h else h + ":latest" for h in have}
    return [w for w in wanted if (w if ":" in w else w + ":latest") not in norm]


def _detached(cmd: List[str], log: Path) -> subprocess.Popen:
    log.parent.mkdir(parents=True, exist_ok=True)
    fh = open(log, "ab")  # noqa: SIM115 - handed to the child, which outlives this call
    try:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                start_new_session=True)
    finally:
        fh.close()


def start_server(base: str, wait_s: float = 8.0,
                 which: Callable[[str], Optional[str]] = shutil.which) -> str:
    """Start `ollama serve` for a loopback endpoint. Returns a one-line status."""
    exe = which("ollama")
    if not exe:
        return "ollama is not installed (https://ollama.com/download)"
    env_host = urllib.parse.urlparse(base).netloc
    proc_env = dict(os.environ, OLLAMA_HOST=env_host) if env_host else None
    log = _home() / "logs" / "ollama-serve.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as fh:
        subprocess.Popen([exe, "serve"], stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                         start_new_session=True, env=proc_env)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if reachable(base, timeout=0.5):
            return f"started `ollama serve` at {base}"
        time.sleep(0.25)
    return f"`ollama serve` launched but not answering yet at {base} (log: {log})"


def _lock_path() -> Path:
    return _home() / "run" / "ollama-pull.lock"


def _state_path() -> Path:
    return _home() / "run" / "ollama-pull.state.json"


def _result_path() -> Path:
    return _home() / "run" / "ollama-pull.last.json"


def _pull_log() -> Path:
    return _home() / "logs" / "ollama-pull.log"


def _write_pull_state(payload: Dict[str, Any]) -> None:
    sp = _state_path()
    try:
        sp.parent.mkdir(parents=True, exist_ok=True)
        tmp = sp.parent / f".{sp.name}.tmp.{os.getpid()}"
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(str(tmp), str(sp))
    except OSError:
        pass


def _cleanup_stale_pull_files() -> None:
    for p in (_lock_path(), _state_path()):
        try:
            p.unlink()
        except OSError:
            pass


def _puller_pid() -> Optional[int]:
    """PID of a live background puller, else None (auto-reaping stale PID lock/state files)."""
    lock = _lock_path()
    try:
        pid = int(lock.read_text().strip())
    except (OSError, ValueError):
        return None
    if pid <= 0:
        _cleanup_stale_pull_files()
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        _cleanup_stale_pull_files()
        return None
    except PermissionError:
        return pid
    return pid


def _puller_running() -> bool:
    return _puller_pid() is not None


def pull_in_progress() -> Optional[int]:
    """PID of the background model puller while it runs, else None. The REPL holds its prewarm
    while one runs: loading a model during a pull starved the Fold8 and Ollama answered HTTP 500
    (2026-12-05)."""
    return _puller_pid()


def pull_state() -> Optional[Dict[str, Any]]:
    """Structured download lifecycle state while a puller is alive; None when idle or stale."""
    pid = _puller_pid()
    if pid is None:
        return None
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("pid", pid)
            return data
    except (OSError, ValueError):
        pass
    return {"active_model": None, "pending_models": [], "pid": pid, "schema": "osiris.ollama.pull.state.v1"}


def is_model_pulling(model: Optional[str] = None) -> bool:
    """True if any download is active (when `model` is None) or if `model` is active/queued."""
    st = pull_state()
    if st is None:
        return False
    if not model:
        return True
    target = model if ":" in model else f"{model}:latest"
    active = st.get("active_model")
    pending = st.get("pending_models") or []
    candidates = ([active] if isinstance(active, str) else []) + [
        p for p in pending if isinstance(p, str)
    ]
    if not candidates:
        return True
    return any((c if ":" in c else f"{c}:latest") == target for c in candidates)


def last_failures() -> List[str]:
    try:
        data = json.loads(_result_path().read_text())
        return [m for m in data.get("failed", []) if isinstance(m, str)]
    except (OSError, ValueError, AttributeError):
        return []


def spawn_puller(models: Sequence[str], *,
                 authorization: Optional[str] = None) -> Optional[str]:
    """Pull `models` in one detached process after an explicit operator request."""
    require_acquisition_authorization(models, authorization=authorization)
    if _puller_running():
        return None
    proc = _detached([sys.executable, "-m", "osiris_cli.ollama_bootstrap", "--pull", *models],
                     _pull_log())
    lock = _lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(proc.pid))
    _write_pull_state(
        {
            "active_model": models[0],
            "completed_models": [],
            "failed_models": [],
            "pending_models": list(models),
            "pid": proc.pid,
            "schema": "osiris.ollama.pull.state.v1",
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
    )
    return (f"pulling {len(models)} model(s) in the background, smallest first: {', '.join(models)} "
            f"(progress: tail -f {_pull_log()})")


def ensure_ollama(base: Optional[str] = None, spawn: bool = True) -> List[str]:
    """Start Ollama and queue missing models if allowed. Returns status lines to print.

    With ``spawn=False`` nothing is started or pulled; the lines only describe the state
    (used by ``/ollama``).
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and spawn:
        return []
    base = (base or _base()).rstrip("/")
    notes: List[str] = []
    up = reachable(base)
    if not up:
        if not is_loopback(base):
            return [f"Ollama at {base} is not answering (remote endpoint; not started from here)"]
        if not spawn or not _enabled("OSIRIS_OLLAMA_AUTOSTART"):
            return [f"Ollama is not running at {base} (OSIRIS starts it on launch unless "
                    f"OSIRIS_OLLAMA_AUTOSTART=0)"]
        notes.append(start_server(base))
        up = reachable(base)
        if not up:
            return notes
    have = installed_models(base)
    if have is None:
        return notes + [f"Ollama up at {base}, but its model list could not be read"]
    wanted = desired_models()
    missing = missing_models(wanted, have)
    notes.append(f"Ollama up at {base} · {len(wanted) - len(missing)}/{len(wanted)} models installed")
    if not missing or not is_loopback(base):
        return notes
    pid = _puller_pid()
    if pid is not None:
        notes.append(f"operator-authorized pull in progress (pid {pid}): {', '.join(missing)} "
                     f"(progress: tail -f {_pull_log()})")
        return notes
    failed = [m for m in last_failures() if m in missing]
    if failed:
        notes.append(f"last attended pull failed for {', '.join(failed)} (log: {_pull_log()})")
    notes.append(
        "model acquisition disabled: " + ", ".join(missing) + " not installed "
        "(operator action: python -m osiris_cli.ollama_bootstrap --pull "
        "--authorize-download " + " ".join(missing) + ")"
    )
    return notes


def _pull_all(models: Sequence[str], *, authorization: Optional[str] = None) -> int:
    require_acquisition_authorization(models, authorization=authorization)
    exe = shutil.which("ollama")
    if not exe:
        print("ollama is not installed", flush=True)
        return 1
    ok: List[str] = []
    failed: List[str] = []
    model_list = list(models)
    try:
        for idx, m in enumerate(model_list):
            _write_pull_state(
                {
                    "active_model": m,
                    "completed_models": list(ok),
                    "failed_models": list(failed),
                    "pending_models": model_list[idx:],
                    "pid": os.getpid(),
                    "schema": "osiris.ollama.pull.state.v1",
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            )
            print(f"== {time.strftime('%Y-%m-%dT%H:%M:%S')} pull {m}", flush=True)
            rc = subprocess.run([exe, "pull", m], stdin=subprocess.DEVNULL).returncode
            print(f"== {m}: {'ok' if rc == 0 else f'failed (exit {rc})'}", flush=True)
            (ok if rc == 0 else failed).append(m)
            try:
                _result_path().parent.mkdir(parents=True, exist_ok=True)
                _result_path().write_text(json.dumps({"ok": ok, "failed": failed,
                                                       "at": time.strftime('%Y-%m-%dT%H:%M:%S')}))
            except OSError:
                pass
    finally:
        try:
            if _lock_path().read_text().strip() == str(os.getpid()):
                _lock_path().unlink()
        except OSError:
            pass
        try:
            _state_path().unlink()
        except OSError:
            pass
    return 1 if failed else 0


def _pull_cli(argv: Sequence[str]) -> int:
    """The one attended, explicit model-acquisition path. Returns a process exit code."""
    args = list(argv)
    if "--authorize-download" not in args:
        print("model acquisition denied: pass --authorize-download to request it",
              file=sys.stderr)
        return 2
    args.remove("--authorize-download")
    assume_yes = "--yes" in args
    args = [a for a in args if a != "--yes"]
    requested = [m for m in args if m]
    if not requested:
        print("model acquisition denied: name the model(s) explicitly", file=sys.stderr)
        return 2
    denial = acquisition_denial(requested)
    if denial:
        print(f"model acquisition denied: {denial}", file=sys.stderr)
        return 2
    pull, skipped = plan_pull(requested, memory_budget_gb(), free_disk_gb())
    for note in skipped:
        print(f"refused: {note}", file=sys.stderr)
    if not pull:
        return 2
    if not assume_yes:
        if not sys.stdin.isatty():
            print("model acquisition requires an interactive confirmation or --yes",
                  file=sys.stderr)
            return 2
        shown = ", ".join(f"{m} (~{MODEL_SIZE_GB.get(m, 'unknown')} GB)" for m in pull)
        print(f"about to download: {shown}")
        if input("type 'authorize' to continue: ").strip().lower() != "authorize":
            print("not authorized; nothing downloaded", file=sys.stderr)
            return 2
    return _pull_all(pull, authorization=AUTHORIZATION_TOKEN)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--pull":
        sys.exit(_pull_cli(sys.argv[2:]))
    for line in ensure_ollama():
        print(line)
