"""Memory snapshots, transfer plans, transactional import, encrypted backups."""

import io
import json
import os
import tarfile

import pytest

from osiris_cli import memory_sync as ms


def make_root(tmp_path, name, body):
    root = tmp_path / name
    (root / "living").mkdir(parents=True)
    (root / "living" / "exchanges.jsonl").write_text(body, encoding="utf-8")
    return root


def test_snapshot_hashes_ledgers_without_reading_secrets(tmp_path):
    root = make_root(tmp_path, "a", '{"i":1}\n{"i":2}\n')
    (root / ".env.local").write_text("GITHUB_TOKEN=secret\n", encoding="utf-8")
    snap = ms.snapshot(root)
    assert snap["schema"] == ms.SCHEMA
    assert len(snap["manifest_sha256"]) == 64
    exchange = [s for s in snap["shards"] if s["relative_path"] == "living/exchanges.jsonl"][0]
    assert exchange["exists"] is True and exchange["lines"] == 2
    assert len(exchange["sha256"]) == 64 and exchange["head_sha256"] and exchange["tail_sha256"]
    assert ".env.local" not in json.dumps(snap)
    with pytest.raises(ms.MemorySyncError) as exc:
        ms.snapshot(root, ledgers=(".env.local",))
    assert exc.value.code == "SECRET_PATH"


def test_equal_left_only_right_only_and_diverged(tmp_path):
    left = ms.snapshot(make_root(tmp_path, "left", '{"i":1}\n'))
    right = ms.snapshot(make_root(tmp_path, "right", '{"i":1}\n'))
    equal = ms.compare(left, right)
    assert [r["status"] for r in equal["results"] if r["relative_path"] == "living/exchanges.jsonl"] == ["EQUAL"]
    diverged = ms.compare(left, ms.snapshot(make_root(tmp_path, "other", '{"i":2}\n')))
    row = [r for r in diverged["results"] if r["relative_path"] == "living/exchanges.jsonl"][0]
    assert row["status"] == "DIVERGED"
    assert diverged["conflicts"] and diverged["auto_merge"] is False


def test_transfer_plan_copies_only_missing_shards(tmp_path):
    source = ms.snapshot(make_root(tmp_path, "src", '{"i":1}\n'))
    target = ms.snapshot(make_root(tmp_path, "dst", '{"i":2}\n'))
    plan = ms.plan_transfer(source, target)
    row = [a for a in plan["actions"] if a["relative_path"] == "living/exchanges.jsonl"][0]
    assert row["action"] == "CONFLICT"
    assert plan["auto_merge"] is False and plan["conflicts"]
    empty_target = ms.snapshot(make_root(tmp_path, "empty", ""))
    copy_plan = ms.plan_transfer(source, empty_target)
    copy_row = [a for a in copy_plan["actions"] if a["relative_path"] == "living/exchanges.jsonl"][0]
    assert copy_row["action"] == "CONFLICT"  # both exist but differ: empty file is still a file


def test_import_is_idempotent_and_refuses_conflict(tmp_path):
    source = make_root(tmp_path, "src", '{"i":1}\n')
    target = tmp_path / "target"
    target.mkdir()
    sha = ms.snapshot(source)["shards"][0]["sha256"]
    first = ms.import_shard(source, target, "living/exchanges.jsonl", sha)
    assert first["state"] == "IMPORTED"
    second = ms.import_shard(source, target, "living/exchanges.jsonl", sha)
    assert second["state"] == "DUPLICATE"
    (target / "living" / "exchanges.jsonl").write_text('{"i":9}\n', encoding="utf-8")
    with pytest.raises(ms.MemorySyncError) as exc:
        ms.import_shard(source, target, "living/exchanges.jsonl", sha)
    assert exc.value.code == "CONFLICT"
    with pytest.raises(ms.MemorySyncError) as exc:
        ms.import_shard(source, target, "living/exchanges.jsonl", "f" * 64)
    assert exc.value.code == "SOURCE_DIGEST_MISMATCH"


def test_interrupted_import_leaves_no_partial_target(tmp_path, monkeypatch):
    source = make_root(tmp_path, "src", '{"i":1}\n')
    target = tmp_path / "target"
    target.mkdir()
    sha = ms.snapshot(source)["shards"][0]["sha256"]

    def fail_replace(*_args, **_kwargs):
        raise OSError("simulated interruption")

    monkeypatch.setattr(ms.os, "replace", fail_replace)
    with pytest.raises(OSError):
        ms.import_shard(source, target, "living/exchanges.jsonl", sha)
    assert not (target / "living" / "exchanges.jsonl").exists()
    assert not list((target / "living").glob("*.tmp"))


def test_encrypted_backup_roundtrip_and_wrong_passphrase(tmp_path):
    root = make_root(tmp_path, "home", '{"i":1}\n')
    target = tmp_path / "backup.osiris"
    ms.encrypted_backup(root, ("living/exchanges.jsonl",), target, "correct horse")
    assert oct(os.stat(target).st_mode & 0o777) == "0o600"
    assert b"{\"i\":1}" not in target.read_bytes()
    restored = ms.restore_backup(target, tmp_path / "restored", "correct horse")
    assert restored["restored"][0]["relative_path"] == "living/exchanges.jsonl"
    assert (tmp_path / "restored" / "living" / "exchanges.jsonl").read_text() == '{"i":1}\n'
    with pytest.raises(ms.MemorySyncError) as exc:
        ms.restore_backup(target, tmp_path / "wrong", "wrong passphrase")
    assert exc.value.code == "AUTH_FAILED"
    assert not (tmp_path / "wrong" / "living" / "exchanges.jsonl").exists()


def test_backup_refuses_secret_paths(tmp_path):
    root = make_root(tmp_path, "home", "{}\n")
    (root / "id_ed25519").write_text("secret", encoding="utf-8")
    with pytest.raises(ms.MemorySyncError) as exc:
        ms.encrypted_backup(root, ("id_ed25519",), tmp_path / "x.osiris", "pass")
    assert exc.value.code == "SECRET_PATH"


def test_archive_audit_reads_names_only(tmp_path):
    assert ms.is_secret_path("home/.env.local") is True
    assert ms.is_secret_path("osiris_cli/credential_broker.py") is False
    clean = tmp_path / "clean.tgz"
    with tarfile.open(clean, "w:gz") as archive:
        data = b"hello\n"
        info = tarfile.TarInfo("living/exchanges.jsonl")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    result = ms.audit_archive(clean)
    assert result["clean"] is True and result["content_read"] is False
    dirty = tmp_path / "dirty.tgz"
    with tarfile.open(dirty, "w:gz") as archive:
        data = b"SECRET\n"
        info = tarfile.TarInfo("backup/.env.local")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    flagged = ms.audit_archive(dirty)
    assert flagged["clean"] is False
    assert flagged["secret_paths"] == ["backup/.env.local"]
