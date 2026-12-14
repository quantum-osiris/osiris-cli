"""Pick the local model for a turn.

Measured on this host (RTX 5070 Ti 12 GB, 2026-12-11): a loaded 7-8B model answers in about a
second, and loading one first takes 8-23 s. So a swap has to be worth it:

* with measurements (``bench.py``), one *home* model -- the best over every case -- takes all turns,
  and another takes a kind of turn only where its confidence interval lies above the home model's;
* ``OSIRIS_TERMINAL_MODEL``, when that model is installed, takes every turn instead;
* without measurements, the evidence router ranks the models for the role, and a model already in memory
  gets a head start.

Only Ollama models are used. Terminal output can hold anything, so no prompt goes to a cloud model.
"""

from __future__ import annotations

import json
import math
import os
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from osiris_cli import evidence_router

from .intent import ADVANCE, ANSWER, CONVERSE, DO, FIX, ORGANISM, PLAN, QUANTUM

AUTO = "auto"
PREFERRED = "OSIRIS_TERMINAL_MODEL"  # environment variable: the model the operator wants for every turn
ROLE = {ORGANISM: "code", QUANTUM: "architect", FIX: "code", DO: "code", ADVANCE: "code", PLAN: "architect", ANSWER: "architect", CONVERSE: "voice"}
# Smaller models invented facts here (a 3B model, asked for free VRAM, made up RAM figures), so
# they only make conversation.
MIN_PARAMS_B = {ORGANISM: 4.0, QUANTUM: 4.0, FIX: 4.0, DO: 4.0, ADVANCE: 4.0, PLAN: 7.0, ANSWER: 4.0, CONVERSE: 0.0}
MAX_PARAMS_B = 14.0  # larger ones spill out of 12 GB of VRAM and stop being interactive
RESIDENT_BONUS = 0.10  # a swap costs about ten seconds
MIN_BENCH_CASES = 10


@dataclass(frozen=True)
class Route:
    model: str
    role: str
    chain: Tuple[str, ...]  # fallbacks, best first, excluding ``model``
    reasons: Tuple[str, ...] = field(default=())
    loaded: bool = True  # already in memory

    @property
    def why(self) -> str:
        return "; ".join(self.reasons)


class NoModel(RuntimeError):
    """No usable local model. The turn says so rather than answering some other way."""


def bench_path() -> Path:
    home = os.environ.get("OSIRIS_HOME") or os.path.join(os.path.expanduser("~"), ".osiris")
    return Path(home) / "telemetry" / "terminal_bench.json"


def load_bench(path: Optional[Path] = None) -> Dict[str, Dict[str, Dict[str, float]]]:
    """``{model: {kind: {"n":, "passed":, "median_s":}}}`` from the last bench run, or {}."""
    try:
        data = json.loads((path or bench_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    models = data.get("models") if isinstance(data, dict) else None
    return models if isinstance(models, dict) else {}


def _wilson(passed: float, n: float, z: float = 1.96) -> Tuple[float, float]:
    p = passed / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (mid - half) / (1 + z * z / n), (mid + half) / (1 + z * z / n)


def _get(path: str, timeout: float = 1.5) -> Dict[str, Any]:
    from osiris_cli.providers.ollama_compat import OllamaCompatibilityProvider, ollama_base_url

    base = ollama_base_url()
    prov = OllamaCompatibilityProvider(host=base, timeout=timeout, loopback_only=True)
    req = urllib.request.Request(f"{base}{path}", method="GET")
    with prov._urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def installed_models() -> List[str]:
    try:
        rows = _get("/api/tags").get("models", [])
    except (OSError, ValueError):
        return []
    return [m["name"] for m in rows if m.get("name") and "embed" not in m["name"]]


def resident_models() -> List[str]:
    try:
        return [m.get("name", "") for m in _get("/api/ps").get("models", [])]
    except (OSError, ValueError):
        return []


def _rank(kind: str, request: str, names: Sequence[str]) -> List[Tuple[str, float, str]]:
    role = ROLE.get(kind, "architect")
    ranked = evidence_router.rank_models(role, installed=list(names), task_text=request, is_edge_low_ram=False)
    return [(c.model, c.total_score, f"{role} score {c.total_score:.2f}") for c in ranked if not c.demoted] or \
        [(c.model, c.total_score, f"{role} score {c.total_score:.2f}, demoted") for c in ranked]


def _by_evidence(kind: str, names: Sequence[str], bench: Dict[str, Any]) -> Tuple[List[str], str]:
    """Models best first, and why; ([], "") when no model here has been measured."""

    def row(name: str, what: str) -> Optional[Tuple[int, int, float]]:
        r = (bench.get(name) or {}).get(what) or {}
        n = int(r.get("n", 0))
        return (int(r.get("passed", 0)), n, float(r.get("median_s", 0.0))) if n >= MIN_BENCH_CASES else None

    overall = {n: r for n in names for r in [row(n, "all")] if r}
    if not overall:
        return [], ""
    # Passes first, then speed.
    order = sorted(overall, key=lambda n: (-overall[n][0] / overall[n][1], overall[n][2]))
    home = order[0]
    why = f"best measured, {overall[home][0]}/{overall[home][1]} cases"
    case_kind = DO if kind == ADVANCE else kind
    mine = row(home, case_kind)
    for name in order[1:] if mine else []:
        theirs = row(name, case_kind)
        if theirs and _wilson(theirs[0], theirs[1])[0] > _wilson(mine[0], mine[1])[1]:
            order.remove(name)
            order.insert(0, name)
            why = f"measured better at this kind of request, {theirs[0]}/{theirs[1]}"
            break
    return order + [n for n in names if n not in overall], why


def choose(kind: str, request: str, *, override: Optional[str] = None,
           installed: Callable[[], Sequence[str]] = installed_models,
           resident: Callable[[], Sequence[str]] = resident_models,
           bench: Optional[Dict[str, Any]] = None,
           rank: Callable[[str, str, Sequence[str]], List[Tuple[str, float, str]]] = _rank) -> Route:
    names = list(installed())
    if not names:
        raise NoModel("no Ollama model answers at the configured address; start Ollama and try again")
    role = ROLE.get(kind, "architect")
    floor = MIN_PARAMS_B.get(kind, 4.0)
    size = {n: evidence_router.estimate_param_billions(n) for n in names}
    fit = [n for n in names if floor <= size[n] <= MAX_PARAMS_B] or \
        sorted(names, key=lambda n: size[n], reverse=True)[:1]
    order, why = _by_evidence(kind, fit, load_bench() if bench is None else bench)
    loaded = set(resident())
    if not order:
        scored = sorted(((score + (RESIDENT_BONUS if name in loaded else 0.0), name,
                          reason + (", already loaded" if name in loaded else ""))
                         for name, score, reason in rank(kind, request, fit)), key=lambda t: -t[0])
        order, why = [t[1] for t in scored] or fit, scored[0][2] if scored else "only model that fits"
    if override and override != AUTO:
        if override not in names:
            raise NoModel(f"{override} is not installed; choose auto or one of: {', '.join(sorted(names))}")
        return Route(override, role, tuple(n for n in order if n != override), ("chosen by you",), override in loaded)
    preferred = os.environ.get(PREFERRED, "")
    if preferred in names:
        return Route(preferred, role, tuple(n for n in order if n != preferred), (f"set by {PREFERRED}",), preferred in loaded)
    return Route(order[0], role, tuple(order[1:]), (why,), order[0] in loaded)
