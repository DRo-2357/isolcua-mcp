"""VirtualDesktop tool: Route 3 virtual-desktop (VDD) permission, not a window share.

AI can request virtual-desktop permission, ask the user to migrate existing windows
onto the already authorized virtual desktop, inspect status, list candidates and
release it; the user approves/denies/revokes in the monitor window or the
token-protected local control API.  After approval use ``target="vdd"`` with
Screenshot / Snapshot / Click / Type / Scroll / Move.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.types import ToolAnnotations

from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import INVALID_ARGUMENT, WMISError
from windows_mcp_isolated.tools._helpers import run_action


def register(mcp: Any) -> None:
    @mcp.tool(
        name="VirtualDesktop",
        description=(
            "Route 3 (VDD) virtual-desktop permission. Unlike ShareWindow (Route 2, window-level PrintWindow sharing), "
            "this requests permission to use the whole virtual display: the signed MttVDD virtual monitor is captured "
            "full-screen with WGC (including same-app popups/menus/dialogs on that display); the physical primary "
            "screen is never captured. Input is posted only to allowed windows of approved app(s) on that virtual "
            "display (approved window + same-PID windows + owner/owned chains), routed by z-order; other processes' "
            "windows are never clicked and make AI yield (foreign_window_on_display). Same-app windows newly opened on "
            "the physical desktop are auto-migrated to the virtual desktop; windows are restored on release/revoke. "
            "The display only exists while the IsolCUA monitor is running (WMIS_VDD_LIFECYCLE=monitor); a request "
            "surfaces the monitor window and attaches the virtual display. "
            "Actions: request (ask the user for virtual-desktop permission; scope='observe' default or 'interact' for "
            "posted input; reason optional; window_id optional to also migrate that window, otherwise an empty virtual "
            "desktop is shared; approved automatically after the consent countdown unless the USER denies), "
            "attach_window (ask the user to approve migrating an existing window onto the already authorized virtual "
            "desktop; separate migration confirmation, never auto-allowed silently), "
            "detach_window (restore one attached window back to its original physical placement), "
            "list (window candidates + status; read-only), status (pending request, approval audit, active virtual "
            "desktop sessions with display/allowed windows/moved windows/limitations), release (AI gives up the "
            "virtual desktop and restores every migrated window). "
            "After approval use target='vdd' with Screenshot/Snapshot/Click/Type/Scroll/Move. "
            "Only posted window messages are used for input (no UIA writes, no physical cursor/keyboard, no system clipboard)."
        ),
        annotations=ToolAnnotations(
            title="VirtualDesktop",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def virtual_desktop_tool(
        action: Literal["request", "attach_window", "detach_window", "list", "status", "release"],
        scope: Literal["observe", "interact"] = "observe",
        reason: str | None = None,
        window_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        session = get_session()

        def _do() -> dict[str, Any]:
            manager = session.virtual_desktop
            try:
                if action == "request":
                    prepared = False
                    prepare = getattr(session, "prepare_virtual_desktop", None)
                    if callable(prepare):
                        prepare()
                        prepared = True
                    try:
                        return manager.request_virtual_desktop(
                            scope=scope,
                            reason=reason or "",
                            window_id=window_id or None,
                        )
                    except Exception:
                        if prepared:
                            cleanup = getattr(session, "cleanup_prepared_virtual_desktop", None)
                            if callable(cleanup):
                                cleanup()
                        raise
                if action == "attach_window":
                    if not window_id:
                        raise ValueError("window_id is required for VirtualDesktop(action='attach_window')")
                    return manager.request_attach(window_id, scope=scope, reason=reason or "")
                if action == "detach_window":
                    if not window_id:
                        raise ValueError("window_id is required for VirtualDesktop(action='detach_window')")
                    return manager.detach_window(window_id, session_id=session_id or None)
                if action == "list":
                    candidates = session.shared.list_candidates()
                    state = manager.status_snapshot()
                    return {
                        "status": "ok",
                        "mode": "virtual-desktop",
                        "virtual_desktop": state,
                        "windows": candidates,
                        "note": (
                            "Call VirtualDesktop(action='request', scope='observe'|'interact', window_id=...) to ask the "
                            "user for virtual-desktop permission; use attach_window to migrate additional existing windows "
                            "into an already authorized virtual desktop. The request surfaces the monitor window and is "
                            "auto-approved after the consent countdown unless the user denies it."
                        ),
                    }
                if action == "status":
                    return {"status": "ok", **manager.status_snapshot()}
                if action == "release":
                    return manager.release_session(session_id or None)
                raise WMISError(INVALID_ARGUMENT, f"Unknown VirtualDesktop action: {action!r}")
            finally:
                session.notify_state()

        summary = (
            f"action={action}, scope={scope}, window_id={window_id}, session_id={session_id}, "
            f"reason={str(reason or '')[:60]!r}"
        )
        return run_action("VirtualDesktop", summary, _do, session=session)
