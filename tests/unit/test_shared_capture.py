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



def test_sharewindow_rejects_auto_and_virtual_placement(monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.errors import INVALID_ARGUMENT, WMISError

    manager, _ = _make_manager(monkeypatch, [(1, 2, 3)], vdd_mode="prefer")
    monkeypatch.setattr(manager, "_candidate", lambda wid: {"hwnd": 555, "pid": 4242, "exe": "msedge.exe", "title": "T", "class_name": "Chrome_WidgetWin_1", "rect": {}})
    for placement in ("auto", "virtual"):
        with pytest.raises(WMISError) as excinfo:
            manager.request_share("win-1", "", "observe", placement)
        assert excinfo.value.code == INVALID_ARGUMENT
        assert "VirtualDesktop" in str(excinfo.value)
    requested = manager.request_share("win-1", "", "observe")
    req = requested["request"]
    assert req["placement"] == "keep"
    assert req["route"] == "shared-desktop"
    assert req["share_mode"] == "window"
    assert req["will_move_window"] is False
    assert req["will_share_full_display"] is False
    assert req["fallback_reason"] == ""
