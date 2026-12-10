"""Memory-bounded RTX 5070 Ti (`12,227 MiB` `sm_120`) + `15.4 GB` host RAM QLoRA planner (`--dry-run` default).

Never downloads Hugging Face weights or allocates GPU memory unless `--execute-gpu` is explicitly
passed by the human operator after offline dry-run verification.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Dict, Iterable, List, Sequence, Tuple

# docs/prereg/VOICE-1.md fixes both: the fallback is used only if exporting the untouched base fails.
PRIMARY_BASE_MODEL = "Qwen/Qwen3.5-4B"
FALLBACK_BASE_MODEL = "google/gemma-4-E4B-it"

CANDIDATE_LINEAR_SUFFIXES: Tuple[str, ...] = (
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
    "in_proj_qkvz",
    "in_proj_ba",
    "out_proj",
)


@dataclass(frozen=True)
class VoiceQloraConfig:
    base_model: str = PRIMARY_BASE_MODEL
    load_in_4bit: bool = True
    bnb_4bit_quant_type: str = "nf4"
    bnb_4bit_use_double_quant: bool = True
    compute_dtype: str = "bfloat16"
    lora_r: int = 16
    lora_alpha: int = 32
    lora_dropout: float = 0.05
    max_seq_length: int = 2048
    per_device_train_batch_size: int = 2
    gradient_accumulation_steps: int = 8
    learning_rate: float = 1.5e-4
    num_train_epochs: int = 1  # prereg: "1 epoch first"
    optim: str = "paged_adamw_8bit"
    dataloader_num_workers: int = 0
    dataloader_pin_memory: bool = False
    host_rss_ceiling_mb: int = 8500
    cuda_reserved_ceiling_mb: int = 11200
    dry_run: bool = True


def select_hybrid_lora_targets(module_names: Iterable[str]) -> List[str]:
    """Bind text Attention + Gated DeltaNet linear modules while freezing any `visual` tower."""
    found: set[str] = set()
    for full_name in module_names:
        parts = full_name.split(".")
        if "visual" in parts or "vision_tower" in parts:
            continue
        leaf = parts[-1]
        if leaf in CANDIDATE_LINEAR_SUFFIXES:
            found.add(leaf)
    return sorted(found)


def check_memory_guardrails(*, host_rss_mb: float, cuda_reserved_mb: float, config: VoiceQloraConfig) -> Tuple[bool, str]:
    if host_rss_mb > config.host_rss_ceiling_mb:
        return False, f"HOST_RSS_CEILING_EXCEEDED ({host_rss_mb:.1f} MB > {config.host_rss_ceiling_mb} MB)"
    if cuda_reserved_mb > config.cuda_reserved_ceiling_mb:
        return False, f"CUDA_VRAM_CEILING_EXCEEDED ({cuda_reserved_mb:.1f} MB > {config.cuda_reserved_ceiling_mb} MB)"
    return True, "MEMORY_WITHIN_BUDGET"


def build_dry_run_plan(config: VoiceQloraConfig, sample_module_names: Sequence[str] = ()) -> Dict[str, object]:
    targets = select_hybrid_lora_targets(sample_module_names) if sample_module_names else list(CANDIDATE_LINEAR_SUFFIXES)
    return {
        "schema": "osiris.voice1.qlora.plan.v1",
        "dry_run": True,
        "hardware_profile": "RTX_5070_Ti_12GB_sm_120_15.4GB_HostRAM",
        "config": asdict(config),
        "target_modules": targets,
        "effective_batch_size": config.per_device_train_batch_size * config.gradient_accumulation_steps,
    }
