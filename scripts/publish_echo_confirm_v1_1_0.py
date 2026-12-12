#!/usr/bin/env python3
"""Publish ECHO-FEZ-CONFIRM v1.1.0 as a new version of doi:10.5281/zenodo.24988612, in separate steps.

  (no flag) / --dry-run
        Check the candidate offline and print the plan: target record, every file in the final v1.1.0
        record with size and sha256, the files to delete from the new-version draft, the files to upload,
        and the metadata. No network access, no token needed.

  --draft --approve-sha256sums <sha256>
        Create the new-version draft on Zenodo (actions/newversion on deposition 24988612), delete the 13
        files carried over from v1.0.0 that v1.1.0 replaces, check the 24 kept files against the local
        copies, upload the 23 new or replaced files, set the metadata, and check the draft's final file list.
        A draft is private and can be discarded on zenodo.org. Nothing is published. The sha256 you pass
        must equal the current sha256 of the candidate's SHA256SUMS.txt, the hash on
        PUBLICATION_AUTHORIZATION_CARD.md, so the draft is tied to the files the operator approved.

  --publish --confirm <draft deposition id>
        Re-check the draft recorded by --draft against the plan, then publish it. Irreversible: it mints
        the v1.1.0 DOI and makes the files permanent.

The token is read only from the ZENODO_TOKEN environment variable, and only by --draft and --publish.
This script never opens a .env file and never prints the token, its length or any hash of it.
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
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
CAND = ROOT / "papers" / "echo_fez_confirm_six_window_v1_1_0_candidate"
V100 = ROOT / "papers" / "echo_fez_confirm_six_window"
RECEIPT = ROOT / "papers" / "echo_fez_confirm_six_window_v1_1_0_publication" / "zenodo_receipt.json"

API = "https://zenodo.org/api/deposit/depositions"
TOKEN_ENV = "ZENODO_TOKEN"
PARENT_DEPOSITION = 24988612
PARENT_DOI = "10.5281/zenodo.24988612"
VERSION = "1.1.0"
EXPECTED_FINAL_COUNT = 47

Call = Callable[..., Dict[str, Any]]


class PlanError(SystemExit):
    pass


# ---------------------------------------------------------------- offline plan

def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def build_plan(root: Path = ROOT) -> Dict[str, Any]:
    """Check the candidate against its manifest, SHA256SUMS.txt and the v1.0.0 receipt; return the plan.

    Raises PlanError listing every problem found. Reads local files only.
    """
    cand = root / CAND.relative_to(ROOT)
    v100 = root / V100.relative_to(ROOT)
    manifest = json.loads((cand / "CANDIDATE_MANIFEST.json").read_text(encoding="utf-8"))
    v100_receipt = json.loads((v100 / "zenodo_receipt.json").read_text(encoding="utf-8"))
    v100_files: Dict[str, str] = v100_receipt["files"]
    problems: List[str] = []

    if manifest.get("version") != VERSION:
        problems.append(f"manifest version is {manifest.get('version')!r}, expected {VERSION}")
    if manifest.get("corrects") != PARENT_DOI:
        problems.append(f"manifest corrects {manifest.get('corrects')!r}, expected {PARENT_DOI}")
    if v100_receipt.get("deposition_id") != PARENT_DEPOSITION or v100_receipt.get("state") != "published":
        problems.append("v1.0.0 receipt does not describe published deposition 24988612")

    keep: List[Dict[str, Any]] = []      # carried over from v1.0.0 unchanged; not re-uploaded
    upload: List[Dict[str, Any]] = []    # new or replaced; uploaded from the repository
    names = [f["upload_name"] for f in manifest["upload_plan"]]
    if len(set(names)) != len(names):
        problems.append("duplicate upload names in CANDIDATE_MANIFEST.json")

    for f in manifest["upload_plan"]:
        name, path = f["upload_name"], root / f["repository_path"]
        if not path.is_file():
            problems.append(f"missing: {f['repository_path']}")
            continue
        sha = _sha256(path)
        if sha != f["sha256"]:
            problems.append(f"sha256 of {f['repository_path']} differs from the manifest")
        entry = {"name": name, "path": path, "sha256": sha, "size": path.stat().st_size,
                 "md5": _md5(path), "status": f["status"]}
        if f["status"] == "unchanged":
            if v100_files.get(name) != sha:
                problems.append(f"{name} is marked unchanged but differs from the v1.0.0 receipt")
            keep.append(entry)
        elif f["status"] in ("replaced", "new"):
            if name in v100_files and f["status"] == "new":
                problems.append(f"{name} is marked new but v1.0.0 has a file with that name")
            if f["status"] == "replaced":
                old = f.get("replaces")
                if old not in v100_files:
                    problems.append(f"{name} replaces {old!r}, which v1.0.0 does not have")
                elif f.get("replaced_sha256") and f["replaced_sha256"] != v100_files[old]:
                    problems.append(f"{name}: replaced_sha256 differs from the v1.0.0 receipt for {old}")
            upload.append(entry)
        else:
            problems.append(f"{name}: unknown status {f['status']!r}")

    for name in ("CANDIDATE_MANIFEST.json", "SHA256SUMS.txt"):
        p = cand / name
        upload.append({"name": name, "path": p, "sha256": _sha256(p), "size": p.stat().st_size,
                       "md5": _md5(p), "status": "replaced" if name in v100_files else "new"})

    # SHA256SUMS.txt must list exactly every uploaded file except itself, with matching hashes.
    sums: Dict[str, str] = {}
    for line in (cand / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, _, fname = line.partition("  ")
            sums[fname] = digest
    final = {e["name"]: e for e in keep + upload}
    expected_sums = {n: e["sha256"] for n, e in final.items() if n != "SHA256SUMS.txt"}
    if sums != expected_sums:
        extra = sorted(set(sums) - set(expected_sums))
        missing = sorted(set(expected_sums) - set(sums))
        wrong = sorted(n for n in set(sums) & set(expected_sums) if sums[n] != expected_sums[n])
        problems.append(f"SHA256SUMS.txt mismatch: extra={extra} missing={missing} wrong_hash={wrong}")

    # Every v1.0.0 file the new-version draft inherits is either kept as-is or deleted.
    delete = sorted(set(v100_files) - {e["name"] for e in keep})
    listed_removed = set(manifest.get("removed_from_v1_0_0", []))
    if set(delete) - {"SHA256SUMS.txt"} != listed_removed:
        problems.append(f"files to delete {delete} do not match removed_from_v1_0_0 (+ SHA256SUMS.txt)")
    clash = sorted({e["name"] for e in upload} & (set(v100_files) - set(delete)))
    if clash:
        problems.append(f"uploads would collide with kept v1.0.0 files: {clash}")

    if len(final) != EXPECTED_FINAL_COUNT:
        problems.append(f"final record has {len(final)} files, expected {EXPECTED_FINAL_COUNT}")

    metadata = json.loads((cand / "zenodo_metadata.json").read_text(encoding="utf-8"))
    if metadata.get("version") != VERSION:
        problems.append(f"zenodo_metadata.json version is {metadata.get('version')!r}")

    if problems:
        raise PlanError("candidate is not ready:\n  - " + "\n  - ".join(problems))
    return {
        "keep": sorted(keep, key=lambda e: e["name"]),
        "upload": sorted(upload, key=lambda e: e["name"]),
        "delete": delete,
        "final": [final[n] for n in sorted(final)],
        "metadata": metadata,
        "sha256sums_sha256": _sha256(cand / "SHA256SUMS.txt"),
        "manifest_sha256": _sha256(cand / "CANDIDATE_MANIFEST.json"),
        "metadata_sha256": _sha256(cand / "zenodo_metadata.json"),
    }


def deposit_metadata(plan: Dict[str, Any]) -> Dict[str, Any]:
    meta = dict(plan["metadata"])
    meta.pop("prereserve_doi", None)  # a new-version draft gets its own prereserved DOI from Zenodo
    return meta


def dry_run(plan: Dict[str, Any]) -> None:
    print(f"target: new version {VERSION} of doi:{PARENT_DOI} (POST {API}/{PARENT_DEPOSITION}/actions/newversion)")
    print("mode: DRY RUN - no network access, no token read, nothing written")
    print(f"approval hashes: SHA256SUMS.txt {plan['sha256sums_sha256']}")
    print(f"                 CANDIDATE_MANIFEST.json {plan['manifest_sha256']}")
    print(f"                 zenodo_metadata.json {plan['metadata_sha256']}")
    print(f"\nfinal v1.1.0 record: {len(plan['final'])} files "
          f"(kept from v1.0.0 {len(plan['keep'])}, uploaded {len(plan['upload'])})")
    for e in plan["final"]:
        action = "keep" if e in plan["keep"] else f"upload ({e['status']})"
        print(f"  {e['size']:>10,}  {e['sha256']}  {e['name']:<44} {action}")
    print(f"\ndelete from the new-version draft before uploading: {len(plan['delete'])} files")
    for n in plan["delete"]:
        print(f"  - {n}")
    meta = deposit_metadata(plan)
    print("\nmetadata to set:")
    for k in ("title", "version", "publication_date", "upload_type", "publication_type", "license",
              "access_right"):
        print(f"  {k}: {meta.get(k)}")
    print(f"  creators: {[c.get('name') for c in meta.get('creators', [])]}")
    print(f"  related_identifiers: {[(r['relation'], r['identifier']) for r in meta.get('related_identifiers', [])]}")
    print(f"  description: {len(meta.get('description', ''))} characters (from zenodo_metadata.json)")
    print(f"\nnext step (operator): --draft --approve-sha256sums {plan['sha256sums_sha256']}")


# ---------------------------------------------------------------- network steps

def _token() -> str:
    val = os.environ.get(TOKEN_ENV, "").strip()
    if not val:
        raise SystemExit(f"no Zenodo token: set ${TOKEN_ENV} in this shell's environment")
    print(f"[zenodo] using token from ${TOKEN_ENV}", file=sys.stderr)
    return val


def http_call(method: str, url: str, token: str, body: Optional[bytes] = None,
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


def _draft_files(call: Call, token: str, dep_id: int) -> List[Dict[str, Any]]:
    res = call("GET", f"{API}/{dep_id}/files", token)
    return res if isinstance(res, list) else res.get("files", [])


def _check_final(files: List[Dict[str, Any]], plan: Dict[str, Any]) -> None:
    have = {f["filename"]: str(f.get("checksum", "")).replace("md5:", "") for f in files}
    want = {e["name"]: e["md5"] for e in plan["final"]}
    if have != want:
        extra = sorted(set(have) - set(want))
        missing = sorted(set(want) - set(have))
        wrong = sorted(n for n in set(have) & set(want) if have[n] != want[n])
        raise SystemExit(f"draft file list differs from the plan: extra={extra} missing={missing} "
                         f"wrong_checksum={wrong}; nothing was published")


def _write_receipt(rec: Dict[str, Any]) -> None:
    RECEIPT.parent.mkdir(parents=True, exist_ok=True)
    with open(RECEIPT, "w", encoding="utf-8", newline="\n") as fh:  # Path.write_text has no newline= before 3.10
        fh.write(json.dumps(rec, indent=2, sort_keys=True) + "\n")


def draft(plan: Dict[str, Any], approved: str, call: Call = http_call) -> Dict[str, Any]:
    if approved != plan["sha256sums_sha256"]:
        raise SystemExit("--approve-sha256sums does not match the current SHA256SUMS.txt "
                         f"({plan['sha256sums_sha256']}); review the candidate and the card again")
    prev = json.loads(RECEIPT.read_text(encoding="utf-8")) if RECEIPT.is_file() else {}
    if prev.get("state") in ("draft", "published"):
        raise SystemExit(f"a v1.1.0 {prev['state']} is already recorded in {RECEIPT.relative_to(ROOT)} "
                         f"(deposition {prev.get('deposition_id')}); not creating another")
    token = _token()
    parent = call("POST", f"{API}/{PARENT_DEPOSITION}/actions/newversion", token)
    latest = parent.get("links", {}).get("latest_draft")
    if not latest:
        raise SystemExit("Zenodo returned no latest_draft link for the new version")
    dep = call("GET", latest, token)
    dep_id = int(dep["id"])
    print(f"[zenodo] new-version draft {dep_id} created (private, not published)")
    _write_receipt({"paper": "echo_fez_confirm_six_window", "version": VERSION, "parent_doi": PARENT_DOI,
                    "deposition_id": dep_id, "state": "draft_incomplete"})

    files = _draft_files(call, token, dep_id)
    by_name = {f["filename"]: f for f in files}
    for name in plan["delete"]:
        if name not in by_name:
            raise SystemExit(f"expected carried-over file {name} is not in the draft")
        call("DELETE", f"{API}/{dep_id}/files/{by_name[name]['id']}", token)
        print(f"[zenodo] deleted carried-over {name}")
    for e in plan["keep"]:
        got = str(by_name.get(e["name"], {}).get("checksum", "")).replace("md5:", "")
        if got != e["md5"]:
            raise SystemExit(f"carried-over {e['name']} does not match the local file (md5 {got!r})")

    bucket = dep["links"]["bucket"]
    for e in plan["upload"]:
        data = e["path"].read_bytes()
        res = call("PUT", f"{bucket}/{urllib.parse.quote(e['name'])}", token, data,
                   ctype="application/octet-stream")
        if res.get("checksum") != f"md5:{e['md5']}":
            raise SystemExit(f"checksum mismatch after uploading {e['name']}: {res.get('checksum')}")
        print(f"[zenodo] uploaded {e['name']}")

    call("PUT", f"{API}/{dep_id}", token, json.dumps({"metadata": deposit_metadata(plan)}).encode("utf-8"))
    dep = call("GET", f"{API}/{dep_id}", token)
    _check_final(_draft_files(call, token, dep_id), plan)
    doi = (dep.get("metadata", {}).get("prereserve_doi") or {}).get("doi")
    rec = {"paper": "echo_fez_confirm_six_window", "version": VERSION, "parent_doi": PARENT_DOI,
           "deposition_id": dep_id, "state": "draft", "prereserved_doi": doi,
           "draft_url": dep.get("links", {}).get("html"),
           "approved_sha256sums": approved,
           "files": {e["name"]: e["sha256"] for e in plan["final"]}}
    _write_receipt(rec)
    print(f"[zenodo] draft {dep_id} ready, {len(plan['final'])} files checked; prereserved DOI {doi}")
    print(f"[zenodo] review it at {rec['draft_url']}, then: --publish --confirm {dep_id}")
    return rec


def publish(plan: Dict[str, Any], confirm: Optional[int], call: Call = http_call) -> Dict[str, Any]:
    rec = json.loads(RECEIPT.read_text(encoding="utf-8")) if RECEIPT.is_file() else {}
    if rec.get("state") != "draft":
        raise SystemExit(f"no complete v1.1.0 draft recorded in {RECEIPT.relative_to(ROOT)}; run --draft first")
    if confirm != rec["deposition_id"]:
        raise SystemExit(f"publishing is irreversible; pass --confirm {rec['deposition_id']} to publish that draft")
    if rec.get("approved_sha256sums") != plan["sha256sums_sha256"]:
        raise SystemExit("SHA256SUMS.txt changed since the draft was made; discard the draft and run --draft again")
    token = _token()
    _check_final(_draft_files(call, token, rec["deposition_id"]), plan)
    dep = call("POST", f"{API}/{rec['deposition_id']}/actions/publish", token)
    if not dep.get("submitted") or dep.get("state") != "done":
        raise SystemExit(f"publish did not complete: state={dep.get('state')} submitted={dep.get('submitted')}")
    rec.update(state="published", doi=dep.get("doi") or rec.get("prereserved_doi"),
               record_url=dep.get("links", {}).get("record_html") or dep.get("links", {}).get("html"))
    _write_receipt(rec)
    print(f"[zenodo] published v{VERSION}: doi {rec['doi']} {rec['record_url']}")
    return rec


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="default; offline")
    mode.add_argument("--draft", action="store_true", help="create and fill the new-version draft (network)")
    mode.add_argument("--publish", action="store_true", help="publish the recorded draft (network, irreversible)")
    ap.add_argument("--approve-sha256sums", metavar="SHA256", help="required with --draft")
    ap.add_argument("--confirm", type=int, metavar="DEPOSITION_ID", help="required with --publish")
    args = ap.parse_args(argv)
    plan = build_plan()
    if args.draft:
        if not args.approve_sha256sums:
            ap.error("--draft needs --approve-sha256sums <sha256 of SHA256SUMS.txt from the card>")
        draft(plan, args.approve_sha256sums)
    elif args.publish:
        publish(plan, args.confirm)
    else:
        dry_run(plan)


if __name__ == "__main__":
    main()
