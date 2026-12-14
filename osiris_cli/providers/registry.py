"""
OSIRIS Model Provider Registry
==============================
Central registry and factory for managing and activating model providers.
Supports automatic discovery, prioritization, and fallbacks:
  Gemma (default/native) -> Gemini (cloud burst) -> Ollama (local compat)
"""

from __future__ import annotations

import logging
import os
from typing import Dict, List, Optional, Type

from .base import BaseModelProvider
from .gemini_compat import GeminiCompatibilityProvider
from .gemma import GemmaProvider
from .ollama_compat import OllamaCompatibilityProvider
from .openai_compat import OpenAICompatProvider

logger = logging.getLogger("OSIRIS_PROVIDER_REGISTRY")

_REGISTRY: Dict[str, Type[BaseModelProvider]] = {
    "gemma": GemmaProvider,
    "gemini": GeminiCompatibilityProvider,
    "ollama": OllamaCompatibilityProvider,
    "openai": OpenAICompatProvider,
    "mistral": lambda **kw: OpenAICompatProvider("mistral", **kw),
    "nvidia": lambda **kw: OpenAICompatProvider("nvidia", **kw),
}

_ACTIVE_PROVIDER: Optional[BaseModelProvider] = None


def register_provider(name: str, provider_cls: Type[BaseModelProvider]) -> None:
    """Register a custom provider class."""
    _REGISTRY[name.lower()] = provider_cls


def get_available_providers() -> List[str]:
    """Return names of registered providers."""
    return list(_REGISTRY.keys())


def create_provider(name: str, **kwargs) -> BaseModelProvider:
    """Instantiate a provider by name."""
    cls = _REGISTRY.get(name.lower())
    if not cls:
        raise ValueError(f"Unknown provider '{name}'. Available: {get_available_providers()}")
    return cls(**kwargs)


def _is_mock_provider(provider: BaseModelProvider) -> bool:
    return getattr(provider, "mode", None) == "mock"


def get_active_provider(
    force_name: Optional[str] = None,
    *,
    allow_mock: Optional[bool] = None,
    require_live: bool = False,
    **kwargs,
) -> BaseModelProvider:
    """
    Get or resolve the active model provider.
    Priority order:
      1. Explicit force_name
      2. Environment variable OSIRIS_MODEL_PROVIDER
      3. GemmaProvider if live endpoint is available/configured
      4. Gemini if GEMINI_API_KEY is configured and healthy
      5. Ollama if running locally
      6. Deterministic mock mode ONLY when explicitly permitted (mode="mock", allow_mock=True,
         or OSIRIS_GEMMA_MOCK="1" without require_live/allow_mock=False). Never silently falls
         back to mock when a live provider was requested.
    """
    global _ACTIVE_PROVIDER
    explicit_mock_mode = kwargs.get("mode") == "mock"
    mock_permitted = (
        explicit_mock_mode
        or (allow_mock is True and not require_live)
        or (
            not require_live
            and allow_mock is not False
            and os.environ.get("OSIRIS_GEMMA_MOCK") == "1"
        )
    )

    if force_name:
        prov = create_provider(force_name, **kwargs)
        if not explicit_mock_mode and not mock_permitted and _is_mock_provider(prov):
            raise RuntimeError(
                f"Live provider {force_name!r} requested, but no live endpoint is available "
                "(refusing silent mock fallback)"
            )
        if (require_live or allow_mock is False) and not explicit_mock_mode and not prov.health().available:
            raise RuntimeError(
                f"Live provider {force_name!r} is unavailable: {prov.health().message}"
            )
        _ACTIVE_PROVIDER = prov
        return _ACTIVE_PROVIDER

    if _ACTIVE_PROVIDER is not None:
        if (require_live or allow_mock is False) and _is_mock_provider(_ACTIVE_PROVIDER):
            _ACTIVE_PROVIDER = None
        else:
            return _ACTIVE_PROVIDER

    env_provider = os.environ.get("OSIRIS_MODEL_PROVIDER", "").strip().lower()
    if env_provider:
        if env_provider not in _REGISTRY:
            raise ValueError(
                f"Unknown OSIRIS_MODEL_PROVIDER '{env_provider}'. Available: {get_available_providers()}"
            )
        prov = create_provider(env_provider, **kwargs)
        if not explicit_mock_mode and not mock_permitted and _is_mock_provider(prov):
            raise RuntimeError(
                f"Live provider {env_provider!r} requested via OSIRIS_MODEL_PROVIDER, "
                "but resolved to mock (refusing silent mock fallback)"
            )
        if (require_live or allow_mock is False) and not explicit_mock_mode and not prov.health().available:
            raise RuntimeError(
                f"Live provider {env_provider!r} is unavailable: {prov.health().message}"
            )
        _ACTIVE_PROVIDER = prov
        return _ACTIVE_PROVIDER

    if explicit_mock_mode:
        _ACTIVE_PROVIDER = GemmaProvider(**kwargs)
        return _ACTIVE_PROVIDER

    # 1. Gemma if configured or live local endpoint
    gemma = GemmaProvider(**kwargs)
    if gemma.mode == "endpoint" and gemma.health().available:
        _ACTIVE_PROVIDER = gemma
        return _ACTIVE_PROVIDER

    # 2. Gemini if configured
    try:
        import gemini_bridge
        if gemini_bridge.is_configured():
            gemini = GeminiCompatibilityProvider(**kwargs)
            if gemini.health().available:
                _ACTIVE_PROVIDER = gemini
                return _ACTIVE_PROVIDER
    except Exception:
        pass

    # 3. Local Ollama if running
    ollama_kwargs = {k: v for k, v in kwargs.items() if k in ("host", "model", "timeout")}
    ollama = OllamaCompatibilityProvider(**ollama_kwargs)
    if ollama.health().available:
        _ACTIVE_PROVIDER = ollama
        return _ACTIVE_PROVIDER

    # 4. Explicit mock mode ONLY when permitted; otherwise fail closed
    if not mock_permitted:
        raise RuntimeError(
            "No live model provider is available (Gemma endpoint, Gemini, and local Ollama are all "
            "unavailable); refusing silent mock fallback"
        )
    _ACTIVE_PROVIDER = gemma
    return _ACTIVE_PROVIDER


def reset_active_provider() -> None:
    """Reset the cached singleton."""
    global _ACTIVE_PROVIDER
    _ACTIVE_PROVIDER = None
