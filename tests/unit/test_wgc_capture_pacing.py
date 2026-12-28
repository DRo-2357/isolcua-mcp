"""Unit tests for WGC frame conversion, sequence ids and Python-side pacing."""
from __future__ import annotations

import threading
import time
from typing import Any

import numpy as np
import pytest

from windows_mcp_isolated.runtime import wgc_capture as wgc_mod


class _FakeControl:
    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


class _FakeCapture:
    instances: list["_FakeCapture"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.handlers: dict[str, Any] = {}
        self.control: _FakeControl | None = None
        _FakeCapture.instances.append(self)

    def event(self, fn):
        self.handlers[fn.__name__] = fn
        return fn

    def start_free_threaded(self):
        self.control = _FakeControl()
        return self.control


class _FakeFrame:
    def __init__(self, buf: Any, timespan: int = 0) -> None:
        self.frame_buffer = buf
        self.timespan = timespan


@pytest.fixture
def fake_capture(monkeypatch: pytest.MonkeyPatch):
    import windows_capture

    _FakeCapture.instances.clear()
    monkeypatch.setattr(windows_capture, "WindowsCapture", _FakeCapture)
    clock = {"now": 0.0}
    monkeypatch.setattr(wgc_mod.time, "monotonic", lambda: clock["now"])
    return _FakeCapture.instances, clock


def _bgra(h: int = 4, w: int = 4) -> np.ndarray:
    arr = np.zeros((h, w, 4), dtype=np.uint8)
    arr[:, :, 0] = 10
    arr[:, :, 1] = 20
    arr[:, :, 2] = 30
    arr[:, :, 3] = 255
    return arr


@pytest.mark.parametrize(
    ("cls", "init_kwargs", "capture_key", "capture_val"),
    [
        (wgc_mod.WgcMonitorSession, {"monitor_index": 2}, "monitor_index", 2),
        (wgc_mod.WgcSession, {"hwnd": 12345}, "window_hwnd", 12345),
    ],
)
def test_wgc_frames_have_seq_and_unthrottled_default(fake_capture, cls, init_kwargs, capture_key, capture_val) -> None:
    captures, clock = fake_capture
    session = cls(**init_kwargs, minimum_update_interval_ms=None)
    capture = captures[-1]
    assert capture.kwargs[capture_key] == capture_val
    assert capture.kwargs["minimum_update_interval"] is None
    cb = capture.handlers["on_frame_arrived"]
    for i in range(3):
        clock["now"] = i * 0.005
        cb(_FakeFrame(_bgra(i + 2, i + 3), timespan=i), capture.control)
    frame = session.latest_frame()
    assert frame is not None and frame.seq == 3
    assert frame.width == 5 and frame.height == 4
    assert frame.bgr.shape == (4, 5, 3)
    health = session.health()
    assert health["seq"] == 3
    assert health["callback_frames"] == 3 and health["accepted_frames"] == 3
    assert health["max_fps"] is None
    assert session.error is None
    session.close()
    assert capture.control.stopped is True


def test_frame_buffer_conversion_shapes_correctness_and_ownership() -> None:
    bgra = _bgra(3, 5)
    bgr = wgc_mod._frame_buffer_to_bgr(np, bgra)
    assert bgr.shape == (3, 5, 3) and bgr.flags["C_CONTIGUOUS"]
    assert tuple(int(v) for v in bgr[0, 0]) == (10, 20, 30)
    # Output owns its memory: mutating the callback buffer must not change it.
    bgra[:, :, 0] = 99
    assert tuple(int(v) for v in bgr[0, 0]) == (10, 20, 30)

    # Non-contiguous padded BGRA rows.
    base = np.zeros((3, 6, 4), dtype=np.uint8)
    base[:, :, 0] = 1
    base[:, :, 1] = 2
    base[:, :, 2] = 3
    base[:, :, 3] = 255
    padded = base[:, :4, :]
    assert not padded.flags["C_CONTIGUOUS"]
    out = wgc_mod._frame_buffer_to_bgr(np, padded)
    assert out.shape == (3, 4, 3)
    assert tuple(int(v) for v in out[0, 0]) == (1, 2, 3)
    base[:, :, 0] = 77
    assert tuple(int(v) for v in out[0, 0]) == (1, 2, 3)

    # 3-channel source is copied once, still owned.
    rgb_free = np.zeros((2, 3, 3), dtype=np.uint8)
    rgb_free[:, :, 0] = 5
    out3 = wgc_mod._frame_buffer_to_bgr(np, rgb_free)
    rgb_free[:, :, 0] = 200
    assert out3.shape == (2, 3, 3) and int(out3[0, 0, 0]) == 5

    # 2D / single-channel input is expanded to BGR.
    gray = np.full((2, 4), 42, dtype=np.uint8)
    out_gray = wgc_mod._frame_buffer_to_bgr(np, gray)
    assert out_gray.shape == (2, 4, 3)
    assert tuple(int(v) for v in out_gray[0, 0]) == (42, 42, 42)

    with pytest.raises(ValueError):
        wgc_mod._frame_buffer_to_bgr(np, np.zeros((2, 2, 2, 2), dtype=np.uint8))
    with pytest.raises(ValueError):
        wgc_mod._frame_buffer_to_bgr(np, np.zeros((2, 2, 2), dtype=np.uint8))


def test_pacing_60hz_accepts_about_30fps_then_runtime_changes(fake_capture, monkeypatch: pytest.MonkeyPatch) -> None:
    captures, clock = fake_capture
    session = wgc_mod.WgcMonitorSession(2, minimum_update_interval_ms=None)
    cb = captures[-1].handlers["on_frame_arrived"]
    buf = _bgra()
    clock["now"] = 0.0
    cb(_FakeFrame(buf), captures[-1].control)  # first frame always accepted
    assert session.latest_frame().seq == 1
    session.set_max_fps(30.0)
    accepted = 1
    for i in range(1, 121):  # 60 Hz for 2.0 s
        clock["now"] = i / 60.0
        cb(_FakeFrame(buf), captures[-1].control)
    accepted = session._accepted_frames
    assert 58 <= accepted <= 64, accepted
    assert session.latest_frame().seq == accepted
    assert session.health()["max_fps"] == 30.0

    session.set_max_fps(10.0)
    before = session._accepted_frames
    start = clock["now"]
    for i in range(1, 61):  # +1.0 s
        clock["now"] = start + i / 60.0
        cb(_FakeFrame(buf), captures[-1].control)
    assert 9 <= session._accepted_frames - before <= 11
    session.set_max_fps(5.0)
    before = session._accepted_frames
    start = clock["now"]
    for i in range(1, 61):  # +1.0 s
        clock["now"] = start + i / 60.0
        cb(_FakeFrame(buf), captures[-1].control)
    assert 4 <= session._accepted_frames - before <= 6
    session.set_max_fps(None)
    before = session._accepted_frames
    start = clock["now"]
    for i in range(1, 11):  # +10 callbacks at 60 Hz
        clock["now"] = start + i / 60.0
        cb(_FakeFrame(buf), captures[-1].control)
    assert session._accepted_frames - before == 10
    for bad in (0, 0.0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            session.set_max_fps(bad)
    session.close()


def test_throttled_callback_skips_conversion_and_preserves_latest(fake_capture, monkeypatch: pytest.MonkeyPatch) -> None:
    captures, clock = fake_capture
    session = wgc_mod.WgcMonitorSession(2, minimum_update_interval_ms=None)
    cb = captures[-1].handlers["on_frame_arrived"]
    buf = _bgra()
    clock["now"] = 0.0
    cb(_FakeFrame(buf), captures[-1].control)
    first = session.latest_frame()
    assert first is not None and first.seq == 1
    calls = {"n": 0}
    orig = wgc_mod._frame_buffer_to_bgr

    def counted(np_mod, buf_arg):
        calls["n"] += 1
        return orig(np_mod, buf_arg)

    monkeypatch.setattr(wgc_mod, "_frame_buffer_to_bgr", counted)
    session.set_max_fps(5.0)
    clock["now"] = 0.01  # too soon
    cb(_FakeFrame(buf), captures[-1].control)
    assert calls["n"] == 0
    assert session.latest_frame() is first and session.latest_frame().seq == 1
    assert session._callback_frames == 2 and session._accepted_frames == 1
    clock["now"] = 0.20
    cb(_FakeFrame(buf), captures[-1].control)
    assert calls["n"] == 1
    assert session.latest_frame().seq == 2 and session._accepted_frames == 2


def test_callback_conversion_error_sets_error_and_keeps_latest(fake_capture) -> None:
    captures, clock = fake_capture
    session = wgc_mod.WgcMonitorSession(2, minimum_update_interval_ms=None)
    cb = captures[-1].handlers["on_frame_arrived"]
    clock["now"] = 0.0
    cb(_FakeFrame(_bgra()), captures[-1].control)
    first = session.latest_frame()
    assert first is not None and first.seq == 1 and session.error is None
    clock["now"] = 0.1
    cb(_FakeFrame(np.zeros((2, 2, 2, 2), dtype=np.uint8)), captures[-1].control)
    assert session.error is not None and "frame callback failed" in session.error
    assert session.latest_frame() is first
    assert session.health()["error"] == session.error
    session.close()
