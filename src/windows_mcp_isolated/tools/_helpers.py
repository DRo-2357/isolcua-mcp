"""Shared helpers for MCP tool modules."""

from __future__ import annotations

import time
from typing import Any, Callable

from fastmcp.exceptions import ToolError

from windows_mcp_isolated.compat.input_args import as_loc
from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import WMISError, to_tool_error


def _summarize(result: Any) -> str:
    if isinstance(result, list):
        parts = []
        for item in result:
            if isinstance(item, str):
                parts.append(item)
            else:
                parts.append(type(item).__name__)
        return " | ".join(parts)
    text = str(result)
    return text[:300]


def run_action(
    tool: str,
    params_summary: str,
    fn: Callable[[], Any],
    *,
    session: Any | None = None,
) -> Any:
    """Execute a tool body, record the action, and map errors to FastMCP ToolError."""
    session = session or get_session()
    started = time.perf_counter()
    try:
        result = fn()
    except WMISError as exc:
        session.record_action(tool, params_summary, ok=False, duration_ms=(time.perf_counter() - started) * 1000, result_summary=str(exc))
        raise to_tool_error(exc) from exc
    except ToolError as exc:
        session.record_action(tool, params_summary, ok=False, duration_ms=(time.perf_counter() - started) * 1000, result_summary=str(exc))
        raise
    except ValueError as exc:
        session.record_action(tool, params_summary, ok=False, duration_ms=(time.perf_counter() - started) * 1000, result_summary=str(exc))
        raise ToolError(str(exc)) from exc
    except Exception as exc:
        session.record_action(tool, params_summary, ok=False, duration_ms=(time.perf_counter() - started) * 1000, result_summary=f"{type(exc).__name__}: {exc}")
        raise
    session.record_action(tool, params_summary, ok=True, duration_ms=(time.perf_counter() - started) * 1000, result_summary=_summarize(result))
    return result


def ensure_and_request(
    session: Any,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    mutating: bool = False,
    timeout: float | None = None,
) -> Any:
    session.ensure_started()
    return session.request(method, params or {}, mutating=mutating, timeout=timeout)


def parse_shared_target(target: Any) -> str | None:
    """Return the share id for target='shared:<id>' (or a bare 's<digits>' id), else None."""
    if target is None:
        return None
    raw = str(target).strip()
    if not raw:
        return None
    import re

    if raw.startswith("shared:"):
        share_id = raw.split(":", 1)[1].strip()
        if not share_id:
            raise ValueError("target='shared:' is missing a share id")
        return share_id
    if re.fullmatch(r"s\d+", raw):
        return raw
    raise ValueError("target must be 'shared:<share_id>' (for example target='shared:s1')")


def parse_vdd_target(target: Any) -> str | None:
    """Return the session id (or '' for the single active session) for target='vdd'/'vdd:<id>', else None."""
    if target is None:
        return None
    raw = str(target).strip()
    if not raw:
        return None
    lower = raw.lower()
    if lower == "vdd":
        return ""
    if lower.startswith("vdd:"):
        session_id = raw.split(":", 1)[1].strip()
        if not session_id:
            raise ValueError("target='vdd:' is missing a session id")
        return session_id
    return None


def resolve_target(session: Any, loc: Any, label: Any) -> tuple[list[int], dict[str, Any] | None]:
    """Resolve [x, y] from loc or a Snapshot label; returns (loc, label_entry)."""
    loc_parsed = as_loc(loc)
    entry: dict[str, Any] | None = None
    if label is not None:
        try:
            label_int = int(label)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid label: {label!r}") from exc
        entry = session.snapshot_cache.resolve(label_int)
        loc_parsed = [int(entry["x"]), int(entry["y"])]
    if loc_parsed is None:
        raise ValueError("Either loc or label must be provided.")
    if len(loc_parsed) != 2:
        raise ValueError("Location must be a list of exactly 2 integers [x, y]")
    return loc_parsed, entry
