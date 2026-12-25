"""Unit tests for the isolated-desktop active-window metadata used by the monitor."""

from __future__ import annotations

from types import SimpleNamespace

from windows_mcp_isolated.runtime import worker
from windows_mcp_isolated.runtime.capture import CaptureResult


def _result() -> CaptureResult:
    return CaptureResult(
        png=b"",
        width=64,
        height=48,
        origin_x=0,
        origin_y=0,
        scale=1.0,
        capture_width=64,
        capture_height=48,
        windows=[],
        failed_windows=[],
        displays=[],
        pointer={},
    )


def test_select_active_hwnd_prefers_foreground_then_last_focus_then_topmost() -> None:
    assert worker._select_active_hwnd(22, 11, [11, 22, 33]) == 22
    # Foreground not in the visible list: fall back to the last AI-focused window.
    assert worker._select_active_hwnd(999, 33, [11, 22, 33]) == 33
    # Neither valid: topmost visible window.
    assert worker._select_active_hwnd(0, 999, [11, 22]) == 11
    assert worker._select_active_hwnd(0, 0, []) == 0


def test_runtime_active_hwnd_uses_foreground_then_last_focus_then_registry(monkeypatch) -> None:
    runtime = object.__new__(worker.WorkerRuntime)
    runtime._last_focus_hwnd = 22
    runtime.registry = SimpleNamespace(
        list_windows=lambda: [SimpleNamespace(hwnd=11), SimpleNamespace(hwnd=22), SimpleNamespace(hwnd=33)]
    )
    monkeypatch.setattr(worker.api, "get_foreground_window", lambda: 11)
    assert runtime._active_hwnd() == 11

    monkeypatch.setattr(worker.api, "get_foreground_window", lambda: 0)
    assert runtime._active_hwnd() == 22

    runtime._last_focus_hwnd = 0
    assert runtime._active_hwnd() == 11


def test_capture_result_meta_carries_active_hwnd() -> None:
    result = _result()
    assert result.meta()["active_hwnd"] == 0
    result.active_hwnd = 77
    assert result.meta()["active_hwnd"] == 77


def test_preview_window_activate_updates_last_focus_hwnd() -> None:
    runtime = object.__new__(worker.WorkerRuntime)
    runtime._input_epoch = 0
    runtime._last_focus_hwnd = 0
    runtime.input_router = SimpleNamespace(
        preview_input=lambda params: {"ok": True, "op": "activate", "hwnd": int(params["hwnd"])}
    )
    result = runtime.handle("preview.input", {"action": "window", "op": "activate", "hwnd": 99})
    assert result["ok"] is True and runtime._last_focus_hwnd == 99
    # A non-window preview input must not change the tracked active window.
    runtime.input_router = SimpleNamespace(preview_input=lambda params: {"ok": True, "op": "pointer"})
    runtime.handle("preview.input", {"action": "pointer", "event": "move"})
    assert runtime._last_focus_hwnd == 99


def test_preview_and_compose_capture_set_active_hwnd(monkeypatch) -> None:
    runtime = object.__new__(worker.WorkerRuntime)
    runtime.config = {
        "preview_max_width": 0,
        "preview_jpeg_quality": 70,
        "screenshot_scale": 1.0,
        "max_image_size": (1920, 1080),
    }
    runtime._preview_fps = 10.0
    runtime._input_epoch = 0
    runtime._preview_push_event = None
    runtime.input_router = SimpleNamespace(ai_pointer_state=lambda: {"visible": False})
    runtime.diag = SimpleNamespace(inc=lambda *_a, **_k: None, observe=lambda *_a, **_k: None, counter=lambda *_a, **_k: 1)

    def _fake_render(**_kwargs):
        return _result()

    runtime.pipeline = SimpleNamespace(render=_fake_render)
    monkeypatch.setattr(runtime, "_active_hwnd", lambda: 77)
    preview = runtime._preview_capture_impl({})
    assert preview.active_hwnd == 77
    assert preview.fullscreen is True
    assert preview.meta()["active_hwnd"] == 77

    composed = runtime.handle("capture.compose", {})
    assert composed.active_hwnd == 77
    assert composed.meta()["active_hwnd"] == 77
