#!/usr/bin/env python3
"""Read-only ingestion audit for OSIRIS-ECHO-FEZ-CONFIRM windows (diagnostic, NOT an endpoint).

The pre-registered scorer (echo_fez_staged.analyze_harvested) is lenient in three places:
  * bitstrings are coerced with zfill(5)[-5:]  (silent pad/truncate),
  * a missing cell scores 0/max(1,0) = 0       (missing data looks like zero fidelity),
  * spearmanr on constant ranks returns NaN     (and max(nan, x) is order-dependent).
This audit re-ingests each window's raw counts strictly and reports whether any of those paths
was exercised. It never modifies window records and never changes the primary endpoint; it
only says whether the recorded endpoint was computed from complete, well-formed data.

Usage: python audit_ingestion.py [W1 W2 ...]     (default: every windows/W*/ with a record)
Exit 0 iff every audited window is clean.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE.parent / "echo_fez_staged" / "echo_fez_staging_manifest.json"
BITS = re.compile(r"^[01]+$")


def audit_window(wdir: Path, manifest: dict) -> dict:
    rec = json.loads((wdir / "window_record.json").read_text())
    gz = (wdir / "raw_counts.json.gz").read_bytes()
    issues: list[str] = []
    if hashlib.sha256(gz).hexdigest() != rec.get("raw_counts_gz_sha256"):
        issues.append("raw_counts.json.gz sha256 differs from window_record")
    raw = json.loads(gzip.decompress(gz))
    sched = manifest["schedule"]
    shots = int(manifest.get("shots_per_pub", 256))
    expected = {str(s["pub_index"]) for s in sched}
    if len(expected) != len(sched):
        issues.append("duplicate pub_index in manifest schedule")
    if set(raw) - expected:
        issues.append(f"unexpected PUBs: {sorted(set(raw) - expected)[:5]}")
    if expected - set(raw):
        issues.append(f"missing PUBs: {sorted(expected - set(raw))[:5]}")
    widths, cells = set(), {}
    for s in sched:
        counts = raw.get(str(s["pub_index"]), {})
        tot = 0
        for b, c in counts.items():
            b2 = b.replace(" ", "")
            widths.add(len(b2))
            if not BITS.match(b2):
                issues.append(f"PUB {s['pub_index']}: invalid bitstring {b!r}")
            if isinstance(c, bool) or not isinstance(c, int) or c < 0:
                issues.append(f"PUB {s['pub_index']}: invalid count {c!r}")
            else:
                tot += c
        if tot != shots:
            issues.append(f"PUB {s['pub_index']}: {tot} shots, expected {shots}")
        key = (int(s["placement_id"]), str(s["workload"]))
        cells[key] = cells.get(key, 0) + tot
    if widths != {5}:
        issues.append(f"bitstring widths {sorted(widths)} (scorer assumes exactly 5; zfill/truncate would apply)")
    pids = {int(p["placement_id"]) for p in manifest["placements"]}
    wls = {str(s["workload"]) for s in sched}
    zero = [k for k in ((p, w) for p in pids for w in wls) if cells.get(k, 0) == 0]
    if zero:
        issues.append(f"{len(zero)} zero-shot (placement, workload) cells")
    res = rec.get("results", {})
    for k in ("spearman_echo", "spearman_fresh_calibration", "spearman_frozen_calibration", "spearman_topology",
              "delta_primary_vs_fresh_cal"):
        v = res.get(k)
        if not isinstance(v, (int, float)) or v != v:
            issues.append(f"{k} is not a finite number ({v!r}); constant ranks or missing data")
    per_cell = sorted(set(cells.values()))
    return {"window": rec.get("window"), "job_id": rec.get("job_id"), "pubs": len(raw), "cells": len(cells),
            "shots_per_cell": per_cell, "clean": not issues, "issues": issues}


def main(argv: list[str]) -> int:
    manifest = json.loads(MANIFEST.read_text())
    wdirs = [HERE / "windows" / w for w in argv] if argv else sorted(
        d for d in (HERE / "windows").glob("W*") if (d / "window_record.json").is_file())
    out = [audit_window(d, manifest) for d in wdirs]
    print(json.dumps({"diagnostic": "ingestion audit; not a pre-registered endpoint", "windows": out}, indent=2))
    return 0 if all(w["clean"] for w in out) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
