"""Offline model eligibility: five independently observed rungs, no model calls.

This is an evaluator, not a second router. ``orchestration.model_router.route`` remains the
router; it can consult ``evaluate``/``select_model`` before it tries a local candidate.
``evidence_router`` can filter its ranked list with the same result. The module is pure:
it opens no socket, starts no process, writes no file and never contacts Ollama.

The rungs are separate observations, not one inferred flag:

  INSTALLED       /api/tags listed the exact tag and digest
  SERVICE_UP      /api/tags answered within the probe window
  INFERENCE_READY a bounded generation answered as the requested model
  BENCHMARKED     a sealed bench row for this task family, digest and runner
  PROMOTED        an operator-signed grant for this digest and task family

Outcomes are explicit: ELIGIBLE, UNKNOWN, STALE, INELIGIBLE, INSUFFICIENT_EVIDENCE, and
(only from ``select_model``) NO_ELIGIBLE_MODEL. A missing observation is never a pass.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, fields
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCHEMA = "osiris.model-eligibility/v1"
OBSERVATION_SCHEMA = "osiris.model-observation/v1"
SELECTION_SCHEMA = "osiris.model-selection/v1"

STATES = ("INSTALLED", "SERVICE_UP", "INFERENCE_READY", "BENCHMARKED", "PROMOTED")
_STATE_RANK = {name: rank for rank, name in enumerate(STATES)}
OUTCOMES = ("ELIGIBLE", "UNKNOWN", "STALE", "INELIGIBLE", "INSUFFICIENT_EVIDENCE", "NO_ELIGIBLE_MODEL")
OBSERVATION_KINDS = ("installation", "service", "inference", "benchmark", "promotion")
OBSERVATION_SOURCES = ("operator", "probe", "bench", "promotion")
TASK_FAMILIES = ("claims", "backlog", "gaps", "code", "research", "general")
BENCH_VERDICTS = ("PASS", "FAIL", "INCONCLUSIVE")
AGENT_PRINCIPALS = ("model", "agent", "skill", "claude_code")

#: A rung older than this no longer supports a decision. Seconds, integers only.
MAX_AGE_S = {
    "installation": 7 * 24 * 3600,
    "service": 300,
    "inference": 3600,
    "benchmark": 30 * 24 * 3600,
    "promotion": 90 * 24 * 3600,
}
#: A leader's evidence needs at least this many paired samples (matches protege's task floor).
MIN_BENCH_SAMPLES = 3

_ACCEPTED_DIGEST = "an installation digest is required"
_HEX = frozenset("0123456789abcdef")


class EligibilityError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _is_sha256(value: str) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in _HEX for c in value)


@dataclass(frozen=True)
class Observation:
    """One independently validated fact about a model. Data, not a verdict."""

    kind: str
    model: str
    digest: str
    observed_epoch_s: int
    evidence_sha256: str
    source: str
    task_family: str = ""
    valid: bool = True
    detail: str = ""
    verdict: str = ""
    evaluator_revision: str = ""
    task_manifest_sha256: str = ""
    runner_sha256: str = ""
    sample_count: int = 0
    passed_count: int = 0
    memory_mb: int = 0
    wall_ms: int = 0
    promoted_by: str = ""
    grant_id: str = ""
    expires_epoch_s: int = 0

    def __post_init__(self) -> None:
        if self.kind not in OBSERVATION_KINDS:
            raise EligibilityError("BAD_KIND", f"unknown observation kind {self.kind!r}")
        if not isinstance(self.model, str) or not self.model.strip():
            raise EligibilityError("BAD_MODEL", "model must be a non-empty string")
        if not isinstance(self.digest, str) or not self.digest.strip():
            raise EligibilityError("BAD_DIGEST", _ACCEPTED_DIGEST)
        if not _is_sha256(self.evidence_sha256):
            raise EligibilityError("BAD_EVIDENCE", "evidence_sha256 must be 64 lowercase hex chars")
        if not isinstance(self.observed_epoch_s, int) or isinstance(self.observed_epoch_s, bool) \
                or self.observed_epoch_s <= 0:
            raise EligibilityError("BAD_TIME", "observed_epoch_s must be a positive integer")
        if self.source not in OBSERVATION_SOURCES:
            raise EligibilityError("BAD_SOURCE", f"unknown observation source {self.source!r}")
        if not isinstance(self.valid, bool):
            raise EligibilityError("BAD_VALID", "valid must be a bool")
        for name in ("sample_count", "passed_count", "memory_mb", "wall_ms", "expires_epoch_s"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise EligibilityError("BAD_INT", f"{name} must be a non-negative integer")
        if self.kind == "benchmark":
            if self.verdict not in BENCH_VERDICTS:
                raise EligibilityError("BAD_VERDICT", f"benchmark verdict must be one of {BENCH_VERDICTS}")
            if not (self.evaluator_revision and self.task_manifest_sha256 and self.runner_sha256):
                raise EligibilityError("INCOMPLETE_BENCH",
                                       "benchmark needs evaluator_revision, task_manifest_sha256 and runner_sha256")
            if not self.task_family:
                raise EligibilityError("INCOMPLETE_BENCH", "benchmark needs a task_family")
            if self.sample_count < 1 or self.passed_count > self.sample_count:
                raise EligibilityError("BAD_SAMPLES", "benchmark needs 1..sample_count passed_count")
        if self.kind == "promotion":
            if self.promoted_by in AGENT_PRINCIPALS or not self.promoted_by:
                raise EligibilityError("AGENT_PROMOTION", "a model, agent or skill cannot promote itself")
            if not self.grant_id:
                raise EligibilityError("PROMOTION_WITHOUT_GRANT", "promotion needs an operator grant id")
            if self.expires_epoch_s <= self.observed_epoch_s:
                raise EligibilityError("BAD_PROMOTION_EXPIRY", "promotion expiry must follow its observation")
            if not self.task_family:
                raise EligibilityError("INCOMPLETE_PROMOTION", "promotion needs a task_family")

    def to_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Observation":
        if not isinstance(data, Mapping):
            raise EligibilityError("MALFORMED_OBSERVATION", "an observation must be an object")
        expected = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - expected)
        missing = sorted(expected - set(data))
        if unknown:
            raise EligibilityError("UNKNOWN_FIELD", f"unexpected observation field(s): {unknown}")
        if missing:
            raise EligibilityError("MISSING_FIELD", f"missing observation field(s): {missing}")
        try:
            return cls(**{f.name: data[f.name] for f in fields(cls)})
        except TypeError as exc:
            raise EligibilityError("MALFORMED_OBSERVATION", str(exc)) from None


@dataclass(frozen=True)
class Eligibility:
    schema: str
    model: str
    digest: str
    task_family: str
    required_state: str
    state: str
    outcome: str
    eligible: bool
    reasons: Tuple[str, ...]
    missing_kinds: Tuple[str, ...]
    stale_kinds: Tuple[str, ...]
    evidence: Dict[str, str]
    observed_epoch_s: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "model": self.model,
            "digest": self.digest,
            "task_family": self.task_family,
            "required_state": self.required_state,
            "state": self.state,
            "outcome": self.outcome,
            "eligible": self.eligible,
            "reasons": list(self.reasons),
            "missing_kinds": list(self.missing_kinds),
            "stale_kinds": list(self.stale_kinds),
            "evidence": dict(self.evidence),
            "observed_epoch_s": self.observed_epoch_s,
        }


@dataclass(frozen=True)
class Candidate:
    model: str
    digest: str
    runtime: str = "ollama"

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise EligibilityError("BAD_MODEL", "candidate model must be a non-empty string")
        if not isinstance(self.digest, str) or not self.digest.strip():
            raise EligibilityError("BAD_DIGEST", "candidate digest must be a non-empty string")
        if not isinstance(self.runtime, str) or not self.runtime.strip():
            raise EligibilityError("BAD_RUNTIME", "candidate runtime must be a non-empty string")


@dataclass(frozen=True)
class Selection:
    schema: str
    task_family: str
    required_state: str
    selected: Optional[str]
    outcome: str
    evaluations: Tuple[Eligibility, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "task_family": self.task_family,
            "required_state": self.required_state,
            "selected": self.selected,
            "outcome": self.outcome,
            "evaluations": [item.to_dict() for item in self.evaluations],
        }


@dataclass(frozen=True)
class EligibilityContext:
    observations: Tuple[Observation, ...]
    now_epoch_s: int
    required_state: str
    cloud_allowed: bool
    task_family: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "observations": [item.to_dict() for item in self.observations],
            "now_epoch_s": self.now_epoch_s,
            "required_state": self.required_state,
            "cloud_allowed": self.cloud_allowed,
            "task_family": self.task_family,
        }


_CONTEXT_FIELDS = frozenset({"observations", "now_epoch_s", "required_state", "cloud_allowed", "task_family"})


def parse_context(data: Any, *, task_family: str = "") -> EligibilityContext:
    """Parse a dispatch context. A missing, empty or malformed context is an error, never a pass."""
    if data is None:
        raise EligibilityError("ELIGIBILITY_REQUIRED", "governed dispatch needs an eligibility context")
    if not isinstance(data, Mapping):
        raise EligibilityError("ELIGIBILITY_MALFORMED", "the eligibility context must be an object")
    unknown = sorted(set(data) - _CONTEXT_FIELDS)
    if unknown:
        raise EligibilityError("ELIGIBILITY_MALFORMED", f"unexpected context field(s): {unknown}")
    raw_observations = data.get("observations")
    if not isinstance(raw_observations, (list, tuple)):
        raise EligibilityError("ELIGIBILITY_MALFORMED", "observations must be a list")
    observations: List[Observation] = []
    for item in raw_observations:
        if isinstance(item, Observation):
            observations.append(item)
        elif isinstance(item, Mapping):
            observations.append(Observation.from_dict(item))
        else:
            raise EligibilityError("ELIGIBILITY_MALFORMED", "each observation must be an object")
    now = data.get("now_epoch_s")
    if not isinstance(now, int) or isinstance(now, bool) or now <= 0:
        raise EligibilityError("ELIGIBILITY_MALFORMED", "now_epoch_s must be a positive integer")
    required = str(data.get("required_state") or "INFERENCE_READY")
    if required not in STATES:
        raise EligibilityError("ELIGIBILITY_MALFORMED", f"unknown required_state {required!r}")
    cloud = data.get("cloud_allowed", False)
    if not isinstance(cloud, bool):
        raise EligibilityError("ELIGIBILITY_MALFORMED", "cloud_allowed must be a bool")
    family = str(data.get("task_family") or task_family or "")
    if family and family not in TASK_FAMILIES:
        raise EligibilityError("ELIGIBILITY_MALFORMED", f"unknown task family {family!r}")
    return EligibilityContext(tuple(observations), now, required, cloud, family)


def _latest(observations: Sequence[Observation]) -> Dict[str, Observation]:
    latest: Dict[str, Observation] = {}
    for item in observations:
        current = latest.get(item.kind)
        if current is None or item.observed_epoch_s >= current.observed_epoch_s:
            latest[item.kind] = item
    return latest


def evaluate(model: str, digest: str, task_family: str, observations: Sequence[Observation],
             *, now_epoch_s: int, required_state: str = "INFERENCE_READY") -> Eligibility:
    """Evaluate one model against its observations. Pure and fail-closed."""
    if required_state not in STATES:
        raise EligibilityError("BAD_REQUIRED_STATE", f"unknown required state {required_state!r}")
    if not isinstance(now_epoch_s, int) or isinstance(now_epoch_s, bool) or now_epoch_s <= 0:
        raise EligibilityError("BAD_TIME", "now_epoch_s must be a positive integer")
    if task_family and task_family not in TASK_FAMILIES:
        raise EligibilityError("BAD_TASK_FAMILY", f"unknown task family {task_family!r}")

    mine = [o for o in observations if o.model == model]
    mismatched = [o for o in mine if o.digest and o.digest != digest]
    if mismatched:
        return _result(model, digest, task_family, required_state, "UNKNOWN", "INELIGIBLE", False,
                       (f"observation digest {mismatched[0].digest[:12]} does not match {digest[:12]}",),
                       (), (), {}, now_epoch_s)

    latest = _latest(mine)
    reasons: List[str] = []
    missing = tuple(k for k in ("installation", "service", "inference") if k not in latest)
    stale = tuple(k for k, item in latest.items()
                  if now_epoch_s - item.observed_epoch_s > MAX_AGE_S[k])
    evidence = {k: item.evidence_sha256 for k, item in latest.items()}
    observed = max((item.observed_epoch_s for item in latest.values()), default=0)

    if "installation" not in latest:
        return _result(model, digest, task_family, required_state, "UNKNOWN", "UNKNOWN", False,
                       ("no installation observation",), missing, stale, evidence, observed)
    install = latest["installation"]
    if not install.valid:
        return _result(model, digest, task_family, required_state, "UNKNOWN", "INELIGIBLE", False,
                       (f"installation observation is invalid: {install.detail or 'no detail'}",),
                       missing, stale, evidence, observed)
    if "installation" in stale:
        return _result(model, digest, task_family, required_state, "INSTALLED", "STALE", False,
                       ("installation observation is stale",), missing, stale, evidence, observed)

    state = "INSTALLED"
    required_rank = _STATE_RANK[required_state]
    for kind, rung in (("service", "SERVICE_UP"), ("inference", "INFERENCE_READY")):
        item = latest.get(kind)
        if item is not None:
            if not item.valid:
                if _STATE_RANK[rung] <= required_rank:
                    return _result(model, digest, task_family, required_state, state, "INELIGIBLE", False,
                                   (f"{kind} observation is invalid: {item.detail or 'failed'}",),
                                   missing, stale, evidence, observed)
            elif kind in stale:
                if _STATE_RANK[rung] <= required_rank:
                    return _result(model, digest, task_family, required_state, state, "STALE", False,
                                   (f"{kind} observation is stale",), missing, stale, evidence, observed)
            else:
                state = rung
        elif _STATE_RANK[rung] <= required_rank:
            return _result(model, digest, task_family, required_state, state, "UNKNOWN", False,
                           (f"missing observation(s): {kind}",), missing, stale, evidence, observed)

    bench = latest.get("benchmark")
    if bench is None:
        if required_rank >= _STATE_RANK["BENCHMARKED"]:
            return _result(model, digest, task_family, required_state, state, "INSUFFICIENT_EVIDENCE", False,
                           ("no benchmark observation for this task family",), missing, stale, evidence, observed)
    elif bench.task_family != task_family:
        if required_rank >= _STATE_RANK["BENCHMARKED"]:
            return _result(model, digest, task_family, required_state, state, "INSUFFICIENT_EVIDENCE", False,
                           (f"benchmark is for {bench.task_family!r}, not {task_family!r}",),
                           missing, stale, evidence, observed)
    elif bench.verdict == "FAIL":
        if required_rank >= _STATE_RANK["BENCHMARKED"]:
            return _result(model, digest, task_family, required_state, state, "INELIGIBLE", False,
                           ("benchmark verdict is FAIL",), missing, stale, evidence, observed)
    elif bench.verdict == "INCONCLUSIVE" or bench.sample_count < MIN_BENCH_SAMPLES:
        if required_rank >= _STATE_RANK["BENCHMARKED"]:
            return _result(model, digest, task_family, required_state, state, "INSUFFICIENT_EVIDENCE", False,
                           (f"benchmark is {bench.verdict} with {bench.sample_count} samples, "
                            f"needs PASS and {MIN_BENCH_SAMPLES}",), missing, stale, evidence, observed)
    elif "benchmark" in stale:
        if required_rank >= _STATE_RANK["BENCHMARKED"]:
            return _result(model, digest, task_family, required_state, state, "STALE", False,
                           ("benchmark observation is stale",), missing, stale, evidence, observed)
    else:
        state = "BENCHMARKED"

    promotion = latest.get("promotion")
    if promotion is None:
        if required_rank >= _STATE_RANK["PROMOTED"]:
            return _result(model, digest, task_family, required_state, state, "INSUFFICIENT_EVIDENCE", False,
                           ("no operator promotion observation",), missing, stale, evidence, observed)
    elif promotion.task_family != task_family:
        if required_rank >= _STATE_RANK["PROMOTED"]:
            return _result(model, digest, task_family, required_state, state, "INSUFFICIENT_EVIDENCE", False,
                           ("promotion is for another task family",), missing, stale, evidence, observed)
    elif promotion.expires_epoch_s <= now_epoch_s:
        if required_rank >= _STATE_RANK["PROMOTED"]:
            return _result(model, digest, task_family, required_state, state, "STALE", False,
                           ("operator promotion has expired",), missing, stale, evidence, observed)
    else:
        state = "PROMOTED"

    if _STATE_RANK[state] < required_rank:
        if stale:
            return _result(model, digest, task_family, required_state, state, "STALE", False,
                           tuple(reasons) + ("required observations are stale",), missing, stale, evidence, observed)
        return _result(model, digest, task_family, required_state, state, "UNKNOWN", False,
                       tuple(reasons) + (f"{required_state} is not reached",), missing, stale, evidence, observed)
    return _result(model, digest, task_family, required_state, state, "ELIGIBLE", True,
                   tuple(reasons) or ("every required observation is present and fresh",),
                   missing, stale, evidence, observed)


def _result(model: str, digest: str, task_family: str, required_state: str, state: str, outcome: str,
            eligible: bool, reasons: Sequence[str], missing: Sequence[str], stale: Sequence[str],
            evidence: Mapping[str, str], observed: int) -> Eligibility:
    return Eligibility(
        schema=SCHEMA, model=model, digest=digest, task_family=task_family,
        required_state=required_state, state=state, outcome=outcome, eligible=eligible,
        reasons=tuple(reasons), missing_kinds=tuple(missing), stale_kinds=tuple(stale),
        evidence=dict(evidence), observed_epoch_s=observed,
    )


def select_model(candidates: Iterable[Candidate], task_family: str,
                 observations: Sequence[Observation], *, now_epoch_s: int,
                 required_state: str = "INFERENCE_READY") -> Selection:
    """Pick the best eligible local model, or return NO_ELIGIBLE_MODEL. Deterministic."""
    if task_family and task_family not in TASK_FAMILIES:
        raise EligibilityError("BAD_TASK_FAMILY", f"unknown task family {task_family!r}")
    evaluations: List[Eligibility] = []
    for candidate in candidates:
        if candidate.runtime != "ollama":
            evaluations.append(_result(candidate.model, candidate.digest, task_family, required_state,
                                       "UNKNOWN", "INELIGIBLE", False,
                                       ("a non-local runtime is not eligible in this evaluator",),
                                       (), (), {}, 0))
            continue
        evaluations.append(evaluate(candidate.model, candidate.digest, task_family, observations,
                                    now_epoch_s=now_epoch_s, required_state=required_state))
    eligible = [item for item in evaluations if item.eligible]
    if not eligible:
        return Selection(schema=SELECTION_SCHEMA, task_family=task_family, required_state=required_state,
                         selected=None, outcome="NO_ELIGIBLE_MODEL", evaluations=tuple(evaluations))
    best = sorted(eligible, key=lambda item: (-_STATE_RANK[item.state], item.model))[0]
    return Selection(schema=SELECTION_SCHEMA, task_family=task_family, required_state=required_state,
                     selected=best.model, outcome="ELIGIBLE", evaluations=tuple(evaluations))


def observation_digest(item: Observation) -> str:
    """Stable RFC 8785 digest of one observation, for an evidence field."""
    from ..exec_kernel import canon

    return "sha256:" + hashlib.sha256(canon(item.to_dict()).encode("utf-8")).hexdigest()
