"""WaitFor argument validation aligned with Windows-MCP 0.9.1.

Adapted from CursorTouch/Windows-MCP 0.9.1 (MIT).
Copyright (c) 2025 JEOMON GEORGE. See third_party/windows-mcp/LICENSE.md.
"""

from __future__ import annotations

from typing import Any

CONDITIONS = {
    "text_exists",
    "active_window",
    "element_exists",
    "element_enabled",
    "focused_element",
}


def validate_wait_for_args(
    *,
    condition: str,
    text: str | None,
    window_name: str | None,
    timeout: float,
    interval: float,
) -> str:
    if not isinstance(condition, str) or condition.strip() not in CONDITIONS:
        raise ValueError(f"Unknown WaitFor condition '{condition}'. Valid: {', '.join(sorted(CONDITIONS))}")
    normalized = condition.strip()
    if normalized == "text_exists" and (text is None or not str(text).strip()):
        raise ValueError("text is required for condition 'text_exists'")
    if window_name is not None and not str(window_name).strip():
        raise ValueError("window_name must not be empty")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if interval <= 0:
        raise ValueError("interval must be positive")
    return normalized
