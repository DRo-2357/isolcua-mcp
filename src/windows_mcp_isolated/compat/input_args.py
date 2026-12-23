"""Argument coercion helpers aligned with Windows-MCP tool semantics.

Adapted from CursorTouch/Windows-MCP 0.9.1 (MIT).
Copyright (c) 2025 JEOMON GEORGE. See third_party/windows-mcp/LICENSE.md.
"""

from __future__ import annotations

import json
from typing import Any


def as_bool(value: bool | str | None, name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "on"}:
            return True
        if low in {"false", "0", "no", "off"}:
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{name} must be a boolean")


def as_loc(value: Any) -> list[int] | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid loc JSON: {exc}") from exc
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("Location must be a list of exactly 2 integers [x, y]")
    try:
        return [int(value[0]), int(value[1])]
    except (TypeError, ValueError) as exc:
        raise ValueError("Location must be a list of exactly 2 integers [x, y]") from exc


def as_int_list(value: Any, name: str) -> list[int] | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid {name} JSON: {exc}") from exc
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list of integers")
    try:
        return [int(v) for v in value]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a list of integers") from exc


def as_region(value: Any) -> list[int] | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid region JSON: {exc}") from exc
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("region must be [left, top, right, bottom]")
    try:
        return [int(v) for v in value]
    except (TypeError, ValueError) as exc:
        raise ValueError("region must be [left, top, right, bottom]") from exc


def as_float(value: Any, name: str, default: float | None = None) -> float | None:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number") from exc
