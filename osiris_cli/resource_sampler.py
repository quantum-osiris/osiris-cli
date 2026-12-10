"""Peak memory while a benchmark task runs (S118 P1 evidence-weighted routing).

A background thread samples, at a fixed interval:

- **host RAM in use:** MemTotal - MemAvailable from /proc/meminfo;
- **Ollama's resident memory:** the summed VmRSS of the Ollama server (comm `ollama`) and every process descended
  from it. Model runners are the server's children and their names differ between Ollama builds (`ollama runner`;
  `llama-server` in the 0.40 snap), so they are found by ancestry, not by name;
- **GPU memory in use:** `nvidia-smi --query-gpu=memory.used`, summed over GPUs.

GPU memory is device-wide, so other programs' use is counted too. The baseline sampled before the task starts is
recorded beside the peak for that reason. A source that cannot be read (no /proc on this platform, no nvidia-smi,
another user's processes) is recorded as None and is never guessed. Measurement only: nothing here changes what a
model is asked or how it is scored.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from typing import Any, Dict, List, Optional

#: v1 (runner d6d6e56c, 2026-12-10) counted only processes named `ollama`: the server, not the `llama-server`
#: runner that holds the model, so its ollama_rss_mib is not a model figure. protege.run_metrics ignores it.
SCHEMA = "osiris.bench.resources.v2"


def host_ram_used_mib() -> Optional[float]:
    try:
        vals: Dict[str, int] = {}
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    vals[key] = int(rest.split()[0])
        return round((vals["MemTotal"] - vals["MemAvailable"]) / 1024, 1)
    except (OSError, KeyError, ValueError, IndexError):
        return None


def ollama_rss_mib(proc_root: str = "/proc") -> Optional[float]:
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return None
    comm: Dict[str, str] = {}
    ppid: Dict[str, str] = {}
    rss: Dict[str, int] = {}
    for pid in entries:
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, pid, "comm"), encoding="utf-8", errors="replace") as fh:
                comm[pid] = fh.read().strip()
            with open(os.path.join(proc_root, pid, "status"), encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("PPid:"):
                        ppid[pid] = line.split()[1]
                    elif line.startswith("VmRSS:"):
                        rss[pid] = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            continue
    members = {pid for pid, name in comm.items() if name == "ollama"}
    while True:
        children = {pid for pid, parent in ppid.items() if parent in members and pid not in members}
        if not children:
            break
        members |= children
    seen = [rss[pid] for pid in members if pid in rss]
    return round(sum(seen) / 1024, 1) if seen else None


def gpu_mem_used_mib(timeout: float = 5.0) -> Optional[float]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        return float(sum(float(x) for x in out.stdout.split() if x.strip()))
    except ValueError:
        return None


def _peak(values: List[Optional[float]]) -> Optional[float]:
    seen = [v for v in values if v is not None]
    return max(seen) if seen else None


class ResourceSampler:
    """`with ResourceSampler() as s: ...` then `s.report()`. Sampling never raises into the task."""

    def __init__(self, interval_s: float = 1.0, probes: Optional[Dict[str, Any]] = None) -> None:
        self.interval_s = interval_s
        self._probes = probes or {"host_ram_used_mib": host_ram_used_mib, "ollama_rss_mib": ollama_rss_mib,
                                  "gpu_mem_used_mib": gpu_mem_used_mib}
        self._samples: Dict[str, List[Optional[float]]] = {k: [] for k in self._probes}
        self._baseline: Dict[str, Optional[float]] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _sample(self) -> Dict[str, Optional[float]]:
        out: Dict[str, Optional[float]] = {}
        for key, fn in self._probes.items():
            try:
                out[key] = fn()
            except Exception:  # noqa: BLE001 - a broken probe records None, never stops the task
                out[key] = None
        return out

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            for key, val in self._sample().items():
                self._samples[key].append(val)

    def __enter__(self) -> "ResourceSampler":
        self._baseline = self._sample()
        for key, val in self._baseline.items():
            self._samples[key].append(val)
        self._thread = threading.Thread(target=self._loop, name="bench-resource-sampler", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_s + 6.0)
        for key, val in self._sample().items():
            self._samples[key].append(val)

    def report(self) -> Dict[str, Any]:
        return {"schema": SCHEMA, "interval_s": self.interval_s,
                "samples": len(next(iter(self._samples.values()), [])),
                "baseline": dict(self._baseline),
                "peak": {k: _peak(v) for k, v in self._samples.items()},
                "gpu_scope": "device-wide (other processes included)",
                "ollama_scope": "server and its descendant processes"}
