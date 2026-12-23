"""Unit tests for manual takeover routing: drag moves, popups, geometry, chrome UIA."""

from __future__ import annotations

import queue
import threading
from types import SimpleNamespace

import windows_mcp_isolated.runtime.input_router as router_mod
from windows_mcp_isolated.runtime.input_router import InputRouter


class _Registry:
    def __init__(self, windows=None) -> None:
        self.windows = list(windows or [])

    def list_windows(self):
        return list(self.windows)


class _FakeCdp:
    def __init__(self, geometry=None) -> None:
        self.geometry = dict(
            geometry
            or {"origin_x": 0, "origin_y": 100, "width": 500, "height": 400, "dpr": 1.0}
        )
        self.refresh_calls = 0
        self.mouse: list[tuple[str, dict]] = []
        self.keys: list[tuple[str, str, int, str, int]] = []
        self.texts: list[str] = []

    def cached_geometry(self):
        return dict(self.geometry)

    def refresh_metrics(self, timeout=4.0):
        self.refresh_calls += 1
        return dict(self.geometry)

    def dispatch_mouse(self, event_type, x, y, **kwargs):
        self.mouse.append((event_type, {"x": x, "y": y, **kwargs}))

    def dispatch_key(self, key, code, vk, *, event_type="keyDown", modifiers=0):
        self.keys.append((key, code, vk, event_type, modifiers))

    def insert_text(self, text):
        self.texts.append(text)


def _pointer_kwargs(monkeypatch, router: InputRouter, *, geo=None, popups=None, browser=55):
    monkeypatch.setattr(router, "_norm_to_screen", lambda nx, ny: (int(nx), int(ny)))
    monkeypatch.setattr(router, "_browser_popups", lambda: list(popups or []))
    monkeypatch.setattr(router, "_top_window_at", lambda x, y: (browser, browser))
    monkeypatch.setattr(router, "_cdp_browser_hwnd", lambda: browser)
    monkeypatch.setattr(router, "_cdp_geo_at", lambda x, y: ((geo, 0.0, 0.0) if geo else (None, 0.0, 0.0)))
    monkeypatch.setattr(router, "_preview_hit_test", lambda root, hit, x, y: 1)  # HTCLIENT


def test_preview_cdp_geometry_refreshes_when_browser_rect_changes(monkeypatch) -> None:
    cdp = _FakeCdp()
    router = InputRouter(_Registry([SimpleNamespace(hwnd=55, minimized=False)]), None)  # type: ignore[arg-type]
    router.cdp = cdp  # type: ignore[assignment]
    monkeypatch.setattr(router, "_cdp_browser_hwnd", lambda: 55)

    rect = SimpleNamespace(left=0, top=0, width=lambda: 800, height=lambda: 600)
    monkeypatch.setattr(router_mod.api, "is_window", lambda h: h == 55)
    monkeypatch.setattr(router_mod.api, "get_window_rect", lambda h: rect)

    first = router._preview_cdp_geometry()
    assert first["origin_y"] == 100
    assert cdp.refresh_calls == 1
    # Same rect within the periodic window: no repeated CDP round-trip.
    assert router._preview_cdp_geometry()["origin_y"] == 100
    assert cdp.refresh_calls == 1

    cdp.geometry = {"origin_x": 0, "origin_y": 220, "width": 700, "height": 500, "dpr": 1.0}
    rect = SimpleNamespace(left=40, top=20, width=lambda: 700, height=lambda: 500)
    refreshed = router._preview_cdp_geometry()
    assert refreshed["origin_y"] == 220
    assert cdp.refresh_calls == 2


def test_titled_browser_bubble_is_not_a_modal_popup(monkeypatch) -> None:
    browser = SimpleNamespace(
        hwnd=55, class_name="Chrome_WidgetWin_1", pid=10, minimized=False,
        z_index=5, title="about:blank - Edge", rect={"left": 0, "top": 0, "right": 2560, "bottom": 1600, "width": 2560, "height": 1600},
    )
    bubble = SimpleNamespace(
        hwnd=56, class_name="Chrome_WidgetWin_1", pid=10, minimized=False,
        z_index=1, title="还原页面", rect={"left": 2000, "top": 100, "right": 2500, "bottom": 350, "width": 500, "height": 250},
    )
    menu = SimpleNamespace(
        hwnd=57, class_name="Chrome_WidgetWin_1", pid=10, minimized=False,
        z_index=1, title="", rect={"left": 2000, "top": 100, "right": 2300, "bottom": 400, "width": 300, "height": 300},
    )
    router = InputRouter(  # type: ignore[arg-type]
        _Registry([browser]), None
    )
    router.registry.windows = [browser, bubble, menu]
    monkeypatch.setattr(router, "_cdp_browser_hwnd", lambda: 55)
    monkeypatch.setattr(router_mod.api, "get_window_owner", lambda h: 55 if h in {56, 57} else 0)
    monkeypatch.setattr(router_mod.api, "get_window_gwl_style", lambda h: router_mod.api.WS_POPUP)
    popups, _ignored = router._browser_overlays()
    assert [p.hwnd for p in popups] == [57]


def test_browser_drag_sequence_reaches_cdp_with_buttons(monkeypatch) -> None:
    cdp = _FakeCdp()
    router = InputRouter(_Registry([SimpleNamespace(hwnd=55, minimized=False)]), None)  # type: ignore[arg-type]
    router.cdp = cdp  # type: ignore[assignment]
    geo = {"origin_x": 0, "origin_y": 100, "width": 500, "height": 400, "dpr": 1.0}
    _pointer_kwargs(monkeypatch, router, geo=geo)
    monkeypatch.setattr(router_mod.api, "is_window", lambda h: h == 55)
    monkeypatch.setattr(router_mod.api, "get_window_rect", lambda h: SimpleNamespace(left=0, top=0, width=lambda: 800, height=lambda: 600))

    down = router.preview_input({"action": "pointer", "event": "down", "nx": 100, "ny": 200, "button": "left", "buttons": 1, "clicks": 1})
    move = router.preview_input({"action": "pointer", "event": "move", "nx": 160, "ny": 260, "button": "left", "buttons": 1, "clicks": 1})
    up = router.preview_input({"action": "pointer", "event": "up", "nx": 180, "ny": 280, "button": "left", "buttons": 0, "clicks": 1})
    assert down["method"] == move["method"] == up["method"] == "cdp"
    assert [item[0] for item in cdp.mouse] == ["mousePressed", "mouseMoved", "mouseReleased"]
    assert cdp.mouse[0][1]["buttons"] == 1
    assert cdp.mouse[1][1]["buttons"] == 1
    assert cdp.mouse[1][1]["button"] == "left"
    assert cdp.mouse[2][1]["buttons"] == 0
    assert router._last_focus_source == "cdp"


def test_unclosable_popup_does_not_swallow_page_pointer(monkeypatch) -> None:
    cdp = _FakeCdp()
    router = InputRouter(_Registry([SimpleNamespace(hwnd=55, minimized=False)]), None)  # type: ignore[arg-type]
    router.cdp = cdp  # type: ignore[assignment]
    geo = {"origin_x": 0, "origin_y": 100, "width": 500, "height": 400, "dpr": 1.0}
    popup = SimpleNamespace(hwnd=57)
    _pointer_kwargs(monkeypatch, router, geo=geo, popups=[popup])
    monkeypatch.setattr(router, "_dismiss_popup_verified", lambda hwnd: False)
    monkeypatch.setattr(router_mod.api, "is_window", lambda h: h == 55)

    result = router.preview_input({"action": "pointer", "event": "down", "nx": 100, "ny": 200, "button": "left", "buttons": 1, "clicks": 1})
    assert result["method"] == "cdp"
    assert router._preview_swallow_pointer is False


def test_stale_swallow_flag_is_cleared_by_next_press(monkeypatch) -> None:
    cdp = _FakeCdp()
    router = InputRouter(_Registry([SimpleNamespace(hwnd=55, minimized=False)]), None)  # type: ignore[arg-type]
    router.cdp = cdp  # type: ignore[assignment]
    geo = {"origin_x": 0, "origin_y": 100, "width": 500, "height": 400, "dpr": 1.0}
    _pointer_kwargs(monkeypatch, router, geo=geo)
    monkeypatch.setattr(router_mod.api, "is_window", lambda h: h == 55)
    router._preview_swallow_pointer = True
    result = router.preview_input({"action": "pointer", "event": "down", "nx": 100, "ny": 200, "button": "left", "buttons": 1, "clicks": 1})
    assert result["method"] == "cdp"
    assert router._preview_swallow_pointer is False


def test_browser_chrome_text_and_backspace_use_uia_value(monkeypatch) -> None:
    class _Element:
        pass

    class _Uia:
        def __init__(self) -> None:
            self.value = "about:blank"
            self.focused = 0

        def element_from_point(self, x, y):
            return _Element()

        def control_type_id(self, element):
            return 50004  # Edit

        def get_value_pattern(self, element):
            return object()

        def try_focus(self, element):
            self.focused += 1
            return True

        def get_value(self, element):
            return self.value

        def set_value(self, element, text):
            self.value = text
            return True

    uia = _Uia()
    cdp = _FakeCdp()
    router = InputRouter(_Registry([SimpleNamespace(hwnd=55, minimized=False)]), uia)  # type: ignore[arg-type]
    router.cdp = cdp  # type: ignore[assignment]
    _pointer_kwargs(monkeypatch, router, geo=None, browser=55)
    monkeypatch.setattr(router_mod.api, "is_window", lambda h: h == 55)
    monkeypatch.setattr(router_mod.api, "activate_window", lambda h: True)
    monkeypatch.setattr(router_mod.api, "post_message", lambda *a: True)

    clicked = router.preview_input({"action": "pointer", "event": "down", "nx": 100, "ny": 50, "button": "left", "buttons": 1, "clicks": 1})
    assert clicked["method"] == "uia" and clicked["op"] == "focus"
    assert uia.focused == 1 and router._last_focus_source == "chrome-uia"
    up = router.preview_input({"action": "pointer", "event": "up", "nx": 100, "ny": 50, "button": "left", "buttons": 0, "clicks": 1})
    assert up["method"] == "uia"

    typed = router.preview_input({"action": "text", "text": "abc"})
    assert typed["method"] == "uia_value" and typed["verified"] == "verified"
    assert uia.value == "abc"  # first input replaces the selected address-bar text
    typed2 = router.preview_input({"action": "text", "text": "d"})
    assert typed2["value"] == "abcd"
    back = router.preview_input({"action": "key", "event": "down", "key": "Backspace"})
    assert back["method"] == "uia_value" and back["value"] == "abc"
    up_key = router.preview_input({"action": "key", "event": "up", "key": "Backspace"})
    assert up_key["event"] == "up"


def test_reset_preview_input_clears_gesture_state() -> None:
    router = InputRouter(None, None)  # type: ignore[arg-type]
    router._preview_swallow_pointer = True
    router._preview_pointer_mode = "window"
    router._preview_focus_hwnd = 123
    router._last_focus_source = "chrome-uia"
    router._preview_chrome_element = object()
    result = router.preview_input({"action": "reset"})
    assert result["method"] == "reset"
    assert router._preview_swallow_pointer is False
    assert router._preview_pointer_mode is None
    assert router._preview_focus_hwnd == 0
    assert router._last_focus_source == "window"
    assert router._preview_chrome_element is None


def test_preview_server_keeps_drag_moves_but_coalesces_hover_moves() -> None:
    from windows_mcp_isolated.preview.server import PreviewServer

    class _Session:
        def __init__(self) -> None:
            self.payloads: list[dict] = []
            self.done = threading.Event()

        def preview_input(self, payload):
            self.payloads.append(dict(payload))
            return {"ok": True}

    session = _Session()
    server = PreviewServer.__new__(PreviewServer)
    server._stop_event = threading.Event()
    server._input_queue = queue.Queue()
    server._loop = None
    server.session = session  # type: ignore[assignment]
    # down, three drag moves (buttons=1) + one hover move (buttons=0) queued together, then up.
    items = [
        {"action": "pointer", "event": "down", "buttons": 1, "nx": 0.1, "ny": 0.1},
        {"action": "pointer", "event": "move", "buttons": 1, "nx": 0.2, "ny": 0.2},
        {"action": "pointer", "event": "move", "buttons": 1, "nx": 0.3, "ny": 0.3},
        {"action": "pointer", "event": "move", "buttons": 1, "nx": 0.4, "ny": 0.4},
        {"action": "pointer", "event": "move", "buttons": 0, "nx": 0.5, "ny": 0.5},
        {"action": "pointer", "event": "up", "buttons": 0, "nx": 0.4, "ny": 0.4},
    ]
    for item in items:
        server._input_queue.put(("v", None, item))
    server._input_queue.put(None)
    server._input_loop()
    drag_moves = [p for p in session.payloads if p["action"] == "pointer" and p["event"] == "move" and p.get("buttons") == 1]
    assert len(drag_moves) == 3
    events = [(p["event"], p.get("buttons")) for p in session.payloads]
    # The queued hover move may be coalesced, but down/drag moves/up stay ordered.
    assert events[0] == ("down", 1) and events[-1] == ("up", 0)
    assert [e for e in events if e == ("move", 1)] == [("move", 1)] * 3
