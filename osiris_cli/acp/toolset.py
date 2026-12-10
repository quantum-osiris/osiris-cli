"""Curated editor toolsets for ACP sessions, mirroring the Hermes ACP convention.

Editors get the tools that fit an editor workflow and not things like messaging delivery
or cron management. Selection resolves in two steps: start from the defaults, replace
them with an explicit ``platform_toolsets`` list when one is given, then remove anything
named in ``disabled_toolsets``. This matches the Hermes resolution order so a host can
reason about it the same way, but it is plain data here -- no config file is read.
"""

from __future__ import annotations

from typing import Iterable, Optional, Tuple

# Groups an editor normally wants. Keep in sync with the tool ``toolset`` tags.
DEFAULT_ACP_TOOLSETS: Tuple[str, ...] = (
    "file",
    "terminal",
    "web",
    "memory",
    "todo",
    "skills",
    "code_execution",
    "delegate",
    "vision",
)

# Toolsets that do not fit editor UX; never offered unless a host overrides defaults.
EXCLUDED_ACP_TOOLSETS: Tuple[str, ...] = ("messaging", "cron")

KNOWN_ACP_TOOLSETS: Tuple[str, ...] = DEFAULT_ACP_TOOLSETS + EXCLUDED_ACP_TOOLSETS


def select_toolsets(
    *,
    platform_toolsets: Optional[Iterable[str]] = None,
    disabled_toolsets: Optional[Iterable[str]] = None,
) -> Tuple[str, ...]:
    """Resolve the enabled toolset names, preserving order and dropping duplicates.

    ``platform_toolsets`` replaces the defaults when provided (empty list means "none").
    ``disabled_toolsets`` is then subtracted from whatever remains.
    """
    if platform_toolsets is None:
        chosen = list(DEFAULT_ACP_TOOLSETS)
    else:
        chosen = list(platform_toolsets)
    disabled = set(disabled_toolsets or ())

    seen: set = set()
    resolved = []
    for name in chosen:
        if not isinstance(name, str):
            raise ValueError(f"toolset name must be a string, got {type(name).__name__}")
        if name in seen:
            continue
        seen.add(name)
        if name in disabled:
            continue
        resolved.append(name)
    return tuple(resolved)
