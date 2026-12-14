"""ACT-20: the shard plan and the collected inventory partition the same test IDs."""

import json
import os

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAN = os.path.join(BIN, "docs", "architecture", "TEST_SHARD_PLAN.json")
INVENTORY = os.path.join(BIN, "docs", "architecture", "PHASE5_TEST_INVENTORY.txt")


def load_plan():
    with open(PLAN, encoding="utf-8") as handle:
        return json.load(handle)


def load_ids():
    with open(INVENTORY, encoding="utf-8") as handle:
        return [line.strip() for line in handle if line.strip()]


def test_the_inventory_ids_are_unique():
    ids = load_ids()
    assert ids
    assert len(ids) == len(set(ids))


def test_the_shard_files_cover_every_test_file_once():
    plan = load_plan()
    shard_files = []
    for shard in plan["shards"]:
        shard_files.extend(shard["files"])
    assert len(shard_files) == len(set(shard_files)), "a file appears in two shards"
    inventory_files = {line.split("::", 1)[0] for line in load_ids()}
    assert set(shard_files) == inventory_files


def test_the_shard_counts_sum_to_the_inventory():
    plan = load_plan()
    assert sum(shard["tests"] for shard in plan["shards"]) == len(load_ids())
    assert plan["total_collected"] == len(load_ids())


def test_the_split_is_documented_without_double_counting():
    plan = load_plan()
    note = plan.get("execution_note", {}).get("shard-07", {})
    assert note.get("split_into") == ["shard-07a", "shard-07b"]
    assert note.get("files_07a", 0) + note.get("files_07b", 0) == len(plan["shards"][6]["files"])
