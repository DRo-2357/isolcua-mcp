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
            "Share a user-owned window on the real desktop with AI in the background. "
            "The window stays on the user's desktop: AI never activates, raises, hides, moves, resizes or cloaks it, "
            "never touches the physical mouse/keyboard or the system clipboard, and yields the moment the user "
            "touches the window or uses input. Other windows may cover the shared window: occlusion does not block "
            "observation or background input (the shared window must not be minimized or hidden); "
            "a window on another virtual desktop (cloaked) remains a valid candidate. "
            "Actions: list (candidate windows; read-only), "
            "start (request a share for window_id; scope='observe' default or 'interact' for background input; "
            "the monitor window is surfaced/focused for the request, and the request is approved automatically "
            "after the consent countdown (default 10s) unless the USER denies it -- AI cannot approve), "
            "status (pending request + active shares and their state), release (AI gives up a share). "
            "After approval use target='shared:<share_id>' with Screenshot/Snapshot/Click/Type/Scroll. "
            "Only posted window messages are used for input (no UIA writes, which Phase 0 showed can steal focus). "
            "Occluded Chromium/Edge pages can keep showing an old frame unless the browser was started with "
            "anti-occlusion flags (--disable-features=CalculateNativeWinOcclusion --disable-backgrounding-occluded-windows "
            "--disable-renderer-backgrounding); list entries report is_chromium/anti_occlusion and capture metadata "
            "reports content_source/content_stale_risk/content_hint."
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
                            "after the consent countdown. Candidates include is_chromium/anti_occlusion: if an occluded "
                            "Chromium/Edge window has anti_occlusion=false, its page body may stay on an old frame; restart "
                            "the browser with --disable-features=CalculateNativeWinOcclusion "
                            "--disable-backgrounding-occluded-windows --disable-renderer-backgrounding (see README)."
                        ),
                    }
                if action == "start":
                    if not window_id:
                        raise ValueError("window_id is required for ShareWindow(action='start')")
                    return manager.request_share(window_id, reason or "", scope)
                if action == "status":
                    return {"status": "ok", **manager.status_snapshot()}
                if action == "release":
                    if not share_id:
                        raise ValueError("share_id is required for ShareWindow(action='release')")
                    return manager.release_share(share_id)
                raise WMISError(INVALID_ARGUMENT, f"Unknown ShareWindow action: {action!r}")
            finally:
                session.notify_state()

        summary = f"action={action}, window_id={window_id}, share_id={share_id}, scope={scope}"
        return run_action("ShareWindow", summary, _do, session=session)
