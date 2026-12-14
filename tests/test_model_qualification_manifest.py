"""ACT-13: the qualification manifest is prepared and explicitly not run."""

import hashlib
import json
import os

from osiris_cli.exec_kernel import canon

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST = os.path.join(BIN, "docs", "architecture", "MODEL_QUALIFICATION_V1.json")


def load():
    with open(MANIFEST, encoding="utf-8") as handle:
        return json.load(handle)


def test_the_manifest_is_prepared_and_blocked():
    data = load()
    assert data["schema"] == "osiris.model-qualification/v1"
    assert data["status"] == "PREPARED_NOT_RUN"
    assert data["gate_card"] == "GC-03"
    assert data["authority"]["grant"] is None
    assert data["authority"]["state"] == "BLOCKED_UNTIL_OPERATOR_GRANT"


def test_no_model_is_claimed_installed_or_promoted():
    data = load()
    assert data["provider"]["cloud_allowed"] is False
    assert data["provider"]["downloads"] is False
    assert data["provider"]["max_heavy_jobs"] == 1
    assert data["models"]
    for model in data["models"]:
        assert model["installed_tag"] is None
        assert model["digest"] is None
    assert "automatic_promotion" in data["prohibited"]
    assert "cloud_fallback" in data["prohibited"]
    assert "download" in data["prohibited"]


def test_the_prompts_are_synthetic_and_non_sensitive():
    data = load()
    assert data["prompts"]
    for prompt in data["prompts"]:
        assert prompt["synthetic"] is True and prompt["sensitive"] is False
        assert prompt["text"].strip()


def test_the_task_manifest_hash_is_recomputable():
    data = load()
    recomputed = hashlib.sha256(canon(data["prompts"]).encode("utf-8")).hexdigest()
    assert recomputed == data["task_manifest_sha256"]


def test_the_measurements_cover_identity_latency_memory_and_completion():
    data = load()
    required = set(data["measurements_required"])
    assert {"cold_latency_ms", "warm_latency_ms", "tokens_per_second", "peak_memory_mb",
            "completion_status", "model_identity", "evaluator_revision"} <= required
    assert data["evaluator_revision"]
