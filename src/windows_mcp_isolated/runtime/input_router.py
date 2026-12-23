"""Input routing for the hidden desktop: UIA patterns then window messages.

No SetCursorPos / mouse_event / keybd_event / SendInput / clipboard calls are
ever used here. Unsupported interactions raise structured errors.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from windows_mcp_isolated.errors import (
    CDP_UNAVAILABLE,
    INPUT_NOT_VERIFIED,
    UNSUPPORTED_INTERACTION,
    WINDOW_NOT_FOUND,
    WMISError,
)
from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.runtime.uia import UiaService
from windows_mcp_isolated.runtime.windows import WindowRegistry


def _lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _coerce_point(loc: Any = None, x: Any = None, y: Any = None) -> tuple[int, int]:
    if loc is not None:
        if isinstance(loc, str):
            import json

            loc = json.loads(loc)
        if not isinstance(loc, (list, tuple)) or len(loc) != 2:
            raise ValueError("Location must be a list of exactly 2 integers [x, y]")
        return int(loc[0]), int(loc[1])
    if x is not None and y is not None:
        return int(x), int(y)
    raise ValueError("Either loc or label must be provided.")


def _as_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "on"}:
            return True
        if low in {"false", "0", "no", "off"}:
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{name} must be a boolean")


class InputRouter:
    def __init__(self, registry: WindowRegistry, uia: UiaService) -> None:
        self.registry = registry
        self.uia = uia
        self.cdp: Any = None
        self._preview_pointer_mode: str | None = None
        self._preview_pointer_target: int = 0
        self._preview_pointer_button: str = "left"
        self._preview_focus_hwnd: int = 0
        self._last_focus_source: str = "window"
        self._last_cdp_geometry: dict[str, Any] = {}
        self._preview_swallow_pointer: bool = False
        self._preview_window_action: dict[str, Any] | None = None
        # Chrome browser-chrome (address bar/toolbar) UIA text target from manual takeover.
        self._preview_chrome_element: Any = None
        self._preview_chrome_replace: bool = False
        # Cached CDP geometry freshness check (window rect + last check time).
        self._preview_cdp_rect: tuple[int, int, int, int] | None = None
        self._preview_cdp_geo_checked_at: float = 0.0
        self.chrome_input_counter: int = 0
        self.cdp_reconnect: Any = None
        self.cdp_follow_window: Any = None
        self._pointer_lock = threading.RLock()
        self._ai_pointer: dict[str, Any] = {
            "visible": False,
            "x": 0,
            "y": 0,
            "down": False,
            "seq": 0,
            "press_seq": 0,
            "press_ts": 0.0,
            "action": "",
            "source": "",
            "ts": 0.0,
        }

    def _pointer_update(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        action: str | None = None,
        down: bool | None = None,
        press: bool = False,
        source: str | None = None,
    ) -> None:
        """Record the logical AI pointer in hidden-desktop screen coordinates."""
        with self._pointer_lock:
            ptr = self._ai_pointer
            if x is not None:
                ptr["x"] = int(x)
            if y is not None:
                ptr["y"] = int(y)
            if down is not None:
                ptr["down"] = bool(down)
            if source is not None:
                ptr["source"] = source
            if action is not None:
                ptr["action"] = action
                ptr["visible"] = True
                ptr["seq"] = int(ptr["seq"]) + 1
                ptr["ts"] = time.time()
            if press:
                ptr["press_seq"] = int(ptr["press_seq"]) + 1
                ptr["press_ts"] = time.time()

    def ai_pointer_state(self) -> dict[str, Any]:
        with self._pointer_lock:
            return dict(self._ai_pointer)

    def reset_preview_input(self) -> None:
        """Clear all per-takeover state so stale gestures never block the next user."""
        self._preview_pointer_mode = None
        self._preview_pointer_target = 0
        self._preview_pointer_button = "left"
        self._preview_focus_hwnd = 0
        self._last_focus_source = "window"
        self._last_cdp_geometry = {}
        self._preview_swallow_pointer = False
        self._preview_window_action = None
        self._preview_chrome_element = None
        self._preview_chrome_replace = False
        self._preview_cdp_rect = None
        self._preview_cdp_geo_checked_at = 0.0

    def _cdp_retry(self, action: Any) -> Any:
        """Run a CDP operation; on timeout/disconnect reconnect once and retry.

        Reconnecting also re-resolves the page target (e.g. the user opened a result in a
        new active tab), which is the usual cause of input commands timing out on the old
        background target.
        """
        try:
            return action()
        except WMISError as exc:
            if exc.code != CDP_UNAVAILABLE or self.cdp_reconnect is None:
                raise
            try:
                if not self.cdp_reconnect():
                    raise
            except Exception:
                raise exc
            return action()

    def _cdp_browser_hwnd(self) -> int:
        candidates = [
            w for w in self.registry.list_windows()
            if w.class_name.startswith("Chrome_WidgetWin") and not w.minimized
        ]
        if not candidates:
            return 0
        unowned = [w for w in candidates if not api.get_window_owner(w.hwnd)]
        if unowned:
            candidates = unowned
        geo = self.cdp.cached_geometry() if self.cdp is not None else {}
        if geo and geo.get("width") and geo.get("height"):
            cx1 = int(geo["origin_x"])
            cy1 = int(geo["origin_y"])
            cx2 = cx1 + int(geo["width"])
            cy2 = cy1 + int(geo["height"])

            def overlap(w: Any) -> int:
                r = w.rect
                ox = max(0, min(cx2, r["right"]) - max(cx1, r["left"]))
                oy = max(0, min(cy2, r["bottom"]) - max(cy1, r["top"]))
                return ox * oy

            best = max(candidates, key=overlap)
            if overlap(best) > 0:
                return int(best.hwnd)
        return int(max(candidates, key=lambda w: w.rect["width"] * w.rect["height"]).hwnd)

    def _browser_overlays(self) -> tuple[list[Any], set[int]]:
        """Classify owned Chromium windows stacked above the browser window.

        Returns ``(menu_popups, noninteractive_overlays)``. Real menus/dropdowns behave as
        modal popups (clicks on them go to their window, clicks outside dismiss them), while
        very thin windows such as the link-target status bubble/tooltips are non-interactive
        overlays that must not swallow or block input to the browser/page underneath.
        """
        browser_hwnd = self._cdp_browser_hwnd()
        if not browser_hwnd:
            return [], set()
        windows = self.registry.list_windows()
        browser = next((w for w in windows if w.hwnd == browser_hwnd), None)
        if browser is None:
            return [], set()
        popups: list[Any] = []
        ignored: set[int] = set()
        for w in windows:
            if w.hwnd == browser_hwnd or w.minimized or w.z_index >= browser.z_index:
                continue
            if not w.class_name.startswith("Chrome_WidgetWin"):
                continue
            if w.pid != browser.pid:
                continue
            # Titled Chromium bubbles (e.g. Edge's "还原页面" restore prompt) are not
            # modal menus: treating them as popups made every click outside get swallowed
            # and every page drag move ignored. Only untitled menu/dropdown popups are modal.
            if w.title:
                continue
            owner = api.get_window_owner(w.hwnd)
            if not (owner == browser_hwnd or ((api.get_window_gwl_style(w.hwnd) & api.WS_POPUP) and not w.title)):
                continue
            rect = w.rect
            if int(rect.get("width", 0)) < 64 or int(rect.get("height", 0)) < 64:
                ignored.add(int(w.hwnd))
            else:
                popups.append(w)
        return popups, ignored

    def _browser_popups(self) -> list[Any]:
        return self._browser_overlays()[0]

    @staticmethod
    def _dismiss_popup(hwnd: int) -> bool:
        return api.post_message(hwnd, api.WM_CANCELMODE, 0, 0)

    def _dismiss_popup_verified(self, hwnd: int) -> bool:
        """Ask a browser popup to close and confirm it actually disappeared."""
        self._dismiss_popup(hwnd)
        deadline = time.monotonic() + 0.12
        while time.monotonic() < deadline:
            if not api.is_window(hwnd):
                return True
            time.sleep(0.02)
        return not api.is_window(hwnd)

    @staticmethod
    def _root_window(hwnd: int) -> int:
        if not hwnd or not api.is_window(hwnd):
            return 0
        root = api.get_ancestor(hwnd, api.GA_ROOT)
        return int(root or hwnd)

    # ------------------------------------------------------------------
    # Target resolution
    # ------------------------------------------------------------------
    def _top_window_at(self, x: int, y: int) -> tuple[int, int]:
        """Return (top_level_hwnd, hit_hwnd) of the topmost interactive hidden-desktop window at (x, y)."""
        _popups, ignored = self._browser_overlays()
        hit = api.window_from_point(x, y)
        if hit and api.is_window(hit):
            root = self._root_window(hit)
            if root not in ignored:
                return root, int(hit)
        # Fallback: search registry top-level windows in z-order, skipping non-interactive overlays.
        for record in self.registry.list_windows():
            if record.minimized or int(record.hwnd) in ignored:
                continue
            rect = record.rect
            if rect["left"] <= x < rect["right"] and rect["top"] <= y < rect["bottom"]:
                child = self._descend_child(record.hwnd, x, y)
                return int(record.hwnd), int(child or record.hwnd)
        return 0, 0

    def _window_containing_point(self, x: int, y: int) -> int:
        _root, hit = self._top_window_at(x, y)
        if hit and api.is_window(hit):
            return hit
        return 0

    def _descend_child(self, top_hwnd: int, x: int, y: int) -> int:
        current = top_hwnd
        for _ in range(8):
            child = api.real_child_window_from_point(current, x, y, screen_coords=True)
            if not child or child == current or not api.is_window(child):
                # ChildWindowFromPointEx can be more forgiving for some controls.
                child = api.child_window_from_point(current, x, y, screen_coords=True)
            if not child or child == current or not api.is_window(child):
                break
            current = child
        return current

    def _element_at_point(self, x: int, y: int) -> tuple[Any, dict[str, Any] | None]:
        # First use cached snapshot elements (smallest containing rect).
        best: tuple[int, dict[str, Any]] | None = None
        for entry in self.uia.elements.values():
            meta = entry.get("meta") or {}
            rect = meta.get("rect")
            if not rect:
                continue
            if rect["left"] <= x < rect["right"] and rect["top"] <= y < rect["bottom"]:
                area = rect["width"] * rect["height"]
                if best is None or area < best[0]:
                    best = (area, entry)
        if best is not None:
            return best[1]["element"], best[1]["meta"]
        element = self.uia.element_from_point(x, y)
        return element, None

    def _maybe_element(self, element_id: Any, x: int, y: int) -> tuple[Any, dict[str, Any] | None]:
        if element_id is not None:
            entry = self.uia.elements.get(str(element_id))
            if entry:
                return entry["element"], entry["meta"]
        return self._element_at_point(x, y)

    # ------------------------------------------------------------------
    # Click
    # ------------------------------------------------------------------
    def click(
        self,
        *,
        loc: Any = None,
        x: Any = None,
        y: Any = None,
        button: str = "left",
        clicks: Any = 1,
        element_id: Any = None,
        window_hint: Any = None,
        **_: Any,
    ) -> int:
        px, py = _coerce_point(loc, x, y)
        source = "cdp" if self.cdp is not None and self.cdp.contains_point(px, py) else "window"
        self._pointer_update(px, py, action="click", down=True, press=True, source=source)
        try:
            return self._click_action(
                loc=[px, py], button=button, clicks=clicks, element_id=element_id, window_hint=window_hint
            )
        finally:
            self._pointer_update(down=False)

    def _click_action(
        self,
        *,
        loc: Any = None,
        x: Any = None,
        y: Any = None,
        button: str = "left",
        clicks: Any = 1,
        element_id: Any = None,
        window_hint: Any = None,
        **_: Any,
    ) -> int:
        if button not in {"left", "right", "middle"}:
            raise ValueError("button must be 'left', 'right' or 'middle'")
        clicks = int(clicks)
        if clicks < 0:
            raise ValueError("clicks must be 0 or more")
        px, py = _coerce_point(loc, x, y)
        root, hit = self._activate_root_at(px, py)
        if root and button == "left":
            consumed = self._handle_nc_click(root, hit, px, py, clicks)
            if consumed:
                return consumed
        geo_css = self._cdp_ai_point(px, py) if self.cdp is not None else (None, 0.0, 0.0)
        if geo_css[0] is not None:
            _geo, css_x, css_y = geo_css
            self._cdp_retry(lambda: self.cdp.click_css(css_x, css_y, button=button, clicks=clicks))
            return self._cdp_browser_hwnd() or self._window_containing_point(px, py)
        cached_entry = self.uia.elements.get(str(element_id)) if element_id is not None else None
        element, meta = (cached_entry["element"], cached_entry["meta"]) if cached_entry else (None, None)
        if element is None:
            element, meta = self._element_at_point(px, py)

        hwnd_from_meta = int(meta.get("hwnd", 0)) if meta else 0
        if element is not None and clicks == 1 and button == "left":
            control_type = (meta or {}).get("control_type")
            handled = False
            if control_type in {"Button", "SplitButton", "Hyperlink", "MenuItem"}:
                handled = self.uia.try_invoke(element)
            elif control_type == "CheckBox":
                handled = self.uia.try_toggle(element) or self.uia.try_invoke(element)
            elif control_type in {"RadioButton", "ListItem", "TabItem", "TreeItem", "DataItem"}:
                handled = self.uia.try_select_item(element)
            elif control_type == "ComboBox":
                handled = self.uia.try_expand_collapse(element) or self.uia.try_invoke(element)
            if handled:
                return hwnd_from_meta or self._window_containing_point(px, py)
        elif element is not None and clicks == 0 and button == "left":
            # Hover only: try a UIA move? none standard; fall through to WM_MOUSEMOVE.
            pass

        target = self._window_containing_point(px, py)
        if not target:
            raise WMISError(
                WINDOW_NOT_FOUND,
                f"No hidden-desktop window found at screen point ({px}, {py}).",
                hint="Ensure the target application is running inside the hidden desktop and call Snapshot first.",
            )
        sx, sy = api.screen_to_client(target, px, py)
        lp = _lparam(sx, sy)
        if button == "left":
            down, up, dbl, mk = api.WM_LBUTTONDOWN, api.WM_LBUTTONUP, api.WM_LBUTTONDBLCLK, api.MK_LBUTTON
        elif button == "right":
            down, up, dbl, mk = api.WM_RBUTTONDOWN, api.WM_RBUTTONUP, api.WM_RBUTTONDBLCLK, api.MK_RBUTTON
        else:
            down, up, dbl, mk = api.WM_MBUTTONDOWN, api.WM_MBUTTONUP, api.WM_MBUTTONDBLCLK, api.MK_MBUTTON

        api.post_message(target, api.WM_MOUSEMOVE, 0, lp)
        if clicks == 0:
            return target
        for index in range(clicks):
            if index > 0 and clicks >= 2:
                api.post_message(target, dbl, mk, lp)
            else:
                api.post_message(target, down, mk, lp)
            time.sleep(0.03)
            api.post_message(target, up, 0, lp)
            time.sleep(0.05)
        return target

    # ------------------------------------------------------------------
    # Type
    # ------------------------------------------------------------------
    def type_text(
        self,
        *,
        text: str,
        loc: Any = None,
        x: Any = None,
        y: Any = None,
        element_id: Any = None,
        clear: Any = False,
        caret_position: str = "idle",
        press_enter: Any = False,
        last_focus_hwnd: Any = 0,
        window_hint: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        clear = _as_bool(clear, "clear")
        press_enter = _as_bool(press_enter, "press_enter")
        if caret_position not in {"start", "idle", "end"}:
            raise ValueError("caret_position must be 'start', 'idle' or 'end'")
        if loc is None and x is None and y is None and element_id is None:
            if last_focus_hwnd and api.is_window(int(last_focus_hwnd)):
                px = py = None
            else:
                raise ValueError("Either loc or label must be provided.")
        else:
            px, py = _coerce_point(loc, x, y)

        if px is not None and py is not None:
            src = "cdp" if self.cdp is not None and self.cdp.contains_point(px, py) else "window"
            self._pointer_update(px, py, action="type", down=False, source=src)
        elif element_id is not None:
            _entry = self.uia.elements.get(str(element_id))
            _center = ((_entry or {}).get("meta") or {}).get("center")
            if _center and len(_center) == 2:
                self._pointer_update(int(_center[0]), int(_center[1]), action="type", down=False, source="uia")
        if px is not None and py is not None and self.cdp is not None:
            _geo, css_x, css_y = self._cdp_ai_point(px, py)
            if _geo is not None:
                result = self._cdp_retry(
                    lambda: self.cdp.type_at_css(
                        css_x,
                        css_y,
                        text,
                        clear=clear,
                        caret_position=caret_position,
                        press_enter=press_enter,
                    )
                )
                result["hwnd"] = self._cdp_browser_hwnd()
                return result

        element = None
        meta = None
        if element_id is not None:
            entry = self.uia.elements.get(str(element_id))
            if entry:
                element, meta = entry["element"], entry["meta"]
        if element is None and px is not None and py is not None:
            element, meta = self._element_at_point(px, py)

        target = 0
        if px is not None and py is not None:
            target = self._window_containing_point(px, py)
        if not target and last_focus_hwnd and api.is_window(int(last_focus_hwnd)):
            target = int(last_focus_hwnd)
        if not target and meta:
            target = int(meta.get("hwnd", 0))
        if not target:
            raise WMISError(
                WINDOW_NOT_FOUND,
                "No hidden-desktop input target found for Type.",
                hint="Call Snapshot and pass loc/label of a control in the hidden desktop.",
            )

        current: str | None = None
        if element is not None:
            current = self.uia.get_value(element)
        if current is None:
            current = api.get_control_text(target, timeout_ms=500)

        base = "" if clear else (current or "")
        if caret_position == "start":
            new_text = text + base
        else:
            new_text = base + text

        method = ""
        if element is not None and self.uia.set_value(element, new_text):
            method = "uia_value"
        elif api.set_control_text(target, new_text):
            method = "wm_settext"
        else:
            # Last resort: posted character messages after clearing selection.
            if clear:
                api.send_message_timeout(target, api.EM_SETSEL, 0, -1, 500)
                api.send_message_timeout(target, 0x0303, 0, 0, 500)  # WM_CLEAR
            for ch in text:
                api.post_message(target, api.WM_CHAR, ord(ch), 1)
            method = "wm_char"
        time.sleep(0.04)

        # Read back.
        readback: str | None = None
        if element is not None:
            readback = self.uia.get_value(element)
        if readback is None:
            readback = api.get_control_text(target, timeout_ms=500)

        verified = "verified"
        note = ""
        if readback is None:
            verified = "unverifiable"
            note = "Target control did not expose a readable value; input was sent but cannot be verified."
        elif text == "":
            if clear and readback.strip() != "":
                raise WMISError(
                    INPUT_NOT_VERIFIED,
                    f"Clearing the control could not be verified (read back {readback!r}).",
                    details={"readback": readback, "hwnd": target, "method": method},
                )
        elif text not in readback:
            raise WMISError(
                INPUT_NOT_VERIFIED,
                f"Typed text could not be verified in the control (expected {text!r} in readback {readback!r}).",
                details={"readback": readback, "expected": text, "hwnd": target, "method": method},
            )

        if press_enter:
            api.post_message(target, api.WM_KEYDOWN, api.VK_RETURN, 0x001C0001)
            time.sleep(0.02)
            api.post_message(target, api.WM_KEYUP, api.VK_RETURN, 0xC01C0001)
        return {
            "verified": verified,
            "value": readback,
            "hwnd": target,
            "method": method,
            "note": note,
            "press_enter": press_enter,
        }

    # ------------------------------------------------------------------
    # Scroll
    # ------------------------------------------------------------------
    def scroll(
        self,
        *,
        loc: Any = None,
        x: Any = None,
        y: Any = None,
        type: str = "vertical",
        direction: str = "down",
        wheel_times: Any = 1,
        element_id: Any = None,
        last_focus_hwnd: Any = 0,
        window_hint: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        if type not in {"vertical", "horizontal"}:
            raise ValueError("type must be 'vertical' or 'horizontal'")
        wheel_times = int(wheel_times)
        if wheel_times <= 0:
            raise ValueError("wheel_times must be a positive integer")
        if type == "vertical" and direction not in {"up", "down"}:
            raise ValueError("direction for vertical scroll must be 'up' or 'down'")
        if type == "horizontal" and direction not in {"left", "right"}:
            raise ValueError("direction for horizontal scroll must be 'left' or 'right'")

        px = py = None
        if loc is not None or (x is not None and y is not None):
            px, py = _coerce_point(loc, x, y)

        element = None
        meta = None
        if element_id is not None:
            entry = self.uia.elements.get(str(element_id))
            if entry:
                element, meta = entry["element"], entry["meta"]
        if px is not None and py is not None:
            src = "cdp" if self.cdp is not None and self.cdp.contains_point(px, py) else "window"
            self._pointer_update(px, py, action="scroll", down=False, source=src)
        elif meta and meta.get("center"):
            _center = meta["center"]
            self._pointer_update(int(_center[0]), int(_center[1]), action="scroll", down=False, source="uia")
        if px is not None and py is not None and self.cdp is not None:
            _geo, css_x, css_y = self._cdp_ai_point(px, py)
            if _geo is not None:
                amount = max(1, wheel_times) * 120.0
                if type == "vertical":
                    delta_x, delta_y = 0.0, (amount if direction == "down" else -amount)
                else:
                    delta_x, delta_y = (amount if direction == "right" else -amount), 0.0
                self._cdp_retry(lambda: self.cdp.scroll_at_css(css_x, css_y, delta_x, delta_y))
                return {"ok": True, "method": "cdp", "hwnd": self._cdp_browser_hwnd()}

        if element is None and px is not None and py is not None:
            element, meta = self._element_at_point(px, py)

        if element is not None:
            sp = self.uia.get_scroll_pattern(element)
            if sp is not None:
                try:
                    v_scroll = bool(sp.CurrentVerticallyScrollable)
                    h_scroll = bool(sp.CurrentHorizontallyScrollable)
                    delta = max(1.0, wheel_times * 10.0)
                    if type == "vertical" and v_scroll:
                        cur = float(sp.CurrentVerticalScrollPercent)
                        new_v = max(0.0, min(100.0, cur + (delta if direction == "down" else -delta)))
                        hr = sp.SetScrollPercent(-1.0, new_v)
                        if hr == 0:
                            return {"ok": True, "method": "uia_scroll", "hwnd": int((meta or {}).get("hwnd", 0))}
                    if type == "horizontal" and h_scroll:
                        cur = float(sp.CurrentHorizontalScrollPercent)
                        new_h = max(0.0, min(100.0, cur + (delta if direction == "right" else -delta)))
                        hr = sp.SetScrollPercent(new_h, -1.0)
                        if hr == 0:
                            return {"ok": True, "method": "uia_scroll", "hwnd": int((meta or {}).get("hwnd", 0))}
                except Exception:
                    pass

        if px is not None and py is not None:
            target = self._window_containing_point(px, py)
        else:
            target = int(last_focus_hwnd) if last_focus_hwnd and api.is_window(int(last_focus_hwnd)) else 0
        if not target:
            raise WMISError(WINDOW_NOT_FOUND, "No hidden-desktop window found for Scroll.")
        if px is None or py is None:
            rect = api.get_window_rect(target)
            px = rect.left + rect.width() // 2
            py = rect.top + rect.height() // 2
            self._pointer_update(px, py, action="scroll", down=False, source="window")
        if type == "vertical":
            delta = api.WHEEL_DELTA * wheel_times * (1 if direction == "up" else -1)
            wparam = ((delta & 0xFFFF) << 16) & 0xFFFFFFFF
            msg = api.WM_MOUSEWHEEL
        else:
            delta = api.WHEEL_DELTA * wheel_times * (1 if direction == "right" else -1)
            wparam = ((delta & 0xFFFF) << 16) & 0xFFFFFFFF
            msg = api.WM_MOUSEHWHEEL
        if not api.post_message(target, msg, wparam, _lparam(px, py)):
            raise WMISError(UNSUPPORTED_INTERACTION, "PostMessage(WM_MOUSEWHEEL/WM_MOUSEHWHEEL) failed for the target window.")
        return {"ok": True, "method": "message", "hwnd": target, "delta": delta}

    # ------------------------------------------------------------------
    # Move / drag
    # ------------------------------------------------------------------
    def move(
        self,
        *,
        loc: Any = None,
        x: Any = None,
        y: Any = None,
        drag: Any = False,
        from_loc: Any = None,
        duration: Any = None,
        element_id: Any = None,
        last_focus_hwnd: Any = 0,
        window_hint: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        px, py = _coerce_point(loc, x, y)
        drag = _as_bool(drag, "drag")
        self._pointer_update(
            px,
            py,
            action="drag" if drag else "move",
            down=bool(drag),
            press=bool(drag),
            source="cdp" if self.cdp is not None and self.cdp.contains_point(px, py) else "window",
        )
        if not drag:
            if self.cdp is not None:
                _geo, css_x, css_y = self._cdp_ai_point(px, py)
                if _geo is not None:
                    self._cdp_retry(lambda: self.cdp.click_css(css_x, css_y, clicks=0))
                    return {"ok": True, "method": "cdp", "hwnd": self._cdp_browser_hwnd(), "note": "logical page pointer only; system cursor is not moved"}
            target = self._window_containing_point(px, py)
            if not target:
                raise WMISError(WINDOW_NOT_FOUND, f"No hidden-desktop window found at ({px}, {py}).")
            cx, cy = api.screen_to_client(target, px, py)
            api.post_message(target, api.WM_MOUSEMOVE, 0, _lparam(cx, cy))
            return {"ok": True, "method": "message", "hwnd": target, "note": "logical pointer only; system cursor is not moved"}

        if from_loc is not None:
            sx, sy = _coerce_point(from_loc)
        else:
            if not (last_focus_hwnd and api.is_window(int(last_focus_hwnd))):
                raise WMISError(
                    UNSUPPORTED_INTERACTION,
                    "Drag without from_loc requires a prior focus target in the hidden desktop.",
                    hint="Provide from_loc=[x, y], or click a control first.",
                )
            rect = api.get_window_rect(int(last_focus_hwnd))
            sx, sy = rect.left + rect.width() // 2, rect.top + rect.height() // 2
        root, hit = self._top_window_at(sx, sy)
        if root and api.is_window(root):
            topmost = next((w.hwnd for w in self.registry.list_windows() if not w.minimized), 0)
            if topmost and root != topmost:
                api.activate_window(root)
            ht = self._preview_hit_test(root, hit, sx, sy)
            if ht == api.HTCAPTION:
                rect = api.get_window_rect(root)
                if api.is_zoomed(root):
                    api.toggle_maximize_window(root)
                    rect = api.get_window_rect(root)
                    vx, _vy, vw, _vh = api.get_virtual_screen_metrics()
                    offset_x = int(rect.width() * min(0.9, max(0.1, (sx - vx) / max(1, vw))))
                    offset_y = min(48, max(16, rect.height() // 30))
                else:
                    offset_x = sx - rect.left
                    offset_y = sy - rect.top
                width, height = rect.width(), rect.height()
                total = 0.2 if duration is None else max(0.0, min(2.0, float(duration)))
                steps = 8
                vx, vy, vw, vh = api.get_virtual_screen_metrics()
                start_left, start_top = rect.left, rect.top
                end_left = max(vx - width + 160, min(vx + vw - 160, px - offset_x))
                end_top = max(vy, min(vy + vh - 48, py - offset_y))
                for i in range(1, steps + 1):
                    if total:
                        time.sleep(total / steps)
                    t = i / steps
                    lx = int(round(start_left + (end_left - start_left) * t))
                    ty = int(round(start_top + (end_top - start_top) * t))
                    api.set_window_rect(root, lx, ty, width, height)
                    self._pointer_update(int(round(sx + (px - sx) * t)), int(round(sy + (py - sy) * t)))
                api.set_window_rect(root, end_left, end_top, width, height)
                self._pointer_update(px, py, down=False)
                self.chrome_input_counter += 1
                return {
                    "ok": True,
                    "method": "window_drag",
                    "hwnd": root,
                    "rect": api.get_window_rect(root).to_dict(),
                    "verified": "verified",
                    "note": "window moved via SetWindowPos; system cursor is not moved",
                }
        target = self._window_containing_point(sx, sy) or self._window_containing_point(px, py)
        if not target:
            raise WMISError(WINDOW_NOT_FOUND, f"No hidden-desktop window found at ({sx}, {sy}).")
        start_cx, start_cy = api.screen_to_client(target, sx, sy)
        end_cx, end_cy = api.screen_to_client(target, px, py)
        total = 0.2 if duration is None else max(0.0, min(2.0, float(duration)))
        steps = 8
        api.post_message(target, api.WM_MOUSEMOVE, 0, _lparam(start_cx, start_cy))
        api.post_message(target, api.WM_LBUTTONDOWN, api.MK_LBUTTON, _lparam(start_cx, start_cy))
        for i in range(1, steps + 1):
            if total:
                time.sleep(total / steps)
            t = i / steps
            mx = int(round(start_cx + (end_cx - start_cx) * t))
            my = int(round(start_cy + (end_cy - start_cy) * t))
            api.post_message(target, api.WM_MOUSEMOVE, api.MK_LBUTTON, _lparam(mx, my))
            self._pointer_update(int(round(sx + (px - sx) * t)), int(round(sy + (py - sy) * t)))
        api.post_message(target, api.WM_LBUTTONUP, 0, _lparam(end_cx, end_cy))
        self._pointer_update(px, py, down=False)
        return {
            "ok": True,
            "method": "message",
            "hwnd": target,
            "verified": "unverifiable",
            "note": "drag was emulated with posted window messages; system cursor is not moved",
        }

    # ------------------------------------------------------------------
    # Shortcut
    # ------------------------------------------------------------------
    def shortcut(
        self,
        *,
        shortcut: str,
        last_focus_hwnd: Any = 0,
        window_hint: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        if not isinstance(shortcut, str) or not shortcut.strip():
            raise ValueError("shortcut must be a non-empty string")
        tokens = [tok.strip().lower() for tok in shortcut.split("+") if tok.strip()]
        if not tokens:
            raise ValueError("shortcut must be a non-empty string")
        modifiers: list[str] = []
        key: str | None = None
        for tok in tokens:
            if tok in {"ctrl", "control"}:
                modifiers.append("ctrl")
            elif tok == "alt":
                modifiers.append("alt")
            elif tok == "shift":
                modifiers.append("shift")
            elif tok in {"win", "meta", "cmd", "super"}:
                raise WMISError(
                    UNSUPPORTED_INTERACTION,
                    f"Global shell shortcut '{shortcut}' is not supported in a hidden desktop.",
                    hint="Win/Alt+Tab/Win+R style shell shortcuts require the interactive desktop.",
                )
            else:
                if key is not None:
                    raise ValueError(f"Unsupported shortcut syntax: {shortcut}")
                key = tok
        if key is None:
            raise ValueError(f"shortcut '{shortcut}' is missing a key")
        normalized = "+".join([*modifiers, key])
        if normalized in {"alt+tab", "alt+shift+tab", "alt+esc", "win", "win+r", "ctrl+shift+esc", "ctrl+alt+del"}:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                f"Global shell shortcut '{shortcut}' is not supported in a hidden desktop.",
            )
        key_vk = _vk_for(key)
        mod_vks = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10}
        target = int(last_focus_hwnd) if last_focus_hwnd and api.is_window(int(last_focus_hwnd)) else 0
        if not target:
            windows = [w for w in self.registry.list_windows() if not w.minimized]
            if windows:
                target = windows[0].hwnd
        if not target:
            raise WMISError(WINDOW_NOT_FOUND, "No hidden-desktop window found for Shortcut.")
        for mod in modifiers:
            api.post_message(target, api.WM_KEYDOWN, mod_vks[mod], 0x00000001)
        api.post_message(target, api.WM_KEYDOWN, key_vk, 0x00000001)
        time.sleep(0.02)
        api.post_message(target, api.WM_KEYUP, key_vk, 0xC0000001)
        for mod in reversed(modifiers):
            api.post_message(target, api.WM_KEYUP, mod_vks[mod], 0xC0000001)
        return {
            "ok": True,
            "pressed": shortcut,
            "hwnd": target,
            "method": "message",
            "verified": "unverifiable",
            "note": "Shortcut was posted as window messages; shortcuts that depend on system keyboard state or the interactive desktop may not apply.",
        }


    # ------------------------------------------------------------------
    # Preview (user takeover) input
    # ------------------------------------------------------------------
    def _norm_to_screen(self, nx: Any, ny: Any) -> tuple[int, int]:
        vx, vy, vw, vh = api.get_virtual_screen_metrics()
        fx = max(0.0, min(1.0, float(nx)))
        fy = max(0.0, min(1.0, float(ny)))
        return vx + int(round(fx * (vw - 1))), vy + int(round(fy * (vh - 1)))

    def _preview_cdp_geometry(self, *, force: bool = False) -> dict[str, Any]:
        """Return fresh-enough CDP page geometry for manual takeover input.

        Browser window moves/resizes invalidate the cached CDP CSS->screen mapping. Refresh
        when the window rect changed, the cache is empty, or the periodic check is due;
        ordinary drag moves only pay for a cheap rect comparison.
        """
        if self.cdp is None:
            return {}
        cached = self.cdp.cached_geometry()
        browser_hwnd = self._cdp_browser_hwnd()
        rect_key: tuple[int, int, int, int] | None = None
        if browser_hwnd and api.is_window(browser_hwnd):
            try:
                rect = api.get_window_rect(browser_hwnd)
                rect_key = (int(rect.left), int(rect.top), int(rect.width()), int(rect.height()))
            except Exception:
                rect_key = None
        now = time.monotonic()
        needs_refresh = (
            force
            or not cached
            or cached.get("width", 0) <= 0
            or cached.get("height", 0) <= 0
            or rect_key is None
            or rect_key != self._preview_cdp_rect
            or (now - self._preview_cdp_geo_checked_at) > 2.0
        )
        if not needs_refresh:
            return cached
        try:
            geo = self.cdp.refresh_metrics(timeout=1.5)
        except WMISError:
            if cached and rect_key is not None and rect_key == self._preview_cdp_rect:
                return cached
            raise
        self._preview_cdp_rect = rect_key
        self._preview_cdp_geo_checked_at = time.monotonic()
        return geo

    def _cdp_geo_at(self, x: int, y: int) -> tuple[dict[str, Any] | None, float, float]:
        if self.cdp is None:
            return None, 0.0, 0.0
        geo = self._preview_cdp_geometry()
        if not geo or not geo.get("width") or not geo.get("height"):
            return None, 0.0, 0.0
        if not (geo["origin_x"] <= x < geo["origin_x"] + geo["width"] and geo["origin_y"] <= y < geo["origin_y"] + geo["height"]):
            return None, 0.0, 0.0
        browser_hwnd = self._cdp_browser_hwnd()
        if browser_hwnd:
            root, _hit = self._top_window_at(x, y)
            if root and root != browser_hwnd:
                # A window above the browser (e.g. the browser's own menu popup) is hit at
                # this point; never bypass it by injecting the click straight into the page.
                return None, 0.0, 0.0
        dpr = float(geo.get("dpr") or 1.0)
        return geo, (x - geo["origin_x"]) / dpr, (y - geo["origin_y"]) / dpr

    def _cdp_ai_point(self, x: int, y: int) -> tuple[dict[str, Any] | None, float, float]:
        """CDP point for AI tools that respects the topmost hidden-desktop window at (x, y)."""
        if self.cdp is None:
            return None, 0.0, 0.0
        try:
            geo = self.cdp.screen_geometry(refresh=True)
        except Exception:
            return None, 0.0, 0.0
        if not geo or not geo.get("width") or not geo.get("height"):
            return None, 0.0, 0.0
        if not (geo["origin_x"] <= x < geo["origin_x"] + geo["width"] and geo["origin_y"] <= y < geo["origin_y"] + geo["height"]):
            return None, 0.0, 0.0
        browser_hwnd = self._cdp_browser_hwnd()
        if browser_hwnd:
            root, _hit = self._top_window_at(x, y)
            if root and root != browser_hwnd:
                root_is_browser = False
                try:
                    registry = self.registry
                    if registry is not None:
                        root_is_browser = any(
                            int(w.hwnd) == int(root) and str(w.class_name).startswith("Chrome_WidgetWin")
                            for w in registry.list_windows()
                        )
                except Exception:
                    root_is_browser = False
                if root_is_browser and self.cdp_follow_window is not None:
                    try:
                        if not self.cdp_follow_window():
                            return None, 0.0, 0.0
                        geo = self.cdp.screen_geometry(refresh=False)
                        browser_hwnd = self._cdp_browser_hwnd()
                    except Exception:
                        return None, 0.0, 0.0
                    if not browser_hwnd or root != browser_hwnd:
                        return None, 0.0, 0.0
                    if not (geo["origin_x"] <= x < geo["origin_x"] + geo["width"] and geo["origin_y"] <= y < geo["origin_y"] + geo["height"]):
                        return None, 0.0, 0.0
                else:
                    return None, 0.0, 0.0
        dpr = float(geo.get("dpr") or 1.0)
        return geo, (x - geo["origin_x"]) / dpr, (y - geo["origin_y"]) / dpr

    def _activate_root_at(self, x: int, y: int) -> tuple[int, int]:
        """Raise the hidden-desktop window visible at (x, y) so clicked windows come to front."""
        root, hit = self._top_window_at(x, y)
        if not root or not api.is_window(root):
            return 0, 0
        topmost = next((w.hwnd for w in self.registry.list_windows() if not w.minimized), 0)
        if topmost and root != topmost:
            api.activate_window(root)
            self._preview_focus_hwnd = root
            self.chrome_input_counter += 1
        return root, hit

    def _handle_nc_click(self, root: int, hit: int, x: int, y: int, clicks: int) -> int:
        """Handle non-client caption buttons / drag region for AI Click; returns hwnd if consumed."""
        ht = self._preview_hit_test(root, hit, x, y)
        if ht == api.HTMINBUTTON:
            api.minimize_window(root)
            self._preview_focus_hwnd = root
            self.chrome_input_counter += 1
            return root
        if ht == api.HTMAXBUTTON:
            api.toggle_maximize_window(root)
            self._preview_focus_hwnd = root
            self.chrome_input_counter += 1
            return root
        if ht == api.HTCLOSE:
            api.post_message(root, api.WM_SYSCOMMAND, api.SC_CLOSE, 0)
            self.chrome_input_counter += 1
            return root
        if ht == api.HTCAPTION:
            if clicks >= 2:
                api.toggle_maximize_window(root)
                self.chrome_input_counter += 1
            self._preview_focus_hwnd = root
            return root
        return 0

    @staticmethod
    def _modifier_names(payload: dict[str, Any]) -> set[str]:
        mods = payload.get("modifiers") or []
        if isinstance(mods, str):
            mods = [mods]
        result = set()
        for item in mods:
            low = str(item).lower()
            if low in {"ctrl", "control"}:
                result.add("ctrl")
            elif low in {"alt"}:
                result.add("alt")
            elif low in {"shift"}:
                result.add("shift")
            elif low in {"meta", "win", "super", "cmd"}:
                result.add("meta")
        return result

    @staticmethod
    def _cdp_modifier_mask(mods: set[str]) -> int:
        return (1 if "alt" in mods else 0) | (2 if "ctrl" in mods else 0) | (4 if "meta" in mods else 0) | (8 if "shift" in mods else 0)

    def preview_input(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "")
        if action == "reset":
            self.reset_preview_input()
            return {"ok": True, "method": "reset"}
        if action == "pointer":
            return self._preview_pointer(payload)
        if action == "wheel":
            return self._preview_wheel(payload)
        if action == "key":
            return self._preview_key(payload)
        if action == "text":
            return self._preview_text(payload)
        if action == "window":
            return self._preview_window(payload)
        raise ValueError(f"Unsupported preview input action: {action!r}")

    def _preview_window(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Window-management actions from the monitor window switcher (user control only)."""
        op = str(payload.get("op") or "activate").lower()
        try:
            hwnd = int(payload.get("hwnd") or 0)
        except Exception:
            hwnd = 0
        root = self._root_window(hwnd)
        if not root or not api.is_window(root):
            raise WMISError(WINDOW_NOT_FOUND, "No hidden-desktop window found for window action.")
        if op in {"activate", "restore", "switch"}:
            api.activate_window(root)
            self._preview_focus_hwnd = root
            self._last_focus_source = "window"
            self._preview_chrome_element = None
            self._preview_chrome_replace = False
            self.chrome_input_counter += 1
            return {
                "ok": True,
                "method": "window",
                "op": "activate",
                "hwnd": root,
                "title": api.get_window_text(root),
                "minimized": api.is_iconic(root),
            }
        if op == "minimize":
            api.minimize_window(root)
            self.chrome_input_counter += 1
            return {"ok": True, "method": "window", "op": "minimize", "hwnd": root}
        if op == "maximize":
            api.toggle_maximize_window(root)
            self.chrome_input_counter += 1
            return {"ok": True, "method": "window", "op": "maximize", "hwnd": root}
        raise ValueError(f"Unsupported window action: {op!r}")

    def _preview_hit_test(self, root: int, hit: int, x: int, y: int) -> int | None:
        """WM_NCHITTEST on the hit window / root, preferring non-client interactive results."""
        special = {
            api.HTCAPTION,
            api.HTMINBUTTON,
            api.HTMAXBUTTON,
            api.HTCLOSE,
            api.HTSYSMENU,
            api.HTLEFT,
            api.HTRIGHT,
            api.HTTOP,
            api.HTTOPLEFT,
            api.HTTOPRIGHT,
            api.HTBOTTOM,
            api.HTBOTTOMLEFT,
            api.HTBOTTOMRIGHT,
        }
        seen: set[int] = set()
        results: list[int] = []
        for hwnd in (hit, root):
            if not hwnd or hwnd in seen or not api.is_window(hwnd):
                continue
            seen.add(hwnd)
            ht = api.window_hit_test(hwnd, x, y, timeout_ms=120)
            if ht is not None and ht >= 0:
                results.append(ht)
                if ht in special:
                    return ht
        return results[0] if results else None

    def _preview_drag_action(self, x: int, y: int, *, finish: bool = False) -> dict[str, Any]:
        state = self._preview_window_action
        assert state is not None
        hwnd = int(state["hwnd"])
        if not api.is_window(hwnd):
            self._preview_window_action = None
            self.chrome_input_counter += 1
            return {"ok": True, "method": "window_drag", "event": "up" if finish else "move", "x": x, "y": y, "hwnd": hwnd}
        if state["mode"] == "move":
            width, height = int(state["width"]), int(state["height"])
            vx, vy, vw, vh = state["screen"]
            nx = x - int(state["offset_x"])
            ny = y - int(state["offset_y"])
            nx = max(vx - width + 160, min(vx + vw - 160, nx))
            ny = max(vy, min(vy + vh - 48, ny))
            if (nx, ny) != (state.get("last_x"), state.get("last_y")):
                api.set_window_rect(hwnd, nx, ny, width, height)
                state["last_x"], state["last_y"] = nx, ny
        elif state["mode"] == "resize":
            left, top, width, height = (int(state[k]) for k in ("left", "top", "width", "height"))
            dx = x - int(state["start_x"])
            dy = y - int(state["start_y"])
            edge = int(state["edge"])
            min_w, min_h = 320, 200
            new_left, new_top, new_right, new_bottom = left, top, left + width, top + height
            if edge in {api.HTLEFT, api.HTTOPLEFT, api.HTBOTTOMLEFT}:
                new_left = min(left + dx, new_right - min_w)
            if edge in {api.HTRIGHT, api.HTTOPRIGHT, api.HTBOTTOMRIGHT}:
                new_right = max(left + width + dx, left + min_w)
            if edge in {api.HTTOP, api.HTTOPLEFT, api.HTTOPRIGHT}:
                new_top = min(top + dy, new_bottom - min_h)
            if edge in {api.HTBOTTOM, api.HTBOTTOMLEFT, api.HTBOTTOMRIGHT}:
                new_bottom = max(top + height + dy, top + min_h)
            rect = (new_left, new_top, new_right - new_left, new_bottom - new_top)
            if rect != (state.get("last_left"), state.get("last_top"), state.get("last_w"), state.get("last_h")):
                api.set_window_rect(hwnd, *rect)
                state["last_left"], state["last_top"], state["last_w"], state["last_h"] = rect
        if finish:
            # Apply the release position too: coalesced/dropped move events must not leave
            # the window lagging behind where the pointer was released.
            self._preview_window_action = None
            self.chrome_input_counter += 1
            return {"ok": True, "method": "window_drag", "event": "up", "x": x, "y": y, "hwnd": hwnd}
        return {"ok": True, "method": "window_drag", "event": "move", "x": x, "y": y, "hwnd": hwnd}

    def _preview_chrome_pointer(
        self,
        event: str,
        x: int,
        y: int,
        root: int,
        *,
        button: str,
        clicks: int,
    ) -> dict[str, Any] | None:
        """Handle browser chrome (address bar/tabs/toolbar) via UIA when page CDP doesn't cover it."""
        if event != "down" or button != "left" or not root or self.cdp is None:
            return None
        browser_hwnd = self._cdp_browser_hwnd()
        if not browser_hwnd or root != browser_hwnd:
            return None
        try:
            element = self.uia.element_from_point(x, y)
        except Exception:
            element = None
        if element is None:
            return None
        try:
            ctype = self.uia.control_type_id(element)
            has_value = self.uia.get_value_pattern(element) is not None
        except Exception:
            return None
        # Address bar / toolbar text inputs: focus via UIA, then route text through ValuePattern.
        if has_value or ctype in {50003, 50004}:
            if self.uia.try_focus(element):
                self._preview_chrome_element = element
                self._preview_chrome_replace = True
                self._preview_pointer_mode = "uia_chrome"
                self._preview_focus_hwnd = root
                self._last_focus_source = "chrome-uia"
                self.chrome_input_counter += 1
                return {
                    "ok": True,
                    "method": "uia",
                    "op": "focus",
                    "event": "down",
                    "x": x,
                    "y": y,
                    "hwnd": root,
                }
        handled = False
        if ctype in {50000, 50005, 50029}:  # Button, Hyperlink, SplitButton
            handled = self.uia.try_invoke(element)
        elif ctype == 50002:  # CheckBox
            handled = self.uia.try_toggle(element) or self.uia.try_invoke(element)
        elif ctype in {50007, 50011, 50019, 50024, 50031}:  # List/Menu/Tab/Tree/Data item
            handled = self.uia.try_select_item(element)
        if handled:
            self._preview_chrome_element = None
            self._preview_chrome_replace = False
            self._preview_pointer_mode = "uia_chrome"
            self._preview_focus_hwnd = root
            self._last_focus_source = "chrome-uia"
            self.chrome_input_counter += 1
            return {
                "ok": True,
                "method": "uia",
                "op": "invoke",
                "event": "down",
                "x": x,
                "y": y,
                "hwnd": root,
            }
        return None

    def _preview_pointer(self, payload: dict[str, Any]) -> dict[str, Any]:
        event = str(payload.get("event") or "")
        if event not in {"down", "move", "up"}:
            raise ValueError(f"Unsupported pointer event: {event!r}")
        x, y = self._norm_to_screen(payload.get("nx", 0), payload.get("ny", 0))
        button = str(payload.get("button") or "left").lower()
        if button not in {"left", "right", "middle"}:
            button = "left"
        buttons = int(payload.get("buttons") or 0)
        clicks = max(1, int(payload.get("clicks") or 1))
        mods = self._modifier_names(payload)
        mod_mask = self._cdp_modifier_mask(mods)

        # A native browser popup (e.g. the Edge "..." menu) overlays the page. Clicks on it
        # must go to the popup window itself; a click anywhere else dismisses it first.
        # Never let a stale swallow flag, or a popup that refuses to close, block all input.
        if self._preview_swallow_pointer:
            if event == "move":
                return {"ok": True, "method": "suppressed", "event": event, "x": x, "y": y}
            if event == "up":
                self._preview_swallow_pointer = False
                return {"ok": True, "method": "suppressed", "event": event, "x": x, "y": y}
            # A new press ended the previous gesture without an up; fall through.
            self._preview_swallow_pointer = False
        popups = self._browser_popups()
        if popups:
            root, _hit = self._top_window_at(x, y)
            over_popup = any(p.hwnd == root for p in popups)
            if event == "down" and not over_popup:
                all_closed = True
                for p in popups:
                    if not self._dismiss_popup_verified(int(p.hwnd)):
                        all_closed = False
                self.chrome_input_counter += 1
                if all_closed and not self._browser_popups():
                    # Only swallow the dismissing click when the popup actually closed.
                    self._preview_swallow_pointer = True
                    return {"ok": True, "method": "popup_dismissed", "event": event, "x": x, "y": y}
                # Popup refused to close: continue handling the event normally instead of
                # leaving the whole page perpetually unresponsive.

        # Interactive window move/resize started from a caption/border hit in the preview.
        if self._preview_window_action is not None:
            if event == "move":
                return self._preview_drag_action(x, y)
            if event == "up":
                return self._preview_drag_action(x, y, finish=True)
            # A new press ends the previous gesture before starting a new one.
            self._preview_window_action = None

        # Gesture started on a UIA-invoked browser chrome control: just finish it cleanly.
        if self._preview_pointer_mode == "uia_chrome":
            if event in {"move", "up"}:
                if event == "up":
                    self._preview_pointer_mode = None
                return {"ok": True, "method": "uia", "event": event, "x": x, "y": y}
            self._preview_pointer_mode = None

        if event == "down":
            root, hit = self._top_window_at(x, y)
            if event == "down" and root and api.is_window(root):
                # Clicking any window brings it to front (matching real desktop activation),
                # and non-client parts of the caption route into manual move/resize/syscmd.
                topmost = next((w.hwnd for w in self.registry.list_windows() if not w.minimized), 0)
                if topmost and root != topmost:
                    api.activate_window(root)
                ht = self._preview_hit_test(root, hit, x, y)
                if ht in {api.HTMINBUTTON, api.HTMAXBUTTON, api.HTCLOSE}:
                    if ht == api.HTMINBUTTON:
                        api.minimize_window(root)
                        op = "minimize"
                    elif ht == api.HTMAXBUTTON:
                        api.toggle_maximize_window(root)
                        op = "maximize"
                    else:
                        api.post_message(root, api.WM_SYSCOMMAND, api.SC_CLOSE, 0)
                        op = "close"
                    self._preview_swallow_pointer = True
                    self._preview_focus_hwnd = root
                    self._last_focus_source = "window"
                    self._preview_chrome_element = None
                    self._preview_chrome_replace = False
                    self.chrome_input_counter += 1
                    return {"ok": True, "method": "window", "op": op, "event": event, "x": x, "y": y, "hwnd": root}
                if button == "left" and ht == api.HTCAPTION:
                    if clicks >= 2:
                        api.toggle_maximize_window(root)
                        self._preview_swallow_pointer = True
                        self.chrome_input_counter += 1
                        return {"ok": True, "method": "window", "op": "maximize", "event": event, "x": x, "y": y, "hwnd": root}
                    if api.is_zoomed(root):
                        api.toggle_maximize_window(root)
                    rect = api.get_window_rect(root)
                    self._preview_window_action = {
                        "mode": "move",
                        "hwnd": root,
                        "offset_x": x - rect.left,
                        "offset_y": y - rect.top,
                        "width": rect.width(),
                        "height": rect.height(),
                        "screen": api.get_virtual_screen_metrics(),
                        "last_x": rect.left,
                        "last_y": rect.top,
                    }
                    self._preview_focus_hwnd = root
                    self._last_focus_source = "window"
                    self._preview_chrome_element = None
                    self._preview_chrome_replace = False
                    self.chrome_input_counter += 1
                    return {"ok": True, "method": "window_drag", "event": event, "x": x, "y": y, "hwnd": root}
                resize_edges = {
                    api.HTLEFT,
                    api.HTRIGHT,
                    api.HTTOP,
                    api.HTBOTTOM,
                    api.HTTOPLEFT,
                    api.HTTOPRIGHT,
                    api.HTBOTTOMLEFT,
                    api.HTBOTTOMRIGHT,
                }
                if button == "left" and ht in resize_edges:
                    rect = api.get_window_rect(root)
                    self._preview_window_action = {
                        "mode": "resize",
                        "edge": int(ht),
                        "hwnd": root,
                        "start_x": x,
                        "start_y": y,
                        "left": rect.left,
                        "top": rect.top,
                        "width": rect.width(),
                        "height": rect.height(),
                        "last_left": rect.left,
                        "last_top": rect.top,
                        "last_w": rect.width(),
                        "last_h": rect.height(),
                    }
                    self._preview_focus_hwnd = root
                    self._last_focus_source = "window"
                    self._preview_chrome_element = None
                    self._preview_chrome_replace = False
                    self.chrome_input_counter += 1
                    return {"ok": True, "method": "window_resize", "event": event, "x": x, "y": y, "hwnd": root}

        # CDP page content route
        geo, css_x, css_y = self._cdp_geo_at(x, y)
        if (
            geo is None
            and event in {"move", "up"}
            and self._preview_pointer_mode == "cdp"
            and self._last_cdp_geometry
        ):
            # Keep a drag that started inside the page flowing to CDP even if the pointer
            # slips onto browser chrome or off the page: otherwise the page is left with
            # a stuck pressed button and never sees the release.
            last = self._last_cdp_geometry
            dpr = float(last.get("dpr") or 1.0)
            css_x = (x - float(last.get("origin_x") or 0)) / dpr
            css_y = (y - float(last.get("origin_y") or 0)) / dpr
            geo = last
        if geo is not None:
            self._last_cdp_geometry = geo
            cdp_button = button
            button_mask = {"left": 1, "right": 2, "middle": 4}[button]
            if event == "down":
                self._cdp_retry(
                    lambda: self.cdp.dispatch_mouse(
                        "mousePressed", css_x, css_y, button=cdp_button,
                        buttons=buttons or button_mask, click_count=clicks, modifiers=mod_mask,
                    )
                )
                self._preview_pointer_mode = "cdp"
                self._preview_pointer_button = button
                self._last_focus_source = "cdp"
                self._preview_chrome_element = None
                self._preview_chrome_replace = False
            elif event == "move":
                use_button = button if (buttons or self._preview_pointer_mode == "cdp") else "none"
                # mouse_event maps button='none' to 'none' when buttons==0; pass the tracked button otherwise.
                self._cdp_retry(
                    lambda: self.cdp.dispatch_mouse(
                        "mouseMoved", css_x, css_y, button=("left" if use_button == "none" else use_button),
                        buttons=buttons, modifiers=mod_mask,
                    )
                )
            else:
                self._cdp_retry(
                    lambda: self.cdp.dispatch_mouse(
                        "mouseReleased", css_x, css_y, button=button if button else self._preview_pointer_button,
                        buttons=buttons, click_count=clicks, modifiers=mod_mask,
                    )
                )
                if self._preview_pointer_mode == "cdp":
                    self._preview_pointer_mode = None
                self._last_focus_source = "cdp"
            return {"ok": True, "method": "cdp", "event": event, "x": x, "y": y}

        # Browser chrome (address bar / tabs / toolbar) sits outside the CDP page rect.
        if event == "down" and api.is_window(self._cdp_browser_hwnd()):
            root_at_point, _hit_at_point = self._top_window_at(x, y)
            chrome_result = self._preview_chrome_pointer(
                event, x, y, root_at_point, button=button, clicks=clicks
            )
            if chrome_result is not None:
                return chrome_result

        # Classic window message route
        if (
            event in {"move", "up"}
            and self._preview_pointer_mode == "window"
            and self._preview_pointer_target
            and api.is_window(self._preview_pointer_target)
        ):
            target = self._preview_pointer_target
        else:
            target = self._window_containing_point(x, y)
        if not target:
            raise WMISError(WINDOW_NOT_FOUND, f"No hidden-desktop window found at ({x}, {y}).")
        cx, cy = api.screen_to_client(target, x, y)
        lp = _lparam(cx, cy)
        maps = {
            "left": (api.WM_LBUTTONDOWN, api.WM_LBUTTONUP, api.WM_LBUTTONDBLCLK, api.MK_LBUTTON),
            "right": (api.WM_RBUTTONDOWN, api.WM_RBUTTONUP, api.WM_RBUTTONDBLCLK, api.MK_RBUTTON),
            "middle": (api.WM_MBUTTONDOWN, api.WM_MBUTTONUP, api.WM_MBUTTONDBLCLK, api.MK_MBUTTON),
        }
        down_msg, up_msg, dbl_msg, mk_button = maps[self._preview_pointer_button if (event != "down" and self._preview_pointer_mode == "window" and self._preview_pointer_button) else button]
        # Convert CDP-style buttons mask (1=left,2=right,4=middle) to WM_MOUSE wParam flags.
        move_wparam = 0
        if buttons & 1:
            move_wparam |= api.MK_LBUTTON
        if buttons & 2:
            move_wparam |= api.MK_RBUTTON
        if buttons & 4:
            move_wparam |= api.MK_MBUTTON
        if event == "down":
            api.post_message(target, api.WM_MOUSEMOVE, 0, lp)
            if clicks >= 2:
                api.post_message(target, dbl_msg, mk_button, lp)
            else:
                api.post_message(target, down_msg, mk_button, lp)
            time.sleep(0.02)
            self._preview_pointer_mode = "window"
            self._preview_pointer_target = target
            self._preview_pointer_button = button
            self._preview_focus_hwnd = target
            self._last_focus_source = "window"
            self._preview_chrome_element = None
            self._preview_chrome_replace = False
        elif event == "move":
            api.post_message(target, api.WM_MOUSEMOVE, move_wparam or mk_button if self._preview_pointer_mode == "window" else 0, lp)
        else:
            api.post_message(target, up_msg, 0, lp)
            self._preview_pointer_mode = None
            self._preview_pointer_target = 0
        self.chrome_input_counter += 1
        return {"ok": True, "method": "message", "event": event, "x": x, "y": y, "hwnd": target}

    def _preview_wheel(self, payload: dict[str, Any]) -> dict[str, Any]:
        x, y = self._norm_to_screen(payload.get("nx", 0), payload.get("ny", 0))
        dx = float(payload.get("dx") or 0)
        dy = float(payload.get("dy") or 0)
        if dx == 0 and dy == 0:
            return {"ok": True, "method": "noop"}
        popups = self._browser_popups()
        if popups:
            root, _hit = self._top_window_at(x, y)
            if not any(p.hwnd == root for p in popups):
                for p in popups:
                    self._dismiss_popup_verified(int(p.hwnd))
                popups = [p for p in popups if api.is_window(int(p.hwnd))]
        geo, css_x, css_y = self._cdp_geo_at(x, y)
        if geo is not None:
            self._cdp_retry(lambda: self.cdp.scroll_at_css(css_x, css_y, dx, dy))
            return {"ok": True, "method": "cdp", "x": x, "y": y}
        target = self._window_containing_point(x, y) or self._preview_focus_hwnd
        if not target:
            raise WMISError(WINDOW_NOT_FOUND, f"No hidden-desktop window found for wheel at ({x}, {y}).")
        if abs(dy) >= abs(dx):
            units = max(1, min(20, int(round(abs(dy) / 100.0))))
            delta = api.WHEEL_DELTA * units * (-1 if dy > 0 else 1)
            msg = api.WM_MOUSEWHEEL
            wparam = ((delta & 0xFFFF) << 16) & 0xFFFFFFFF
        else:
            units = max(1, min(20, int(round(abs(dx) / 100.0))))
            delta = api.WHEEL_DELTA * units * (1 if dx > 0 else -1)
            msg = api.WM_MOUSEHWHEEL
            wparam = ((delta & 0xFFFF) << 16) & 0xFFFFFFFF
        api.post_message(target, msg, wparam, _lparam(x, y))
        self.chrome_input_counter += 1
        return {"ok": True, "method": "message", "x": x, "y": y, "hwnd": target}

    @staticmethod
    def _post_window_key(target: int, event: str, vk: int, mods: set[str]) -> None:
        mod_vks = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "meta": 0x5B}
        if event == "down":
            for mod in ("ctrl", "alt", "shift", "meta"):
                if mod in mods:
                    api.post_message(target, api.WM_KEYDOWN, mod_vks[mod], 1)
            api.post_message(target, api.WM_KEYDOWN, vk, 1)
        else:
            api.post_message(target, api.WM_KEYUP, vk, 0xC0000001)
            for mod in ("meta", "shift", "alt", "ctrl"):
                if mod in mods:
                    api.post_message(target, api.WM_KEYUP, mod_vks[mod], 0xC0000001)

    def _preview_key(self, payload: dict[str, Any]) -> dict[str, Any]:
        event = str(payload.get("event") or "down")
        key_raw = str(payload.get("key") or "")
        if not key_raw:
            raise ValueError("key is required for key input")
        code = str(payload.get("code") or "")
        key_low = " " if key_raw == "Space" else key_raw.lower()
        mods = self._modifier_names(payload)
        mod_mask = self._cdp_modifier_mask(mods)
        try:
            vk = _vk_for(key_low)
        except ValueError:
            vk = _vk_for(key_raw.lower())
        popups = self._browser_popups()
        if popups:
            target = int(popups[0].hwnd)
            if api.is_window(target):
                self._post_window_key(target, event, vk, mods)
                if event == "down" and key_low in {"esc", "escape"}:
                    self._dismiss_popup(target)
                self.chrome_input_counter += 1
                return {"ok": True, "method": "message", "event": event, "key": key_raw, "hwnd": target}
        if self._last_focus_source == "chrome-uia":
            element = self._preview_chrome_element
            if element is not None and key_low in {"backspace", "delete"}:
                if event == "up":
                    return {"ok": True, "method": "uia_value", "event": event, "key": key_raw, "verified": "verified"}
                current = self.uia.get_value(element)
                if current is not None:
                    new_value = current[:-1] if key_low == "backspace" else ""
                    if not self.uia.set_value(element, new_value):
                        raise WMISError(INPUT_NOT_VERIFIED, "Could not edit the browser input via UI Automation.")
                    self._preview_chrome_replace = False
                    self.chrome_input_counter += 1
                    return {
                        "ok": True,
                        "method": "uia_value",
                        "event": event,
                        "key": key_raw,
                        "value": new_value,
                        "verified": "verified",
                    }
            target = self._preview_focus_hwnd
            if not target or not api.is_window(target):
                target = self._cdp_browser_hwnd() or self._last_focus_window() or 0
            if not target:
                raise WMISError(WINDOW_NOT_FOUND, "No hidden-desktop focus window for keyboard input.")
            self._post_window_key(target, event, vk, mods)
            self.chrome_input_counter += 1
            return {"ok": True, "method": "message", "event": event, "key": key_raw, "hwnd": target}
        if self.cdp is not None and self._last_focus_source == "cdp":
            cdp_key = " " if key_raw == "Space" else key_raw
            self._cdp_retry(
                lambda: self.cdp.dispatch_key(
                    cdp_key,
                    code,
                    vk,
                    event_type="keyDown" if event == "down" else "keyUp",
                    modifiers=mod_mask,
                )
            )
            return {"ok": True, "method": "cdp", "event": event, "key": key_raw}
        target = self._preview_focus_hwnd
        if not target or not api.is_window(target):
            target = self._last_focus_window() or 0
        if not target:
            raise WMISError(WINDOW_NOT_FOUND, "No hidden-desktop focus window for keyboard input.")
        self._post_window_key(target, event, vk, mods)
        self.chrome_input_counter += 1
        return {"ok": True, "method": "message", "event": event, "key": key_raw, "hwnd": target}

    def _last_focus_window(self) -> int:
        windows = [w for w in self.registry.list_windows() if not w.minimized]
        if not windows:
            return 0
        # Prefer a window from the same process as the last clicked control if possible.
        if self._preview_focus_hwnd and api.is_window(self._preview_focus_hwnd):
            pid = api.get_window_pid(self._preview_focus_hwnd)
            for w in windows:
                if w.pid == pid:
                    return self._preview_focus_hwnd
        return windows[0].hwnd

    def _preview_text(self, payload: dict[str, Any]) -> dict[str, Any]:
        text = str(payload.get("text") or "")
        if not text:
            return {"ok": True, "method": "noop"}
        popups = self._browser_popups()
        if popups:
            target = int(popups[0].hwnd)
            if api.is_window(target):
                for ch in text:
                    api.post_message(target, api.WM_CHAR, ord(ch), 1)
                self.chrome_input_counter += 1
                return {"ok": True, "method": "wm_char", "text": text, "verified": "unverifiable", "hwnd": target}
        if self._last_focus_source == "chrome-uia" and self._preview_chrome_element is not None:
            element = self._preview_chrome_element
            current = self.uia.get_value(element)
            if current is not None:
                base = "" if self._preview_chrome_replace else current
                new_value = base + text
                if not self.uia.set_value(element, new_value):
                    raise WMISError(INPUT_NOT_VERIFIED, "Could not set text on the browser input via UI Automation.")
                self._preview_chrome_replace = False
                after = self.uia.get_value(element)
                self.chrome_input_counter += 1
                if after is not None and text not in after:
                    raise WMISError(
                        INPUT_NOT_VERIFIED,
                        f"Browser UI text input could not be verified (readback={after!r}).",
                    )
                return {
                    "ok": True,
                    "method": "uia_value",
                    "text": text,
                    "value": after if after is not None else new_value,
                    "verified": "verified" if after is not None else "unverifiable",
                }
        if self.cdp is not None and self._last_focus_source == "cdp":
            self._cdp_retry(lambda: self.cdp.insert_text(text))
            return {"ok": True, "method": "cdp", "text": text, "verified": "verified"}
        target = self._preview_focus_hwnd
        if not target or not api.is_window(target):
            raise WMISError(
                WINDOW_NOT_FOUND,
                "No classic-window focus target for text input.",
                hint="Click a text field in the preview first.",
            )
        before = api.get_control_text(target, timeout_ms=500)
        if before is not None:
            if not api.set_control_text(target, before + text, timeout_ms=800):
                raise WMISError("INPUT_NOT_VERIFIED", f"Failed to set text on control 0x{target:X}.")
            after = api.get_control_text(target, timeout_ms=500)
            if after is None or text not in after:
                raise WMISError("INPUT_NOT_VERIFIED", f"Text input could not be verified (readback={after!r}).")
            self.chrome_input_counter += 1
            return {"ok": True, "method": "wm_settext", "text": text, "verified": "verified", "hwnd": target}
        for ch in text:
            api.post_message(target, api.WM_CHAR, ord(ch), 1)
        self.chrome_input_counter += 1
        return {"ok": True, "method": "wm_char", "text": text, "verified": "unverifiable", "hwnd": target}


_VK_NAMES: dict[str, int] = {
    "enter": api.VK_RETURN,
    "return": api.VK_RETURN,
    "esc": api.VK_ESCAPE,
    "escape": api.VK_ESCAPE,
    "tab": api.VK_TAB,
    "space": api.VK_SPACE,
    "backspace": api.VK_BACK,
    "delete": api.VK_DELETE,
    "del": api.VK_DELETE,
    "insert": api.VK_INSERT,
    "ins": api.VK_INSERT,
    "home": api.VK_HOME,
    "end": api.VK_END,
    "pageup": api.VK_PRIOR,
    "pgup": api.VK_PRIOR,
    "pagedown": api.VK_NEXT,
    "pgdn": api.VK_NEXT,
    "left": api.VK_LEFT,
    "up": api.VK_UP,
    "right": api.VK_RIGHT,
    "down": api.VK_DOWN,
    "arrowleft": api.VK_LEFT,
    "arrowup": api.VK_UP,
    "arrowright": api.VK_RIGHT,
    "arrowdown": api.VK_DOWN,
    " ": api.VK_SPACE,
}


def _vk_for(key: str) -> int:
    if key in _VK_NAMES:
        return _VK_NAMES[key]
    if len(key) == 1:
        ch = key.upper()
        return ord(ch)
    if len(key) in (2, 3) and key[0] == "f" and key[1:].isdigit():
        n = int(key[1:])
        if 1 <= n <= 12:
            return 0x70 + (n - 1)
    raise ValueError(f"Unsupported shortcut key: {key}")
