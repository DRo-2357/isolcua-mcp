"""FastMCP server assembly for IsolCUA (isolcua-mcp)."""

from __future__ import annotations

from textwrap import dedent

from fastmcp import FastMCP

from windows_mcp_isolated import UPSTREAM_BASELINE, __version__
from windows_mcp_isolated.tools import register_all

SERVER_NAME = "isolcua"

INSTRUCTIONS = dedent(
    """
    Use IsolCUA (isolcua-mcp) to see and operate a hidden, AI-only Windows desktop.
    This is an independent open-source MCP project: it borrows Windows-MCP-compatible tool
    names and workflow (Snapshot labels, Click/Type/Scroll/Move/Shortcut, WaitFor, App,
    DisplayInventory, MultiEdit/MultiSelect, private Clipboard, ShareWindow) but never drives the user's
    default desktop mouse/keyboard and never modifies the installed Windows-MCP. The opt-in, user-approved
    ShareWindow mode borrows a specific real-desktop window in the background without activation.

    Workflow:
    - Call IsolationStatus first if you need state; desktop tools start the hidden desktop
      automatically on first use (or call IsolationControl(action='start')).
    - The user owns desktop control by default. Before any desktop operation, call
      IsolationControl(action='request_control', reason='...'). The monitor window shows the
      request with a countdown: the user can approve or deny, and if nobody answers or uses
      the desktop, the countdown ends and control is granted automatically. Check
      IsolationStatus for control.owner == 'ai'. Desktop tools fail with CONTROL_REQUIRED or
      CONTROL_PENDING until control is granted; never try to bypass the request. Once granted,
      AI control has no time limit until the user takes it back. If the user takes control
      back, request again when needed.
    - Prefer Snapshot first for labelled elements; click/type with label=<id> or loc=[x, y]
      from the Snapshot output. Labels are only valid until the next Snapshot.
    - Input uses UI Automation patterns, then posted window messages; worker-launched
      Chromium/Edge browsers use CDP for page screenshots, DOM snapshots and page input.
      It does NOT use the user's real mouse/keyboard or system clipboard.
    - Unsupported applications/controls (GPU/Canvas, some WPF, Store/UWP, real-pointer or
      raw-input widgets) return an explicit error instead of falling back to the user's desktop.
    - To borrow an already-running REAL-desktop window (e.g. WeChat) in the background, use
      ShareWindow(action='list') then ShareWindow(action='start', window_id=..., scope='observe'|'interact').
      The request surfaces and focuses the monitor window and is approved by the USER, or
      automatically after the consent countdown (default 10s) unless the user denies it; AI cannot
      approve itself. Use target='shared:<share_id>' with Screenshot/Snapshot/Click/Type/Scroll. The
      window stays on the user's desktop and is never activated, raised, hidden, moved or cloaked.
      Other windows may cover it: occlusion does not block observation or posted-message input, but
      the shared window must not be minimized or hidden. AI yields automatically (WINDOW_YIELDED)
      when the user touches it, uses physical input, moves the window, when it (or the same app) is
      in the foreground, or when an action makes the app open a new window (call Snapshot again).
      Only posted window messages are used for input. Shared windows are shown read-only inside the
      single main monitor window (source selector) with the same AI logical pointer overlay and the
      shared 30/10/5 FPS cap / 1080p/720p/480p resolution presets. Occluded Chromium/Edge pages can
      stay on an old frame unless the browser was started with anti-occlusion flags
      (--disable-features=CalculateNativeWinOcclusion --disable-backgrounding-occluded-windows
      --disable-renderer-backgrounding); capture metadata reports content_source/content_stale_risk
      and the monitor shows a "页面可能未刷新" warning when the risk applies.
    - Pause/Resume/Stop are available via IsolationControl and the localhost preview page.
      Never claim success for an unverified operation.

    Environment: Windows 11 Home; hidden Win32 desktop via CreateDesktop; PrintWindow capture;
    private virtual clipboard; no sandbox (same user files/network).
    """
).strip()


def build_server() -> FastMCP:
    """Create a fresh FastMCP instance with all registered tools."""
    mcp = FastMCP(
        name=SERVER_NAME,
        version=__version__,
        instructions=INSTRUCTIONS,
    )
    register_all(mcp)
    return mcp


__all__ = ["INSTRUCTIONS", "SERVER_NAME", "UPSTREAM_BASELINE", "build_server"]
