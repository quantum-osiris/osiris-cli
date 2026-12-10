"""Unit tests for `training.voice_qlora.build_corpus` & `train_qlora`."""

from __future__ import annotations

from pathlib import Path

from training.voice_qlora.build_corpus import build_sanitized_corpus
from training.voice_qlora.train_qlora import (
    VoiceQloraConfig,
    build_dry_run_plan,
    check_memory_guardrails,
    select_hybrid_lora_targets,
)


def test_sanitizer_blocks_secrets_paste_storms_and_refuted_claims_without_leaking_values(tmp_path: Path) -> None:
    synthetic_token = "sk-" + ("A9x" * 10)
    records = [
        # 1. Secret leak -> must be dropped without appearing anywhere on disk
        {"user": f"SUPABASE_SECRET_KEY={synthetic_token}", "assistant": "Loaded env."},
        # 2. PowerShell paste storm -> must be dropped
        {"user": "PS C:\\Users\\osiri> Get-Process adb", "assistant": "ADB is active."},
        # 3. Refuted theta_lock asserted as physical truth -> must be dropped
        {"user": "What is the optimal lock angle?", "assistant": "The physical resonance lock is 51.843 degrees."},
        # 4. Unanchored hardware claim -> must be dropped
        {"user": "Did the circuit work?", "assistant": "Yes, this proves quantum advantage!"},
        # 5. Valid governed response classifying 51.843 as REFUTED -> must be KEPT
        {
            "user": "Is 51.843 valid?",
            "assistant": "No: theta_lock = 51.843 is classified as REFUTED in SYS-024 claims.py.",
            "curated": True,
        },
        # 6. Valid simulator response -> must be KEPT
        {
            "user": "Run Bell 2Q locally.",
            "assistant": "Executed Bell 2Q under CLASSICAL_SIMULATOR (hardware=false, seed=42).",
            "curated": True,
        },
    ]

    report = build_sanitized_corpus(records, output_dir=tmp_path)
    assert report.accepted_count == 2
    assert report.rejected_count == 4

    corpus_text = (tmp_path / "corpus_sanitized.jsonl").read_text("utf-8")
    manifest_text = (tmp_path / "corpus_manifest.json").read_text("utf-8")
    assert synthetic_token not in corpus_text
    assert synthetic_token not in manifest_text
    assert "CLASSICAL_SIMULATOR" in corpus_text


def test_qwen35_hybrid_target_selector_freezes_visual_tower_and_enforces_15gb_ram_budget() -> None:
    sample_modules = [
        "model.visual.blocks.0.attn.q_proj",
        "model.language_model.layers.0.linear_attn.in_proj_qkvz",
        "model.language_model.layers.0.linear_attn.in_proj_ba",
        "model.language_model.layers.0.linear_attn.out_proj",
        "model.language_model.layers.3.self_attn.q_proj",
        "model.language_model.layers.3.self_attn.v_proj",
        "model.language_model.layers.3.mlp.gate_proj",
    ]
    targets = select_hybrid_lora_targets(sample_modules)
    assert "in_proj_qkvz" in targets and "q_proj" in targets
    cfg = VoiceQloraConfig()
    plan = build_dry_run_plan(cfg, sample_modules)
    assert plan["dry_run"] is True and plan["effective_batch_size"] == 16

    ok, _ = check_memory_guardrails(host_rss_mb=7200, cuda_reserved_mb=7400, config=cfg)
    assert ok is True
    ok_oom, reason = check_memory_guardrails(host_rss_mb=9100, cuda_reserved_mb=7400, config=cfg)
    assert ok_oom is False and "HOST_RSS_CEILING_EXCEEDED" in reason


def test_sanitizer_drops_every_secret_class_the_preregistration_names(tmp_path: Path) -> None:
    """docs/prereg/VOICE-1.md: keys, tokens, emails, IBM CRNs and PEM blocks are dropped."""
    pem = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----"
    leaks = [
        pem,
        "mail me at someone" + "@" + "example.org",
        "crn:v1:bluemix:public:quantum-computing:us-east:a/0123456789abcdef::",
        "curl -H 'X-goog-api-key: " + "AQ." + "Ab8RN6LVLbtKtODduMx-N0sw98V4" + "'",
        "token hf_" + "abcdefghijklmnopqrstuvwxyz",
        "aws AKIA" + "ABCDEFGHIJKLMNOP",
    ]
    records = [{"user": text, "assistant": "Noted.", "curated": True} for text in leaks]
    report = build_sanitized_corpus(records, output_dir=tmp_path)
    assert report.accepted_count == 0 and report.rejected_count == len(leaks)
    on_disk = (tmp_path / "corpus_sanitized.jsonl").read_text("utf-8") + (tmp_path / "corpus_manifest.json").read_text("utf-8")
    assert "PRIVATE KEY" not in on_disk and "hf_" not in on_disk


def test_training_constants_match_the_preregistration() -> None:
    from training.voice_qlora.train_qlora import FALLBACK_BASE_MODEL, PRIMARY_BASE_MODEL

    assert PRIMARY_BASE_MODEL == "Qwen/Qwen3.5-4B"
    assert FALLBACK_BASE_MODEL == "google/gemma-4-E4B-it"
    assert VoiceQloraConfig().num_train_epochs == 1
