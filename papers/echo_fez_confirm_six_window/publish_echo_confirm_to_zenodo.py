#!/usr/bin/env python3
"""Archive the OSIRIS-ECHO-FEZ-CONFIRM paper and its data on Zenodo, in two separate steps.

  --dry-run   list the bundle and the metadata; no network.
  --draft     create (or reuse) a draft deposition, print its prereserved DOI into the paper by rerunning
              generate_echo_confirm_paper.py, and upload the bundle. A draft is private and can be deleted.
  --publish   publish the draft recorded in zenodo_receipt.json. This is irreversible: the DOI becomes permanent.
              It also requires --confirm <deposition id>.

The token is read only from the environment (ZENODO_API_TOKEN, OSIRIS_ZENODO_TOKEN or ZENODO_TOKEN); this
script never opens a .env file and never prints the token.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

API = "https://zenodo.org/api/deposit/depositions"
TOKEN_NAMES = ("ZENODO_API_TOKEN", "OSIRIS_ZENODO_TOKEN", "ZENODO_TOKEN")
RECEIPT = HERE / "zenodo_receipt.json"
CONF = ROOT / "experiments" / "echo_fez_confirmatory"
PARENT = ROOT / "experiments" / "echo_fez_staged"
STEM = "echo_fez_confirm_six_window"


def bundle() -> List[Tuple[Path, str]]:
    """(local path, name in the Zenodo record). Record names are flat, so data files get a prefix."""
    paper = [f"{STEM}.pdf", f"{STEM}.tex", "fig1_echo_confirm_rank_correlations.pdf",
             "fig1_echo_confirm_rank_correlations.svg", "fig2_echo_confirm_per_placement.pdf",
             "fig2_echo_confirm_per_placement.svg", "echo_confirm_numbers.json", "compute_echo_confirm_numbers.py",
             "generate_echo_confirm_paper.py", "SHA256SUMS.txt"]
    out = [(HERE / n, n) for n in paper]
    out.append((ROOT / "papers" / "_pdf_preprint_renderer.py", "_pdf_preprint_renderer.py"))
    out += [(CONF / "PRE_REGISTRATION.md", "echo_confirm_PRE_REGISTRATION.md"),
            (CONF / "run_echo_confirmatory.py", "run_echo_confirmatory.py"),
            (CONF / "confirmatory_results.json", "confirmatory_results.json")]
    for w in range(1, 7):
        for n in ("calibration_snapshot.json", "raw_counts.json.gz", "window_record.json"):
            out.append((CONF / "windows" / f"W{w}" / n, f"W{w}_{n}"))
    out += [(PARENT / "PRE_REGISTRATION.md", "echo_fez_parent_PRE_REGISTRATION.md"),
            (PARENT / "stage_and_harvest_echo_fez.py", "stage_and_harvest_echo_fez.py"),
            (PARENT / "echo_fez_staged_circuits.qpy", "echo_fez_staged_circuits.qpy"),
            (PARENT / "echo_fez_staging_manifest.json", "echo_fez_staging_manifest.json"),
            (PARENT / "physical_echo_fez_results.json", "pilot_P1_physical_echo_fez_results.json")]
    missing = [str(p) for p, _ in out if not p.is_file()]
    if missing:
        raise SystemExit(f"bundle files missing: {missing}")
    names = [n for _, n in out]
    if len(set(names)) != len(names):
        raise SystemExit("duplicate names in the bundle")
    return out


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _token() -> str:
    for name in TOKEN_NAMES:
        val = os.environ.get(name, "").strip()
        if val:
            print(f"[zenodo] token from ${name} (len {len(val)}, sha256[:8] "
                  f"{hashlib.sha256(val.encode()).hexdigest()[:8]})", file=sys.stderr)
            return val
    raise SystemExit(f"no Zenodo token in the environment ({', '.join(TOKEN_NAMES)})")


def _call(method: str, url: str, token: str, body: Optional[bytes] = None,
          ctype: str = "application/json") -> Dict[str, Any]:
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": ctype,
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:800]
        raise SystemExit(f"{method} {url} -> HTTP {exc.code}: {detail}") from None
    return json.loads(raw) if raw else {}


def _metadata() -> Dict[str, Any]:
    meta = json.loads((HERE / "zenodo_metadata.json").read_text(encoding="utf-8"))
    meta.pop("prereserve_doi", None)
    return meta


def _write_receipt(rec: Dict[str, Any]) -> None:
    RECEIPT.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def dry_run() -> None:
    for path, name in bundle():
        print(f"{path.stat().st_size:>10,}  {_sha256(path)[:16]}  {name}")
    print(json.dumps(_metadata(), indent=2, ensure_ascii=False)[:1500])


def draft() -> None:
    token = _token()
    prev = json.loads(RECEIPT.read_text(encoding="utf-8")) if RECEIPT.is_file() else {}
    if prev.get("state") == "published":
        raise SystemExit("already published; a new version needs actions/newversion, not --draft")
    if prev.get("deposition_id"):
        dep = _call("GET", f"{API}/{prev['deposition_id']}", token)
    else:
        meta = _metadata()
        meta["prereserve_doi"] = True
        dep = _call("POST", API, token, json.dumps({"metadata": meta}).encode("utf-8"))
    dep_id = int(dep["id"])
    doi = dep["metadata"]["prereserve_doi"]["doi"]
    print(f"[zenodo] draft deposition {dep_id}, prereserved DOI {doi}")

    from papers.echo_fez_confirm_six_window.generate_echo_confirm_paper import generate
    generate(doi)
    _call("PUT", f"{API}/{dep_id}", token, json.dumps({"metadata": _metadata()}).encode("utf-8"))

    bucket = dep["links"]["bucket"]
    files: Dict[str, str] = {}
    for path, name in bundle():
        res = _call("PUT", f"{bucket}/{urllib.parse.quote(name)}", token, path.read_bytes(),
                    ctype="application/octet-stream")
        sha = _sha256(path)
        if res.get("checksum") != f"md5:{hashlib.md5(path.read_bytes()).hexdigest()}":
            raise SystemExit(f"checksum mismatch after uploading {name}: {res.get('checksum')}")
        files[name] = sha
        print(f"[zenodo] uploaded {name}")
    _write_receipt({"paper": "echo_fez_confirm_six_window", "deposition_id": dep_id, "state": "draft",
                    "prereserved_doi": doi, "draft_url": dep["links"].get("html"), "files": files})
    print(f"[zenodo] draft ready: {dep['links'].get('html')} (not published)")


def publish(confirm: Optional[int]) -> None:
    rec = json.loads(RECEIPT.read_text(encoding="utf-8")) if RECEIPT.is_file() else {}
    if rec.get("state") != "draft":
        raise SystemExit("no draft recorded in zenodo_receipt.json; run --draft first")
    if confirm != rec["deposition_id"]:
        raise SystemExit(f"publishing is irreversible; pass --confirm {rec['deposition_id']} to publish this draft")
    for path, name in bundle():
        if rec["files"].get(name) != _sha256(path):
            raise SystemExit(f"{name} changed since it was uploaded; rerun --draft before publishing")
    token = _token()
    dep = _call("POST", f"{API}/{rec['deposition_id']}/actions/publish", token)
    if not dep.get("submitted") or dep.get("state") != "done":
        raise SystemExit(f"publish did not complete: state={dep.get('state')} submitted={dep.get('submitted')}")
    rec.update(state="published", doi=dep.get("doi") or rec["prereserved_doi"],
               record_url=dep["links"].get("record_html") or dep["links"].get("html"))
    _write_receipt(rec)
    print(f"[zenodo] published: doi {rec['doi']} {rec['record_url']}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--draft", action="store_true")
    mode.add_argument("--publish", action="store_true")
    ap.add_argument("--confirm", type=int, help="deposition id; required with --publish")
    args = ap.parse_args()
    if args.dry_run:
        dry_run()
    elif args.draft:
        draft()
    else:
        publish(args.confirm)


if __name__ == "__main__":
    main()
