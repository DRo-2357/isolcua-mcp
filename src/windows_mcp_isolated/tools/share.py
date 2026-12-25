"""ShareWindow tool: user-owned real-desktop windows borrowed by AI in the background.

A share is approved only by the user (monitor window or the token-protected local
control API); AI can request, list, inspect and release, but never approve itself.
Once approved, the share id is used as ``target="shared:<share_id>"`` in
Screenshot / Snapshot / Click / Type / Scroll.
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
            "Share a user-owned window on the real desktop with AI in the background (three-route model: "
            "Route 1 = isolated desktop where AI opens its own new windows; Route 2 = shared desktop that borrows "
            "the user's existing real-desktop window with PrintWindow capture; Route 3 = virtual desktop (VDD) "
            "that temporarily moves the approved window onto a validated non-primary virtual display and shares "
            "the WHOLE virtual display full-screen with WGC monitor capture (all same-app popups/menus/dialogs on "
            "that display are included; the physical primary screen is never captured); "
            "Route 3 is the recommended upgrade when a signed MttVDD driver is installed, otherwise Route 2 is the "
            "zero-install default). "
            "Route 2 limitations: window-level sharing does not capture or click top-level popups/menus/dialogs "
            "created as separate HWNDs by the app; occluded Chromium/video windows may stop repainting, GPU/DRM "
            "surfaces may not be capturable, background input into custom-drawn windows (e.g. Qt/WeChat) is "
            "unverified; shared windows are not isolated (same real session/account/files as the user). "
            "Route 3 input is routed by z-order on the shared virtual display to allowed windows only (approved "
            "window + same-app windows + owner/owned chains); other processes' windows are never clicked; posted "
            "input into IME candidate windows is not supported. "
            "The window stays on the user's desktop: AI never activates, raises, hides, moves, resizes or cloaks it, "
            "never touches the physical mouse/keyboard or the system clipboard, and yields the moment the user "
            "touches the window or uses input. Other windows may cover the shared window: occlusion does not block "
            "observation or background input (the shared window must not be minimized or hidden); "
            "a window on another Windows virtual desktop (cloaked) remains a valid candidate. "
            "Actions: list (candidate windows; read-only), "
            "start (request a share for window_id; scope='observe' default or 'interact' for background input; "
            "placement='auto'|'keep'|'virtual' where auto with the default WMIS_VDD_MODE=prefer automatically uses "
            "Route 3 when a safe VDD + WGC are available and silently falls back to Route 2 otherwise; "
            "Route 3 requires the user-installed signed MttVDD driver; with user approval the window is moved onto the "
            "virtual display and the whole virtual monitor is shared (additional approved windows join the same "
            "single full-display session, and same-app windows newly opened on the physical desktop are moved there "
            "too); release/user revoke restores every moved window to its original placement; the monitor window is "
            "surfaced/focused for the request, and the request is approved automatically after the consent countdown "
            "(default 10s) unless the USER denies it -- AI cannot approve), "
            "status (pending request + active shares with route/share_mode/capture_backend/display_device/limitations/fallback_reason), "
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
        placement: Literal["auto", "keep", "virtual"] = "auto",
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
                            "Call ShareWindow(action='start', window_id=..., scope='observe'|'interact') to request one; "
                            "the user can approve or deny it in the monitor window, otherwise it is approved automatically "
                            "after the consent countdown. Route 3 (virtual desktop, VDD + WGC whole-display capture) is "
                            "preferred by default when a safe virtual display is available; otherwise Route 2 (shared "
                            "desktop window-level PrintWindow) is used and its limitations (including popups not captured) apply."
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
