"""OSIRIS architecture package (was the flat module osiris_cli/architecture.py).

`from osiris_cli import architecture` keeps working unchanged: the L0-L8 layer table and
the live-state / compact / full renderers are re-exported from `._core`. The
verification-aware Cartographer (evidence resolver, seam contracts, substrate topology,
manifest + SVG/HTML exporter) is loaded lazily so the startup panel never pays for it.
"""

from __future__ import annotations

from typing import Any

from ._core import LAYERS, PRINCIPLE, SUBSYSTEMS, Layer, compact, full, ledger_detail, live_state


def build_architecture_manifest(*args: Any, **kwargs: Any):
    """Build the `osiris.architecture_manifest.v1` dict (see renderer.build_architecture_manifest)."""
    from .renderer import build_architecture_manifest as _build
    return _build(*args, **kwargs)


def export_architecture(*args: Any, **kwargs: Any):
    """Write the manifest as json | svg | html (see renderer.export_architecture)."""
    from .renderer import export_architecture as _export
    return _export(*args, **kwargs)


__all__ = [
    "PRINCIPLE",
    "Layer",
    "LAYERS",
    "SUBSYSTEMS",
    "live_state",
    "compact",
    "full",
    "ledger_detail",
    "build_architecture_manifest",
    "export_architecture",
]
