"""ShareWindow tool: Route 2 window-level sharing of user-owned real-desktop windows.

A share is approved only by the user (monitor window or the token-protected local
control API); AI can request, list, inspect and release, but never approve itself.
Once approved, the share id is used as ``target="shared:<share_id>"`` in
Screenshot / Snapshot / Click / Type / Scroll.

Route 3 (virtual desktop / VDD whole-display permission) is a separate tool:
``VirtualDesktop`` with ``target="vdd"``; ``ShareWindow`` never routes to or falls
back to the virtual display.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.types import ToolAnnotations

from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import WMISError, INVALID_ARGUMENT
from windows_mcp_isolated.tools._helpers import run_action


def register(mcp: Any) -> None:
    @mcp.tool(
        name="ShareWindow",
        description=(
            "Route 2 共享桌面: share ONE existing user-owned window on the real desktop with AI in the background "
            "(PrintWindow capture + posted window messages; window-level only). "
            "Route 1 隔离桌面 is the hidden isolated desktop (AI opens its own windows); Route 3 虚拟桌面VDD "
            "(whole virtual display, VDD full-screen WGC capture) is requested separately with the VirtualDesktop tool "
            "and operated with target='vdd'. ShareWindow no longer accepts placement='auto'|'virtual' (those return an explicit error "
            "pointing to VirtualDesktop). "
            "Route 2 limitations: window-level sharing does not capture or click top-level popups/menus/dialogs "
            "created as separate HWNDs by the app (content inside the same HWND still works); occluded Chromium/video "
            "windows may stop repainting, GPU/DRM surfaces may not be capturable, background input into custom-drawn "
            "windows (e.g. Qt/WeChat) is unverified; shared windows are not isolated (same real session/account/files "
            "as the user). "
            "The window stays on the user's desktop: AI never activates, raises, hides, moves, resizes or cloaks it, "
            "never touches the physical mouse/keyboard or the system clipboard, and yields the moment the user "
            "touches the window or uses input. Other windows may cover the shared window: occlusion does not block "
            "observation or background input (the shared window must not be minimized or hidden); "
            "a window on another Windows virtual desktop (cloaked) remains a valid candidate. "
            "Actions: list (candidate windows; read-only), "
            "start (request a Route 2 window share for window_id; scope='observe' default or 'interact' for background "
            "input; placement='keep' only; the monitor window is surfaced/focused for the request, and the request is "
            "approved automatically after the consent countdown (default 10s) unless the USER denies it -- AI cannot "
            "approve), status (pending request, approval audit, and active window-level shares), "
            "release (AI gives up a share). "
            "After approval use target='shared:<share_id>' with Screenshot/Snapshot/Click/Type/Scroll. "
            "Only posted window messages are used for input (no UIA writes, which Phase 0 showed can steal focus)."
        ),
        annotations=ToolAnnotations(
            title="ShareWindow",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def share_window_tool(
        action: Literal["list", "start", "status", "release"],
        window_id: str | None = None,
        share_id: str | None = None,
        reason: str | None = None,
        scope: Literal["observe", "interact"] = "observe",
        placement: Literal["auto", "keep", "virtual"] = "keep",
    ) -> dict[str, Any]:
        session = get_session()

        def _do() -> dict[str, Any]:
            manager = session.shared
            try:
                if action == "list":
                    candidates = manager.list_candidates()
                    return {
                        "status": "ok",
                        "mode": "shared-real-desktop",
                        "windows": candidates,
                        "note": (
                            "Call ShareWindow(action='start', window_id=..., scope='observe'|'interact') to request one "
                            "Route 2 window-level share; the user can approve or deny it in the monitor window, otherwise "
                            "it is approved automatically after the consent countdown. For the whole virtual display "
                            "(Route 3, VDD), use VirtualDesktop(action='request', ...) and target='vdd'."
                        ),
                    }
                if action == "start":
                    if not window_id:
                        raise ValueError("window_id is required for ShareWindow(action='start')")
                    return manager.request_share(window_id, reason or "", scope, placement)
                if action == "status":
                    return {"status": "ok", **manager.status_snapshot()}
                if action == "release":
                    if not share_id:
                        raise ValueError("share_id is required for ShareWindow(action='release')")
                    return manager.release_share(share_id)
                raise WMISError(INVALID_ARGUMENT, f"Unknown ShareWindow action: {action!r}")
            finally:
                session.notify_state()

        summary = f"action={action}, window_id={window_id}, share_id={share_id}, scope={scope}, placement={placement}"
        return run_action("ShareWindow", summary, _do, session=session)
