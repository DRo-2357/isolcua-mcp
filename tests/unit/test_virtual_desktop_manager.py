"""Unit tests for the Route 3 virtual desktop (VDD) manager and session semantics."""

from __future__ import annotations

import json
import threading
import time

import numpy as np
import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller import virtual_desktop_manager as vdm
from windows_mcp_isolated.controller.virtual_desktop_manager import VirtualDesktopManager


class _Rect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left, self.top, self.right, self.bottom = left, top, right, bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top

    def to_dict(self) -> dict[str, int]:
        return {"left": self.left, "top": self.top, "right": self.right, "bottom": self.bottom, "width": self.width(), "height": self.height()}


def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition was not reached in time")


def _approve_and_wait(manager: VirtualDesktopManager, request_id: int, *, source: str = "user_api") -> dict:
    ack = manager.approve_request(request_id, source=source)
    assert ack["status"] == "approving"
    assert ack["source"] == source
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        status = manager.status_snapshot()
        approval = status.get("approval") or {}
        if approval.get("request_id") == int(request_id) and approval.get("state") in {"approved", "failed"}:
            assert approval["state"] == "approved", approval
            session = approval.get("session")
            return {"status": "approved", "session": session, "approval": approval}
        time.sleep(0.02)
    raise AssertionError("approval did not finish")


def _cand(hwnd: int, pid: int = 4242, title: str = "Shared Test", exe: str = "msedge.exe") -> dict:
    return {
        "window_id": f"win-{hwnd:x}",
        "hwnd": hwnd,
        "pid": pid,
        "exe": exe,
        "title": title,
        "class_name": "Chrome_WidgetWin_1",
        "rect": {"left": 10, "top": 20, "right": 130, "bottom": 100, "width": 120, "height": 80},
        "minimized": False,
        "cloaked": False,
    }


def _setup_manager(tmp_path, monkeypatch: pytest.MonkeyPatch, *, wgc_ok: bool = True, vdd_mode: str = "prefer", countdown: float = 5.0):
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
    saved_state = {
        "hwnd": 555,
        "pid": 4242,
        "class_name": "Chrome_WidgetWin_1",
        "monitor_device": "\\\\.\\DISPLAY1",
        "placement": {"showCmd": 1},
        "rect": {"left": 10, "top": 20, "right": 130, "bottom": 100, "width": 120, "height": 80},
    }

    monkeypatch.setattr(vdm, "probe_virtual_display", lambda settings=None: {"available": True, "selected": display, "candidates": [display], "monitors": [], "reason": ""})
    monkeypatch.setattr(vdm, "monitor_index_for_display", lambda disp: 2)
    monkeypatch.setattr(vdm, "snapshot_topology", lambda settings=None: [])
    monkeypatch.setattr(vdm, "save_window_state", lambda hwnd: dict(saved_state, hwnd=int(hwnd), pid=4243 if int(hwnd) == 556 else 4242))

    def fake_move(hwnd, disp, **kw):
        moved["value"] = True
        moved.setdefault("calls", []).append((int(hwnd), dict(kw)))
        if int(hwnd) == 556:
            moved["556"] = True
        return {"ok": True, "saved": saved_state, "target_placement": {}, "result_rect": {}}

    def fake_restore(hwnd, saved, **kw):
        restored_calls["count"] += 1
        if int(hwnd) == 555:
            moved["value"] = False
        return {"restored": True, "reason": "", "result_rect": saved_state["rect"]}

    monkeypatch.setattr(vdm, "move_window_to_display", fake_move)
    monkeypatch.setattr(vdm, "restore_window", fake_restore)

    import windows_mcp_isolated.runtime.wgc_capture as wgc_mod

    class _Frame:
        width = 1920
        height = 1080
        bgr = np.zeros((1080, 1920, 3), dtype=np.uint8)

        def __init__(self) -> None:
            self.timestamp = time.time()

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

    monkeypatch.setattr(wgc_mod, "WgcMonitorSession", _FakeMonitorWgc)
    monkeypatch.setattr(vdm.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(vdm.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(vdm.api, "get_window_text", lambda hwnd: "Shared Test")
    monkeypatch.setattr(vdm.api, "get_window_rect", lambda hwnd: _Rect(1920, 0, 3840, 1080) if moved["value"] else _Rect(10, 20, 130, 100))
    monkeypatch.setattr(vdm.api, "get_last_input_age_ms", lambda: 0)
    monkeypatch.setattr(vdm.api, "get_foreground_window", lambda: 0)
    monkeypatch.setattr(vdm.api, "enum_windows", lambda: [555])
    monkeypatch.setattr(vdm.api, "get_window_owner", lambda hwnd: 0)
    monkeypatch.setattr(vdm.api, "get_ancestor", lambda hwnd, flags=0: hwnd)
    monkeypatch.setattr(vdm.api.kernel32, "GetCurrentProcessId", lambda: 12345)

    settings = Settings(vdd_mode=vdd_mode, runtime_dir=tmp_path, shared_consent_countdown_seconds=countdown)
    manager = VirtualDesktopManager(settings)
    manager._candidates = {
        "win-22b": _cand(555),
        "win-22c": _cand(556, 4243, "Second App", "notepad.exe"),
    }
    return manager, moved, restored_calls, display


def test_virtual_desktop_request_approve_capture_release(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls, display = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", reason="whole desktop", window_id="win-22b")
    assert requested["status"] == "pending_user_approval"
    req = requested["request"]
    assert req["kind"] == "virtual_desktop"
    assert req["route"] == "shared-vdd"
    assert req["share_mode"] == "virtual-display"
    assert req["will_move_window"] is True and req["will_share_full_display"] is True
    assert any("MttVDD" in item for item in req["limitations"])
    approved = _approve_and_wait(manager, req["id"], source="user_click")
    session = approved["session"]
    assert session["session_id"] == "vdd1" and session["share_id"] == "vdd1"
    assert session["route"] == "shared-vdd"
    assert session["route_name"] == "虚拟桌面 (Route 3, VDD 整屏共享)"
    assert session["share_mode"] == "virtual-display"
    assert session["capture_backend"] == "wgc-monitor"
    assert session["approved_by"] == "user_click"
    assert session["display_device"] == "\\\\.\\DISPLAY2"
    assert session["display_rect"]["left"] == 1920
    assert session["allowed_pids"] == [4242]
    assert session["moved_windows"] and session["moved_windows"][0]["hwnd"] == 555
    assert any(w["hwnd"] == 555 and w["added_by"] == "request" for w in session["allowed_windows"])
    assert moved["value"] is True
    assert restored_calls["count"] == 0
    journal_path = tmp_path / "vdd-journal.json"
    assert journal_path.exists()
    entries = json.loads(journal_path.read_text(encoding="utf-8"))
    assert entries and entries[0]["session_id"] == "vdd1" and entries[0]["phase"] == "placed"
    assert entries[0]["windows"] and entries[0]["windows"][0]["hwnd"] == 555
    captured = manager._capture(manager.active_sessions()[0])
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
    assert meta["source"] == "shared" and meta["share_id"] == "vdd1"
    assert any(w["hwnd"] == 555 for w in meta["allowed_windows"])
    assert captured["data"][:8] == b"\x89PNG\r\n\x1a\n"
    text = manager.screenshot("vdd1")["text"]
    assert "Virtual Desktop Screenshot" in text
    assert "整屏共享" in text
    assert "Allowed windows on virtual display" in text
    assert "whole-screen share" in text
    assert "user_click" in text
    released = manager.release_session("vdd1")
    assert released["status"] == "released"
    assert released["restored"] is True
    assert restored_calls["count"] == 1
    assert moved["value"] is False
    assert not journal_path.exists()
    assert manager.status_snapshot()["sessions"] == []


def test_virtual_desktop_without_window_attach_detach_and_release(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", reason="empty desktop")
    req = requested["request"]
    assert req["will_move_window"] is False and req["will_share_full_display"] is True
    approved = _approve_and_wait(manager, req["id"], source="user_click")
    session = approved["session"]
    assert session["session_id"] == "vdd1"
    assert session["moved_windows"] == [] and session["allowed_pids"] == []
    # Empty virtual desktop still captures and is observable.
    shot = manager.screenshot("vdd1")
    assert shot["meta"]["width"] == 1920 and shot["meta"]["height"] == 1080
    assert "Virtual desktop is empty" in shot["text"]
    assert moved["value"] is False

    # Whole-virtual-desktop permission: attach_window is immediate (no second confirmation),
    # works for any process/window, and logs/records the migrated window.
    attached = manager.attach_window("win-22c", scope="interact", reason="migrate notepad")
    assert attached["status"] == "approved" and attached["attached"] is True
    assert attached["session_id"] == "vdd1" and attached["hwnd"] == 556
    assert attached["session"]["allowed_pids"] == [4243]
    assert any(item["hwnd"] == 556 and item["added_by"] == "attach_window" for item in attached["session"]["moved_windows"])
    assert moved.get("556") is True
    assert manager.status_snapshot()["pending_request"] is None
    assert len(manager.active_sessions()) == 1
    journal = tmp_path / "vdd-journal.json"
    entries = json.loads(journal.read_text(encoding="utf-8"))
    assert len(entries) == 1 and [w["hwnd"] for w in entries[0]["windows"]] == [556]

    # Attaching the same window again is idempotent.
    assert manager.attach_window("win-22c", scope="interact")["status"] == "already_allowed"

    # detach_window restores only that window and keeps the virtual desktop session.
    detached = manager.detach_window("win-22c")
    assert detached["status"] == "detached"
    assert detached["session"]["moved_windows"] == []
    assert detached["session"]["allowed_pids"] == []
    assert restored_calls["count"] == 1
    assert not journal.exists()

    # Requesting with a window while a session exists attaches it immediately.
    reattach = manager.request_virtual_desktop(scope="interact", window_id="win-22c")
    assert reattach["status"] == "approved" and reattach["attached"] is True
    assert any(item["hwnd"] == 556 for item in reattach["session"]["moved_windows"])
    assert manager.status_snapshot()["pending_request"] is None
    released = manager.release_session("vdd1")
    assert released["restored"] is True
    assert restored_calls["count"] == 2
    assert not (tmp_path / "vdd-journal.json").exists()


def test_attach_window_cannot_upgrade_observe_scope(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import SHARE_READ_ONLY, WMISError

    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="observe", reason="observe only")
    _approve_and_wait(manager, requested["request"]["id"])
    with pytest.raises(WMISError) as excinfo:
        manager.attach_window("win-22b", scope="interact")
    assert excinfo.value.code == SHARE_READ_ONLY


def test_observe_scope_is_read_only_and_preflight_errors(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import SHARE_READ_ONLY, SHARE_REQUEST_NOT_FOUND, VDD_UNAVAILABLE, WMISError

    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="observe", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    with pytest.raises(WMISError) as excinfo:
        manager.click("vdd1", 2000, 200)
    assert excinfo.value.code == SHARE_READ_ONLY
    with pytest.raises(WMISError) as excinfo:
        manager.deny_request(999)
    assert excinfo.value.code == SHARE_REQUEST_NOT_FOUND
    manager.release_session("vdd1")

    # Disabled virtual desktop mode is explicit; it never silently falls back to Route 2.
    off = VirtualDesktopManager(Settings(vdd_mode="off", runtime_dir=tmp_path))
    with pytest.raises(WMISError) as excinfo:
        off.request_virtual_desktop(scope="observe")
    assert excinfo.value.code == VDD_UNAVAILABLE
    assert "ShareWindow" in str(excinfo.value)

    monkeypatch.setattr(vdm, "probe_virtual_display", lambda settings=None: {"available": False, "selected": None, "reason": "no_virtual_display"})
    manager2, _, _, _ = _setup_manager(tmp_path / "b", monkeypatch)
    monkeypatch.setattr(vdm, "probe_virtual_display", lambda settings=None: {"available": False, "selected": None, "reason": "no_virtual_display"})
    with pytest.raises(WMISError) as excinfo:
        manager2.request_virtual_desktop(scope="observe")
    assert excinfo.value.code == VDD_UNAVAILABLE

    import windows_mcp_isolated.runtime.wgc_capture as wgc_mod

    manager3, _, _, _ = _setup_manager(tmp_path / "c", monkeypatch)
    monkeypatch.setattr(wgc_mod, "wgc_available", lambda: False)
    with pytest.raises(WMISError) as excinfo:
        manager3.request_virtual_desktop(scope="observe")
    assert excinfo.value.code == VDD_UNAVAILABLE


def test_wgc_failure_fails_approval_without_moving_window(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch, wgc_ok=False)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    ack = manager.approve_request(requested["request"]["id"], source="user_click")
    assert ack["status"] == "approving"
    _wait_for(lambda: (manager.status_snapshot()["approval"] or {}).get("state") == "failed")
    approval = manager.status_snapshot()["approval"]
    assert approval["code"] == "VDD_UNAVAILABLE"
    assert "WGC" in approval["error"] or "capture" in approval["error"]
    assert manager.status_snapshot()["sessions"] == []
    assert moved["value"] is False
    assert restored_calls["count"] == 0
    assert not (tmp_path / "vdd-journal.json").exists()


def test_auto_countdown_virtual_desktop_marks_auto_source(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch, countdown=0.12)
    requested = manager.request_virtual_desktop(scope="observe", window_id="win-22b")
    rid = requested["request"]["id"]
    _wait_for(lambda: bool(manager.status_snapshot()["sessions"]), timeout=5.0)
    status = manager.status_snapshot()
    approval = status["approval"]
    assert approval["state"] == "approved" and approval["source"] == "auto_countdown"
    assert status["sessions"][0]["approved_by"] == "auto_countdown"
    assert status["sessions"][0]["session_id"] == "vdd1"
    assert status["pending_request"] is None
    manager.release_all()


def test_virtual_desktop_input_hits_any_window_on_display_and_rejects_blank_and_outside(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import UNSUPPORTED_INTERACTION, WMISError

    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    session = manager._get_session(approved["session"]["session_id"])
    display_left = 1920
    main_rect = _Rect(display_left, 0, display_left + 1920, 1080)
    popup_rect = _Rect(display_left + 100, 100, display_left + 270, 176)
    foreign_rect = _Rect(display_left + 90, 90, display_left + 400, 300)
    windows = {"order": [6000, 555], "rects": {555: main_rect, 6000: popup_rect, 7000: foreign_rect}, "pids": {555: 4242, 6000: 4242, 7000: 9999}, "owners": {}}
    monkeypatch.setattr(vdm.api, "enum_windows", lambda: list(windows["order"]))
    monkeypatch.setattr(vdm.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "get_window_pid", lambda hwnd: windows["pids"].get(hwnd, 4242))
    monkeypatch.setattr(vdm.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(vdm.api, "get_window_rect", lambda hwnd: windows["rects"].get(hwnd, main_rect))
    monkeypatch.setattr(vdm.api, "get_window_owner", lambda hwnd: windows["owners"].get(hwnd, 0))
    monkeypatch.setattr(vdm.api, "get_ancestor", lambda hwnd, flags=0: hwnd)
    monkeypatch.setattr(vdm.api, "get_client_rect", lambda hwnd: _Rect(0, 0, windows["rects"][hwnd].width(), windows["rects"][hwnd].height()))
    monkeypatch.setattr(vdm.api, "client_to_screen", lambda hwnd, x, y: (windows["rects"][hwnd].left + x, windows["rects"][hwnd].top + y))
    monkeypatch.setattr(vdm.api, "enum_child_windows", lambda hwnd: [])
    # Whole-virtual-desktop permission: z-order topmost window receives the click, even another process.
    target = manager._target_at(session, display_left + 180, 130)
    assert target == 6000
    windows["order"] = [7000, 6000, 555]
    assert manager._target_at(session, display_left + 180, 130) == 7000
    # Shell/blank area is still not clickable.
    windows["order"] = []
    with pytest.raises(WMISError) as excinfo:
        manager._target_at(session, display_left + 1800, 900)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert "No allowed window" in str(excinfo.value)
    # Points outside the shared virtual display are rejected.
    with pytest.raises(WMISError) as excinfo:
        manager._target_at(session, 100, 100)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert "outside" in str(excinfo.value)


def test_virtual_desktop_click_posts_to_other_process_window_on_display(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    sid = approved["session"]["session_id"]
    main_rect = _Rect(1920, 0, 3840, 1080)
    foreign_rect = _Rect(2000, 100, 2300, 300)
    posted: list[tuple] = []
    monkeypatch.setattr(vdm.api, "enum_windows", lambda: [7000, 555])
    monkeypatch.setattr(vdm.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "get_window_pid", lambda hwnd: 9999 if hwnd == 7000 else 4242)
    monkeypatch.setattr(vdm.api, "get_window_rect", lambda hwnd: foreign_rect if hwnd == 7000 else main_rect)
    monkeypatch.setattr(vdm.api, "get_client_rect", lambda hwnd: _Rect(0, 0, (foreign_rect if hwnd == 7000 else main_rect).width(), (foreign_rect if hwnd == 7000 else main_rect).height()))
    monkeypatch.setattr(vdm.api, "client_to_screen", lambda hwnd, x, y: (2000 + x, 100 + y) if hwnd == 7000 else (1920 + x, y))
    monkeypatch.setattr(vdm.api, "screen_to_client", lambda hwnd, x, y: (10, 10))
    monkeypatch.setattr(vdm.api, "enum_child_windows", lambda hwnd: [])
    monkeypatch.setattr(vdm.api, "post_message", lambda *a: posted.append(a) or True)
    monkeypatch.setattr(manager, "_evaluate", lambda s: [])
    result = manager.click(sid, 2100, 150)
    assert result["ok"] is True
    assert posted and all(call[0] == 7000 for call in posted)
    assert any(call[1] == vdm.api.WM_LBUTTONDOWN for call in posted)


def test_virtual_desktop_adopts_new_same_pid_window_and_popup_on_display_does_not_yield(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    session = manager._get_session(approved["session"]["session_id"])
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

    monkeypatch.setattr(vdm, "save_window_state", fake_save)
    monkeypatch.setattr(vdm, "move_window_to_display", fake_move)
    monkeypatch.setattr(vdm.api, "enum_windows", lambda: [6000, 557, 555])
    monkeypatch.setattr(vdm.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(vdm.api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(vdm.api, "get_window_text", lambda hwnd: {555: "Main", 6000: "", 557: "New Window"}.get(hwnd, ""))
    monkeypatch.setattr(vdm.api, "get_window_rect", lambda hwnd: {6000: popup_rect, 557: (main_rect if int(hwnd) in moved_hwnds else primary_rect)}.get(hwnd, main_rect))

    reasons = manager._evaluate(session)
    assert reasons == []
    assert session.state == "active"
    assert 6000 in session.root_windows and 6000 in session.allowed_windows
    assert any(int(item["hwnd"]) == 557 and item.get("auto_adopted") for item in session.moved_windows)
    assert 557 in session.root_windows
    assert 557 in save_calls and 555 not in save_calls
    released = manager.release_session(session.session_id)
    assert released["restored"] is True
    assert restored_calls["count"] == 2
    assert not (tmp_path / "vdd-journal.json").exists()


def test_virtual_desktop_other_process_window_on_display_is_allowed(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    session = manager._get_session(approved["session"]["session_id"])
    main_rect = _Rect(1920, 0, 3840, 1080)
    foreign_rect = _Rect(2100, 100, 2400, 300)
    monkeypatch.setattr(vdm.api, "enum_windows", lambda: [7000, 555])
    monkeypatch.setattr(vdm.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "get_window_pid", lambda hwnd: 9999 if hwnd == 7000 else 4242)
    monkeypatch.setattr(vdm.api, "get_class_name", lambda hwnd: "Notepad" if hwnd == 7000 else "Chrome_WidgetWin_1")
    monkeypatch.setattr(vdm.api, "get_window_text", lambda hwnd: "Foreign" if hwnd == 7000 else "Shared Test")
    monkeypatch.setattr(vdm.api, "get_window_rect", lambda hwnd: foreign_rect if hwnd == 7000 else main_rect)
    reasons = manager._evaluate(session)
    assert reasons == []
    assert session.state == "active"
    allowed = manager._allowed_display_windows(session)
    assert any(w["hwnd"] == 7000 and w["pid"] == 9999 for w in allowed)
    meta = session.allowed_windows[7000]
    assert meta["added_by"] == "virtual_desktop" and meta["moved"] is False


def test_virtual_desktop_wgc_closed_restarts_or_fails_without_physical_capture(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import CAPTURE_UNAVAILABLE, WMISError

    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    sid = approved["session"]["session_id"]
    session = manager._get_session(sid)
    session.wgc_session.close()
    # A fresh monitor WGC session is established transparently.
    shot = manager.screenshot(sid)
    assert shot["meta"]["capture_backend"] == "wgc-monitor"
    assert shot["meta"]["share_mode"] == "virtual-display"
    # If restarting WGC also fails, capture fails explicitly and never grabs the physical screen.
    session.wgc_session.close()
    monkeypatch.setattr(manager, "_start_monitor_wgc", lambda s: False)
    physical_called: list[int] = []
    monkeypatch.setattr(vdm, "api", vdm.api)
    import windows_mcp_isolated.controller.shared_desktop as sd

    monkeypatch.setattr(sd.api, "capture_window_bitmap", lambda *a, **k: physical_called.append(1))
    with pytest.raises(WMISError) as excinfo:
        manager.screenshot(sid)
    assert excinfo.value.code == CAPTURE_UNAVAILABLE
    assert physical_called == []


def test_virtual_desktop_multi_window_journal_reconcile(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.virtual_display import VddJournal

    journal_path = tmp_path / "vdd-journal.json"
    journal = VddJournal(journal_path)
    journal.upsert(
        {
            "session_id": "vdd1",
            "share_id": "vdd1",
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

    monkeypatch.setattr(vdm, "restore_window", fake_restore)
    monkeypatch.setattr(vdm, "probe_virtual_display", lambda settings=None: {"available": True, "selected": None})
    VirtualDesktopManager(Settings(vdd_mode="prefer", runtime_dir=tmp_path))
    assert calls == [555, 556]
    assert not journal_path.exists()

    calls.clear()
    journal.upsert(
        {
            "session_id": "vdd2",
            "share_id": "vdd2",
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

    monkeypatch.setattr(vdm, "restore_window", partial_restore)
    VirtualDesktopManager(Settings(vdd_mode="prefer", runtime_dir=tmp_path))
    assert calls == [655, 656]
    entries = journal.load()
    assert len(entries) == 1
    windows = {item["hwnd"]: item for item in entries[0]["windows"]}
    assert windows[655]["phase"] == "placed"
    assert windows[656]["phase"] == "restore_failed" and windows[656]["restore_failure"] == "verify_failed"


def test_virtual_desktop_minimized_window_attach_restore_and_window_actions(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch)
    state = {"iconic": True}
    monkeypatch.setattr(vdm.api, "is_iconic", lambda hwnd: state["iconic"])
    # Attaching a minimized window restores it directly onto the VDD (restore_minimized=True).
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    session = manager._get_session(approved["session"]["session_id"])
    assert any(kw.get("restore_minimized") is True for _, kw in moved["calls"])
    assert session.moved_windows
    state["iconic"] = False

    restore_calls: list[tuple] = []
    orig_move = vdm.move_window_to_display

    def tracking_move(hwnd, disp, **kw):
        restore_calls.append((int(hwnd), dict(kw)))
        state["iconic"] = False
        return {"ok": True, "saved": {"hwnd": hwnd}, "target_placement": {}, "result_rect": {}}

    monkeypatch.setattr(vdm, "move_window_to_display", tracking_move)
    posted: list[tuple] = []

    def fake_post(hwnd, msg, wparam=0, lparam=0):
        posted.append((int(hwnd), int(msg), int(wparam)))
        if msg == vdm.api.WM_SYSCOMMAND and wparam == 0xF020:
            state["iconic"] = True
        if msg == vdm.api.WM_SYSCOMMAND and wparam in {0xF120, 0xF030}:
            state["iconic"] = False
        return True

    monkeypatch.setattr(vdm.api, "post_message", fake_post)
    # A migrated window minimized outside AI control is automatically re-shown on the VDD.
    state["iconic"] = True
    reasons = manager._evaluate(session)
    assert reasons == []
    assert restore_calls and restore_calls[-1][1].get("restore_minimized") is True
    assert state["iconic"] is False

    # AI minimize_window keeps the window minimized (not auto-restored), restore_window brings it back.
    result = manager.window_action("vdd1", "minimize_window", "win-22b")
    assert result["ok"] is True and state["iconic"] is True
    assert session.moved_windows[0].get("ai_minimized") is True
    count_before = len(restore_calls)
    manager._evaluate(session)
    assert len(restore_calls) == count_before  # AI-intentional minimize is respected
    restored = manager.window_action("vdd1", "restore_window", "win-22b")
    assert restored["ok"] is True and state["iconic"] is False
    assert not session.moved_windows[0].get("ai_minimized")
    maximized = manager.window_action("vdd1", "maximize_window", "win-22b")
    assert maximized["ok"] is True
    assert any(msg == vdm.api.WM_SYSCOMMAND and wparam == 0xF030 for _, msg, wparam in posted)

    # close_window: if the window closes, its journal/record entry is dropped cleanly.
    alive = {"value": True}
    monkeypatch.setattr(vdm.api, "is_window", lambda hwnd: alive["value"] if int(hwnd) == 555 else True)

    def closing_post(hwnd, msg, wparam=0, lparam=0):
        posted.append((int(hwnd), int(msg), int(wparam)))
        if msg == 0x0010:  # WM_CLOSE
            alive["value"] = False
        return True

    monkeypatch.setattr(vdm.api, "post_message", closing_post)
    closed = manager.window_action("vdd1", "close_window", "win-22b")
    assert closed["ok"] is True
    assert session.moved_windows == []
    assert not (tmp_path / "vdd-journal.json").exists()
    released = manager.release_session("vdd1")
    assert released["restored"] is True


def test_parse_vdd_target_helper() -> None:
    from windows_mcp_isolated.tools._helpers import parse_vdd_target

    assert parse_vdd_target(None) is None
    assert parse_vdd_target("shared:s1") is None
    assert parse_vdd_target("vdd") == ""
    assert parse_vdd_target("vdd:vdd2") == "vdd2"
    with pytest.raises(ValueError):
        parse_vdd_target("vdd:")


def test_revoke_restore_failure_keeps_session_and_journal_for_retry(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _, display = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    sid = approved["session"]["session_id"]
    journal = tmp_path / "vdd-journal.json"
    assert journal.exists()

    monkeypatch.setattr(
        vdm,
        "restore_window",
        lambda hwnd, saved, **kw: {"restored": False, "reason": "verify_failed", "result_rect": {}},
    )
    failed = manager.revoke()
    assert failed["ok"] is False and failed["status"] == "partial"
    assert failed["failed_sessions"] == [sid]
    status = manager.status_snapshot()
    assert [s["session_id"] for s in status["sessions"]] == [sid]
    assert status["sessions"][0]["state"] == "restore_failed"
    assert status["sessions"][0]["vdd_restore_status"] == "failed:verify_failed"
    entries = json.loads(journal.read_text(encoding="utf-8"))
    assert entries and entries[0]["phase"] == "restore_failed"

    restored_calls: list[int] = []

    def ok_restore(hwnd, saved, **kw):
        restored_calls.append(int(hwnd))
        return {"restored": True, "reason": "", "result_rect": saved.get("rect", {})}

    monkeypatch.setattr(vdm, "restore_window", ok_restore)
    retried = manager.revoke()
    assert retried["ok"] is True and retried["status"] == "revoked"
    assert restored_calls == [555]
    assert manager.status_snapshot()["sessions"] == []
    assert not journal.exists()


def test_revoke_restore_exception_does_not_drop_other_sessions(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.virtual_desktop_manager import VirtualDesktopSession

    manager, _, _, display = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    base = manager._get_session(approved["session"]["session_id"])
    saved = {"hwnd": 556, "pid": 4243, "monitor_device": "\\\\.\\DISPLAY1", "placement": {"showCmd": 1}, "rect": {"left": 10, "top": 20, "right": 130, "bottom": 100, "width": 120, "height": 80}}
    second = VirtualDesktopSession(
        session_id="vdd2",
        scope="interact",
        display=dict(display),
        moved_windows=[{"hwnd": 556, "window_id": "win-22c", "pid": 4243, "class_name": "Notepad", "title": "Second", "saved": saved, "phase": "placed"}],
    )
    with manager._lock:
        manager._sessions["vdd2"] = second
    # Session 1 restore raises inside restore_window_records; session 2 must still be restored.
    base.moved_windows[0]["hwnd"] = 555
    monkeypatch.setattr(
        vdm,
        "restore_window",
        lambda hwnd, saved, **kw: (_ for _ in ()).throw(RuntimeError("boom")) if int(hwnd) == 555 else {"restored": True, "reason": "", "result_rect": {}},
    )
    result = manager.revoke()
    assert result["ok"] is False and result["status"] == "partial"
    assert result["failed_sessions"] == ["vdd1"]
    sessions = manager.status_snapshot()["sessions"]
    assert [s["session_id"] for s in sessions] == ["vdd1"]
    assert sessions[0]["state"] == "restore_failed"
    assert "boom" in sessions[0]["state_reason"]


def test_release_all_returns_failures_and_stop_keeps_journal(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.session import IsolationSession
    from windows_mcp_isolated.models import SessionState

    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    _approve_and_wait(manager, requested["request"]["id"])
    monkeypatch.setattr(
        vdm,
        "restore_window",
        lambda hwnd, saved, **kw: {"restored": False, "reason": "verify_failed", "result_rect": {}},
    )
    session = IsolationSession(Settings(runtime_dir=tmp_path, vdd_mode="prefer", preview=False, monitor=False))
    session.virtual_desktop = manager
    session.stop()
    status = session.status()
    assert session.gate.state is SessionState.STOPPED
    assert status["virtual_desktop"]["last_release"]["ok"] is False
    assert status["virtual_desktop"]["last_release"]["failed_sessions"] == ["vdd1"]
    journal = tmp_path / "vdd-journal.json"
    assert journal.exists()

    calls: list[int] = []

    def ok_restore(hwnd, saved, **kw):
        calls.append(int(hwnd))
        return {"restored": True, "reason": "", "result_rect": saved.get("rect", {})}

    monkeypatch.setattr(vdm, "restore_window", ok_restore)
    restarted = VirtualDesktopManager(Settings(vdd_mode="prefer", runtime_dir=tmp_path))
    assert calls == [555]
    assert not journal.exists()
    assert restarted.status_snapshot()["sessions"] == []


def test_revoke_marks_approval_released(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"], source="user_click")
    result = manager.revoke()
    assert result["ok"] is True and result["status"] == "revoked"
    status = manager.status_snapshot()
    assert status["sessions"] == []
    approval = status["approval"]
    assert approval is not None and approval["state"] == "approved"
    assert approval["session"]["state"] == "released"
    assert approval["release_reason"] == "revoked"
    assert approval["released_at"] is not None


def test_revoke_pending_request_cancelled_no_new_session(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch, countdown=0.2)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    assert requested["status"] == "pending_user_approval"
    result = manager.revoke()
    assert result["status"] == "nothing_to_release" and result["ok"] is True
    assert result["pending_cancelled"] is True
    assert manager.status_snapshot()["pending_request"] is None
    time.sleep(0.35)
    assert manager.status_snapshot()["sessions"] == []
    assert manager._pending is None


def test_release_session_when_none_is_idempotent(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    for fn in (manager.release_session, manager.revoke):
        result = fn()
        assert result["status"] == "nothing_to_release"
        assert result["ok"] is True
        assert result["failed_sessions"] == []
        assert result["restores"] == []


def test_revoke_waits_for_approving_serial_without_orphan(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    started = threading.Event()
    proceed = threading.Event()
    original_execute = manager._execute_request

    def slow_execute(pending, *, approval=None):
        started.set()
        assert proceed.wait(5.0)
        return original_execute(pending, approval=approval)

    monkeypatch.setattr(manager, "_execute_request", slow_execute)
    ack = manager.approve_request(requested["request"]["id"], source="user_click")
    assert ack["status"] == "approving"
    assert started.wait(1.0)
    result_box: dict = {}

    def run_revoke() -> None:
        result_box["result"] = manager.revoke()

    thread = threading.Thread(target=run_revoke)
    thread.start()
    time.sleep(0.15)
    assert thread.is_alive(), "revoke must wait for the in-flight approval"
    proceed.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "revoke deadlocked"
    assert result_box["result"]["ok"] is True
    assert result_box["result"]["session_ids"] == ["vdd1"]
    status = manager.status_snapshot()
    assert status["sessions"] == []
    assert status["approval"]["state"] == "approved"
    assert status["approval"]["session"]["state"] == "released"
    assert status["approval"]["release_reason"] == "revoked"


def _fake_launch_result(hwnd: int = 7000, pid: int = 6000, *, owned: bool = True) -> dict:
    return {
        "ok": True,
        "status": "launched",
        "method": "post_show_noactivate",
        "executable": "C:\\Tools\\notepad.exe",
        "pid": pid,
        "owned_process": owned,
        "windows": [
            {
                "hwnd": hwnd,
                "window_id": f"win-{hwnd:x}",
                "pid": pid,
                "class_name": "Notepad",
                "title": "Untitled - Notepad",
                "on_display": True,
            }
        ],
        "launched_pids": [pid],
        "flash_observed": False,
        "stages": {"spawn": 1.0, "place": 2.0, "show": 1.0, "wait_window": 4.0, "total": 5.0},
        "limitations": ["posted key/mouse messages cannot reach DirectInput/Raw Input/game/anti-cheat apps"],
        "note": "",
    }


def test_virtual_desktop_launch_registers_windows_and_release_leaves_them_running(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller import vdd_launcher
    from windows_mcp_isolated.errors import SHARE_READ_ONLY, WINDOW_NOT_SHARED, WMISError

    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch)
    resolved: list[dict] = []
    launched_calls: list[dict] = []

    def fake_resolve(**kwargs):
        resolved.append(kwargs)
        return vdd_launcher.LaunchTarget(executable=vm_missing(), argv=[], cwd=None)

    def vm_missing():
        from pathlib import Path

        return Path("C:/Tools/notepad.exe")

    def fake_launch(target, display, *, wait_timeout=10.0):
        launched_calls.append({"display": dict(display), "wait_timeout": wait_timeout})
        return _fake_launch_result()

    monkeypatch.setattr(vdd_launcher, "resolve_launch_target", fake_resolve)
    monkeypatch.setattr(vdd_launcher, "launch_on_virtual_desktop", fake_launch)
    posted: list[tuple] = []
    monkeypatch.setattr(vdm.api, "post_message", lambda *a: posted.append(a) or True)

    # Observe-only sessions can never launch.
    obs_req = manager.request_virtual_desktop(scope="observe")
    _approve_and_wait(manager, obs_req["request"]["id"])
    with pytest.raises(WMISError) as excinfo:
        manager.launch(executable="C:\\Tools\\notepad.exe")
    assert excinfo.value.code == SHARE_READ_ONLY
    manager.release_session("vdd1")

    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    sid = approved["session"]["session_id"]
    result = manager.launch(executable="C:\\Tools\\notepad.exe", args=["--demo"], wait_timeout=3.0)
    assert result["ok"] is True and result["session_id"] == sid and result["state"] == "active"
    assert resolved == [{"executable": "C:\\Tools\\notepad.exe", "name": None, "args": ["--demo"], "cwd": None, "folder_path": None}]
    assert launched_calls and launched_calls[0]["wait_timeout"] == 3.0
    assert result["stages"]["resolve"] >= 0 and result["stages"]["total"] >= result["stages"]["resolve"]
    session = manager._get_session(sid)
    assert session.launched_windows and session.launched_windows[0]["hwnd"] == 7000
    assert session.launched_pids == {6000}
    assert 6000 in session.allowed_pids and 4242 in session.allowed_pids
    assert session.allowed_windows[7000]["added_by"] == "launched" and session.allowed_windows[7000]["launched"] is True
    # Launch windows never enter moved_windows / journal restore list.
    assert all(int(item["hwnd"]) != 7000 for item in session.moved_windows)
    entries = json.loads((tmp_path / "vdd-journal.json").read_text(encoding="utf-8"))
    assert all(int(w["hwnd"]) != 7000 for e in entries for w in e["windows"])

    released = manager.revoke()
    assert released["ok"] is True
    assert posted == [], "launched windows must never receive WM_CLOSE on revoke"
    assert restored_calls["count"] == 1  # only the migrated window 555 is restored
    released_item = released["restores"][0]
    assert released_item["closed_launched"] == []
    assert released_item["released_launched"] == 1
    assert "left running" in released_item["note"]
    assert manager.status_snapshot()["sessions"] == []


def test_virtual_desktop_launch_restore_failed_session_and_close_window_cleanup(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller import vdd_launcher
    from windows_mcp_isolated.errors import WINDOW_NOT_SHARED, WMISError

    manager, _, _, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    sid = approved["session"]["session_id"]
    monkeypatch.setattr(
        vdd_launcher,
        "resolve_launch_target",
        lambda **kw: vdd_launcher.LaunchTarget(executable=__import__("pathlib").Path("C:/Tools/notepad.exe"), argv=[], cwd=None),
    )
    monkeypatch.setattr(vdd_launcher, "launch_on_virtual_desktop", lambda target, display, *, wait_timeout=10.0: _fake_launch_result())
    manager.launch(executable="C:\\Tools\\notepad.exe")
    session = manager._get_session(sid)
    assert session.launched_windows

    # AI explicitly closes a launched window via close_window: registration is cleaned.
    posted: list[tuple] = []
    alive = {"value": True}

    def fake_post(hwnd, msg, wparam=0, lparam=0):
        posted.append((int(hwnd), int(msg), int(wparam), int(lparam)))
        if int(hwnd) == 7000 and int(msg) == vdm.api.WM_CLOSE:
            alive["value"] = False
        return True

    monkeypatch.setattr(vdm.api, "is_window", lambda hwnd: alive["value"] if int(hwnd) == 7000 else True)
    monkeypatch.setattr(vdm.api, "post_message", fake_post)
    closed = manager.window_action(sid, "close_window", "win-1b58")
    assert closed["ok"] is True
    assert (7000, vdm.api.WM_CLOSE, 0, 0) in posted
    assert session.launched_windows == [] and 7000 not in session.allowed_windows
    assert 6000 not in session.allowed_pids

    # A restore_failed session is not active and refuses launch.
    monkeypatch.setattr(vdm.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(vdm, "restore_window", lambda hwnd, saved, **kw: {"restored": False, "reason": "verify_failed", "result_rect": {}})
    manager.revoke()
    assert manager._get_session(sid).state == "restore_failed"
    with pytest.raises(WMISError) as excinfo:
        manager.launch(executable="C:\\Tools\\notepad.exe")
    assert excinfo.value.code == WINDOW_NOT_SHARED


def _setup_two_same_pid(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Two migrated windows from the same PID (555 + 556, both pid 4242)."""
    manager, moved, restored_calls, display = _setup_manager(tmp_path, monkeypatch)
    positions = {555: "physical", 556: "physical"}
    vdd_rect = _Rect(1920, 0, 3840, 1080)
    phys_rect = _Rect(100, 100, 400, 300)
    move_calls: list[int] = []
    restored_hwnds: list[int] = []

    def fake_save(hwnd: int) -> dict:
        return {
            "hwnd": int(hwnd),
            "pid": 4242,
            "monitor_device": "\\\\.\\DISPLAY1",
            "placement": {"showCmd": 1},
            "rect": phys_rect.to_dict(),
        }

    def fake_move(hwnd, disp, **kw):
        move_calls.append(int(hwnd))
        positions[int(hwnd)] = "vdd"
        return {"ok": True, "saved": fake_save(hwnd), "target_placement": {}, "result_rect": vdd_rect.to_dict()}

    def fake_restore(hwnd, saved, **kw):
        restored_hwnds.append(int(hwnd))
        positions[int(hwnd)] = "physical"
        restored_calls["count"] += 1
        return {"restored": True, "reason": "", "result_rect": saved.get("rect", {})}

    monkeypatch.setattr(vdm, "save_window_state", fake_save)
    monkeypatch.setattr(vdm, "move_window_to_display", fake_move)
    monkeypatch.setattr(vdm, "restore_window", fake_restore)
    monkeypatch.setattr(vdm.api, "enum_windows", lambda: [555, 556])
    monkeypatch.setattr(vdm.api, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(vdm.api, "get_window_rect", lambda hwnd: vdd_rect if positions.get(int(hwnd)) == "vdd" else phys_rect)
    monkeypatch.setattr(vdm.api, "get_window_text", lambda hwnd: {555: "First Window", 556: "Second Window"}.get(int(hwnd), ""))
    monkeypatch.setattr(vdm.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_visible", lambda hwnd: True)
    monkeypatch.setattr(vdm.api, "is_window_cloaked", lambda hwnd: False)
    monkeypatch.setattr(vdm.api, "is_iconic", lambda hwnd: False)
    manager._candidates = {
        "win-22b": _cand(555, 4242, "First Window"),
        "win-22c": _cand(556, 4242, "Second Window"),
    }
    return manager, positions, move_calls, restored_hwnds, restored_calls


def test_detach_window_same_pid_multi_window_not_readopted_or_yielded(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, positions, move_calls, restored_hwnds, restored_calls = _setup_two_same_pid(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    sid = approved["session"]["session_id"]
    assert manager.attach_window("win-22b")["status"] == "approved"
    assert manager.attach_window("win-22c")["status"] == "approved"
    session = manager._get_session(sid)
    assert session.allowed_pids == {4242}
    assert sorted(item["hwnd"] for item in session.moved_windows) == [555, 556]
    assert sorted(move_calls) == [555, 556]

    detached = manager.detach_window("win-22b")
    assert detached["status"] == "detached" and detached["hwnd"] == 555
    assert detached["source"] == "ai"
    assert positions[555] == "physical" and positions[556] == "vdd"
    assert 555 in session.user_returned_hwnds
    assert detached["session"]["returned_windows"] == [555]
    assert "win-22b" in detached["session"]["returned_window_ids"]
    assert [item["hwnd"] for item in detached["session"]["moved_windows"]] == [556]
    assert 555 not in session.allowed_windows and 555 not in session.root_windows
    assert session.allowed_pids == {4242}  # same PID still has window 556 on the VDD
    assert len(session.moved_windows) == 1

    # Evaluation / preview-style re-evaluation must not auto-adopt the returned window or yield.
    moves_before = len(move_calls)
    reasons = manager._evaluate(session)
    assert reasons == [] and session.state == "active"
    assert positions[555] == "physical"
    assert len(move_calls) == moves_before
    assert 555 not in session.allowed_windows

    # Explicit re-attach clears the returned marker and moves the window again.
    reattached = manager.attach_window("win-22b")
    assert reattached["status"] == "approved" and positions[555] == "vdd"
    assert 555 not in session.user_returned_hwnds
    assert manager._evaluate(session) == []
    assert any(item["hwnd"] == 555 and item.get("title") == "First Window" for item in session.public()["moved_windows"])

    released = manager.release_session(sid)
    assert released["restored"] is True
    assert sorted(restored_hwnds) == [555, 555, 556]
    assert restored_calls["count"] == 3
    assert not (tmp_path / "vdd-journal.json").exists()


def test_detach_window_rejects_launched_and_native_vdd_windows(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller import vdd_launcher
    from windows_mcp_isolated.errors import UNSUPPORTED_INTERACTION, WMISError

    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    session = manager._get_session(approved["session"]["session_id"])
    monkeypatch.setattr(
        vdd_launcher,
        "resolve_launch_target",
        lambda **kw: vdd_launcher.LaunchTarget(executable=__import__("pathlib").Path("C:/Tools/notepad.exe"), argv=[], cwd=None),
    )
    monkeypatch.setattr(vdd_launcher, "launch_on_virtual_desktop", lambda target, display, *, wait_timeout=10.0: _fake_launch_result())
    manager.launch(executable="C:\\Tools\\notepad.exe")
    assert any(int(item["hwnd"]) == 7000 for item in session.launched_windows)
    with pytest.raises(WMISError) as exc_launched:
        manager.detach_window("win-1b58")
    assert exc_launched.value.code == UNSUPPORTED_INTERACTION
    assert "close_window" in (exc_launched.value.hint or "")
    assert (exc_launched.value.details or {}).get("reason") == "launched_window"
    assert 7000 in session.allowed_windows
    assert any(int(item["hwnd"]) == 7000 for item in session.launched_windows)

    # A window that already lives on the VDD (not migrated from the physical desktop) is also rejected.
    native_rect = _Rect(2000, 100, 2300, 300)
    monkeypatch.setattr(vdm.api, "enum_windows", lambda: [8000])
    monkeypatch.setattr(vdm.api, "get_window_pid", lambda hwnd: 9999)
    monkeypatch.setattr(vdm.api, "get_class_name", lambda hwnd: "Notepad")
    monkeypatch.setattr(vdm.api, "get_window_text", lambda hwnd: "Native On VDD")
    monkeypatch.setattr(vdm.api, "get_window_rect", lambda hwnd: native_rect)
    allowed = manager._allowed_display_windows(session)
    assert any(int(item["hwnd"]) == 8000 for item in allowed)
    with pytest.raises(WMISError) as exc_native:
        manager.detach_window("win-1f40")
    assert exc_native.value.code == UNSUPPORTED_INTERACTION
    assert (exc_native.value.details or {}).get("reason") == "not_migrated"
    assert 8000 in session.allowed_windows
    assert restored_calls["count"] == 0


def test_request_attach_detach_window_ids_batch(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import WINDOW_NOT_FOUND, WMISError

    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_ids=["win-22b", "win-22c"])
    req = requested["request"]
    assert req["window_count"] == 2 and req["will_move_window"] is True
    assert [item["window_id"] for item in req["windows"]] == ["win-22b", "win-22c"]
    assert [item["hwnd"] for item in req["windows"]] == [555, 556]
    assert req["window_id"] == "win-22b" and req["title"] == "Shared Test"
    assert "_batch" not in req
    approved = _approve_and_wait(manager, req["id"])
    session = approved["session"]
    assert sorted(item["hwnd"] for item in session["moved_windows"]) == [555, 556]
    assert approved["approval"]["state"] == "approved"
    assert manager.release_session(session["session_id"])["restored"] is True
    assert not (tmp_path / "vdd-journal.json").exists()

    # Empty approved desktop; batch attach accepts a JSON-encoded list too.
    empty_req = manager.request_virtual_desktop(scope="interact")
    _approve_and_wait(manager, empty_req["request"]["id"])
    attached = manager.attach_window(window_ids=json.dumps(["win-22b", "win-22c"]))
    assert attached["status"] == "approved" and attached["ok"] is True
    assert attached["attached_count"] == 2 and attached["failed_count"] == 0
    assert [item["window_id"] for item in attached["windows"]] == ["win-22b", "win-22c"]
    assert [item["hwnd"] for item in attached["windows"]] == [555, 556]
    assert all(item["ok"] and item["status"] == "approved" for item in attached["windows"])
    again = manager.attach_window(window_ids=["win-22b", "win-22c"])
    assert again["status"] == "already_allowed" and again["already_allowed_count"] == 2
    assert all(item["ok"] and item["status"] == "already_allowed" for item in again["windows"])

    # Batch detach: valid windows are returned even when another id fails.
    detached = manager.detach_window(window_ids=["win-22b", "win-999", "win-22c"], source="user_click")
    assert detached["status"] == "partial" and detached["ok"] is False
    assert detached["detached_count"] == 2 and detached["failed_count"] == 1
    by_id = {item["window_id"]: item for item in detached["windows"]}
    assert by_id["win-22b"]["ok"] is True and by_id["win-22b"]["status"] == "detached"
    assert by_id["win-22c"]["ok"] is True and by_id["win-22c"]["status"] == "detached"
    assert by_id["win-999"]["ok"] is False and by_id["win-999"]["code"] == WINDOW_NOT_FOUND
    assert detached["source"] == "user_click"
    assert detached["session"]["moved_windows"] == []
    assert detached["session"]["returned_windows"] == [555, 556]
    assert restored_calls["count"] == 4  # 2 from the first release + 2 from this batch detach
    assert not (tmp_path / "vdd-journal.json").exists()

    # Input validation: window_id + window_ids together and empty window_ids are rejected.
    with pytest.raises(ValueError):
        manager.attach_window("win-22b", window_ids=["win-22c"])
    with pytest.raises(ValueError):
        manager.detach_window("win-22b", window_ids=["win-22c"])
    with pytest.raises(ValueError):
        manager.detach_window(window_ids=[])
    with pytest.raises(ValueError):
        manager.request_virtual_desktop(scope="interact", window_id="win-22b", window_ids=["win-22c"])

    # All candidates are validated before any pending state is created.
    manager.release_all()  # drop the still-active empty VDD session first
    with pytest.raises(WMISError) as exc_missing:
        manager.request_virtual_desktop(scope="interact", window_ids=["win-22b", "win-999"])
    assert exc_missing.value.code == WINDOW_NOT_FOUND
    assert manager._pending is None
    status = manager.status_snapshot()
    assert status["pending_request"] is None


def test_request_window_ids_partial_migration_failure_keeps_attached_windows(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch)
    original_move = vdm.move_window_to_display

    def flaky_move(hwnd, disp, **kw):
        if int(hwnd) == 556:
            raise vdm.WindowMoveError("move failed", reason="move_timeout", result={})
        return original_move(hwnd, disp, **kw)

    monkeypatch.setattr(vdm, "move_window_to_display", flaky_move)
    requested = manager.request_virtual_desktop(scope="interact", window_ids=["win-22b", "win-22c"])
    approved = _approve_and_wait(manager, requested["request"]["id"])
    session = approved["session"]
    assert approved["approval"]["state"] == "approved"
    assert [item["hwnd"] for item in session["moved_windows"]] == [555]
    live = manager._get_session(session["session_id"])
    assert 555 in live.allowed_windows and 556 not in live.allowed_windows
    assert not any(int(item.get("hwnd", 0)) == 556 for item in live.moved_windows)
    assert restored_calls["count"] == 0
    assert manager.release_session(session["session_id"])["restored"] is True
    assert restored_calls["count"] == 1
    assert not (tmp_path / "vdd-journal.json").exists()


def test_attach_window_batch_reports_individual_failures(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, moved, restored_calls, _ = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact")
    _approve_and_wait(manager, requested["request"]["id"])
    original_move = vdm.move_window_to_display

    def flaky_move(hwnd, disp, **kw):
        if int(hwnd) == 556:
            raise vdm.WindowMoveError("move failed", reason="move_timeout", result={})
        return original_move(hwnd, disp, **kw)

    monkeypatch.setattr(vdm, "move_window_to_display", flaky_move)
    result = manager.attach_window(window_ids=["win-22b", "win-22c"])
    assert result["status"] == "partial" and result["ok"] is False
    assert result["attached_count"] == 1 and result["failed_count"] == 1
    by_id = {item["window_id"]: item for item in result["windows"]}
    assert by_id["win-22b"]["ok"] is True and by_id["win-22b"]["status"] == "approved"
    assert by_id["win-22c"]["ok"] is False and by_id["win-22c"]["status"] == "failed"
    assert "move failed" in by_id["win-22c"]["error"]
    session = manager._get_session("vdd1")
    assert 555 in session.allowed_windows and 556 not in session.allowed_windows
    assert [item["hwnd"] for item in session.moved_windows] == [555]
