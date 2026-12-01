"""Zenodo client: offline logic only (no network)."""
import hashlib
import json

from osiris_cli import zenodo_client as z

REC = {"id": 7, "doi": "10.5281/zenodo.7", "conceptdoi": "10.5281/zenodo.6",
       "metadata": {"title": "T", "creators": [{"name": "A B"}], "publication_date": "2026-01-02", "version": "1.0",
                    "resource_type": {"type": "publication", "subtype": "preprint", "title": "Preprint"}},
       "files": [{"key": "a.txt", "size": 1, "checksum": "md5:" + hashlib.md5(b"x").hexdigest()}]}


def test_classification_never_claims_reproduction():
    assert z.classify_evidence(REC) == "preprint"
    journal = {"metadata": {"resource_type": {"subtype": "article"}, "journal": {"title": "J"}}}
    assert z.classify_evidence(journal) == "peer_reviewed_publication_claimed"
    assert "reproduced" not in z.classify_evidence({"metadata": {}})


def test_cite_and_checksum(tmp_path):
    assert z.cite(REC) == "A B (2026). T (version 1.0). Zenodo. https://doi.org/10.5281/zenodo.7"
    f = tmp_path / "a.txt"
    f.write_bytes(b"x")
    assert z.verify_checksum(str(f), REC["files"][0]["checksum"])
    f.write_bytes(b"y")
    assert not z.verify_checksum(str(f), REC["files"][0]["checksum"])


def test_prepare_draft_is_local_and_unpublished(tmp_path):
    f = tmp_path / "d.bin"
    f.write_bytes(b"abc")
    out = tmp_path / "m.json"
    m = z.prepare_draft("T", "D", ["A"], [str(f)], str(out))
    assert m["published"] is False and m["files"][0]["sha256"] == hashlib.sha256(b"abc").hexdigest()
    assert json.loads(out.read_text())["requires_explicit_authorization"] is True
