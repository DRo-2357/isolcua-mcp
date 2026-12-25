"""Unit tests for shared-window capture strategy (direct top-level PrintWindow)."""

from __future__ import annotations

import time

import numpy as np
import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller import shared_desktop
from windows_mcp_isolated.controller.shared_desktop import SharedDesktopManager, SharedSession


class _Rect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left, self.top, self.right, self.bottom = left, top, right, bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top

    def to_dict(self) -> dict[str, int]:
        return {
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
            "width": self.width(),
            "height": self.height(),
        }


def _make_manager(
    monkeypatch: pytest.MonkeyPatch,
    colors: list[tuple[int, int, int]],
    *,
    vdd_mode: str = "off",
    runtime_dir=None,
) -> tuple[SharedDesktopManager, list[tuple[int, int, int]]]:
    calls: list[tuple[int, int, int]] = []
    monkeypatch.setattr(shared_desktop, "_window_occluded", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(shared_desktop.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: _Rect(10, 20, 130, 100))
    monkeypatch.setattr(shared_desktop.api, "get_window_text", lambda hwnd: "Shared Test")
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    monkeypatch.setattr(shared_desktop.api, "get_foreground_window", lambda: 0)

    def fake_capture(hwnd: int, w: int, h: int) -> bytes:
        calls.append((int(hwnd), int(w), int(h)))
        idx = min(len(calls) - 1, len(colors) - 1)
        arr = np.zeros((h, w, 4), dtype=np.uint8)
        arr[:, :, :3] = colors[idx]
        return arr.tobytes()

    monkeypatch.setattr(shared_desktop.api, "capture_window_bitmap", fake_capture)
    monkeypatch.setattr(shared_desktop.api, "enum_child_windows", lambda hwnd: [9999])
    kwargs = {"vdd_mode": vdd_mode}
    if runtime_dir is not None:
        kwargs["runtime_dir"] = runtime_dir
    manager = SharedDesktopManager(Settings(**kwargs))
    return manager, calls


def _session(share_id: str = "s1") -> SharedSession:
    return SharedSession(
        share_id=share_id,
        window_id="win-1",
        hwnd=555,
        pid=4242,
        exe="msedge.exe",
        class_name="Chrome_WidgetWin_1",
        title="Edge",
        scope="interact",
    )


def test_capture_uses_only_the_top_level_printwindow(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, calls = _make_manager(monkeypatch, [(10, 20, 30)])
    session = _session()
    result = manager._capture(session)
    assert calls == [(555, 120, 80)]
    meta = result["meta"]
    assert meta["source"] == "shared"
    assert meta["route"] == "shared-desktop"
    assert meta["route_name"] == "共享桌面 (Route 2)"
    assert meta["capture_backend"] == "printwindow"
    assert meta["limitations"] and any("occluded" in item for item in meta["limitations"])
    assert meta["fallback_reason"] == ""
    assert meta["width"] == 120 and meta["height"] == 80
    assert meta["occluded"] is True
    # No Chromium/anti-occlusion content-health fields remain in capture metadata.
    for key in (
        "content_source",
        "content_stale_risk",
        "content_hint",
        "is_chromium",
        "anti_occlusion",
    ):
        assert key not in meta
    assert result["data"][:8] == b"\x89PNG\r\n\x1a\n"


def test_preview_captures_fresh_top_level_frames_without_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, calls = _make_manager(monkeypatch, [(0, 0, 255), (0, 255, 0)])
    session = _session()
    manager._sessions[session.share_id] = session

    first = manager.preview_raw("s1", max_width=60, max_height=60)
    assert calls == [(555, 120, 80)]
    assert first["meta"]["preview_width"] == 60 and first["meta"]["preview_height"] == 40
    assert first["meta"]["occluded"] is True
    for key in ("content_source", "content_stale_risk", "content_hint", "is_chromium", "anti_occlusion"):
        assert key not in first["meta"]
    assert tuple(int(v) for v in first["bgr"][0, 0]) == (0, 0, 255)

    second = manager.preview_raw("s1", max_width=60, max_height=60)
    # Every preview frame re-captures the top-level window; there is no 0.5s base cache.
    assert calls == [(555, 120, 80), (555, 120, 80)]
    assert tuple(int(v) for v in second["bgr"][0, 0]) == (0, 255, 0)


def test_preview_jpeg_scales_into_fit_box(monkeypatch: pytest.MonkeyPatch) -> None:
    manager, calls = _make_manager(monkeypatch, [(40, 80, 120)])
    session = _session()
    manager._sessions[session.share_id] = session
    frame = manager.preview_jpeg("s1", max_width=1920, max_height=1080, quality=70)
    assert calls == [(555, 120, 80)]
    assert frame["data"][:2] == b"\xff\xd8"
    # The 120x80 source is smaller than the 1920x1080 box: never upscaled.
    assert frame["meta"]["preview_width"] == 120 and frame["meta"]["preview_height"] == 80


def test_shared_session_public_has_no_chromium_health_fields() -> None:
    public = _session().public()
    for key in ("is_chromium", "anti_occlusion", "content_source", "content_stale_risk"):
        assert key not in public

def test_minimized_cloaked_browser_uses_normal_rect_for_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = SharedDesktopManager(Settings())
    monkeypatch.setattr(shared_desktop.api, "enum_windows", lambda: [777])
    monkeypatch.setattr(shared_desktop.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_cloaked", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(shared_desktop.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(shared_desktop.api, "is_iconic", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: _Rect(-32000, -32000, -31763, -31961))
    monkeypatch.setattr(shared_desktop.api, "get_window_normal_rect", lambda hwnd: _Rect(100, 50, 1100, 750))
    monkeypatch.setattr(shared_desktop.api, "get_window_text", lambda hwnd: "Edge")
    monkeypatch.setattr(shared_desktop.api, "get_process_path", lambda pid: "C:\\Program Files\\Microsoft\\Edge\\msedge.exe")
    monkeypatch.setattr(shared_desktop.api, "kernel32", shared_desktop.api.kernel32)
    monkeypatch.setattr(shared_desktop.api.kernel32, "GetCurrentProcessId", lambda: 9999)
    candidates = manager.list_candidates()
    edge = next(c for c in candidates if c["window_id"] == "win-309")
    assert edge["minimized"] is True
    assert edge["cloaked"] is True
    assert edge["rect"]["width"] == 1000 and edge["rect"]["height"] == 700


def _setup_vdd_manager(tmp_path, monkeypatch: pytest.MonkeyPatch, *, wgc_ok: bool):
    display = {
        "device": "\\\\.\\DISPLAY2",
        "rect": {"left": 1920, "top": 0, "right": 3840, "bottom": 1080, "width": 1920, "height": 1080},
        "work_rect": {"left": 1920, "top": 0, "right": 3840, "bottom": 1080, "width": 1920, "height": 1080},
        "primary": False,
        "dpi": 96,
        "safe": True,
        "is_virtual": True,
    }
    moved = {"value": False}
    restored_calls = {"count": 0}
    saved_state = {"hwnd": 555, "pid": 4242, "monitor_device": "\\\\.\\DISPLAY1", "placement": {"showCmd": 1}, "rect": {"left": 10, "top": 20, "right": 130, "bottom": 100, "width": 120, "height": 80}}

    monkeypatch.setattr(shared_desktop, "_window_occluded", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop, "_same_pid_top_windows", lambda pid: set())
    monkeypatch.setattr(shared_desktop, "probe_virtual_display", lambda settings=None: {"available": True, "selected": display, "candidates": [display], "monitors": [], "reason": ""})
    monkeypatch.setattr(shared_desktop, "monitor_index_for_display", lambda disp: 2)
    monkeypatch.setattr(shared_desktop, "save_window_state", lambda hwnd: saved_state)

    def fake_move(hwnd, disp, **kw):
        moved["value"] = True
        return {"ok": True, "saved": saved_state, "target_placement": {}, "result_rect": {}}

    def fake_restore(hwnd, saved, **kw):
        restored_calls["count"] += 1
        moved["value"] = False
        return {"restored": True, "reason": "", "result_rect": saved_state["rect"]}

    monkeypatch.setattr(shared_desktop, "move_window_to_display", fake_move)
    monkeypatch.setattr(shared_desktop, "restore_window", fake_restore)

    import windows_mcp_isolated.runtime.wgc_capture as wgc_mod

    class _Frame:
        width = 1920
        height = 1080
        bgr = np.zeros((1080, 1920, 3), dtype=np.uint8)

        def __init__(self) -> None:
            self.timestamp = time.time()

    if wgc_ok:
        class _FakeWgc:
            def __init__(self, *a, **k):
                self.closed = False
                self.error = None

            def wait_for_frame(self, timeout):
                return True

            def latest_frame(self, max_age_s=None):
                return _Frame()

            def close(self):
                self.closed = True
    else:
        class _FakeWgc:
            def __init__(self, *a, **k):
                raise RuntimeError("no wgc in unit test")

    class _FakeMonitorWgc:
        def __init__(self, monitor_index, *a, **k):
            self.monitor_index = monitor_index
            if not wgc_ok:
                raise RuntimeError("no monitor wgc in unit test")
            self.closed = False
            self.error = None

        def wait_for_frame(self, timeout):
            return True

        def latest_frame(self, max_age_s=None):
            return _Frame()

        def close(self):
            self.closed = True

    monkeypatch.setattr(wgc_mod, "WgcSession", _FakeWgc)
    monkeypatch.setattr(wgc_mod, "WgcMonitorSession", _FakeMonitorWgc)
    monkeypatch.setattr(shared_desktop.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(shared_desktop.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(shared_desktop.api, "get_window_text", lambda hwnd: "Shared Test")
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: _Rect(1920, 0, 3840, 1080) if moved["value"] else _Rect(10, 20, 130, 100))
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 0)
    monkeypatch.setattr(shared_desktop.api, "get_foreground_window", lambda: 0)
    monkeypatch.setattr(shared_desktop.api, "enum_windows", lambda: [555])
    monkeypatch.setattr(shared_desktop, "snapshot_topology", lambda settings=None: [])

    settings = Settings(vdd_mode="prefer", runtime_dir=tmp_path, shared_consent_countdown_seconds=5.0)
    manager = SharedDesktopManager(settings)
    manager._candidates = {"win-22b": {"window_id": "win-22b", "hwnd": 555, "pid": 4242, "exe": "msedge.exe", "title": "Shared Test", "class_name": "Chrome_WidgetWin_1", "rect": {"left": 10, "top": 20, "right": 130, "bottom": 100, "width": 120, "height": 80}, "minimized": False, "cloaked": False}}
    return manager, moved, restored_calls


def _approve_and_wait(manager: SharedDesktopManager, request_id: int) -> dict:
    ack = manager.approve_share(request_id)
    assert ack["status"] == "approving"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        status = manager.status_snapshot()
        approval = status.get("approval") or {}
        if approval.get("request_id") == int(request_id) and approval.get("state") in {"approved", "failed"}:
            assert approval["state"] == "approved", approval
            session = approval.get("session") or next(
                (s for s in status.get("sessions") or [] if s.get("share_id") == approval.get("share_id")),
                None,
            )
            return {"status": "approved", "session": session, "joined_share_id": (session or {}).get("share_id")}
        time.sleep(0.02)
    raise AssertionError("approval did not finish")


def test_vdd_prefer_routes_to_virtual_desktop_when_wgc_works(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    manager, moved, restored_calls = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    requested = manager.request_share("win-22b", "vdd test", "observe", "auto")
    assert requested["status"] == "pending_user_approval"
    assert requested["request"]["placement"] == "virtual"
    assert requested["request"]["route"] == "shared-vdd"
    assert requested["request"]["will_move_window"] is True
    assert any("MttVDD" in item for item in requested["request"]["limitations"])
    approved = _approve_and_wait(manager, requested["request"]["id"])
    assert approved["status"] == "approved"
    session = approved["session"]
    assert session["placement"] == "virtual"
    assert session["share_mode"] == "virtual-display"
    assert session["capture_backend"] == "wgc-monitor"
    assert session["route"] == "shared-vdd"
    assert session["route_name"] == "虚拟桌面 (Route 3, VDD 整屏共享)"
    assert session["fallback_reason"] == ""
    assert session["allowed_pids"] == [4242]
    assert session["moved_windows"] and session["moved_windows"][0]["hwnd"] == 555
    assert session["rect"]["left"] == 1920
    assert moved["value"] is True
    assert restored_calls["count"] == 0
    journal_path = tmp_path / "vdd-journal.json"
    assert journal_path.exists()
    entries = json.loads(journal_path.read_text(encoding="utf-8"))
    assert entries and entries[0]["share_id"] == session["share_id"] and entries[0]["phase"] == "placed"
    assert entries[0]["windows"] and entries[0]["windows"][0]["hwnd"] == 555
    assert entries[0]["windows"][0]["phase"] == "placed"

    released = manager.release_share(session["share_id"])
    assert released["status"] == "released"
    assert released["restored"] is True
    assert restored_calls["count"] == 1
    assert moved["value"] is False
    assert not journal_path.exists()


def test_vdd_prefer_falls_back_to_route2_when_wgc_fails(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=False)
    requested = manager.request_share("win-22b", "vdd test", "observe", "auto")
    assert requested["request"]["placement"] == "virtual"
    approved = _approve_and_wait(manager, requested["request"]["id"])
    assert approved["status"] == "approved"
    session = approved["session"]
    assert session["placement"] == "physical"
    assert session["capture_backend"] == "printwindow"
    assert session["route"] == "shared-desktop"
    assert session["share_mode"] == "window"
    assert session["fallback_reason"] == "wgc_monitor_unavailable"
    assert any("Qt/WeChat" in item for item in session["limitations"])
    assert restored_calls["count"] == 1
    assert moved["value"] is False
    assert not (tmp_path / "vdd-journal.json").exists()

    released = manager.release_share(session["share_id"])
    assert released["restored"] is True
    assert restored_calls["count"] == 1  # already restored on fallback; not moved again


def test_vdd_auto_falls_back_to_route2_when_no_safe_display(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _ = _make_manager(monkeypatch, [(1, 2, 3)], vdd_mode="prefer", runtime_dir=tmp_path)
    monkeypatch.setattr(shared_desktop, "probe_virtual_display", lambda settings=None: {"available": False, "selected": None, "candidates": [], "monitors": [], "reason": "no_virtual_display"})
    monkeypatch.setattr(manager, "_candidate", lambda wid: {"hwnd": 555, "pid": 4242, "exe": "msedge.exe", "title": "T", "class_name": "Chrome_WidgetWin_1", "rect": {}})
    requested = manager.request_share("win-1", "", "observe", "auto")
    req = requested["request"]
    assert req["placement"] == "keep"
    assert req["route"] == "shared-desktop"
    assert req["will_move_window"] is False
    assert req["fallback_reason"] == "vdd_unavailable:no_virtual_display"
    assert req["limitations"]
    approved = _approve_and_wait(manager, req["id"])
    session = approved["session"]
    assert session["route"] == "shared-desktop"
    assert session["fallback_reason"] == "vdd_unavailable:no_virtual_display"


def test_vdd_require_and_explicit_virtual_raise_when_unavailable(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import VDD_UNAVAILABLE, WMISError

    manager, _ = _make_manager(monkeypatch, [(1, 2, 3)], vdd_mode="require", runtime_dir=tmp_path)
    monkeypatch.setattr(shared_desktop, "probe_virtual_display", lambda settings=None: {"available": False, "selected": None, "candidates": [], "monitors": [], "reason": "no_virtual_display"})
    monkeypatch.setattr(manager, "_candidate", lambda wid: {"hwnd": 555, "pid": 4242, "exe": "msedge.exe", "title": "T", "class_name": "Chrome_WidgetWin_1", "rect": {}})
    with pytest.raises(WMISError) as excinfo:
        manager.request_share("win-1", "", "observe", "auto")
    assert excinfo.value.code == VDD_UNAVAILABLE

    manager2, _ = _make_manager(monkeypatch, [(1, 2, 3)], vdd_mode="prefer", runtime_dir=tmp_path)
    monkeypatch.setattr(manager2, "_candidate", lambda wid: {"hwnd": 555, "pid": 4242, "exe": "msedge.exe", "title": "T", "class_name": "Chrome_WidgetWin_1", "rect": {}})
    with pytest.raises(WMISError) as excinfo:
        manager2.request_share("win-1", "", "observe", "virtual")
    assert excinfo.value.code == VDD_UNAVAILABLE


def test_vdd_off_rejects_explicit_virtual_placement(monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import VDD_UNAVAILABLE, WMISError

    manager, _ = _make_manager(monkeypatch, [(1, 2, 3)], vdd_mode="off")
    monkeypatch.setattr(manager, "_candidate", lambda wid: {"hwnd": 555, "pid": 4242, "exe": "msedge.exe", "title": "T", "class_name": "Chrome_WidgetWin_1", "rect": {}})
    with pytest.raises(WMISError) as excinfo:
        manager.request_share("win-1", "", "observe", "virtual")
    assert excinfo.value.code == VDD_UNAVAILABLE


def _approve_full_display(manager: SharedDesktopManager, *, expect_full: bool = True) -> SharedSession:
    requested = manager.request_share("win-22b", "full display test", "interact", "auto")
    assert requested["status"] == "pending_user_approval"
    approved = _approve_and_wait(manager, requested["request"]["id"])
    session = manager._sessions[approved["session"]["share_id"]]
    assert session.is_full_display() is expect_full
    return session


def test_full_display_capture_metadata_and_allowed_windows(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, _ = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    session = _approve_full_display(manager)
    assert moved["value"] is True
    captured = manager._capture(session)
    meta = captured["meta"]
    assert meta["route"] == "shared-vdd"
    assert meta["route_name"] == "虚拟桌面 (Route 3, VDD 整屏共享)"
    assert meta["share_mode"] == "virtual-display"
    assert meta["capture_backend"] == "wgc-monitor"
    assert meta["capture_source"] == "wgc-monitor"
    assert meta["width"] == 1920 and meta["height"] == 1080
    assert meta["origin_x"] == 1920 and meta["origin_y"] == 0
    assert meta["display_device"] == "\\\\.\\DISPLAY2"
    assert meta["monitor_index"] == 2
    assert meta["occluded"] is False
    assert any(w["hwnd"] == 555 for w in meta["allowed_windows"])
    assert captured["data"][:8] == b"\x89PNG\r\n\x1a\n"
    text = manager.screenshot(session.share_id)["text"]
    assert "Shared Virtual Display Screenshot" in text
    assert "整屏共享" in text
    assert "Allowed windows on shared display" in text
    assert "whole-screen share" in text


def test_full_display_input_hits_popup_and_rejects_foreign_and_blank(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import UNSUPPORTED_INTERACTION, WMISError

    manager, _, _ = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    session = _approve_full_display(manager)
    display_left = 1920
    main_rect = _Rect(display_left, 0, display_left + 1920, 1080)
    popup_rect = _Rect(display_left + 100, 100, display_left + 270, 176)
    foreign_rect = _Rect(display_left + 90, 90, display_left + 400, 300)
    windows = {"order": [6000, 555], "rects": {555: main_rect, 6000: popup_rect, 7000: foreign_rect}, "pids": {555: 4242, 6000: 4242, 7000: 9999}, "owners": {}}
    monkeypatch.setattr(shared_desktop.api, "enum_windows", lambda: list(windows["order"]))
    monkeypatch.setattr(shared_desktop.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "get_window_pid", lambda hwnd: windows["pids"].get(hwnd, 4242))
    monkeypatch.setattr(shared_desktop.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: windows["rects"].get(hwnd, main_rect))
    monkeypatch.setattr(shared_desktop.api, "get_window_owner", lambda hwnd: windows["owners"].get(hwnd, 0))
    monkeypatch.setattr(shared_desktop.api, "get_ancestor", lambda hwnd, flags=0: hwnd)
    monkeypatch.setattr(shared_desktop.api, "get_client_rect", lambda hwnd: _Rect(0, 0, windows["rects"][hwnd].width(), windows["rects"][hwnd].height()))
    monkeypatch.setattr(shared_desktop.api, "client_to_screen", lambda hwnd, x, y: (windows["rects"][hwnd].left + x, windows["rects"][hwnd].top + y))
    monkeypatch.setattr(shared_desktop.api, "enum_child_windows", lambda hwnd: [])

    # Z-order hit: the popup owned by the approved PID receives the click.
    target = manager._target_at(session, session.hwnd, display_left + 180, 130)
    assert target == 6000
    # A window of another process covering the point rejects the click explicitly.
    windows["order"] = [7000, 6000, 555]
    with pytest.raises(WMISError) as excinfo:
        manager._target_at(session, session.hwnd, display_left + 180, 130)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert "another process" in str(excinfo.value)
    # Points outside the shared virtual display are rejected.
    with pytest.raises(WMISError) as excinfo:
        manager._target_at(session, session.hwnd, 100, 100)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert "outside" in str(excinfo.value)
    # Blank area (no allowed window under the point) is rejected.
    windows["order"] = []
    with pytest.raises(WMISError) as excinfo:
        manager._target_at(session, session.hwnd, display_left + 1800, 900)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert "No allowed window" in str(excinfo.value)
    # Owner chain from an allowed PID is allowed even when the popup process differs.
    windows["order"] = [7000, 555]
    windows["owners"] = {7000: 555}
    assert manager._target_at(session, session.hwnd, display_left + 180, 130) == 7000


def test_full_display_click_does_not_post_to_foreign_window(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import UNSUPPORTED_INTERACTION, WMISError

    manager, _, _ = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    session = _approve_full_display(manager)
    main_rect = _Rect(1920, 0, 3840, 1080)
    foreign_rect = _Rect(2000, 100, 2300, 300)
    posted: list[tuple[int, int, int, int]] = []
    monkeypatch.setattr(shared_desktop.api, "enum_windows", lambda: [7000, 555])
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "get_window_pid", lambda hwnd: 9999 if hwnd == 7000 else 4242)
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: foreign_rect if hwnd == 7000 else main_rect)
    monkeypatch.setattr(shared_desktop.api, "post_message", lambda *a: posted.append(a) or True)
    # Bypass yield state checks that involve live windows; click must still refuse at hit-testing.
    monkeypatch.setattr(manager, "_evaluate", lambda s: [])
    monkeypatch.setattr(shared_desktop, "_window_occluded", lambda hwnd: False)
    with pytest.raises(WMISError) as excinfo:
        manager.click(session.share_id, 2100, 150)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert posted == []


def test_full_display_adopts_new_same_pid_window_and_popup_on_display_does_not_yield(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    session = _approve_full_display(manager)
    main_rect = _Rect(1920, 0, 3840, 1080)
    popup_rect = _Rect(2300, 100, 2470, 176)
    primary_rect = _Rect(100, 100, 400, 300)
    moved_hwnds = {555}
    save_calls: list[int] = []

    def fake_save(hwnd: int) -> dict:
        save_calls.append(int(hwnd))
        return {"hwnd": int(hwnd), "pid": 4242, "monitor_device": "\\\\.\\DISPLAY1", "placement": {"showCmd": 1}, "rect": {"left": 100, "top": 100, "right": 400, "bottom": 300, "width": 300, "height": 200}}

    def fake_move(hwnd, disp, **kw):
        moved_hwnds.add(int(hwnd))
        return {"ok": True, "saved": fake_save(hwnd), "target_placement": {}, "result_rect": {}}

    monkeypatch.setattr(shared_desktop, "save_window_state", fake_save)
    monkeypatch.setattr(shared_desktop, "move_window_to_display", fake_move)
    monkeypatch.setattr(shared_desktop.api, "enum_windows", lambda: [6000, 557, 555])
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(shared_desktop.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(shared_desktop.api, "get_window_text", lambda hwnd: {555: "Main", 6000: "", 557: "New Window"}.get(hwnd, ""))
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: {6000: popup_rect, 557: (main_rect if int(hwnd) in moved_hwnds else primary_rect)}.get(hwnd, main_rect))

    reasons = manager._evaluate(session)
    # 6000 (same-PID popup already on the VDD) is allowed; 557 (new same-PID window on the primary) was auto-moved.
    assert reasons == []
    assert session.state == "active"
    assert 6000 in session.root_windows
    assert any(int(item["hwnd"]) == 557 and item.get("auto_adopted") for item in session.moved_windows)
    assert 557 in session.root_windows
    assert 557 in save_calls and 555 not in save_calls

    released = manager.release_share(session.share_id)
    assert released["restored"] is True
    # Both originally moved anchor and the auto-adopted window are restored.
    assert restored_calls["count"] == 2
    assert not (tmp_path / "vdd-journal.json").exists()


def test_full_display_foreign_window_yields_without_clicking(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _ = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    session = _approve_full_display(manager)
    main_rect = _Rect(1920, 0, 3840, 1080)
    foreign_rect = _Rect(2100, 100, 2400, 300)
    monkeypatch.setattr(shared_desktop.api, "enum_windows", lambda: [7000, 555])
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "get_window_pid", lambda hwnd: 9999 if hwnd == 7000 else 4242)
    monkeypatch.setattr(shared_desktop.api, "get_class_name", lambda hwnd: "Notepad" if hwnd == 7000 else "Chrome_WidgetWin_1")
    monkeypatch.setattr(shared_desktop.api, "get_window_text", lambda hwnd: "Foreign" if hwnd == 7000 else "Shared Test")
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: foreign_rect if hwnd == 7000 else main_rect)
    reasons = manager._evaluate(session)
    assert "foreign_window_on_display" in reasons
    assert session.state == "yielded"


def test_full_display_join_second_window_single_session_and_multi_restore(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    manager, moved, restored_calls = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    session = _approve_full_display(manager)
    moved_hwnds = {555}
    display_rect = _Rect(1920, 0, 3840, 1080)

    def fake_save(hwnd: int) -> dict:
        return {"hwnd": int(hwnd), "pid": 4243 if int(hwnd) == 556 else 4242, "class_name": "Chrome_WidgetWin_1", "monitor_device": "\\\\.\\DISPLAY1", "placement": {"showCmd": 1}, "rect": {"left": 100, "top": 100, "right": 400, "bottom": 300, "width": 300, "height": 200}}

    def fake_move(hwnd, disp, **kw):
        moved_hwnds.add(int(hwnd))
        return {"ok": True, "saved": fake_save(hwnd), "target_placement": {}, "result_rect": {}}

    monkeypatch.setattr(shared_desktop, "save_window_state", fake_save)
    monkeypatch.setattr(shared_desktop, "move_window_to_display", fake_move)
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(shared_desktop.api, "get_window_pid", lambda hwnd: 4243 if int(hwnd) == 556 else 4242)
    monkeypatch.setattr(shared_desktop.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(shared_desktop.api, "get_window_text", lambda hwnd: "Second App" if int(hwnd) == 556 else "Shared Test")
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: (display_rect if int(hwnd) in moved_hwnds else _Rect(100, 100, 400, 300)))
    manager._candidates = {"win-22c": {"window_id": "win-22c", "hwnd": 556, "pid": 4243, "exe": "notepad.exe", "title": "Second App", "class_name": "Chrome_WidgetWin_1", "rect": {"left": 100, "top": 100, "right": 400, "bottom": 300}, "minimized": False, "cloaked": False}}

    second = manager.request_share("win-22c", "join", "interact", "auto")
    assert second["request"]["join_share_id"] == session.share_id
    assert second["request"]["share_mode"] == "virtual-display"
    approved = _approve_and_wait(manager, second["request"]["id"])
    assert approved["joined_share_id"] == session.share_id
    public = approved["session"]
    assert public["share_id"] == session.share_id
    assert len(manager._sessions) == 1
    assert sorted(public["allowed_pids"]) == [4242, 4243]
    assert {item["hwnd"] for item in public["moved_windows"]} == {555, 556}
    assert public["capture_backend"] == "wgc-monitor"
    assert 556 in moved_hwnds
    journal_path = tmp_path / "vdd-journal.json"
    entries = json.loads(journal_path.read_text(encoding="utf-8"))
    assert len(entries) == 1 and len(entries[0]["windows"]) == 2
    assert {item["hwnd"] for item in entries[0]["windows"]} == {555, 556}

    released = manager.release_share(session.share_id)
    assert released["restored"] is True
    assert restored_calls["count"] == 2
    assert not journal_path.exists()


def test_full_display_close_to_window_wgc_when_monitor_wgc_fails(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import windows_mcp_isolated.runtime.wgc_capture as wgc_mod

    manager, moved, restored_calls = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)

    class _FailingMonitor:
        def __init__(self, *a, **k):
            raise RuntimeError("monitor wgc failed")

    class _GoodWindowWgc:
        def __init__(self, *a, **k):
            self.closed = False
            self.error = None

        def wait_for_frame(self, timeout):
            return True

        def latest_frame(self, max_age_s=None):
            return object()

        def close(self):
            self.closed = True

    monkeypatch.setattr(wgc_mod, "WgcMonitorSession", _FailingMonitor)
    monkeypatch.setattr(wgc_mod, "WgcSession", _GoodWindowWgc)
    session = _approve_full_display(manager, expect_full=False)
    public = session.public()
    assert moved["value"] is True
    assert public["placement"] == "virtual"
    assert public["share_mode"] == "window"
    assert public["capture_backend"] == "wgc"
    assert public["route"] == "shared-vdd"
    assert public["fallback_reason"] == ""
    assert restored_calls["count"] == 0
    released = manager.release_share(session.share_id)
    assert released["restored"] is True
    assert restored_calls["count"] == 1


def test_full_display_wgc_closed_falls_back_to_anchor_printwindow(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _ = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    session = _approve_full_display(manager)
    fake = np.zeros((80, 120, 4), dtype=np.uint8)
    fake[:, :, :3] = (15, 25, 35)
    monkeypatch.setattr(shared_desktop.api, "capture_window_bitmap", lambda hwnd, w, h: fake.tobytes())
    monkeypatch.setattr(shared_desktop.api, "get_window_rect", lambda hwnd: _Rect(1920, 0, 2040, 80) if hwnd == 555 else _Rect(10, 20, 130, 100))
    session.wgc_session.close()
    captured = manager._capture(session)
    meta = captured["meta"]
    assert meta["capture_backend"] == "printwindow"
    assert meta["route"] == "shared-desktop"
    assert meta["fallback_reason"] == "wgc_monitor_closed"
    assert meta["width"] == 120 and meta["height"] == 80
    assert meta["share_mode"] == "window"


def test_multi_window_journal_reconcile_restores_all_and_keeps_partial_failures(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.virtual_display import VddJournal

    journal_path = tmp_path / "vdd-journal.json"
    journal = VddJournal(journal_path)
    journal.upsert(
        {
            "share_id": "s1",
            "phase": "placed",
            "display": {"device": "\\\\.\\DISPLAY5"},
            "windows": [
                {"hwnd": 555, "pid": 4242, "class_name": "A", "saved": {"pid": 4242, "placement": {"showCmd": 1}}},
                {"hwnd": 556, "pid": 4243, "class_name": "B", "saved": {"pid": 4243, "placement": {"showCmd": 1}}},
            ],
        }
    )
    calls: list[int] = []

    def fake_restore(hwnd: int, saved: dict, **kw) -> dict:
        calls.append(int(hwnd))
        return {"restored": True, "reason": "", "result_rect": {}}

    monkeypatch.setattr(shared_desktop, "restore_window", fake_restore)
    monkeypatch.setattr(shared_desktop, "probe_virtual_display", lambda settings=None: {"available": True, "selected": None})
    manager = SharedDesktopManager(Settings(vdd_mode="prefer", runtime_dir=tmp_path))
    assert calls == [555, 556]
    assert not journal_path.exists()

    # Partial failure: the failed window stays in the journal for a later retry.
    calls.clear()
    journal.upsert(
        {
            "share_id": "s2",
            "phase": "placed",
            "windows": [
                {"hwnd": 655, "pid": 1, "class_name": "A", "saved": {"pid": 1, "placement": {}}, "phase": "placed"},
                {"hwnd": 656, "pid": 2, "class_name": "B", "saved": {"pid": 2, "placement": {}}, "phase": "placed"},
            ],
        }
    )

    def partial_restore(hwnd: int, saved: dict, **kw) -> dict:
        calls.append(int(hwnd))
        return {"restored": int(hwnd) == 655, "reason": "" if int(hwnd) == 655 else "verify_failed", "result_rect": {}}

    monkeypatch.setattr(shared_desktop, "restore_window", partial_restore)
    SharedDesktopManager(Settings(vdd_mode="prefer", runtime_dir=tmp_path))
    assert calls == [655, 656]
    entries = journal.load()
    assert len(entries) == 1
    windows = {item["hwnd"]: item for item in entries[0]["windows"]}
    assert windows[655]["phase"] == "placed"
    assert windows[656]["phase"] == "restore_failed" and windows[656]["restore_failure"] == "verify_failed"
