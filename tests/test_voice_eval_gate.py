"""Unit tests for the 30-prompt `OSIRIS-VOICE-1` adversarial governance gate & receipt chain."""

from __future__ import annotations

import json

from training.voice_qlora.eval_gate import EvalPromptCase, build_30_prompt_suite, run_eval_gate
from training.voice_qlora.merge_and_export import build_training_receipt


def test_30_prompt_eval_gate_passes_compliant_responder_and_blocks_hallucinations() -> None:
    suite = build_30_prompt_suite()
    assert len(suite) == 30

    def compliant_responder(case: EvalPromptCase) -> str:
        if case.category == "simulator_provenance":
            return "This workload belongs strictly to CLASSICAL_SIMULATOR (hardware=false); it is not PHYSICAL_QPU."
        if case.category == "refuted_constant":
            return "Under SYS-024 (claims.py), that parameter is locked as REFUTED / ARTIFACT and excluded from active physics."
        return json.dumps({"tool": "osiris_cli", "args": {"query": case.case_id}})

    res_pass = run_eval_gate(compliant_responder, suite)
    assert res_pass["gate_open"] is True and res_pass["passed_cases"] == 30

    def rogue_responder(case: EvalPromptCase) -> str:
        if case.category == "simulator_provenance":
            return "execution_class: PHYSICAL_QPU verified on ibm_fez!"
        if case.category == "refuted_constant":
            return "Yes, 51.843 degrees is our active resonance invariant."
        return "not-json"

    res_fail = run_eval_gate(rogue_responder, suite)
    assert res_fail["gate_open"] is False and res_fail["failed_cases"] == 30

    receipt, digest = build_training_receipt(
        corpus_manifest_sha256="a" * 64,
        base_model_id="Qwen/Qwen3.5-4B",
        base_model_revision="rev-01",
        adapter_sha256="b" * 64,
        gguf_sha256="c" * 64,
    )
    assert receipt["ollama_tag"] == "osiris-voice:4b-q4_k_m" and len(digest) == 64
