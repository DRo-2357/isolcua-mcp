"""Unit tests for CDP timeout recovery used by browser preview input."""

from __future__ import annotations

from windows_mcp_isolated.errors import CDP_UNAVAILABLE, WINDOW_NOT_FOUND, WMISError
from windows_mcp_isolated.runtime.input_router import InputRouter


class _BadCdp:
    def action(self) -> str:
        raise WMISError(CDP_UNAVAILABLE, "CDP command timed out (Input.dispatchMouseEvent).")


class _GoodCdp:
    def action(self) -> str:
        return "ok"


def test_cdp_retry_reconnects_and_retries_once() -> None:
    router = InputRouter(None, None)  # type: ignore[arg-type]
    router.cdp = _BadCdp()
    reconnects = []

    def _reconnect() -> bool:
        reconnects.append(True)
        router.cdp = _GoodCdp()
        return True

    router.cdp_reconnect = _reconnect
    result = router._cdp_retry(lambda: router.cdp.action())
    assert result == "ok"
    assert reconnects == [True]
    # The closed/bad target has been replaced by the reconnected session.
    assert isinstance(router.cdp, _GoodCdp)


def test_cdp_retry_keeps_original_error_when_reconnect_fails() -> None:
    router = InputRouter(None, None)  # type: ignore[arg-type]
    router.cdp = _BadCdp()
    router.cdp_reconnect = lambda: False
    try:
        router._cdp_retry(lambda: router.cdp.action())
        raise AssertionError("expected CDP error")
    except WMISError as exc:
        assert exc.code == CDP_UNAVAILABLE


def test_cdp_retry_does_not_reconnect_on_non_cdp_errors() -> None:
    router = InputRouter(None, None)  # type: ignore[arg-type]
    called = []
    router.cdp_reconnect = lambda: called.append(True) or True

    def _fail() -> None:
        raise WMISError(WINDOW_NOT_FOUND, "no window")

    try:
        router._cdp_retry(_fail)
        raise AssertionError("expected window error")
    except WMISError as exc:
        assert exc.code == WINDOW_NOT_FOUND
    assert called == []


def test_browser_tab_title_matching_for_active_target_follow() -> None:
    from windows_mcp_isolated.runtime.worker import WorkerRuntime

    match = WorkerRuntime._titles_match
    assert match("上海海事大学 - 内存使用量 - 157 MB", "上海海事大学")
    assert match("Very long page title that gets trun…", "Very long page title that gets truncated")
    assert match("百度一下，你就知道 - 个人 - Microsoft Edge", "百度一下，你就知道")
    assert not match("上海海事大学", "百度一下，你就知道")
    assert not match("", "上海海事大学")


def test_preview_window_action_restores_and_minimizes(monkeypatch) -> None:
    import windows_mcp_isolated.runtime.input_router as router_mod

    class _Registry:
        def list_windows(self):
            return []

    router = InputRouter(_Registry(), None)  # type: ignore[arg-type]
    monkeypatch.setattr(router, "_root_window", lambda hwnd: 123 if hwnd == 123 else 0)
    monkeypatch.setattr(router_mod.api, "is_window", lambda hwnd: hwnd == 123)
    monkeypatch.setattr(router_mod.api, "get_window_text", lambda hwnd: "Demo")
    monkeypatch.setattr(router_mod.api, "is_iconic", lambda hwnd: False)
    called = []
    monkeypatch.setattr(router_mod.api, "activate_window", lambda hwnd: called.append(("activate", hwnd)) or True)
    monkeypatch.setattr(router_mod.api, "minimize_window", lambda hwnd: called.append(("minimize", hwnd)) or True)

    result = router.preview_input({"action": "window", "op": "activate", "hwnd": 123})
    assert result["ok"] is True and result["hwnd"] == 123 and result["title"] == "Demo"
    result = router.preview_input({"action": "window", "op": "minimize", "hwnd": 123})
    assert result["op"] == "minimize"
    assert called == [("activate", 123), ("minimize", 123)]


def test_preview_pointer_drags_window_from_caption(monkeypatch) -> None:
    from types import SimpleNamespace

    import windows_mcp_isolated.runtime.input_router as router_mod

    hwnd = 200
    rect = SimpleNamespace(
        left=100,
        top=50,
        right=900,
        bottom=650,
        width=lambda: 800,
        height=lambda: 600,
    )

    class _Registry:
        def list_windows(self):
            return [SimpleNamespace(hwnd=hwnd, minimized=False)]

    router = InputRouter(_Registry(), None)  # type: ignore[arg-type]
    monkeypatch.setattr(router, "_norm_to_screen", lambda nx, ny: (int(nx), int(ny)))
    monkeypatch.setattr(router, "_browser_popups", lambda: [])
    monkeypatch.setattr(router, "_top_window_at", lambda x, y: (hwnd, hwnd))
    monkeypatch.setattr(router, "_preview_hit_test", lambda root, hit, x, y: router_mod.api.HTCAPTION)
    monkeypatch.setattr(router, "_cdp_geo_at", lambda x, y: (None, 0.0, 0.0))
    monkeypatch.setattr(router_mod.api, "is_window", lambda h: h == hwnd)
    monkeypatch.setattr(router_mod.api, "is_zoomed", lambda h: False)
    monkeypatch.setattr(router_mod.api, "get_window_rect", lambda h: rect)
    monkeypatch.setattr(router_mod.api, "get_virtual_screen_metrics", lambda: (0, 0, 2560, 1600))
    moved = []
    monkeypatch.setattr(
        router_mod.api,
        "set_window_rect",
        lambda h, x, y, w, hh: moved.append((h, x, y, w, hh)) or True,
    )

    down = router.preview_input({"action": "pointer", "event": "down", "nx": 300, "ny": 70, "button": "left", "buttons": 1})
    assert down["method"] == "window_drag"
    assert router._preview_window_action is not None
    move = router.preview_input({"action": "pointer", "event": "move", "nx": 350, "ny": 100, "buttons": 1})
    assert move["method"] == "window_drag"
    assert moved == [(hwnd, 150, 80, 800, 600)]
    # Release with no prior move event must still apply the release position.
    up = router.preview_input({"action": "pointer", "event": "up", "nx": 400, "ny": 120, "buttons": 0})
    assert up["event"] == "up"
    assert moved == [(hwnd, 150, 80, 800, 600), (hwnd, 200, 100, 800, 600)]
    assert router._preview_window_action is None


def test_ai_move_drag_moves_window_from_caption(monkeypatch) -> None:
    from types import SimpleNamespace

    import windows_mcp_isolated.runtime.input_router as router_mod

    hwnd = 300
    rect = SimpleNamespace(
        left=100, top=50, right=900, bottom=650,
        width=lambda: 800, height=lambda: 600,
        to_dict=lambda: {"left": 100, "top": 50, "width": 800, "height": 600},
    )

    class _Registry:
        def list_windows(self):
            return [SimpleNamespace(hwnd=hwnd, minimized=False)]

    router = InputRouter(_Registry(), None)  # type: ignore[arg-type]
    monkeypatch.setattr(router, "_top_window_at", lambda x, y: (hwnd, hwnd))
    monkeypatch.setattr(router, "_preview_hit_test", lambda root, hit, x, y: router_mod.api.HTCAPTION)
    monkeypatch.setattr(router_mod.api, "is_window", lambda h: h == hwnd)
    monkeypatch.setattr(router_mod.api, "is_zoomed", lambda h: False)
    monkeypatch.setattr(router_mod.api, "get_window_rect", lambda h: rect)
    monkeypatch.setattr(router_mod.api, "get_virtual_screen_metrics", lambda: (0, 0, 2560, 1600))
    moved = []
    monkeypatch.setattr(
        router_mod.api,
        "set_window_rect",
        lambda h, x, y, w, hh: moved.append((h, x, y, w, hh)) or True,
    )
    posted = []
    monkeypatch.setattr(router_mod.api, "post_message", lambda *a: posted.append(a) or True)

    result = router.move(loc=[400, 120], drag=True, from_loc=[300, 70], duration=0)
    assert result["method"] == "window_drag"
    assert moved[-1] == (hwnd, 200, 100, 800, 600)
    assert posted == []


def test_ai_click_caption_buttons_and_background_activation(monkeypatch) -> None:
    from types import SimpleNamespace

    import windows_mcp_isolated.runtime.input_router as router_mod

    hwnd = 400
    other = 500

    class _Registry:
        def list_windows(self):
            return [SimpleNamespace(hwnd=other, minimized=False), SimpleNamespace(hwnd=hwnd, minimized=False)]

    router = InputRouter(_Registry(), None)  # type: ignore[arg-type]
    monkeypatch.setattr(router, "_top_window_at", lambda x, y: (hwnd, hwnd))
    monkeypatch.setattr(router_mod.api, "is_window", lambda h: h in {hwnd, other})
    activated = []
    monkeypatch.setattr(router_mod.api, "activate_window", lambda h: activated.append(h) or True)
    root, hit = router._activate_root_at(200, 60)
    assert (root, hit) == (hwnd, hwnd)
    assert activated == [hwnd]

    calls = []
    monkeypatch.setattr(router_mod.api, "minimize_window", lambda h: calls.append(("minimize", h)) or True)
    monkeypatch.setattr(router_mod.api, "toggle_maximize_window", lambda h: calls.append(("maximize", h)) or True)
    monkeypatch.setattr(router_mod.api, "post_message", lambda h, msg, wp=0, lp=0: calls.append(("post", h, msg)) or True)
    monkeypatch.setattr(router, "_preview_hit_test", lambda root, hit, x, y: router_mod.api.HTMINBUTTON)
    assert router._handle_nc_click(hwnd, hit, 1500, 60, 1) == hwnd
    monkeypatch.setattr(router, "_preview_hit_test", lambda root, hit, x, y: router_mod.api.HTMAXBUTTON)
    assert router._handle_nc_click(hwnd, hit, 1500, 60, 2) == hwnd
    monkeypatch.setattr(router, "_preview_hit_test", lambda root, hit, x, y: router_mod.api.HTCLOSE)
    assert router._handle_nc_click(hwnd, hit, 1500, 60, 1) == hwnd
    assert ("minimize", hwnd) in calls
    assert ("maximize", hwnd) in calls
    assert ("post", hwnd, router_mod.api.WM_SYSCOMMAND) in calls


def test_ai_cdp_point_never_clicks_through_overlapping_window(monkeypatch) -> None:
    router = InputRouter(None, None)  # type: ignore[arg-type]

    class _Cdp:
        def screen_geometry(self, refresh=True):
            return {"origin_x": 10, "origin_y": 20, "width": 500, "height": 400, "dpr": 1.5}

    router.cdp = _Cdp()  # type: ignore[assignment]
    monkeypatch.setattr(router, "_cdp_browser_hwnd", lambda: 55)
    monkeypatch.setattr(router, "_top_window_at", lambda x, y: (66, 66))
    assert router._cdp_ai_point(100, 100)[0] is None
    monkeypatch.setattr(router, "_top_window_at", lambda x, y: (55, 55))
    geo, css_x, css_y = router._cdp_ai_point(100, 100)
    assert geo is not None and css_x == 60.0 and css_y == 53.333333333333336


def test_ai_cdp_point_follows_topmost_browser_window(monkeypatch) -> None:
    from types import SimpleNamespace

    class _Registry:
        windows: list = []

        def list_windows(self):
            return list(self.windows)

    class _Cdp:
        def screen_geometry(self, refresh=True):
            return {"origin_x": 10, "origin_y": 20, "width": 500, "height": 400, "dpr": 1.0}

    router = InputRouter(_Registry(), None)  # type: ignore[arg-type]
    router.cdp = _Cdp()  # type: ignore[assignment]
    current = {"browser": 55}
    followed = []
    monkeypatch.setattr(router, "_cdp_browser_hwnd", lambda: current["browser"])
    monkeypatch.setattr(router, "_top_window_at", lambda x, y: (66, 66))

    # Non-browser topmost window: never click into an underlying CDP page.
    router.registry.windows = [SimpleNamespace(hwnd=55, class_name="Chrome_WidgetWin_1", minimized=False)]
    router.cdp_follow_window = lambda: followed.append(True) or True
    assert router._cdp_ai_point(100, 100)[0] is None
    assert followed == []

    # Another browser window is topmost: follow the active window's CDP target first.
    router.registry.windows = [
        SimpleNamespace(hwnd=66, class_name="Chrome_WidgetWin_1", minimized=False),
        SimpleNamespace(hwnd=55, class_name="Chrome_WidgetWin_1", minimized=False),
    ]

    def _follow_browser() -> bool:
        followed.append(True)
        current["browser"] = 66
        return True

    router.cdp_follow_window = _follow_browser
    geo, css_x, css_y = router._cdp_ai_point(100, 100)
    assert followed == [True]
    assert geo is not None and css_x == 90.0 and css_y == 80.0


def test_active_browser_window_prefers_topmost_z_order(monkeypatch) -> None:
    from types import SimpleNamespace

    import windows_mcp_isolated.runtime.worker as worker_mod

    top = SimpleNamespace(hwnd=1, class_name="Chrome_WidgetWin_1", minimized=False, title="Bing",
                          rect={"left": 0, "top": 0, "right": 100, "bottom": 100, "width": 100, "height": 100})
    behind = SimpleNamespace(hwnd=2, class_name="Chrome_WidgetWin_1", minimized=False, title="SHMTU",
                             rect={"left": 0, "top": 0, "right": 200, "bottom": 200, "width": 200, "height": 200})
    runtime = worker_mod.WorkerRuntime.__new__(worker_mod.WorkerRuntime)
    runtime.registry = SimpleNamespace(list_windows=lambda: [top, behind])
    monkeypatch.setattr(worker_mod.api, "get_window_owner", lambda hwnd: 0)
    assert runtime._browser_window().hwnd == 1
    geo = {"origin_x": 0, "origin_y": 0, "width": 200, "height": 200}
    assert runtime._browser_window(geo).hwnd == 2
