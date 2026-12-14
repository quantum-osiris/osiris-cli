"""ACT-05: lease fencing, budgets, cancellation and recovery, with compatibility vectors.

The contract is prepared, not activated. No task-graph receipt schema changed.
"""

import ast
import json
import os

import pytest

from osiris_cli.orchestration import lease_contract as lc

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VECTORS = os.path.join(BIN, "tests", "fixtures", "subagent_lease", "v1_vectors.json")


def load_vectors():
    with open(VECTORS, encoding="utf-8") as handle:
        return json.load(handle)


def valid_record():
    return lc.LeaseRecord.from_dict(load_vectors()["valid"][0])


def test_the_v1_vector_is_valid_and_active():
    record = valid_record()
    lc.validate_active(record, now_epoch_s=1500)
    assert record.schema == lc.SCHEMA
    assert record.fencing_token == 2 and record.parent_fencing_token == 1
    assert record.state == "ACTIVE"


def test_a_stale_token_cannot_write():
    record = valid_record()
    lc.write_with_token(record, fencing_token=2, now_epoch_s=1500)
    with pytest.raises(lc.LeaseError) as exc:
        lc.write_with_token(record, fencing_token=1, now_epoch_s=1500)
    assert exc.value.code == "STALE_FENCING_TOKEN"


def test_an_expired_or_cancelled_lease_cannot_write():
    record = valid_record()
    with pytest.raises(lc.LeaseError) as exc:
        lc.write_with_token(record, fencing_token=2, now_epoch_s=2000)
    assert exc.value.code == "LEASE_EXPIRED"
    cancelled = lc.cancel(record, reason="operator stopped it", now_epoch_s=1200)
    with pytest.raises(lc.LeaseError) as exc:
        lc.write_with_token(cancelled, fencing_token=2, now_epoch_s=1300)
    assert exc.value.code == "LEASE_NOT_ACTIVE"


def test_heartbeat_extends_and_requires_the_current_token():
    record = valid_record()
    renewed = lc.heartbeat(record, fencing_token=2, now_epoch_s=1500, extend_s=600)
    assert renewed.expires_epoch_s == 2100 and renewed.heartbeat_epoch_s == 1500
    with pytest.raises(lc.LeaseError) as exc:
        lc.heartbeat(record, fencing_token=1, now_epoch_s=1500, extend_s=600)
    assert exc.value.code == "STALE_FENCING_TOKEN"


def test_transfer_bumps_the_token_and_fences_the_old_writer():
    record = valid_record()
    taken = lc.transfer(record, new_token=3, worker_id="worker-beta-2", agent_id="agent-2",
                        now_epoch_s=1300)
    assert taken.fencing_token == 3 and taken.parent_fencing_token == 2
    with pytest.raises(lc.LeaseError) as exc:
        lc.write_with_token(taken, fencing_token=2, now_epoch_s=1400)
    assert exc.value.code == "STALE_FENCING_TOKEN"
    lc.write_with_token(taken, fencing_token=3, now_epoch_s=1400)
    with pytest.raises(lc.LeaseError) as exc:
        lc.transfer(taken, new_token=5, worker_id="w", agent_id="a", now_epoch_s=1500)
    assert exc.value.code == "BAD_FENCING_CHAIN"


def test_a_lost_lease_with_uncertain_effects_is_unknown_not_failed():
    record = valid_record()
    lost = lc.on_lease_loss(record, now_epoch_s=1300, effects_uncertain=True)
    assert lost.state == "UNKNOWN"
    lost = lc.on_lease_loss(record, now_epoch_s=1300, effects_uncertain=True,
                            reconciliation_available=True)
    assert lost.state == "RECONCILING"


def test_a_lost_lease_with_certain_effects_expires():
    record = valid_record()
    lost = lc.on_lease_loss(record, now_epoch_s=1300, effects_uncertain=False)
    assert lost.state == "EXPIRED"


def test_reconciliation_requires_evidence_and_can_end_failed():
    record = valid_record()
    lost = lc.on_lease_loss(record, now_epoch_s=1300, effects_uncertain=True)
    reconciling = lc.begin_reconciliation(lost, reconciliation_id="recon-1", now_epoch_s=1400)
    assert reconciling.state == "RECONCILING"
    with pytest.raises(lc.LeaseError) as exc:
        lc.reconcile(reconciling, outcome="FAILED", evidence_sha256="short", now_epoch_s=1500)
    assert exc.value.code == "BAD_DIGEST"
    ended = lc.reconcile(reconciling, outcome="FAILED", evidence_sha256="e" * 64, now_epoch_s=1500)
    assert ended.state == "RECONCILED_FAILED" and ended.last_outcome == "FAILED"


def test_a_terminal_lease_cannot_be_reopened():
    record = valid_record()
    cancelled = lc.cancel(record, reason="operator stopped it", now_epoch_s=1200)
    with pytest.raises(lc.LeaseError) as exc:
        lc.on_lease_loss(cancelled, now_epoch_s=1300, effects_uncertain=True)
    assert exc.value.code == "LEASE_TERMINAL"


@pytest.mark.parametrize("case", load_vectors()["invalid"], ids=lambda c: c["case"])
def test_invalid_vectors_fail_with_the_recorded_code(case):
    with pytest.raises(lc.LeaseError) as exc:
        lc.LeaseRecord.from_dict(case["record"])
    assert exc.value.code == case["expected"]


def test_a_legacy_record_migrates_to_unknown_and_cannot_write():
    legacy = load_vectors()["legacy_v0"]
    migrated = lc.migrate_v0_to_v1(legacy)
    assert migrated.schema == lc.SCHEMA and migrated.state == "UNKNOWN"
    assert migrated.fencing_token == 1 and migrated.parent_fencing_token == 0
    with pytest.raises(lc.LeaseError) as exc:
        lc.write_with_token(migrated, fencing_token=1, now_epoch_s=1500)
    assert exc.value.code == "LEASE_NOT_ACTIVE"
    reconciled = lc.reconcile(migrated, outcome="VERIFIED", evidence_sha256="f" * 64, now_epoch_s=1500)
    assert reconciled.state == "RECONCILED_VERIFIED"


def test_compatibility_window_is_explicit():
    assert lc.COMPATIBILITY == {"min_reader": 1, "max_reader": 1, "min_writer": 1, "max_writer": 1}


def test_the_module_is_pure():
    path = os.path.join(BIN, "osiris_cli", "orchestration", "lease_contract.py")
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    banned = {"socket", "urllib", "http", "requests", "subprocess", "multiprocessing"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "eval", "exec"}
