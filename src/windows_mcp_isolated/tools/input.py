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
            "Performs mouse clicks in the hidden AI desktop at coordinates [x, y] or a Snapshot label. "
            "Uses UI Automation patterns first (invoke/toggle/select), then posted window messages. "
            "button: 'left' | 'right' | 'middle'; clicks: 0=hover, 1=single, 2=double. "
            "The user's real cursor and keyboard are never touched. Unsupported controls return an explicit error. "
            "target='vdd' clicks the approved Route 3 virtual desktop with posted window messages only "
            "(z-order hit test to allowed app windows/popups on the virtual display; foreign-process windows are rejected; "
            "no activation). target='shared:<share_id>' clicks a Route 2 user-shared window client area "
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
    ) -> str:
        session = get_session()

        def _do() -> str:
            if button not in {"left", "right", "middle"}:
                raise ValueError("button must be 'left', 'right' or 'middle'")
            clicks_int = int(clicks)
            if clicks_int < 0:
                raise ValueError("clicks must be 0 or more")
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
                result = session.virtual_desktop.click(sid, point[0], point[1], button=button, clicks=clicks_int)
                session.notify_state()
                return session.virtual_desktop.describe_click_result(result)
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

        return run_action("Click", f"loc={loc}, label={label}, button={button}, clicks={clicks}, target={target}", _do, session=session)

    @mcp.tool(
        name="Type",
        description=(
            "Types text at coordinates [x, y] or a Snapshot label in the hidden AI desktop. "
            "Set clear=True to clear existing text first, caret_position='start'|'idle'|'end', "
            "press_enter=True to send Enter after typing. Uses UIA ValuePattern / WM_SETTEXT / "
            "WM_CHAR and verifies the value when the control exposes it; never touches the system clipboard. "
            "Provide either loc or label. target='vdd' types into the allowed window/popup under the point on the "
            "approved Route 3 virtual desktop with posted window messages only; target='shared:<share_id>' types into "
            "a Route 2 user-shared window (standard Edit controls via WM_SETTEXT/read-back, custom-drawn UI is unverified); "
            "no activation and no system clipboard."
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
    ) -> str:
        session = get_session()

        def _do() -> str:
            if not isinstance(text, str):
                raise ValueError("text must be a string")
            clear_b = as_bool(clear, "clear", False)
            enter_b = as_bool(press_enter, "press_enter", False)
            if caret_position not in {"start", "idle", "end"}:
                raise ValueError("caret_position must be 'start', 'idle' or 'end'")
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
                )
                session.notify_state()
                message = f"Typed {text} at ({point[0]},{point[1]}) in virtual desktop session {sid}."
                if isinstance(result, dict):
                    if result.get("verified") == "unverifiable":
                        message += " Warning: input could not be verified (control exposes no readable value or is custom-drawn)."
                    elif result.get("verified") == "readback":
                        message += f" Verified by read-back ({result.get('method')})."
                    if result.get("note"):
                        message += f" {result['note']}"
                return message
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
            "target='vdd' scrolls the approved Route 3 virtual desktop with posted wheel messages only "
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
            "target='vdd' moves the logical AI pointer over the approved Route 3 virtual desktop (posted WM_MOUSEMOVE "
            "to the allowed window under the point; the physical cursor never moves)."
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
    ) -> str:
        session = get_session()

        def _do() -> str:
            drag_b = as_bool(drag, "drag", False)
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                if drag_b:
                    raise ValueError("Move(target='vdd') supports hover/move only (drag=True is not supported).")
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                if label is not None:
                    entry = session.virtual_desktop.resolve_label(sid, int(label))
                    point = [int(entry["x"]), int(entry["y"])]
                else:
                    point = as_loc(loc)
                    if point is None:
                        raise ValueError("Either loc or label must be provided.")
                session.virtual_desktop.click(sid, point[0], point[1], clicks=0)
                session.notify_state()
                return f"Moved the logical pointer to ({point[0]},{point[1]}) on virtual desktop session {sid}."
            if target is not None:
                raise ValueError("Move target supports only 'vdd' (or omit target for the hidden desktop).")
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
            f"loc={loc}, label={label}, drag={drag}, from_loc={from_loc}, target={target}",
            _do,
            session=session,
        )

    @mcp.tool(
        name="Shortcut",
        description=(
            "Sends an application-level keyboard shortcut (e.g. 'ctrl+c', 'ctrl+shift+s', 'f5') to the "
            "last focused hidden-desktop control using posted key messages. Global shell shortcuts "
            "(win+r, win, alt+tab, ctrl+shift+esc, etc.) are unsupported in a hidden desktop and return an error."
        ),
        annotations=ToolAnnotations(
            title="Shortcut",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def shortcut_tool(shortcut: str) -> str:
        session = get_session()

        def _do() -> str:
            result = ensure_and_request(session, "input.shortcut", {"shortcut": shortcut}, mutating=True)
            message = f"Pressed {shortcut}."
            if isinstance(result, dict) and result.get("note"):
                message += f" {result['note']}"
            return message

        return run_action("Shortcut", f"shortcut={shortcut}", _do, session=session)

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
