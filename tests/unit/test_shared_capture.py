"""Unit tests for shared-window capture strategy (direct top-level PrintWindow)."""

from __future__ import annotations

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

    if wgc_ok:
        class _FakeWgc:
            def __init__(self, *a, **k):
                self.closed = False
                self.error = None

            def wait_for_frame(self, timeout):
                return True

            def latest_frame(self, max_age_s=None):
                return object()

            def close(self):
                self.closed = True
    else:
        class _FakeWgc:
            def __init__(self, *a, **k):
                raise RuntimeError("no wgc in unit test")

    monkeypatch.setattr(wgc_mod, "WgcSession", _FakeWgc)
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


def test_vdd_prefer_routes_to_virtual_desktop_when_wgc_works(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    manager, moved, restored_calls = _setup_vdd_manager(tmp_path, monkeypatch, wgc_ok=True)
    requested = manager.request_share("win-22b", "vdd test", "observe", "auto")
    assert requested["status"] == "pending_user_approval"
    assert requested["request"]["placement"] == "virtual"
    assert requested["request"]["route"] == "shared-vdd"
    assert requested["request"]["will_move_window"] is True
    assert any("MttVDD" in item for item in requested["request"]["limitations"])
    approved = manager.approve_share(requested["request"]["id"])
    assert approved["status"] == "approved"
    session = approved["session"]
    assert session["placement"] == "virtual"
    assert session["capture_backend"] == "wgc"
    assert session["route"] == "shared-vdd"
    assert session["route_name"] == "虚拟桌面 (Route 3, VDD)"
    assert session["fallback_reason"] == ""
    assert session["rect"]["left"] == 1920
    assert moved["value"] is True
    assert restored_calls["count"] == 0
    journal_path = tmp_path / "vdd-journal.json"
    assert journal_path.exists()
    entries = json.loads(journal_path.read_text(encoding="utf-8"))
    assert entries and entries[0]["share_id"] == session["share_id"] and entries[0]["phase"] == "placed"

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
    approved = manager.approve_share(requested["request"]["id"])
    assert approved["status"] == "approved"
    session = approved["session"]
    assert session["placement"] == "physical"
    assert session["capture_backend"] == "printwindow"
    assert session["route"] == "shared-desktop"
    assert session["fallback_reason"] == "wgc_unavailable"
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
    approved = manager.approve_share(req["id"])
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
