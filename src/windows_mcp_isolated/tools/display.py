"""DisplayInventory tool."""

from __future__ import annotations

from typing import Any

from mcp.types import ToolAnnotations

from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.tools._helpers import ensure_and_request, run_action


def register(mcp: Any) -> None:
    @mcp.tool(
        name="DisplayInventory",
        description=(
            "Read display layout and DPI metadata for the Route 1 隔离桌面 (hidden isolated desktop; virtual screen bounds, "
            "resolution, orientation, effective DPI, scale). Read-only."
        ),
        annotations=ToolAnnotations(
            title="DisplayInventory",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def display_inventory_tool() -> list[dict[str, Any]]:
        session = get_session()
        return run_action(
            "DisplayInventory",
            "",
            lambda: ensure_and_request(session, "display.inventory", {}, mutating=False),
            session=session,
        )
