"""Thread-safe session gate (state + pause checks)."""

from __future__ import annotations

import threading

from windows_mcp_isolated.errors import (
    ISOLATION_NOT_STARTED,
    ISOLATION_PAUSED,
    ISOLATION_STOPPED,
    WMISError,
)
from windows_mcp_isolated.models import SessionState


class Gate:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = SessionState.IDLE

    @property
    def state(self) -> SessionState:
        with self._lock:
            return self._state

    def set(self, state: SessionState) -> None:
        with self._lock:
            self._state = state

    def require_running(self) -> None:
        with self._lock:
            state = self._state
        if state is SessionState.RUNNING:
            return
        if state is SessionState.PAUSED:
            raise WMISError(
                ISOLATION_PAUSED,
                "The isolated desktop session is paused. Resume it before issuing desktop operations.",
                hint="Call IsolationControl(action='resume') or use Resume in the preview page.",
            )
        if state is SessionState.STOPPED:
            raise WMISError(
                ISOLATION_STOPPED,
                "The isolated desktop session is stopped.",
                hint="Call IsolationControl(action='start') to create a fresh hidden desktop session.",
            )
        if state is SessionState.IDLE:
            raise WMISError(ISOLATION_NOT_STARTED, "The isolated desktop session has not been started.")
        raise WMISError(ISOLATION_PAUSED, f"The isolated desktop session is not running (state={state.value}).")
