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
    DisplayInventory, MultiEdit/MultiSelect, private Clipboard) but never drives the user's
    default desktop and never modifies the installed Windows-MCP.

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
