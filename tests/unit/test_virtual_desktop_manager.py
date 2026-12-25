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
