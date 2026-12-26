"""Move/restore a shared window to/from a validated virtual display.

The functions here only perform window placement changes requested by the user
through the virtual-display share flow.  They never activate or raise a window.
Every move saves the original ``WINDOWPLACEMENT`` and verifies the result; a
failed move restores the window immediately.
"""

from __future__ import annotations

import time
from typing import Any

from windows_mcp_isolated.runtime import desktop_api as api

SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_SHOWMAXIMIZED = 3
SW_SHOWNOACTIVATE = 4
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010


class WindowMoveError(RuntimeError):
    def __init__(self, message: str, *, reason: str, saved: dict[str, Any] | None = None, result: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.saved = saved
        self.result = result or {}


def save_window_state(hwnd: int) -> dict[str, Any]:
    placement = api.get_window_placement(hwnd)
    rect = api.get_window_rect(hwnd)
    monitor = api.monitor_from_window(hwnd)
    return {
        "hwnd": int(hwnd),
        "pid": int(api.get_window_pid(hwnd)),
        "class_name": api.get_class_name(hwnd),
        "placement": placement,
        "rect": rect.to_dict(),
        "iconic": bool(api.is_iconic(hwnd)),
        "zoomed": bool(api.is_zoomed(hwnd)),
        "dpi": int(api.get_dpi_for_window(hwnd)),
        "monitor_device": str((monitor or {}).get("device", "")),
        "saved_at": time.time(),
    }


def _inside_display(hwnd: int, display: dict[str, Any], *, api_mod: Any = None) -> bool:
    a = api_mod or api
    try:
        monitor = a.monitor_from_window(hwnd)
        if monitor and str(monitor.get("device", "")) == str(display.get("device", "")):
            return True
        rect = a.get_window_rect(hwnd)
        target = display.get("rect") or {}
        # Fallback: substantial overlap with the target display bounds.
        left = max(rect.left, int(target.get("left", 0)))
        top = max(rect.top, int(target.get("top", 0)))
        right = min(rect.right, int(target.get("right", 0)))
        bottom = min(rect.bottom, int(target.get("bottom", 0)))
        if right <= left or bottom <= top:
            return False
        win_area = max(1, rect.width() * rect.height())
        return ((right - left) * (bottom - top)) / float(win_area) >= 0.5
    except Exception:
        return False


def _wait_for_display(hwnd: int, display: dict[str, Any], timeout_s: float = 0.8, *, require_visible: bool = False, api_mod: Any = None) -> bool:
    a = api_mod or api
    deadline = time.monotonic() + timeout_s
    while True:
        visible_ok = (not require_visible) or bool(a.is_window_visible(hwnd))
        if _inside_display(hwnd, display, api_mod=a) and not a.is_iconic(hwnd) and visible_ok:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.03)


def _wait_for_monitor(hwnd: int, monitor_device: str, rect: dict[str, Any], timeout_s: float = 0.8) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            monitor = api.monitor_from_window(hwnd)
            if monitor and monitor_device and str(monitor.get("device", "")) == monitor_device:
                return True
            live = api.get_window_rect(hwnd)
            if (
                live.left == int(rect.get("left", live.left))
                and live.top == int(rect.get("top", live.top))
                and live.right == int(rect.get("right", live.right))
                and live.bottom == int(rect.get("bottom", live.bottom))
            ):
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.03)


def _rect_close(live: Any, expected: dict[str, Any], tolerance: int = 2) -> bool:
    """True when a live RECT matches the saved original rect (within a small tolerance)."""
    try:
        if not expected:
            return True
        return (
            abs(int(live.left) - int(expected.get("left", live.left))) <= tolerance
            and abs(int(live.top) - int(expected.get("top", live.top))) <= tolerance
            and abs(int(live.width()) - int(expected.get("width", live.width()))) <= tolerance
            and abs(int(live.height()) - int(expected.get("height", live.height()))) <= tolerance
        )
    except Exception:
        return False


def _wait_for_restore(
    hwnd: int,
    monitor_device: str,
    rect: dict[str, Any],
    timeout_s: float = 0.8,
    *,
    expect_iconic: bool = False,
) -> bool:
    """Wait until the window is back on its original monitor AND at its original rect.

    For windows that were originally minimized only the monitor + minimized state are
    verified (their iconic rect is synthetic).  Verifying the rect matters for
    per-monitor-DPI apps (e.g. Edge): the app may apply its own WM_DPICHANGED size, so
    callers retry with an explicit SetWindowPos.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            monitor = api.monitor_from_window(hwnd)
            on_monitor = (not monitor_device) or (monitor is not None and str(monitor.get("device", "")) == monitor_device)
            if expect_iconic:
                if on_monitor and api.is_iconic(hwnd):
                    return True
            else:
                live = api.get_window_rect(hwnd)
                if on_monitor and (_rect_close(live, rect) or not rect):
                    return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.03)


def move_window_to_display(
    hwnd: int,
    display: dict[str, Any],
    *,
    margin: int = 0,
    timeout_s: float = 0.8,
    restore_minimized: bool = False,
) -> dict[str, Any]:
    """Move ``hwnd`` onto the validated virtual display without activating it.

    With ``restore_minimized=True`` a minimized or hidden window is restored directly
    onto the virtual display (its saved placement keeps the original minimized/hidden
    state so release/revoke restores it unchanged).  Returns
    ``{"ok": True, "saved": ..., "target_placement": ..., "result_rect": ...}``.
    Raises :class:`WindowMoveError` on failure after restoring the original placement.
    """
    if not hwnd or not api.is_window(hwnd):
        raise WindowMoveError("Window no longer exists.", reason="window_lost")
    iconic = bool(api.is_iconic(hwnd))
    hidden = (not bool(api.is_window_visible(hwnd))) if restore_minimized else False
    if iconic and not restore_minimized:
        raise WindowMoveError("Minimized windows have no renderable surface and are not moved.", reason="window_minimized")
    if not display or not display.get("safe") or not display.get("rect"):
        raise WindowMoveError("No safe virtual display is available.", reason="virtual_display_unavailable")

    saved = save_window_state(hwnd)
    if not saved.get("placement"):
        raise WindowMoveError("Could not read the window placement.", reason="placement_unavailable", saved=saved)

    rect = dict(display.get("rect") or {})
    work = dict(display.get("work_rect") or {}) or rect
    target_left = int(work.get("left", rect.get("left", 0)))
    target_top = int(work.get("top", rect.get("top", 0)))
    target_width = max(1, int(work.get("width", rect.get("width", 0))))
    target_height = max(1, int(work.get("height", rect.get("height", 0))))

    original_placement = dict(saved["placement"])
    original_rect = dict(saved.get("rect") or {})
    saved_normal = dict(original_placement.get("rcNormalPosition") or {})
    if (iconic or hidden) and int(saved_normal.get("width", 0)) > 40 and int(saved_normal.get("height", 0)) > 40:
        original_rect = saved_normal
    orig_w = max(1, int(original_rect.get("width", 0)))
    orig_h = max(1, int(original_rect.get("height", 0)))

    target_placement = {
        "flags": int(original_placement.get("flags", 0)),
        "showCmd": int(original_placement.get("showCmd", SW_SHOWNORMAL)),
        "ptMinPosition": dict(original_placement.get("ptMinPosition") or {"x": -1, "y": -1}),
        "ptMaxPosition": dict(original_placement.get("ptMaxPosition") or {"x": -1, "y": -1}),
    }
    was_maximized = bool(saved.get("zoomed")) or target_placement["showCmd"] == SW_SHOWMAXIMIZED
    if (iconic or hidden) and restore_minimized:
        # Restore directly onto the virtual display; do not keep minimized/hidden state here.
        was_maximized = False
        target_placement["showCmd"] = SW_SHOWNORMAL
    if was_maximized:
        # Keep the window maximized, but make it maximize on the virtual display.
        target_placement["showCmd"] = SW_SHOWMAXIMIZED
        normal = {
            "left": target_left - margin,
            "top": target_top - margin,
            "right": target_left + target_width + margin,
            "bottom": target_top + target_height + margin,
        }
    else:
        show_cmd = target_placement["showCmd"]
        if show_cmd in (0, SW_SHOWMINIMIZED):
            show_cmd = SW_SHOWNORMAL
        if show_cmd not in (SW_SHOWNORMAL, SW_SHOWMAXIMIZED, SW_SHOWNOACTIVATE):
            show_cmd = SW_SHOWNORMAL
        target_placement["showCmd"] = show_cmd
        width = min(orig_w, target_width)
        height = min(orig_h, target_height)
        normal = {
            "left": target_left + max(0, (target_width - width) // 2),
            "top": target_top + max(0, (target_height - height) // 2),
            "right": target_left + max(0, (target_width - width) // 2) + width,
            "bottom": target_top + max(0, (target_height - height) // 2) + height,
        }
    target_placement["rcNormalPosition"] = {
        "left": int(normal["left"]),
        "top": int(normal["top"]),
        "right": int(normal["right"]),
        "bottom": int(normal["bottom"]),
        "width": int(normal["right"] - normal["left"]),
        "height": int(normal["bottom"] - normal["top"]),
    }

    if was_maximized:
        # SetWindowPlacement(showCmd=SW_SHOWMAXIMIZED) keeps a Chromium window maximized
        # on its old monitor; SetWindowPos moves the maximized window onto the target
        # monitor while preserving its maximized state, then placement is refreshed.
        ok = api.set_window_pos(
            hwnd,
            0,
            target_left,
            target_top,
            target_width,
            target_height,
            SWP_NOZORDER | SWP_NOACTIVATE,
        )
        moved = bool(ok) and _wait_for_display(hwnd, display, timeout_s=timeout_s)
        if moved:
            try:
                api.set_window_placement(hwnd, target_placement)
                moved = _wait_for_display(hwnd, display, timeout_s=min(0.3, timeout_s))
            except Exception:
                pass
    else:
        ok = api.set_window_placement(hwnd, target_placement)
        moved = bool(ok) and _wait_for_display(hwnd, display, timeout_s=timeout_s)
    if moved:
        live = api.get_window_rect(hwnd).to_dict()
        return {
            "ok": True,
            "saved": saved,
            "target_placement": target_placement,
            "result_rect": live,
            "display_device": str(display.get("device", "")),
        }

    # Move did not land on the virtual display: restore immediately before failing.
    api.set_window_placement(hwnd, original_placement)
    _wait_for_monitor(hwnd, str(saved.get("monitor_device", "")), original_rect, timeout_s=timeout_s)
    live = api.get_window_rect(hwnd).to_dict()
    raise WindowMoveError(
        "The window did not move onto the virtual display; original placement restored.",
        reason="move_failed",
        saved=saved,
        result={"target_placement": target_placement, "result_rect": live, "display_device": str(display.get("device", ""))},
    )


def place_new_window_on_display(
    hwnd: int,
    display: dict[str, Any],
    *,
    timeout_s: float = 0.8,
    keep_hidden: bool = True,
    api_mod: Any = None,
) -> dict[str, Any]:
    """Place a freshly launched window onto the validated virtual display.

    Unlike :func:`move_window_to_display` this does not save or journal an original
    placement: the window is new and is never restored on release (AI-launched windows
    are left running and Windows moves them to the physical desktop after detach).
    The window stays hidden when ``keep_hidden=True`` so the caller can show it with
    ``SW_SHOWNOACTIVATE`` after it is already on the virtual display.
    """
    a = api_mod or api
    if not hwnd or not a.is_window(hwnd):
        raise WindowMoveError("Window no longer exists.", reason="window_lost")
    if not display or not display.get("safe") or not display.get("rect"):
        raise WindowMoveError("No safe virtual display is available.", reason="virtual_display_unavailable")
    placement = a.get_window_placement(hwnd)
    if not placement:
        raise WindowMoveError("Could not read the window placement.", reason="placement_unavailable")
    try:
        rect = a.get_window_rect(hwnd)
        rect_w, rect_h = int(rect.width()), int(rect.height())
    except Exception:
        rect_w, rect_h = 0, 0
    rect_data = dict(display.get("rect") or {})
    work = dict(display.get("work_rect") or {}) or rect_data
    target_left = int(work.get("left", rect_data.get("left", 0)))
    target_top = int(work.get("top", rect_data.get("top", 0)))
    target_width = max(1, int(work.get("width", rect_data.get("width", 0))))
    target_height = max(1, int(work.get("height", rect_data.get("height", 0))))
    if rect_w < 40 or rect_h < 40:
        width = max(320, int(target_width * 0.8))
        height = max(240, int(target_height * 0.8))
    else:
        width = min(rect_w, target_width)
        height = min(rect_h, target_height)
    width = max(1, min(width, target_width))
    height = max(1, min(height, target_height))
    left = target_left + max(0, (target_width - width) // 2)
    top = target_top + max(0, (target_height - height) // 2)
    target_placement = {
        "flags": int(placement.get("flags", 0)),
        "showCmd": SW_HIDE if keep_hidden else SW_SHOWNOACTIVATE,
        "ptMinPosition": dict(placement.get("ptMinPosition") or {"x": -1, "y": -1}),
        "ptMaxPosition": dict(placement.get("ptMaxPosition") or {"x": -1, "y": -1}),
        "rcNormalPosition": {
            "left": left,
            "top": top,
            "right": left + width,
            "bottom": top + height,
            "width": width,
            "height": height,
        },
    }
    try:
        ok = bool(a.set_window_placement(hwnd, target_placement))
    except Exception as exc:  # noqa: BLE001
        raise WindowMoveError(f"SetWindowPlacement failed: {exc}", reason="place_failed") from exc
    if not ok:
        raise WindowMoveError("SetWindowPlacement was rejected for the new window.", reason="place_failed")
    if not _wait_for_display(hwnd, display, timeout_s=timeout_s, require_visible=not keep_hidden, api_mod=a):
        # Some WinUI/packaged windows ignore a hidden SetWindowPlacement; try an
        # explicit no-activate move/resize before giving up (still never activates).
        try:
            a.set_window_pos(hwnd, 0, left, top, width, height, SWP_NOZORDER | SWP_NOACTIVATE)
        except Exception:
            pass
        if not _wait_for_display(hwnd, display, timeout_s=timeout_s, require_visible=not keep_hidden, api_mod=a):
            raise WindowMoveError("The new window did not land on the virtual display.", reason="place_failed")
    try:
        live = a.get_window_rect(hwnd).to_dict()
    except Exception:
        live = {}
    return {"ok": True, "target_placement": target_placement, "result_rect": live, "display_device": str(display.get("device", ""))}


def restore_window_records(
    records: list[dict[str, Any]],
    *,
    timeout_s: float = 0.8,
    restore_fn: Any = None,
) -> list[dict[str, Any]]:
    """Restore several saved window records (one full-display share may move several).

    Every record is attempted even if an earlier one fails; callers decide whether a
    partial failure keeps the journal entry for crash recovery.  ``restore_fn`` lets a
    caller inject its own (possibly wrapped/mocked) single-window restore function.
    """
    restore = restore_fn or restore_window
    results: list[dict[str, Any]] = []
    for record in records:
        hwnd = int(record.get("hwnd") or 0)
        saved = record.get("saved")
        if not hwnd or not saved:
            results.append({"hwnd": hwnd, "restored": False, "reason": "record_invalid", "saved": saved})
            continue
        result = restore(hwnd, saved, timeout_s=timeout_s)
        results.append(
            {
                "hwnd": hwnd,
                "restored": bool(result.get("restored")),
                "reason": result.get("reason", ""),
                "result_rect": result.get("result_rect", {}),
                "saved": saved,
            }
        )
    return results


def restore_window(hwnd: int, saved: dict[str, Any], *, timeout_s: float = 0.8) -> dict[str, Any]:
    """Restore a saved window placement and verify it returned to the original display."""
    if not hwnd or not api.is_window(hwnd):
        return {"restored": False, "reason": "window_lost", "saved": saved}
    try:
        if int(api.get_window_pid(hwnd)) != int(saved.get("pid", 0)) and saved.get("pid"):
            return {"restored": False, "reason": "pid_mismatch", "saved": saved}
        saved_placement = saved.get("placement")
        if not saved_placement:
            return {"restored": False, "reason": "placement_missing", "saved": saved}
        ok = api.set_window_placement(hwnd, saved_placement)
        monitor_device = str(saved.get("monitor_device", ""))
        original_rect = dict(saved.get("rect") or {})
        was_iconic = bool(saved.get("iconic"))
        restored = bool(ok) and _wait_for_restore(hwnd, monitor_device, original_rect, timeout_s=timeout_s, expect_iconic=was_iconic)
        if not restored and original_rect and not was_iconic:
            # Fallback: direct SetWindowPos to the original rect, then re-apply placement.
            api.set_window_pos(
                hwnd,
                0,
                int(original_rect.get("left", 0)),
                int(original_rect.get("top", 0)),
                max(1, int(original_rect.get("width", 0))),
                max(1, int(original_rect.get("height", 0))),
                SWP_NOZORDER | SWP_NOACTIVATE,
            )
            api.set_window_placement(hwnd, saved_placement)
            restored = _wait_for_restore(hwnd, monitor_device, original_rect, timeout_s=timeout_s)
            if not restored:
                # Some per-monitor-DPI apps re-apply their own scaled rect on WM_DPICHANGED;
                # a final explicit SetWindowPos after the placement has settled pins the rect.
                api.set_window_pos(
                    hwnd,
                    0,
                    int(original_rect.get("left", 0)),
                    int(original_rect.get("top", 0)),
                    max(1, int(original_rect.get("width", 0))),
                    max(1, int(original_rect.get("height", 0))),
                    SWP_NOZORDER | SWP_NOACTIVATE,
                )
                restored = _wait_for_restore(hwnd, monitor_device, original_rect, timeout_s=min(0.4, timeout_s))
        return {
            "restored": bool(restored),
            "reason": "" if restored else "verify_failed",
            "saved": saved,
            "result_rect": api.get_window_rect(hwnd).to_dict() if api.is_window(hwnd) else {},
        }
    except Exception as exc:  # noqa: BLE001
        return {"restored": False, "reason": f"error: {exc}", "saved": saved}
