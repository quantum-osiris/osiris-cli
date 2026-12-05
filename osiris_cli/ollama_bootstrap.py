"""Bring the local Ollama mentor up when the OSIRIS console starts.

`ensure_ollama()` is called once from `boot_repl()`:

1. If the configured Ollama endpoint answers, nothing is started.
2. If it is a loopback endpoint and does not answer, `ollama serve` is launched detached
   (its output goes to ``$OSIRIS_HOME/logs/ollama-serve.log``) and polled for a few seconds.
3. Models in the default set that are not installed yet are pulled by one detached background
   process, so the console never waits on a download. A lock file keeps it to one puller.

Environment:
    OSIRIS_OLLAMA            endpoint (default http://localhost:11434)
    OSIRIS_OLLAMA_AUTOSTART  0 disables starting `ollama serve`
    OSIRIS_OLLAMA_AUTOPULL   0 disables pulling models
    OSIRIS_OLLAMA_MODELS     comma-separated model list replacing the default set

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
from typing import Callable, List, Optional, Sequence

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


def _puller_running() -> bool:
    lock = _lock_path()
    try:
        pid = int(lock.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def spawn_puller(models: Sequence[str]) -> Optional[str]:
    """Pull `models` in one detached process unless a puller is already running."""
    if not models or _puller_running():
        return None
    proc = _detached([sys.executable, "-m", "osiris_cli.ollama_bootstrap", "--pull", *models],
                     _home() / "logs" / "ollama-pull.log")
    lock = _lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(proc.pid))
    return f"pulling {len(models)} model(s) in the background: {', '.join(models)}"


def ensure_ollama(base: Optional[str] = None) -> List[str]:
    """Start Ollama and queue missing models if allowed. Returns status lines to print."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    base = (base or _base()).rstrip("/")
    notes: List[str] = []
    up = reachable(base)
    if not up:
        if not is_loopback(base):
            return [f"Ollama at {base} is not answering (remote endpoint; not started from here)"]
        if not _enabled("OSIRIS_OLLAMA_AUTOSTART"):
            return []
        notes.append(start_server(base))
        up = reachable(base)
    if up and is_loopback(base) and _enabled("OSIRIS_OLLAMA_AUTOPULL"):
        have = installed_models(base)
        if have is not None:
            note = spawn_puller(missing_models(desired_models(), have))
            if note:
                notes.append(note)
    return notes


def _pull_all(models: Sequence[str]) -> int:
    exe = shutil.which("ollama")
    if not exe:
        print("ollama is not installed", flush=True)
        return 1
    failed = 0
    try:
        for m in models:
            print(f"== {time.strftime('%Y-%m-%dT%H:%M:%S')} pull {m}", flush=True)
            rc = subprocess.run([exe, "pull", m], stdin=subprocess.DEVNULL).returncode
            print(f"== {m}: {'ok' if rc == 0 else f'failed (exit {rc})'}", flush=True)
            failed += rc != 0
    finally:
        try:
            if _lock_path().read_text().strip() == str(os.getpid()):
                _lock_path().unlink()
        except OSError:
            pass
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--pull":
        sys.exit(_pull_all(sys.argv[2:]))
    for line in ensure_ollama():
        print(line)
