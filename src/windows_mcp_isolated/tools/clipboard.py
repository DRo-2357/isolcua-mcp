"""Clipboard tool: Route 1 private clipboard and Route 3 VDD private/system-temporary clipboard."""

from __future__ import annotations

from typing import Any, Literal

from mcp.types import ToolAnnotations

from windows_mcp_isolated.compat.input_args import as_bool, as_loc
from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.tools._helpers import ensure_and_request, parse_vdd_target, run_action


def register(mcp: Any) -> None:
    @mcp.tool(
        name="Clipboard",
        description=(
            "Copy/paste text in the Route 1 隔离桌面 (hidden isolated desktop)'s PRIVATE virtual clipboard. This does NOT read or write "
            "the Windows system clipboard. mode='get' returns the private clipboard text; mode='set' replaces "
            "it with text. Plain Unicode text only. "
            "target='vdd' uses the Route 3 虚拟桌面VDD session's own private in-memory clipboard: mode='get'|'set'|'paste'. "
            "mode='paste' inserts the VDD private clipboard text into the VDD window (text-insert semantics via "
            "EM_REPLACESEL/WM_CHAR, read-back verified for standard EDIT/RichEdit controls) and NEVER touches the Windows "
            "system clipboard. Explicit opt-in only: Clipboard(target='vdd', mode='paste', use_system_clipboard=True) "
            "temporarily saves the Windows clipboard text, puts the VDD private clipboard text on it, pastes with "
            "WM_PASTE/posted Ctrl+V, then restores the previous text (other clipboard formats cannot be preserved); "
            "the result reports clipboard_mode='system_temporary' and restored=true/false. Non-text clipboard formats are not preserved."
        ),
        annotations=ToolAnnotations(
            title="Clipboard",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def clipboard_tool(
        mode: Literal["get", "set", "paste"],
        text: str | None = None,
        target: str | None = None,
        loc: list[int] | str | None = None,
        label: int | None = None,
        clear: bool | str = False,
        caret_position: Literal["start", "idle", "end"] = "idle",
        use_system_clipboard: bool | str = False,
    ) -> str:
        session = get_session()

        def _do() -> str:
            use_system_b = as_bool(use_system_clipboard, "use_system_clipboard", False)
            clear_b = as_bool(clear, "clear", False)
            if caret_position not in {"start", "idle", "end"}:
                raise ValueError("caret_position must be 'start', 'idle' or 'end'")
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                if use_system_b and mode != "paste":
                    raise ValueError("use_system_clipboard=True is only valid with target='vdd' and mode='paste'.")
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                if mode == "get":
                    result = session.virtual_desktop.clipboard_get(sid)
                    session.notify_state()
                    value = str(result.get("text") or "")
                    if not value:
                        return "VDD private clipboard (system clipboard untouched) is empty."
                    return f"VDD private clipboard (system clipboard untouched) content:\n{value}"
                if mode == "set":
                    if text is None:
                        raise ValueError("text parameter is required for Clipboard mode='set'.")
                    result = session.virtual_desktop.clipboard_set(sid, str(text))
                    session.notify_state()
                    return (
                        f"VDD private clipboard set to: {result.get('preview')} "
                        f"(length={result.get('length')}; system clipboard untouched)."
                    )
                if mode == "paste":
                    point: list[int] | None = None
                    if label is not None:
                        entry = session.virtual_desktop.resolve_label(sid, int(label))
                        point = [int(entry["x"]), int(entry["y"])]
                    elif loc is not None:
                        parsed = as_loc(loc)
                        if parsed is None:
                            raise ValueError("Location must be a list of exactly 2 integers [x, y]")
                        point = parsed
                    x = point[0] if point else None
                    y = point[1] if point else None
                    if use_system_b:
                        result = session.virtual_desktop.paste_with_system_clipboard(
                            sid,
                            x=x,
                            y=y,
                            clear=clear_b,
                            caret_position=caret_position,
                        )
                        session.notify_state()
                        message = (
                            f"Clipboard paste in virtual desktop session {sid}: clipboard_mode=system_temporary, "
                            f"restored={bool(result.get('restored'))}, method={result.get('method')}, "
                            f"verified={result.get('verified')}, pasted_chars={result.get('pasted_chars')}."
                        )
                        if not result.get("ok", True):
                            message = "WARNING: " + message
                        if result.get("warning"):
                            message += f" {result['warning']}"
                        if result.get("note"):
                            message += f" {result['note']}"
                        if result.get("limitations"):
                            message += f" Limitations: {', '.join(str(item) for item in result['limitations'])}."
                        return message
                    result = session.virtual_desktop.clipboard_paste(
                        sid,
                        x=x,
                        y=y,
                        clear=clear_b,
                        caret_position=caret_position,
                    )
                    session.notify_state()
                    message = (
                        f"VDD private clipboard (system clipboard untouched) paste in virtual desktop session {sid}: "
                        f"clipboard_mode=private, method={result.get('method')}, verified={result.get('verified')}, "
                        f"pasted_chars={result.get('pasted_chars')}."
                    )
                    if result.get("note"):
                        message += f" {result['note']}"
                    return message
                raise ValueError('mode must be "get", "set" or "paste"')
            if use_system_b:
                raise ValueError("use_system_clipboard=True is only valid with target='vdd' and mode='paste'.")
            if target is not None:
                raise ValueError("Clipboard target supports only 'vdd' (VDD private clipboard). Shared-window clipboard is not supported.")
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
            if mode == "paste":
                raise ValueError("mode='paste' requires target='vdd'.")
            raise ValueError('mode must be either "get", "set" or "paste"')

        return run_action(
            "Clipboard",
            f"mode={mode}, target={target}, loc={loc}, label={label}, use_system_clipboard={use_system_clipboard}",
            _do,
            session=session,
        )
