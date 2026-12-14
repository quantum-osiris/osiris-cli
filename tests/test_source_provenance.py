"""Source provenance: real Git identities, secret exclusion, recovery bundle."""

import json
import os
import subprocess

import pytest

from osiris_cli import source_provenance as sp

IDENTITY = {"GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}


def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "osiris_cli").mkdir()
    (root / "osiris_cli" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=root, check=True, env={**os.environ, **IDENTITY})
    return root


def test_manifest_records_git_identities_and_hashes(tmp_path):
    root = repo(tmp_path)
    (root / "osiris_cli" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    data = sp.manifest(root, node="node-beta")
    assert data["schema"] == sp.SCHEMA
    assert len(data["git"]["head"]) == 40 and len(data["git"]["head_tree"]) == 40
    core = [f for f in data["runtime_source"]["files"] if f["path"] == "osiris_cli/core.py"][0]
    assert len(core["sha256"]) == 64
    assert data["git"]["status"][0]["path"] == "osiris_cli/core.py"
    assert data["diff"]["worktree_sha256"] != sp._sha256_bytes(b"")


def test_manifest_never_reads_or_lists_secret_files(tmp_path):
    root = repo(tmp_path)
    (root / ".env.local").write_text("GITHUB_TOKEN=secret\n", encoding="utf-8")
    (root / "id_ed25519").write_text("signing-secret\n", encoding="utf-8")
    (root / "osiris_cli" / "token_store.json").write_text('{"token": "x"}', encoding="utf-8")
    (root / "osiris_cli" / "credential_broker.py").write_text("TOKEN = 'not-a-secret'\n", encoding="utf-8")
    data = sp.manifest(root, node="node-beta")
    text = json.dumps(data)
    assert "GITHUB_TOKEN" not in text and "signing-secret" not in text
    assert ".env.local" not in text and "id_ed25519" not in text
    assert not any(f["path"].endswith("token_store.json") for f in data["source"]["files"])
    assert any(f["path"].endswith("credential_broker.py") for f in data["source"]["files"])
    assert sp._is_secret("creds/token_store.json") is True
    assert sp._is_secret("osiris_cli/credential_broker.py") is False


def test_compare_reports_equal_only_and_different(tmp_path):
    left = sp.manifest(repo(tmp_path / "a"), node="node-alpha")
    right = sp.manifest(repo(tmp_path / "b"), node="node-beta")
    equal = sp.compare(left, right)
    assert equal["equal"] is True and equal["equal_count"] >= 1
    root = repo(tmp_path / "c")
    (root / "osiris_cli" / "extra.py").write_text("X = 1\n", encoding="utf-8")
    (root / "osiris_cli" / "core.py").write_text("VALUE = 3\n", encoding="utf-8")
    changed = sp.compare(left, sp.manifest(root, node="node-beta"))
    assert changed["equal"] is False
    assert "osiris_cli/core.py" in [row["path"] for row in changed["different"]]
    assert "osiris_cli/extra.py" in changed["only_right"]


def test_recovery_bundle_contains_patch_and_untracked_source_only(tmp_path):
    root = repo(tmp_path)
    (root / "osiris_cli" / "core.py").write_text("VALUE = 4\n", encoding="utf-8")
    (root / "osiris_cli" / "new.py").write_text("NEW = True\n", encoding="utf-8")
    (root / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
    data = sp.manifest(root, node="node-alpha")
    target = sp.recovery_bundle(data, tmp_path / "recovery.tgz")
    assert oct(os.stat(target).st_mode & 0o777) == "0o600"
    with sp.tarfile.open(target) as archive:
        names = archive.getnames()
        assert "tracked.patch" in names and "RESTORE.json" in names
        assert "untracked/osiris_cli/new.py" in names
        assert not any(".env" in name for name in names)
        instructions = json.loads(archive.extractfile("RESTORE.json").read())
        assert instructions["schema"] == "osiris.recovery-bundle/v1"
        assert "untracked/osiris_cli/new.py".split("/", 1)[1] in instructions["untracked"]


def test_a_non_git_directory_is_refused(tmp_path):
    with pytest.raises(sp.ProvenanceError) as exc:
        sp.manifest(tmp_path, node="node-beta")
    assert exc.value.code == "NOT_A_GIT_REPO"
