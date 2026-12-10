"""Low-RAM isolated CPU bf16 shard merge & GGUF Q4_K_M receipt generator (`--dry-run` default)."""

from __future__ import annotations

import hashlib
from typing import Any, Dict, Tuple

try:
    import rfc8785 as _rfc8785
except ImportError:  # pragma: no cover
    _rfc8785 = None


def build_training_receipt(
    *,
    corpus_manifest_sha256: str,
    base_model_id: str,
    base_model_revision: str,
    adapter_sha256: str,
    gguf_sha256: str,
    quantization: str = "Q4_K_M",
) -> Tuple[Dict[str, Any], str]:
    body: Dict[str, Any] = {
        "adapter_sha256": adapter_sha256,
        "base_model_id": base_model_id,
        "base_model_revision": base_model_revision,
        "corpus_manifest_sha256": corpus_manifest_sha256,
        "gguf_sha256": gguf_sha256,
        "merge_policy": {
            "device_map": "cpu",
            "low_cpu_mem_usage": True,
            "max_shard_size": "2GB",
            "torch_dtype": "bfloat16",
        },
        "ollama_tag": "osiris-voice-1",  # the registered identity (docs/prereg/VOICE-1.md)
        "quantization": quantization,
        "schema": "osiris.voice1.training_receipt.v1",
    }
    if _rfc8785 is not None:
        raw = bytes(_rfc8785.dumps(body))
    else:
        from osiris_cli.execution_capsule import jcs_canonicalize

        raw = jcs_canonicalize(body).encode("utf-8")
    return body, hashlib.sha256(raw).hexdigest()
