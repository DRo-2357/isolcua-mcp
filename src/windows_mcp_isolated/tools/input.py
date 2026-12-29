"""Input tools: Click, Type, Scroll, Move, Shortcut, Wait, WaitFor."""

from __future__ import annotations

import time
from typing import Any, Literal

from mcp.types import ToolAnnotations

from windows_mcp_isolated.compat.input_args import as_bool, as_float, as_loc
from windows_mcp_isolated.compat.wait_for import validate_wait_for_args
from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import ISOLATION_PAUSED, TIMEOUT, WMISError
from windows_mcp_isolated.models import SessionState
from windows_mcp_isolated.tools._helpers import ensure_and_request, parse_shared_target, parse_vdd_target, resolve_target, run_action


def register(mcp: Any) -> None:
    @mcp.tool(
        name="Click",
        description=(
            "Performs mouse clicks in the Route 1 隔离桌面 (hidden isolated desktop) at coordinates [x, y] or a Snapshot label. "
            "Uses UI Automation patterns first (invoke/toggle/select), then posted window messages. "
            "button: 'left' | 'right' | 'middle'; clicks: 0=hover, 1=single, 2=double (double-click posts the standard "
            "DOWN->UP->DBLCLK->UP sequence). hold_ms (target='vdd' only, 0-60000) keeps the button held before release "
            "(long press). The user's real cursor and keyboard are never touched. Unsupported controls return an explicit error. "
            "target='vdd' clicks the approved Route 3 虚拟桌面VDD with posted window messages only "
            "(z-order hit test to allowed app windows/popups on the virtual display; every non-shell window on the VDD is "
            "allowed; no activation; physical input is never used). Windows 11 Explorer desktop popup menus "
            "(Microsoft.UI.Content.PopupWindowSiteBridge) cannot be driven by posted mouse messages and are reported via "
            "limitations/note; Edge/browser right-click menus remain supported. target='shared:<share_id>' clicks a Route 2 共享桌面 user-shared window client area "
            "(other windows may cover the target without blocking the click; no activation; yields when the shared window "
            "or its app is in the foreground or the user is active)."
        ),
        annotations=ToolAnnotations(
            title="Click",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def click_tool(
        loc: list[int] | str | None = None,
        label: int | None = None,
        button: Literal["left", "right", "middle"] = "left",
        clicks: int = 1,
        target: str | None = None,
        hold_ms: int | None = None,
    ) -> str:
        session = get_session()

        def _do() -> str:
            if button not in {"left", "right", "middle"}:
                raise ValueError("button must be 'left', 'right' or 'middle'")
            clicks_int = int(clicks)
            if clicks_int < 0:
                raise ValueError("clicks must be 0 or more")
            hold_value = 0
            if hold_ms is not None:
                try:
                    hold_value = int(hold_ms)
                except (TypeError, ValueError) as exc:
                    raise ValueError("hold_ms must be an integer between 0 and 60000") from exc
                if hold_value < 0 or hold_value > 60000:
                    raise ValueError("hold_ms must be between 0 and 60000")
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                if label is not None:
                    entry = session.virtual_desktop.resolve_label(sid, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                else:
                    point = as_loc(loc)
                    if point is None:
                        raise ValueError("Either loc or label must be provided.")
                result = session.virtual_desktop.click(
                    sid,
                    point[0],
                    point[1],
                    button=button,
                    clicks=clicks_int,
                    hold_ms=hold_value,
                )
                session.notify_state()
                return session.virtual_desktop.describe_click_result(result)
            if hold_value > 0:
                raise ValueError("hold_ms is only supported for target='vdd'.")
            share_id = parse_shared_target(target)
            if share_id is not None:
                if label is not None:
                    entry = session.shared.resolve_label(share_id, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                else:
                    point = as_loc(loc)
                    if point is None:
                        raise ValueError("Either loc or label must be provided.")
                result = session.shared.click(share_id, point[0], point[1], button=button, clicks=clicks_int)
                session.notify_state()
                return session.shared.describe_click_result(result)
            point, entry = resolve_target(session, loc, label)
            params: dict[str, Any] = {
                "x": point[0],
                "y": point[1],
                "button": button,
                "clicks": clicks_int,
            }
            if entry and entry.get("node_id"):
                params["element_id"] = entry["node_id"]
            ensure_and_request(session, "input.click", params, mutating=True)
            num = {0: "Hover", 1: "Single", 2: "Double", 3: "Triple"}.get(clicks_int, f"{clicks_int}x")
            return f"{num} {button} clicked at ({point[0]},{point[1]})."

        return run_action(
            "Click",
            f"loc={loc}, label={label}, button={button}, clicks={clicks}, target={target}, hold_ms={hold_ms}",
            _do,
            session=session,
        )

    @mcp.tool(
        name="Type",
        description=(
            "Types text at coordinates [x, y] or a Snapshot label in the hidden AI desktop. "
            "Set clear=True to clear existing text first, caret_position='start'|'idle'|'end', "
            "press_enter=True to send Enter after typing. Route 1 uses UIA ValuePattern / WM_SETTEXT / "
            "WM_CHAR and verifies the value when the control exposes it; never touches the system clipboard. "
            "Provide either loc or label. target='vdd' types directly into the allowed window/popup under the point on the "
            "approved Route 3 虚拟桌面VDD with posted/sent window messages only: mode='insert' (default) inserts at the "
            "current caret/selection via EM_REPLACESEL (never rewrites with WM_SETTEXT) and verifies by read-back for "
            "standard EDIT/RichEdit controls; mode='char' streams text per UTF-16 code unit via WM_CHAR, with interval_ms "
            "(0-1000) between units; custom/Chromium controls are unverified (check with Snapshot). "
            "target='shared:<share_id>' types into a Route 2 user-shared window (standard Edit controls via "
            "WM_SETTEXT/read-back, custom-drawn UI is unverified); no activation and no system clipboard."
        ),
        annotations=ToolAnnotations(
            title="Type",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def type_tool(
        text: str,
        loc: list[int] | str | None = None,
        label: int | None = None,
        clear: bool | str = False,
        caret_position: Literal["start", "idle", "end"] = "idle",
        press_enter: bool | str = False,
        target: str | None = None,
        mode: Literal["insert", "char"] = "insert",
        interval_ms: int = 0,
    ) -> str:
        session = get_session()

        def _do() -> str:
            if not isinstance(text, str):
                raise ValueError("text must be a string")
            clear_b = as_bool(clear, "clear", False)
            enter_b = as_bool(press_enter, "press_enter", False)
            if caret_position not in {"start", "idle", "end"}:
                raise ValueError("caret_position must be 'start', 'idle' or 'end'")
            if mode not in {"insert", "char"}:
                raise ValueError("mode must be 'insert' or 'char'")
            try:
                interval_int = int(interval_ms)
            except (TypeError, ValueError) as exc:
                raise ValueError("interval_ms must be an integer between 0 and 1000") from exc
            if interval_int < 0 or interval_int > 1000:
                raise ValueError("interval_ms must be between 0 and 1000")
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                if label is not None:
                    entry = session.virtual_desktop.resolve_label(sid, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                else:
                    point = as_loc(loc)
                    if point is None:
                        raise ValueError("Either loc or label must be provided.")
                result = session.virtual_desktop.type_text(
                    sid,
                    point[0],
                    point[1],
                    text,
                    clear=clear_b,
                    caret_position=caret_position,
                    press_enter=enter_b,
                    mode=mode,
                    interval_ms=interval_int,
                )
                session.notify_state()
                message = f"Typed {text} at ({point[0]},{point[1]}) in virtual desktop session {sid} (mode={mode})."
                if isinstance(result, dict):
                    if result.get("method"):
                        message += f" Method: {result.get('method')}."
                    if result.get("verified") == "unverifiable":
                        message += " Warning: input could not be verified (control exposes no readable value or is custom-drawn)."
                    elif result.get("verified") == "readback":
                        message += f" Verified by read-back ({result.get('method')}, caret_after={result.get('caret_after')})."
                    if result.get("note"):
                        message += f" {result['note']}"
                return message
            if mode != "insert" or interval_int > 0:
                raise ValueError("mode/interval_ms are only supported for target='vdd'.")
            share_id = parse_shared_target(target)
            if share_id is not None:
                if label is not None:
                    entry = session.shared.resolve_label(share_id, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                else:
                    point = as_loc(loc)
                    if point is None:
                        raise ValueError("Either loc or label must be provided.")
                result = session.shared.type_text(
                    share_id,
                    point[0],
                    point[1],
                    text,
                    clear=clear_b,
                    caret_position=caret_position,
                    press_enter=enter_b,
                )
                session.notify_state()
                message = f"Typed {text} at ({point[0]},{point[1]}) in shared window {share_id}."
                if isinstance(result, dict):
                    if result.get("verified") == "unverifiable":
                        message += " Warning: input could not be verified (control exposes no readable value or is custom-drawn)."
                    elif result.get("verified") == "readback":
                        message += f" Verified by read-back ({result.get('method')})."
                    if result.get("note"):
                        message += f" {result['note']}"
                return message
            point, entry = resolve_target(session, loc, label)
            params: dict[str, Any] = {
                "x": point[0],
                "y": point[1],
                "text": text,
                "clear": clear_b,
                "caret_position": caret_position,
                "press_enter": enter_b,
            }
            if entry and entry.get("node_id"):
                params["element_id"] = entry["node_id"]
            result = ensure_and_request(session, "input.type", params, mutating=True)
            message = f"Typed {text} at ({point[0]},{point[1]})."
            if isinstance(result, dict):
                if result.get("verified") == "unverifiable":
                    message += " Warning: input could not be verified because the control exposes no readable value."
                elif result.get("note"):
                    message += f" {result['note']}"
            return message

        return run_action(
            "Type",
            f"loc={loc}, label={label}, clear={clear}, press_enter={press_enter}, target={target}",
            _do,
            session=session,
        )

    @mcp.tool(
        name="Scroll",
        description=(
            "Scrolls at coordinates [x, y], a Snapshot label, or the last focused hidden-desktop control if loc=None. "
            "type: 'vertical' | 'horizontal'; direction: up/down/left/right (matching axis); wheel_times controls amount. "
            "Uses UIA ScrollPattern first, then WM_MOUSEWHEEL/WM_MOUSEHWHEEL posted messages. "
            "target='vdd' scrolls the approved Route 3 虚拟桌面VDD with posted wheel messages only "
            "(requires loc or label; routes by z-order to allowed windows on the virtual display); "
            "target='shared:<share_id>' scrolls a Route 2 shared window; no activation, no physical cursor)."
        ),
        annotations=ToolAnnotations(
            title="Scroll",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def scroll_tool(
        loc: list[int] | str | None = None,
        label: int | None = None,
        type: Literal["horizontal", "vertical"] = "vertical",
        direction: Literal["up", "down", "left", "right"] = "down",
        wheel_times: int = 1,
        target: str | None = None,
    ) -> str:
        session = get_session()

        def _do() -> str:
            if type not in {"vertical", "horizontal"}:
                raise ValueError("type must be 'vertical' or 'horizontal'")
            times = int(wheel_times)
            if times <= 0:
                raise ValueError("wheel_times must be a positive integer")
            if type == "vertical" and direction not in {"up", "down"}:
                raise ValueError("direction for vertical scroll must be 'up' or 'down'")
            if type == "horizontal" and direction not in {"left", "right"}:
                raise ValueError("direction for horizontal scroll must be 'left' or 'right'")
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                if label is not None:
                    entry = session.virtual_desktop.resolve_label(sid, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                else:
                    point = as_loc(loc)
                    if point is None:
                        raise ValueError("Virtual desktop scrolling requires loc or label.")
                if type == "vertical":
                    delta = (-120 if direction == "down" else 120) * times
                else:
                    delta = (120 if direction == "right" else -120) * times
                result = session.virtual_desktop.scroll(sid, point[0], point[1], horizontal=(type == "horizontal"), delta=delta)
                session.notify_state()
                state_note = ""
                if isinstance(result, dict) and result.get("yielded_after"):
                    state_note = f" AI now yields after this action ({result.get('state_reason') or 'yielded'})."
                return f"Scrolled {type} {direction} by {times} wheel times at ({point[0]},{point[1]}) in virtual desktop session {sid} via posted message (unverified).{state_note}"
            share_id = parse_shared_target(target)
            if share_id is not None:
                if label is not None:
                    entry = session.shared.resolve_label(share_id, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                else:
                    point = as_loc(loc)
                    if point is None:
                        raise ValueError("Shared target scrolling requires loc or label.")
                if type == "vertical":
                    delta = (-120 if direction == "down" else 120) * times
                else:
                    delta = (120 if direction == "right" else -120) * times
                result = session.shared.scroll(share_id, point[0], point[1], horizontal=(type == "horizontal"), delta=delta)
                session.notify_state()
                state_note = ""
                if isinstance(result, dict):
                    if result.get("yielded_after"):
                        reason = result.get("state_reason") or "yielded"
                        if "app_window_opened" in str(reason):
                            state_note = f" The target app opened a new window after this action; AI now yields ({reason}). Call Snapshot again to acknowledge it."
                        else:
                            state_note = f" The target app moved itself to the foreground after this action; AI now yields ({reason})."
                return f"Scrolled {type} {direction} by {times} wheel times at ({point[0]},{point[1]}) in shared window {share_id} via posted message (unverified).{state_note}"
            point = as_loc(loc)
            entry = None
            if label is not None:
                entry = session.snapshot_cache.resolve(int(label))
                point = [int(entry["x"]), int(entry["y"])]
            params: dict[str, Any] = {
                "type": type,
                "direction": direction,
                "wheel_times": times,
            }
            if point is not None:
                params["x"] = point[0]
                params["y"] = point[1]
            if entry and entry.get("node_id"):
                params["element_id"] = entry["node_id"]
            ensure_and_request(session, "input.scroll", params, mutating=True)
            where = f"({point[0]},{point[1]})" if point else "the last focused hidden-desktop control"
            return f"Scrolled {type} {direction} by {times} wheel times at {where}."

        return run_action(
            "Scroll",
            f"loc={loc}, label={label}, type={type}, direction={direction}, wheel_times={wheel_times}, target={target}",
            _do,
            session=session,
        )

    @mcp.tool(
        name="Move",
        description=(
            "Moves the logical pointer to [x, y] or a Snapshot label in the hidden AI desktop (posted WM_MOUSEMOVE; "
            "the user's system cursor never moves). Set drag=True with from_loc=[x, y] to emulate drag-and-drop "
            "using posted mouse messages; results may be unverified for controls that require a real pointer. "
            "target='vdd' moves the logical AI pointer over the approved Route 3 虚拟桌面VDD (posted WM_MOUSEMOVE "
            "to the allowed window under the point; the physical cursor never moves). With target='vdd', drag=True "
            "runs the generic posted drag engine from from_loc (or the current logical pointer) to loc/label for "
            "button='left'|'middle'|'right': down -> segmented WM_MOUSEMOVE with MK_* flags -> up, updating the logical "
            "pointer every step; all points must be inside the VDD and belong to the same top-level allowed window "
            "(cross-window/out-of-bounds paths are rejected before pressing; a mid-drag path change releases the button). "
            "steps, hold_ms and duration_ms tune the trajectory; results are unverified and the target app decides how "
            "to respond. Explorer OLE file drag-and-drop may ignore posted messages (reported via limitations/note)."
        ),
        annotations=ToolAnnotations(
            title="Move",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def move_tool(
        loc: list[int] | str | None = None,
        label: int | None = None,
        drag: bool | str = False,
        from_loc: list[int] | str | None = None,
        duration: float | int | str | None = None,
        target: str | None = None,
        button: Literal["left", "middle", "right"] = "left",
        steps: int | None = None,
        hold_ms: int | None = None,
        duration_ms: float | int | str | None = None,
    ) -> str:
        session = get_session()

        def _do() -> str:
            drag_b = as_bool(drag, "drag", False)
            if button not in {"left", "middle", "right"}:
                raise ValueError("button must be 'left', 'middle' or 'right'")
            hold_value = 0
            if hold_ms is not None:
                try:
                    hold_value = int(hold_ms)
                except (TypeError, ValueError) as exc:
                    raise ValueError("hold_ms must be an integer between 0 and 60000") from exc
                if hold_value < 0 or hold_value > 60000:
                    raise ValueError("hold_ms must be between 0 and 60000")
            steps_value = 0
            if steps is not None:
                try:
                    steps_value = int(steps)
                except (TypeError, ValueError) as exc:
                    raise ValueError("steps must be a positive integer") from exc
                if steps_value < 1 or steps_value > 120:
                    raise ValueError("steps must be between 1 and 120")
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                if label is not None:
                    entry = session.virtual_desktop.resolve_label(sid, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                else:
                    point = as_loc(loc)
                    if point is None:
                        raise ValueError("Either loc or label must be provided.")
                if drag_b:
                    if button not in {"left", "right", "middle"}:
                        raise ValueError("button must be 'left', 'right' or 'middle'")
                    start = as_loc(from_loc)
                    duration_f = as_float(duration_ms, "duration_ms")
                    result = session.virtual_desktop.drag(
                        sid,
                        (start[0], start[1]) if start is not None else None,
                        (point[0], point[1]),
                        button=button,
                        steps=steps_value,
                        duration_ms=duration_f,
                        hold_ms=hold_value,
                    )
                    session.notify_state()
                    start_text = f"({start[0]},{start[1]})" if start is not None else "current pointer"
                    message = (
                        f"Dragged with {button} button on virtual desktop session {sid} from {start_text} to "
                        f"({point[0]},{point[1]}) in {result.get('steps')} step(s) via posted messages (result: unverified)."
                    )
                    if result.get("note"):
                        message += f" {result['note']}"
                    if result.get("limitations"):
                        message += f" Limitations: {', '.join(result['limitations'])}."
                    return message
                if from_loc is not None:
                    raise ValueError("from_loc requires drag=True.")
                if button != "left" or steps is not None or hold_value > 0 or duration_ms is not None:
                    raise ValueError("button/steps/hold_ms/duration_ms require drag=True.")
                session.virtual_desktop.click(sid, point[0], point[1], clicks=0)
                session.notify_state()
                return f"Moved the logical pointer to ({point[0]},{point[1]}) on virtual desktop session {sid}."
            if target is not None:
                raise ValueError("Move target supports only 'vdd' (or omit target for the hidden desktop).")
            if button != "left":
                raise ValueError("button is only supported with target='vdd' drag=True.")
            if steps is not None or hold_value > 0 or duration_ms is not None:
                raise ValueError("steps/hold_ms/duration_ms are only supported with target='vdd' drag=True.")
            point, entry = resolve_target(session, loc, label)
            start = as_loc(from_loc)
            duration_f = as_float(duration, "duration")
            if (start is not None or duration_f is not None) and not drag_b:
                raise ValueError("from_loc and duration require drag=True")
            params: dict[str, Any] = {
                "x": point[0],
                "y": point[1],
                "drag": drag_b,
            }
            if entry and entry.get("node_id"):
                params["element_id"] = entry["node_id"]
            if start is not None:
                params["from_loc"] = start
            if duration_f is not None:
                params["duration"] = duration_f
            result = ensure_and_request(session, "input.move", params, mutating=True)
            note = f" {result.get('note')}" if isinstance(result, dict) and result.get("note") else ""
            if drag_b:
                return f"Dragged to ({point[0]},{point[1]}).{note}"
            return f"Moved the logical pointer to ({point[0]},{point[1]}).{note}"

        return run_action(
            "Move",
            f"loc={loc}, label={label}, drag={drag}, from_loc={from_loc}, target={target}, button={button}, steps={steps}, hold_ms={hold_ms}",
            _do,
            session=session,
        )

    @mcp.tool(
        name="Shortcut",
        description=(
            "Sends an application-level keyboard shortcut (e.g. 'ctrl+c', 'ctrl+shift+s', 'f5') to the "
            "last focused hidden-desktop control using posted key messages. Global shell shortcuts "
            "(win+r, win, alt+tab, ctrl+shift+esc, etc.) are unsupported in a hidden desktop and return an error. "
            "target='vdd' sends the shortcut to the Route 3 虚拟桌面VDD window selected by loc/label, window_id, "
            "the last Click/Type focus window, or the topmost allowed VDD window. method='auto' (default) uses the "
            "transient target-thread keyboard state engine (AttachThreadInput + SetKeyboardState + synchronous "
            "SendMessageTimeout; best-effort transient target focus, no physical input, no foreground activation, no "
            "system clipboard, no UIA write) for action='press' shortcuts with modifiers (Ctrl/Shift/Alt/Win) or "
            "verified Chromium/Edge and standard EDIT/RichEdit targets; if that attempt fails (other than "
            "WINDOW_YIELDED) auto falls back to posted messages and reports fallback_reason. When transient focus "
            "cannot be established the sequence is still delivered without focus redirection (works for apps reading "
            "thread keyboard state in their own message loop, e.g. Qt/WeChat; apps requiring focus may ignore it). "
            "Plain keys on other controls and action='down'/'up' stay on posted; method='thread_state' forces that "
            "engine for action='press' only (explicit failure, no silent fallback); method='posted' keeps the old "
            "posted WM_KEYDOWN/WM_KEYUP behavior/diagnostics. "
            "action='press'|'down'|'up' supports held keys across calls (pressed_keys; down/up stays posted), repeat "
            "(N main-key presses) or hold_ms (auto-repeat for a duration, mutually exclusive with repeat>1). Standard "
            "Win32/Edit/browser/Qt shortcuts may work; DirectInput/Raw Input/game/anti-cheat apps and apps reading "
            "GetAsyncKeyState are explicitly unsupported/unreliable and physical input is never used. Returned results "
            "remain unverified (input_model='posted' or 'posted+thread_key_state'); confirm with Snapshot/screenshot. "
            "For thread_state, a target/same-process foreground window or recent physical user input is rejected with "
            "WINDOW_YIELDED instead of interfering (auto does not fall back on WINDOW_YIELDED)."
        ),
        annotations=ToolAnnotations(
            title="Shortcut",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def shortcut_tool(
        shortcut: str,
        target: str | None = None,
        action: Literal["press", "down", "up"] = "press",
        repeat: int = 1,
        hold_ms: int | None = None,
        loc: list[int] | str | None = None,
        label: int | None = None,
        window_id: str | None = None,
        method: Literal["auto", "posted", "thread_state"] = "auto",
    ) -> str:
        session = get_session()

        def _do() -> str:
            if action not in {"press", "down", "up"}:
                raise ValueError("action must be 'press', 'down' or 'up'")
            try:
                repeat_int = int(repeat)
            except (TypeError, ValueError) as exc:
                raise ValueError("repeat must be a positive integer") from exc
            if repeat_int < 1:
                raise ValueError("repeat must be a positive integer")
            hold_value = 0
            if hold_ms is not None:
                try:
                    hold_value = int(hold_ms)
                except (TypeError, ValueError) as exc:
                    raise ValueError("hold_ms must be an integer between 0 and 60000") from exc
                if hold_value < 0 or hold_value > 60000:
                    raise ValueError("hold_ms must be between 0 and 60000")
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                point: list[int] | None = None
                if label is not None:
                    entry = session.virtual_desktop.resolve_label(sid, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                elif loc is not None:
                    parsed_loc = as_loc(loc)
                    if parsed_loc is None:
                        raise ValueError("Location must be a list of exactly 2 integers [x, y]")
                    point = parsed_loc
                result = session.virtual_desktop.key(
                    sid,
                    shortcut,
                    action=action,
                    repeat=repeat_int,
                    hold_ms=hold_value,
                    x=point[0] if point else None,
                    y=point[1] if point else None,
                    window_id=window_id,
                    method=method,
                )
                session.notify_state()
                actual_method = str(result.get("method") or "posted") if isinstance(result, dict) else "posted"
                input_model = str(result.get("input_model") or ("posted+thread_key_state" if actual_method == "thread_state" else "posted")) if isinstance(result, dict) else "posted"
                message = (
                    f"Sent shortcut {shortcut!r} (action={action}, repeat={repeat_int}, hold_ms={hold_value}, "
                    f"method={actual_method}, input_model={input_model}) to virtual desktop session {sid} (result: unverified)."
                )
                if isinstance(result, dict):
                    if "keyboard_state_applied" in result:
                        message += f" keyboard_state_applied={bool(result.get('keyboard_state_applied'))}."
                    if result.get("note"):
                        message += f" {result['note']}"
                    if result.get("limitations"):
                        message += f" Limitations: {', '.join(str(item) for item in result['limitations'])}."
                return message
            if method != "auto":
                raise ValueError("method is only supported for Shortcut(target='vdd').")
            if target is not None:
                raise ValueError("Shortcut target supports only 'vdd' (or omit target for the hidden desktop); shared-window keyboard input is not supported.")
            if action != "press" or repeat_int != 1 or hold_value > 0 or loc is not None or label is not None or window_id is not None:
                raise ValueError("action/repeat/hold_ms/loc/label/window_id are only supported for target='vdd'.")
            result = ensure_and_request(session, "input.shortcut", {"shortcut": shortcut}, mutating=True)
            message = f"Pressed {shortcut}."
            if isinstance(result, dict) and result.get("note"):
                message += f" {result['note']}"
            return message

        return run_action(
            "Shortcut",
            f"shortcut={shortcut}, target={target}, action={action}, repeat={repeat}, hold_ms={hold_ms}, method={method}",
            _do,
            session=session,
        )

    @mcp.tool(
        name="Wait",
        description="Pauses execution for the specified duration in seconds.",
        annotations=ToolAnnotations(
            title="Wait",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def wait_tool(duration: int) -> str:
        session = get_session()

        def _do() -> str:
            value = float(duration)
            if value < 0:
                raise ValueError("duration must not be negative")
            time.sleep(value)
            return f"Waited for {duration} seconds."

        return run_action("Wait", f"duration={duration}", _do, session=session)

    @mcp.tool(
        name="WaitFor",
        description=(
            "Waits until a UI condition is satisfied in the hidden AI desktop, polling the accessibility tree "
            "instead of repeated Snapshot calls. Conditions: text_exists, active_window, element_exists, "
            "element_enabled, focused_element. Provide text and/or window_name as needed. "
            "use_dom=True requires browser CDP and is unsupported for non-CDP targets."
        ),
        annotations=ToolAnnotations(
            title="WaitFor",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def wait_for_tool(
        condition: str,
        text: str | None = None,
        window_name: str | None = None,
        timeout: float = 10.0,
        interval: float = 0.25,
        use_dom: bool | str = False,
    ) -> str:
        session = get_session()

        def _do() -> str:
            normalized = validate_wait_for_args(
                condition=condition,
                text=text,
                window_name=window_name,
                timeout=float(timeout),
                interval=float(interval),
            )
            dom = as_bool(use_dom, "use_dom", False)
            session.ensure_started()
            started = time.monotonic()
            deadline = started + float(timeout)
            attempts = 0
            last_detail = "condition was not evaluated"
            while True:
                if session.gate.state is SessionState.PAUSED:
                    raise WMISError(
                        ISOLATION_PAUSED,
                        "The isolated desktop session was paused while waiting.",
                        hint="Resume the session and retry WaitFor.",
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WMISError(
                        TIMEOUT,
                        f"Timed out after {float(timeout):.2f}s waiting for '{normalized}': {last_detail}.",
                    )
                attempts += 1
                probe = session.request(
                    "state.probe",
                    {
                        "condition": normalized,
                        "text": text,
                        "window_name": window_name,
                        "use_dom": dom,
                    },
                    mutating=False,
                    timeout=max(2.0, min(remaining + 2.0, session.settings.uia_timeout + 5.0)),
                )
                last_detail = str(probe.get("detail", ""))
                if probe.get("matched"):
                    elapsed = time.monotonic() - started
                    return (
                        f"WaitFor condition '{normalized}' satisfied after {elapsed:.2f}s "
                        f"and {attempts} attempt(s): {last_detail}."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WMISError(
                        TIMEOUT,
                        f"Timed out after {float(timeout):.2f}s waiting for '{normalized}': {last_detail}.",
                    )
                sleep_until = time.monotonic() + min(float(interval), remaining)
                while time.monotonic() < sleep_until:
                    if session.gate.state is SessionState.PAUSED:
                        raise WMISError(ISOLATION_PAUSED, "The isolated desktop session was paused while waiting.")
                    time.sleep(min(0.05, max(0.0, sleep_until - time.monotonic())))

        return run_action("WaitFor", f"condition={condition}, text={text}, timeout={timeout}", _do, session=session)
