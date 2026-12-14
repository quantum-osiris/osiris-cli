"""Offline tests for scripts/publish_echo_confirm_v1_1_0.py. No test touches the network: the Zenodo API is a fake."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("publish_v110", ROOT / "scripts" / "publish_echo_confirm_v1_1_0.py")
pub = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pub)

CARD_SHA256SUMS = "cd574f45358aa97f01d15ebbb308be7919685095ef95048af751bd456f92a9a8"
FAKE_TOKEN = "fake-token-value-for-tests-0123456789"


@pytest.fixture(scope="module")
def plan():
    return pub.build_plan()


def test_plan_matches_authorization_card(plan):
    assert len(plan["final"]) == 47
    assert len(plan["keep"]) == 24 and len(plan["upload"]) == 23
    assert plan["sha256sums_sha256"] == CARD_SHA256SUMS
    assert plan["manifest_sha256"] == "dd19f0e255efd446f84082aedb677a0c14998c1e9e0119c217bcd19d1a364558"
    assert plan["metadata_sha256"] == "72199ddcdd6e035da15f10be3f92593ad262602a0da4f922ed71387334ef677f"
    card = (pub.CAND / "PUBLICATION_AUTHORIZATION_CARD.md").read_text(encoding="utf-8")
    card_deletes = sorted(line.strip()[3:-1] for line in card.splitlines()
                          if line.strip().startswith("- `") and line.strip().endswith("`"))
    assert plan["delete"] == card_deletes


def test_dry_run_makes_no_network_call(plan, monkeypatch, capsys):
    def boom(*a, **k):
        raise AssertionError("network used in dry run")
    monkeypatch.setattr(pub.urllib.request, "urlopen", boom)
    monkeypatch.setenv(pub.TOKEN_ENV, FAKE_TOKEN)
    pub.main([])
    out = capsys.readouterr()
    assert "DRY RUN" in out.out and FAKE_TOKEN not in out.out + out.err


def _copy_layout(dst: Path) -> None:
    manifest = json.loads((pub.CAND / "CANDIDATE_MANIFEST.json").read_text(encoding="utf-8"))
    shutil.copytree(pub.CAND, dst / pub.CAND.relative_to(ROOT))
    (dst / pub.V100.relative_to(ROOT)).mkdir(parents=True)
    shutil.copy(pub.V100 / "zenodo_receipt.json", dst / pub.V100.relative_to(ROOT) / "zenodo_receipt.json")
    for f in manifest["upload_plan"]:
        target = dst / f["repository_path"]
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / f["repository_path"], target)


def test_tampered_file_is_refused(tmp_path):
    _copy_layout(tmp_path)
    pub.build_plan(tmp_path)  # the untouched copy passes
    pdf = tmp_path / pub.CAND.relative_to(ROOT) / "echo_fez_confirm_six_window.pdf"
    pdf.write_bytes(pdf.read_bytes() + b"\n")
    with pytest.raises(SystemExit, match="echo_fez_confirm_six_window.pdf"):
        pub.build_plan(tmp_path)


class FakeZenodo:
    """Just enough of the deposit API: newversion copies the v1.0.0 files into a draft."""

    def __init__(self, plan):
        receipt = json.loads((pub.V100 / "zenodo_receipt.json").read_text(encoding="utf-8"))
        local = {e["name"]: e["md5"] for e in plan["keep"]}
        # carried-over files: kept ones have the local md5; the ones v1.1.0 deletes get a placeholder
        self.files = {n: local.get(n, hashlib.md5(n.encode()).hexdigest()) for n in receipt["files"]}
        self.ids = {n: f"id-{i}" for i, n in enumerate(self.files)}
        self.log, self.published, self.metadata = [], False, None

    def __call__(self, method, url, token, body=None, ctype="application/json"):
        assert token == FAKE_TOKEN
        self.log.append((method, url))
        if url.endswith("/24988612/actions/newversion"):
            return {"links": {"latest_draft": f"{pub.API}/999"}}
        if method == "GET" and url.endswith("/999/files"):
            return [{"filename": n, "id": self.ids[n], "checksum": f"md5:{m}"} for n, m in self.files.items()]
        if method == "GET" and url.endswith("/999"):
            return {"id": 999, "links": {"bucket": "https://bucket/x", "html": "https://zenodo.org/deposit/999"},
                    "metadata": {"prereserve_doi": {"doi": "10.5281/zenodo.999"}}}
        if method == "DELETE":
            fid = url.rsplit("/", 1)[1]
            name = next(n for n, i in self.ids.items() if i == fid)
            del self.files[name]
            return {}
        if method == "PUT" and url.startswith("https://bucket/x/"):
            name = pub.urllib.parse.unquote(url.rsplit("/", 1)[1])
            assert name not in self.files, f"upload collides with existing {name}"
            self.files[name] = hashlib.md5(body).hexdigest()
            self.ids[name] = f"id-new-{name}"
            return {"checksum": f"md5:{self.files[name]}"}
        if method == "PUT" and url.endswith("/999"):
            self.metadata = json.loads(body)["metadata"]
            return {}
        if method == "POST" and url.endswith("/999/actions/publish"):
            self.published = True
            return {"submitted": True, "state": "done", "doi": "10.5281/zenodo.999",
                    "links": {"record_html": "https://zenodo.org/records/999"}}
        raise AssertionError(f"unexpected call {method} {url}")


def test_draft_then_publish_with_fake_api(plan, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pub, "RECEIPT", tmp_path / "zenodo_receipt.json")
    monkeypatch.setenv(pub.TOKEN_ENV, FAKE_TOKEN)
    fake = FakeZenodo(plan)

    with pytest.raises(SystemExit, match="does not match"):
        pub.draft(plan, "0" * 64, call=fake)
    assert fake.log == []

    rec = pub.draft(plan, CARD_SHA256SUMS, call=fake)
    assert rec["state"] == "draft" and len(fake.files) == 47 and not fake.published
    assert fake.metadata["version"] == "1.1.0" and "prereserve_doi" not in fake.metadata
    assert sum(1 for m, _ in fake.log if m == "DELETE") == 13

    with pytest.raises(SystemExit, match="--confirm 999"):
        pub.publish(plan, 123, call=fake)
    assert not fake.published
    rec = pub.publish(plan, 999, call=fake)
    assert fake.published and rec["state"] == "published"

    out = capsys.readouterr()
    assert FAKE_TOKEN not in out.out + out.err
    assert FAKE_TOKEN not in (tmp_path / "zenodo_receipt.json").read_text(encoding="utf-8")


def test_publish_refuses_when_draft_differs(plan, tmp_path, monkeypatch):
    monkeypatch.setattr(pub, "RECEIPT", tmp_path / "zenodo_receipt.json")
    monkeypatch.setenv(pub.TOKEN_ENV, FAKE_TOKEN)
    fake = FakeZenodo(plan)
    pub.draft(plan, CARD_SHA256SUMS, call=fake)
    fake.files["stray.txt"], fake.ids["stray.txt"] = "00", "id-stray"
    with pytest.raises(SystemExit, match="stray.txt"):
        pub.publish(plan, 999, call=fake)
    assert not fake.published


def test_no_token_means_no_draft(plan, tmp_path, monkeypatch):
    monkeypatch.setattr(pub, "RECEIPT", tmp_path / "zenodo_receipt.json")
    monkeypatch.delenv(pub.TOKEN_ENV, raising=False)
    fake = FakeZenodo(plan)
    with pytest.raises(SystemExit, match="ZENODO_TOKEN"):
        pub.draft(plan, CARD_SHA256SUMS, call=fake)
    assert fake.log == []
