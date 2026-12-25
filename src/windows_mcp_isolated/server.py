"""FastMCP server assembly for IsolCUA (isolcua-mcp)."""

from __future__ import annotations

from textwrap import dedent

from fastmcp import FastMCP

from windows_mcp_isolated import UPSTREAM_BASELINE, __version__
from windows_mcp_isolated.tools import register_all

SERVER_NAME = "isolcua"

INSTRUCTIONS = dedent(
    """
    Use IsolCUA (isolcua-mcp) to see and operate an AI-only Windows desktop.
    Three routes are named consistently in tools, docs and the monitor UI:
    Route 1 = 隔离桌面 (isolated desktop: hidden CreateDesktop, AI opens its own windows);
    Route 2 = 共享桌面 (shared desktop: user-approved window-level ShareWindow, read-only monitor);
    Route 3 = 虚拟桌面VDD (virtual desktop VDD: whole virtual display, WGC full-screen, target='vdd').
    This is an independent open-source MCP project: it borrows Windows-MCP-compatible tool
    names and workflow (Snapshot labels, Click/Type/Scroll/Move/Shortcut, WaitFor, App,
    DisplayInventory, MultiEdit/MultiSelect, private Clipboard, ShareWindow) but never drives the user's
    default desktop mouse/keyboard and never modifies the installed Windows-MCP. The opt-in, user-approved
    ShareWindow mode borrows a specific real-desktop window in the background without activation.

    Workflow:
    - Call IsolationStatus first if you need state; desktop tools start the hidden isolated desktop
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
    - Route 2 共享桌面 (window-level shared desktop): to borrow an already-running REAL-desktop window
      (e.g. WeChat) in the background, use ShareWindow(action='list') then
      ShareWindow(action='start', window_id=..., scope='observe'|'interact', placement='keep').
      ShareWindow never routes to the virtual display (placement='auto'|'virtual' returns an error).
      The request surfaces and focuses the monitor window and is approved by the USER, or
      automatically after the consent countdown (default 10s) unless the user denies it; AI cannot
      approve itself. Use target='shared:<share_id>' with Screenshot/Snapshot/Click/Type/Scroll. The
      window stays on the user's desktop and is never activated, raised, hidden, moved or cloaked.
      Other windows may cover it: occlusion does not block observation or posted-message input, but
      the shared window must not be minimized or hidden. AI yields automatically (WINDOW_YIELDED)
      when the user touches it, uses physical input, moves the window, when it (or the same app) is
      in the foreground, or when an action makes the app open a new window (call Snapshot again).
      Only posted window messages are used for input.
    - Route 3 虚拟桌面VDD (virtual desktop, VDD): request permission for the WHOLE virtual display with
      VirtualDesktop(action='request', scope='observe'|'interact', window_id optional). The
      virtual display exists only while the IsolCUA monitor runs; the request surfaces the monitor
      and attaches the display. After the initial approval, the entire virtual desktop is the
      authorized AI workspace: all non-shell windows on it (any process) may be observed and
      receive posted input. VirtualDesktop(action='attach_window', window_id=...) immediately
      migrates any user window (including minimized/hidden windows restored onto the VDD) with no
      second confirmation; minimize_window/maximize_window/restore_window/close_window operate on
      VDD windows. VirtualDesktop(action='release') gives the desktop up and restores every
      migrated window. After approval use target='vdd' with Screenshot/Snapshot/Click/Type/Scroll/Move;
      input is posted only to windows on the virtual display (never to the physical desktop).
      The physical primary screen is never captured. The single main monitor window has a fixed
      画面路线 selector with three routes in order 隔离桌面 / 共享桌面 / 虚拟桌面VDD (unavailable routes
      are disabled). Shared/VDD sources are shown read-only; the 窗口 dropdown appears only for
      隔离桌面 and 共享桌面, follows the AI's active window, and is hidden in 虚拟桌面VDD mode.
      Preview supports the AI pointer overlay and 30/10/5 FPS, 1080p/720p/480p presets.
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
