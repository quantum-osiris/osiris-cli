"""Read-only Zenodo research client: search, DOI resolution, metadata, citation, checksum verification.

Nothing here uploads, edits or publishes. Draft deposition preparation only writes a local manifest;
publishing requires a separate, explicitly authorized step that this module does not implement.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterator, List, Optional

API = "https://zenodo.org/api"


def _get(path: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"User-Agent": "osiris-cli", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def search(query: str, size: int = 10, kind: Optional[str] = None) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {"q": query, "size": max(1, min(size, 50)), "sort": "bestmatch"}
    if kind:
        params["type"] = kind
    return [summarize(h) for h in _get("/records", params).get("hits", {}).get("hits", [])]


def resolve(ident: str) -> Dict[str, Any]:
    """Accepts a record id, a Zenodo DOI, a doi.org URL, or any DOI indexed by Zenodo."""
    ident = ident.strip()
    ident = re.sub(r"^https?://(dx\.)?doi\.org/", "", ident)
    m = re.fullmatch(r"(?:10\.5281/zenodo\.)?(\d+)", ident)
    if m:
        return _get(f"/records/{m.group(1)}")
    hits = _get("/records", {"q": f'doi:"{ident}"', "size": 1}).get("hits", {}).get("hits", [])
    if not hits:
        raise LookupError(f"no Zenodo record for {ident!r}")
    return hits[0]


def classify_evidence(rec: Dict[str, Any]) -> str:
    """Provenance class from metadata only. 'independently reproduced' can never be inferred here."""
    meta = rec.get("metadata", {})
    rtype = (meta.get("resource_type") or {})
    sub = rtype.get("subtype") or rtype.get("type") or ""
    if sub in ("article", "conferencepaper") and meta.get("journal", {}).get("title"):
        return "peer_reviewed_publication_claimed"
    return {"preprint": "preprint", "report": "technical_report", "technicalnote": "technical_report",
            "dataset": "dataset", "software": "software", "article": "author_reported_article"}.get(sub, "author_reported")


def summarize(rec: Dict[str, Any]) -> Dict[str, Any]:
    meta = rec.get("metadata", {})
    return {
        "id": rec.get("id"), "doi": rec.get("doi") or meta.get("doi"), "title": meta.get("title"),
        "creators": [c.get("name") for c in meta.get("creators", [])], "publication_date": meta.get("publication_date"),
        "version": meta.get("version"), "concept_doi": rec.get("conceptdoi"),
        "resource_type": (meta.get("resource_type") or {}).get("title"),
        "evidence_class": classify_evidence(rec), "keywords": meta.get("keywords", []),
        "files": [{"key": f.get("key"), "size": f.get("size"), "checksum": f.get("checksum")}
                  for f in rec.get("files", [])],
        "url": rec.get("links", {}).get("self_html"),
    }


def versions(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    link = rec.get("links", {}).get("versions")
    if not link:
        return []
    req = urllib.request.Request(link, headers={"User-Agent": "osiris-cli"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        hits = json.loads(resp.read().decode()).get("hits", {}).get("hits", [])
    return [{"id": h.get("id"), "doi": h.get("doi"), "version": h["metadata"].get("version"),
             "publication_date": h["metadata"].get("publication_date")} for h in hits]


def cite(rec: Dict[str, Any]) -> str:
    s = summarize(rec)
    year = (s["publication_date"] or "")[:4]
    authors = "; ".join(s["creators"]) or "Unknown"
    ver = f" (version {s['version']})" if s["version"] else ""
    return f"{authors} ({year}). {s['title']}{ver}. Zenodo. https://doi.org/{s['doi']}"


def verify_checksum(path: str, expected: str) -> bool:
    """`expected` is Zenodo's '<algo>:<hex>' form (md5 for classic records, sha256 where provided)."""
    algo, _, want = expected.partition(":")
    h = hashlib.new(algo or "md5")
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest() == want


def download(rec: Dict[str, Any], key: str, dest: str) -> Dict[str, Any]:
    f = next((x for x in rec.get("files", []) if x.get("key") == key), None)
    if not f:
        raise LookupError(f"file {key!r} not in record {rec.get('id')}")
    url = f["links"]["self"]
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "osiris-cli"}), timeout=60) as r, \
            open(dest, "wb") as out:
        for chunk in iter(lambda: r.read(1 << 20), b""):
            out.write(chunk)
    return {"file": dest, "checksum_ok": verify_checksum(dest, f["checksum"]), "expected": f["checksum"]}


def prepare_draft(title: str, description: str, creators: List[str], files: List[str], out_path: str,
                  upload_type: str = "dataset") -> Dict[str, Any]:
    """Write a LOCAL deposition manifest with file sha256 digests. Performs no network call."""
    entries = []
    for p in files:
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        entries.append({"path": p, "sha256": h.hexdigest()})
    manifest = {"schema": "osiris.zenodo-draft.v1", "upload_type": upload_type, "title": title,
                "description": description, "creators": [{"name": c} for c in creators], "files": entries,
                "published": False, "requires_explicit_authorization": True}
    with open(out_path, "w") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
    return manifest
