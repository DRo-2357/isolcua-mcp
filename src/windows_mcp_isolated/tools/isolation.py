"""IsolationStatus and IsolationControl tools."""

from __future__ import annotations

from typing import Any, Literal

from mcp.types import ToolAnnotations

from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import WMISError, INVALID_ARGUMENT
from windows_mcp_isolated.tools._helpers import run_action


def register(mcp: Any) -> None:
    @mcp.tool(
        name="IsolationStatus",
        description=(
            "Report the IsolCUA Route 1 隔离桌面 (isolated desktop) server state: session state, worker PID, hidden desktop name, "
            "preview port, last error, snapshot epoch, capabilities, upstream baseline, and settings. "
            "When a worker is running, preview.diagnostics adds render-pipeline counters and frame/capture "
            "latency percentiles. Read-only; does not start the hidden desktop."
        ),
        annotations=ToolAnnotations(
            title="IsolationStatus",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def isolation_status() -> dict[str, Any]:
        session = get_session()
        status = session.status()
        diagnostics = session.preview_diagnostics()
        if diagnostics:
            preview = dict(status.get("preview") or {})
            preview["diagnostics"] = diagnostics
            status["preview"] = preview
        return status

    @mcp.tool(
        name="IsolationControl",
        description=(
            "Control the isolated desktop session. Actions: start (create hidden desktop + worker), "
            "pause (reject mutating tools; preview keeps last frame), resume, stop (destroy worker/desktop), "
            "cleanup (same as stop), request_control (request AI desktop control with reason; the user "
            "owns control by default and can approve or deny in the monitor window. If nobody answers or "
            "uses the desktop, the consent countdown ends and AI control is granted automatically. Once "
            "granted, AI control has no time limit until the user takes it back or the session ends). "
            "Desktop tools fail with CONTROL_REQUIRED or CONTROL_PENDING until control is granted."
        ),
        annotations=ToolAnnotations(
            title="IsolationControl",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def isolation_control(
        action: Literal["start", "pause", "resume", "stop", "cleanup", "request_control"],
        reason: str | None = None,
    ) -> dict[str, Any]:
        session = get_session()

        def _do() -> dict[str, Any]:
            if action == "start":
                return session.start()
            if action == "pause":
                return session.pause()
            if action == "resume":
                return session.resume()
            if action == "stop":
                return session.stop()
            if action == "cleanup":
                return session.cleanup()
            if action == "request_control":
                return session.request_control(reason or "")
            raise WMISError(INVALID_ARGUMENT, f"Unknown IsolationControl action: {action!r}")

        summary = f"action={action}"
        if action == "request_control":
            summary += f", reason={str(reason or '')[:80]!r}"
        return run_action("IsolationControl", summary, _do, session=session)
