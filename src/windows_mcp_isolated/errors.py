"""Structured errors for IsolCUA."""

from __future__ import annotations

from typing import Any

from fastmcp.exceptions import ToolError


class WMISError(Exception):
    """Base error carrying a stable machine-readable code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.retryable = retryable
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": self.details,
            "retryable": self.retryable,
            "hint": self.hint,
        }

    def __str__(self) -> str:
        suffix = f" Hint: {self.hint}" if self.hint else ""
        return f"Error[{self.code}]: {self.message}{suffix}"


def from_worker_error(payload: dict[str, Any]) -> WMISError:
    return WMISError(
        str(payload.get("code") or "WORKER_ERROR"),
        str(payload.get("message") or "Worker reported an unknown error."),
        details=payload.get("details") or {},
        retryable=bool(payload.get("retryable", False)),
        hint=payload.get("hint"),
    )


def to_tool_error(exc: WMISError) -> ToolError:
    return ToolError(str(exc))


# Stable error codes (see docs/implementation-plan.md §4.8)
ISOLATION_NOT_STARTED = "ISOLATION_NOT_STARTED"
ISOLATION_PAUSED = "ISOLATION_PAUSED"
ISOLATION_STOPPED = "ISOLATION_STOPPED"
ISOLATION_BUSY = "ISOLATION_BUSY"
ISOLATION_USER_TAKEOVER = "ISOLATION_USER_TAKEOVER"
ISOLATION_TAKEOVER_REQUIRED = "ISOLATION_TAKEOVER_REQUIRED"
CONTROL_REQUIRED = "CONTROL_REQUIRED"
CONTROL_PENDING = "CONTROL_PENDING"
CONTROL_REQUEST_NOT_FOUND = "CONTROL_REQUEST_NOT_FOUND"
CONTROL_REQUEST_EXPIRED = "CONTROL_REQUEST_EXPIRED"
WORKER_START_FAILED = "WORKER_START_FAILED"
WORKER_CRASHED = "WORKER_CRASHED"
IPC_TIMEOUT = "IPC_TIMEOUT"
IPC_PROTOCOL_ERROR = "IPC_PROTOCOL_ERROR"
UNSUPPORTED_APPLICATION = "UNSUPPORTED_APPLICATION"
UNSUPPORTED_INTERACTION = "UNSUPPORTED_INTERACTION"
CDP_UNAVAILABLE = "CDP_UNAVAILABLE"
CAPTURE_UNAVAILABLE = "CAPTURE_UNAVAILABLE"
UIA_UNAVAILABLE = "UIA_UNAVAILABLE"
ELEMENT_NOT_FOUND = "ELEMENT_NOT_FOUND"
LABEL_NOT_FOUND = "LABEL_NOT_FOUND"
LABEL_STALE = "LABEL_STALE"
WINDOW_NOT_FOUND = "WINDOW_NOT_FOUND"
INPUT_NOT_VERIFIED = "INPUT_NOT_VERIFIED"
APPLICATION_LAUNCH_FAILED = "APPLICATION_LAUNCH_FAILED"
TIMEOUT = "TIMEOUT"
INVALID_ARGUMENT = "INVALID_ARGUMENT"
# Shared real-desktop window mode (user-owned windows, AI borrows in the background)
WINDOW_NOT_SHARED = "WINDOW_NOT_SHARED"
WINDOW_YIELDED = "WINDOW_YIELDED"
WINDOW_LOST = "WINDOW_LOST"
WINDOW_NOT_RENDERABLE = "WINDOW_NOT_RENDERABLE"
SHARE_READ_ONLY = "SHARE_READ_ONLY"
SHARE_REQUEST_NOT_FOUND = "SHARE_REQUEST_NOT_FOUND"
VDD_UNAVAILABLE = "VDD_UNAVAILABLE"
VDD_RESTORE_FAILED = "VDD_RESTORE_FAILED"
