#!/usr/bin/env python3
"""S117 WP-07: deterministic gates for the calibration-aging protocol.

The gates decide; no model output can satisfy them.

- **`external_timestamp_problems`.** A window may be staged only after the frozen protocol has an *externally
  observable* timestamp that precedes staging. Accepted:
  - a GitHub pull request's `created_at`;
  - a GitHub Actions run's `created_at`;
  - a Zenodo deposition's `created`.

  Each comes from the provider's API, captured before staging and bound to the protocol's SHA-256 at a named
  commit. Git author and committer dates are self-reported and are rejected. This is the lesson of ECHO-FEZ-CONFIRM
  erratum E1: its only pre-W1 timestamp was a commit date, and the commit first appeared on GitHub after W1 and W2.
- **`confirmatory_window_problems`.** A window is confirmatory only if it is not development data and was
  submitted after the external timestamp. Development data are the ECHO-FEZ pilot and W1–W6, the job IDs listed
  in `design_calc.json`.
- **`aging_schedule`.** The seeded, stratified ages of the dedicated aging snapshots (H2 and H3). The schedule is
  frozen with the protocol, so age is assigned before any window and is not confounded with calendar drift.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import random
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
EVIDENCE_SCHEMA = "osiris.calibration_aging.external_timestamp/1"
ACCEPTED_KINDS = {
    "github_pull_request": "api.github.com",
    "github_actions_run": "api.github.com",
    "zenodo_deposition": "zenodo.org",
}
SELF_REPORTED_KINDS = ("git_commit", "git_author_date", "git_committer_date", "file_mtime", "local_clock")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_STATUS = re.compile(r"^- \*\*Status:\*\* ([A-Z_]+)", re.M)


def development_job_ids() -> List[str]:
    doc = json.loads((HERE / "design_calc.json").read_text(encoding="utf-8"))
    return list(doc["development_set"]["job_ids"])


def _utc(value: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str):
        return None
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return None if t.tzinfo is None else t.astimezone(dt.timezone.utc)


def protocol_status(text: str) -> Optional[str]:
    m = _STATUS.search(text)
    return m.group(1) if m else None


def _git_show(repo: Path, sha: str, path: str) -> Optional[bytes]:
    try:
        return subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{path}"], check=True,
                              capture_output=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def external_timestamp_problems(evidence: Any, staging_utc: str, repo: Optional[Path] = None) -> List[str]:
    """Return why `evidence` cannot open staging at `staging_utc`; an empty list means it can."""
    if not isinstance(evidence, Mapping):
        return ["EVIDENCE_NOT_AN_OBJECT"]
    out: List[str] = []
    if evidence.get("schema") != EVIDENCE_SCHEMA:
        out.append("EVIDENCE_SCHEMA")
    kind = evidence.get("kind")
    if kind in SELF_REPORTED_KINDS:
        out.append(f"SELF_REPORTED_TIMESTAMP:{kind}")
    elif kind not in ACCEPTED_KINDS:
        out.append(f"UNKNOWN_EVIDENCE_KIND:{kind}")
    else:
        url = evidence.get("api_url")
        parsed = urlparse(url) if isinstance(url, str) else None
        host = parsed.hostname if parsed else None
        if parsed is None or parsed.scheme != "https":
            out.append("API_URL_NOT_HTTPS")
        if host != ACCEPTED_KINDS[kind]:
            out.append(f"API_HOST_MISMATCH:{host}")
    sha, digest, path = evidence.get("head_sha"), evidence.get("protocol_sha256"), evidence.get("protocol_path")
    if not isinstance(sha, str) or not _HEX40.match(sha):
        out.append("HEAD_SHA_NOT_FULL")
    if not isinstance(digest, str) or not _HEX64.match(digest):
        out.append("PROTOCOL_SHA256_MALFORMED")
    if not isinstance(path, str) or not path or path.startswith("/") or ".." in Path(path).parts:
        out.append("PROTOCOL_PATH_INVALID")
    server, captured, staging = (_utc(evidence.get("server_timestamp")), _utc(evidence.get("captured_utc")),
                                 _utc(staging_utc))
    if server is None or captured is None or staging is None:
        out.append("TIMESTAMP_UNPARSEABLE")
    else:
        if not server < staging:
            out.append("EXTERNAL_TIMESTAMP_NOT_BEFORE_STAGING")
        if not server <= captured <= staging:
            out.append("CAPTURE_NOT_BETWEEN_SERVER_TIMESTAMP_AND_STAGING")
    if repo is not None and not out:
        blob = _git_show(Path(repo), sha, path)
        if blob is None:
            out.append("PROTOCOL_NOT_AT_HEAD_SHA")
        else:
            if hashlib.sha256(blob).hexdigest() != digest:
                out.append("PROTOCOL_HASH_MISMATCH")
            if protocol_status(blob.decode("utf-8", errors="replace")) != "FROZEN":
                out.append("PROTOCOL_NOT_FROZEN")
    return out


def confirmatory_window_problems(job_id: str, submitted_utc: str, evidence: Mapping[str, Any],
                                 development_ids: Optional[Sequence[str]] = None) -> List[str]:
    dev = set(development_job_ids() if development_ids is None else development_ids)
    out: List[str] = []
    if job_id in dev:
        out.append("DEVELOPMENT_DATA: this job shaped the hypotheses and cannot confirm them")
    sub, server = _utc(submitted_utc), _utc(evidence.get("server_timestamp"))
    if sub is None or server is None:
        out.append("TIMESTAMP_UNPARSEABLE")
    elif not sub > server:
        out.append("SUBMITTED_BEFORE_EXTERNAL_TIMESTAMP")
    return out


def aging_schedule(seed: int, n: int, age_range_d: Sequence[float] = (0.5, 14.0), bins: int = 4) -> List[Dict[str, Any]]:
    """Ages (days) of the dedicated aging snapshot for planned windows 1..n: strata filled evenly, seeded order."""
    lo, hi = float(age_range_d[0]), float(age_range_d[1])
    width = (hi - lo) / bins
    rng = random.Random(seed)
    strata = [i % bins for i in range(n)]
    rng.shuffle(strata)
    return [{"window": k + 1, "bin": b, "age_d": round(lo + width * (b + rng.random()), 4)}
            for k, b in enumerate(strata)]
