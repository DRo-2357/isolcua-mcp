"""Clipboard tool backed by the isolated desktop's private in-memory clipboard."""

from __future__ import annotations

from typing import Any, Literal

from mcp.types import ToolAnnotations

from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.tools._helpers import ensure_and_request, run_action


def register(mcp: Any) -> None:
    @mcp.tool(
        name="Clipboard",
        description=(
            "Copy/paste text in the Route 1 隔离桌面 (hidden isolated desktop)'s PRIVATE virtual clipboard. This does NOT read or write "
            "the Windows system clipboard. mode='get' returns the private clipboard text; mode='set' replaces "
            "it with text. Plain Unicode text only."
        ),
        annotations=ToolAnnotations(
            title="Clipboard",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def clipboard_tool(mode: Literal["get", "set"], text: str | None = None) -> str:
        session = get_session()

        def _do() -> str:
            if mode == "get":
                result = ensure_and_request(session, "clipboard.get", {}, mutating=False)
                value = str((result or {}).get("text") or "")
                if not value:
                    return "Private clipboard is empty."
                return f"Private clipboard content:\n{value}"
            if mode == "set":
                if text is None:
                    raise ValueError("text parameter is required for set mode.")
                ensure_and_request(session, "clipboard.set", {"text": str(text)}, mutating=True)
                preview = str(text)[:100] + ("..." if len(str(text)) > 100 else "")
                return f"Private clipboard set to: {preview}"
            raise ValueError('mode must be either "get" or "set"')

        return run_action("Clipboard", f"mode={mode}", _do, session=session)
