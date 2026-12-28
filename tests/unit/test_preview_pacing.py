"""Unit tests for preview hot-path pacing, frame-seq dedupe and fps synchronization."""
from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller import virtual_desktop_manager as vdm_mod
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.controller.virtual_desktop_manager import (
    PREVIEW_MAINTENANCE_INTERVAL_S,
    VirtualDesktopManager,
    VirtualDesktopSession,
)
from windows_mcp_isolated.preview import server as preview_mod
from windows_mcp_isolated.preview.server import PreviewServer, ROUTE_VDD


def _wait_for(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "timed out waiting for preview condition"


def _settings(tmp_path: Path, *, fps: float = 30.0) -> Settings:
    return Settings(
        preview=True,
        monitor=False,
        preview_fps=fps,
        preview_resolution="720p",
        preview_jpeg_quality=70,
        runtime_dir=tmp_path / "runtime",
    )


def test_preview_raw_caches_allowed_windows_and_limits_evaluate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = VirtualDesktopManager(_settings(tmp_path))
    session = VirtualDesktopSession(
        session_id="v1",
        display={
            "device": "\\\\.\\DISPLAY2",
            "rect": {"left": 0, "top": 0, "right": 4, "bottom": 4, "width": 4, "height": 4},
            "safe": True,
        },
    )
    manager._sessions["v1"] = session
    calls = {"evaluate": 0, "allowed": 0, "capture": 0}
    allowed = [{"hwnd": 1, "pid": 2, "class_name": "TestWindow", "title": "Original", "rect": {}}]

    def fake_eval(s):
        calls["evaluate"] += 1
        return []

    def fake_allowed(s):
        calls["allowed"] += 1
        return [dict(item) for item in allowed]

    def fake_capture(s, rect, w, h):
        calls["capture"] += 1
        return np.zeros((4, 4, 3), dtype=np.uint8), rect, "wgc-monitor", 0.001, 7, 1234.5

    monkeypatch.setattr(manager, "_evaluate", fake_eval)
    monkeypatch.setattr(manager, "_allowed_display_windows", fake_allowed)
    monkeypatch.setattr(manager, "_capture_source_bgr", fake_capture)

    first = manager.preview_raw("v1")
    assert calls == {"evaluate": 1, "allowed": 1, "capture": 1}
    assert first["frame_seq"] == 7 and first["frame_timestamp"] == 1234.5
    meta = first["meta"]
    assert meta["frame_seq"] == 7 and meta["frame_timestamp"] == 1234.5
    assert meta["allowed_windows"] == allowed
    # Returned metadata must not expose the internal cache list/dicts.
    meta["allowed_windows"][0]["title"] = "mutated"
    second = manager.preview_raw("v1")
    assert second["meta"]["allowed_windows"][0]["title"] == "Original"
    assert calls == {"evaluate": 1, "allowed": 1, "capture": 2}

    # After the maintenance interval expires, the next preview_raw refreshes the cache.
    session.preview_last_eval_at = time.monotonic() - PREVIEW_MAINTENANCE_INTERVAL_S - 0.01
    allowed[0]["title"] = "Updated"
    third = manager.preview_raw("v1")
    assert calls["evaluate"] == 2 and calls["allowed"] == 2
    assert third["meta"]["allowed_windows"][0]["title"] == "Updated"


def test_preview_raw_known_seq_fast_path_skips_capture_and_resize(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = VirtualDesktopManager(_settings(tmp_path))
    session = VirtualDesktopSession(
        session_id="v1",
        display={
            "device": "\\\\.\\DISPLAY2",
            "rect": {"left": 0, "top": 0, "right": 4, "bottom": 4, "width": 4, "height": 4},
            "safe": True,
        },
        preview_last_eval_at=time.monotonic(),
    )
    manager._sessions["v1"] = session
    monkeypatch.setattr(manager, "_evaluate", lambda s: [])
    monkeypatch.setattr(manager, "_allowed_display_windows", lambda s: [])
    monkeypatch.setattr(manager, "_capture_source_bgr", lambda *a, **k: (_ for _ in ()).throw(AssertionError("capture must not run")))
    frame = SimpleNamespace(
        bgr=np.zeros((4, 4, 3), dtype=np.uint8),
        width=4,
        height=4,
        seq=9,
        timestamp=time.time(),
    )

    class FakeWgc:
        closed = False
        error = None

        def latest_frame(self, max_age_s=None):
            return frame

    session.wgc_session = FakeWgc()
    result = manager.preview_raw("v1", max_width=2, max_height=2, known_seq=9)
    assert result["reused"] is True and result["bgr"] is None
    assert result["frame_seq"] == 9
    assert result["meta"]["preview_width"] == 2 and result["meta"]["preview_height"] == 2
    assert result["meta"]["frame_seq"] == 9

    # A different known_seq falls back to the normal capture path (which is stubbed to fail).
    from windows_mcp_isolated.errors import CAPTURE_UNAVAILABLE, WMISError

    with pytest.raises(WMISError) as excinfo:
        manager.preview_raw("v1", max_width=2, max_height=2, known_seq=8)
    assert excinfo.value.code == CAPTURE_UNAVAILABLE


def test_session_set_preview_fps_syncs_managers_and_isolates_errors(tmp_path: Path) -> None:
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path / "runtime"))
    shared_calls: list[float] = []
    vdd_calls: list[float] = []
    monkeypatch_shared = lambda fps: shared_calls.append(float(fps))
    session.shared.set_preview_fps = monkeypatch_shared  # type: ignore[method-assign]

    def raising_vdd(fps: float) -> None:
        raise RuntimeError("wgc setter failed")

    session.virtual_desktop.set_preview_fps = raising_vdd  # type: ignore[method-assign]
    status = session.set_preview_fps(30)
    assert status["preview"]["fps_target"] == 30.0
    assert shared_calls == [30.0]

    def ok_vdd(fps: float) -> None:
        vdd_calls.append(float(fps))

    session.virtual_desktop.set_preview_fps = ok_vdd  # type: ignore[method-assign]
    session.set_preview_fps(5)
    assert vdd_calls == [5.0] and shared_calls == [30.0, 5.0]


@pytest.mark.parametrize("fps", [30.0, 10.0, 5.0])
def test_manager_set_preview_fps_updates_active_wgc_and_start_uses_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fps: float) -> None:
    manager = VirtualDesktopManager(_settings(tmp_path))
    calls: list[Any] = []

    class FakeWgc:
        def set_max_fps(self, value):
            calls.append(value)

    session = VirtualDesktopSession(session_id="v1", wgc_session=FakeWgc(), display={"rect": {"width": 8, "height": 8}})
    manager._sessions["v1"] = session
    manager.set_preview_fps(fps)
    expected = None if fps >= 30.0 else fps
    assert calls == [expected]

    # Starting a new monitor WGC uses the manager's current cap and no Windows interval throttle.
    init_calls: dict[str, Any] = {}
    frame = SimpleNamespace(bgr=np.zeros((8, 8, 3), dtype=np.uint8), width=8, height=8, seq=1, timestamp=time.time())

    class FakeMonitorWgc:
        closed = False
        error = None

        def __init__(self, monitor_index, **kwargs):
            init_calls.update({"monitor_index": monitor_index, **kwargs})

        def set_max_fps(self, value):
            init_calls["max_fps"] = value

        def wait_for_frame(self, timeout):
            return True

        def latest_frame(self, max_age_s=None):
            return frame

        def close(self):
            self.closed = True

    import windows_mcp_isolated.runtime.wgc_capture as wgc_mod

    monkeypatch.setattr(wgc_mod, "WgcMonitorSession", FakeMonitorWgc)
    session.wgc_session = None
    session.vdd_monitor_index = 2
    manager._sessions["v2"] = session
    assert manager._start_monitor_wgc(session) is True
    assert init_calls["monitor_index"] == 2
    assert init_calls["minimum_update_interval_ms"] is None
    assert init_calls["max_fps"] == expected


def test_shared_manager_set_preview_fps_updates_active_wgc(tmp_path: Path) -> None:
    from windows_mcp_isolated.controller.shared_desktop import SharedDesktopManager, SharedSession

    manager = SharedDesktopManager(_settings(tmp_path))
    calls: list[Any] = []

    class FakeWgc:
        def set_max_fps(self, value):
            calls.append(value)

    session = SharedSession(
        share_id="s1",
        window_id="win-1",
        hwnd=555,
        pid=4242,
        exe="test.exe",
        class_name="TestWindow",
        title="Test",
        scope="interact",
        wgc_session=FakeWgc(),
    )
    manager._sessions["s1"] = session
    manager.set_preview_fps(30.0)
    manager.set_preview_fps(10.0)
    manager.set_preview_fps(5.0)
    manager.set_preview_fps(99.0)  # invalid ignored
    assert calls == [None, 10.0, 5.0]


class FakeGate:
    def __init__(self) -> None:
        self.state = SimpleNamespace(value="idle")


class FakeSession:
    def __init__(self, vdd: Any, *, fps: float = 30.0) -> None:
        self.shared = SimpleNamespace(active_sessions=lambda: [])
        self.virtual_desktop = vdd
        self.gate = FakeGate()
        self.preview_fps = float(fps)
        self.preview_resolution = "720p"

    def set_preview_runtime(self, **fields: Any) -> None:
        self.preview_runtime = fields


class FakeVddManager:
    def __init__(self) -> None:
        self.session = VirtualDesktopSession(session_id="vdd1")
        self.seq = 1
        self.calls: list[Any] = []
        self.known_seqs: list[Any] = []

    def active_sessions(self):
        return [self.session]

    def preview_raw(self, session_id: str, *, max_width=None, max_height=None, known_seq=None):
        self.calls.append(session_id)
        self.known_seqs.append(known_seq)
        meta = {
            "source": "shared",
            "route": "shared-vdd",
            "route_name": "虚拟桌面 (Route 3, VDD 整屏共享)",
            "share_mode": "virtual-display",
            "virtual_display": True,
            "share_id": session_id,
            "session_id": session_id,
            "width": 8,
            "height": 8,
            "capture_width": 8,
            "capture_height": 8,
            "pointer": {},
        }
        if known_seq is not None and int(known_seq) == int(self.seq):
            return {"meta": meta, "bgr": None, "frame_seq": self.seq, "frame_timestamp": 123.0, "reused": True}
        bgr = np.full((8, 8, 3), self.seq % 250, dtype=np.uint8)
        bgr[0, 0] = (self.seq * 7) % 255
        return {"meta": meta, "bgr": bgr, "frame_seq": self.seq, "frame_timestamp": 123.0}


class LegacyVddManager(FakeVddManager):
    def preview_raw(self, session_id: str, *, max_width=None, max_height=None, known_seq=None):
        self.calls.append(session_id)
        self.known_seqs.append(known_seq)
        meta = {
            "source": "shared",
            "route": "shared-vdd",
            "route_name": "虚拟桌面 (Route 3, VDD 整屏共享)",
            "share_mode": "virtual-display",
            "virtual_display": True,
            "share_id": session_id,
            "session_id": session_id,
            "width": 8,
            "height": 8,
            "capture_width": 8,
            "capture_height": 8,
            "pointer": {},
        }
        return {"meta": meta, "bgr": np.full((8, 8, 3), 77, dtype=np.uint8)}


class FakeWebSocket:
    def __init__(self) -> None:
        self.frames: list[tuple[dict[str, Any], bytes]] = []
        self._pending_json: dict[str, Any] | None = None

    async def send_json(self, message: dict[str, Any]) -> None:
        self._pending_json = message

    async def send_bytes(self, data: bytes) -> None:
        if self._pending_json is not None:
            self.frames.append((self._pending_json, data))
            self._pending_json = None


def _start_loop(server: PreviewServer) -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="test-preview-loop", daemon=True)
    thread.start()
    server._loop = loop
    return loop


def _stop(server: PreviewServer, thread: threading.Thread, loop: asyncio.AbstractEventLoop) -> None:
    server._stop_event.set()
    server._shared_wake.set()
    thread.join(timeout=2.0)
    loop.call_soon_threadsafe(loop.stop)
    time.sleep(0.02)
    try:
        loop.close()
    except Exception:
        pass


def test_shared_preview_loop_dedupes_by_frame_seq_and_reencodes_on_resubscribe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = FakeVddManager()
    server = PreviewServer(FakeSession(manager), _settings(tmp_path, fps=30.0))
    loop = _start_loop(server)
    ws = FakeWebSocket()
    server._clients["monitor-1"] = ws  # type: ignore[assignment]
    server._viewer_sources["monitor-1"] = {"active": True, "route": ROUTE_VDD, "source": "shared", "share_id": "vdd1"}

    encode_calls = {"n": 0}
    orig_imencode = preview_mod.cv2.imencode

    def counted_imencode(*args, **kwargs):
        encode_calls["n"] += 1
        return orig_imencode(*args, **kwargs)

    md5_calls = {"n": 0}

    class HashProxy:
        def md5(self, *args, **kwargs):
            md5_calls["n"] += 1
            return hashlib.md5(*args, **kwargs)

    monkeypatch.setattr(preview_mod.cv2, "imencode", counted_imencode)
    monkeypatch.setattr(preview_mod, "hashlib", HashProxy())
    thread = threading.Thread(target=server._shared_preview_loop, name="test-shared-preview", daemon=True)
    thread.start()
    try:
        _wait_for(lambda: len(ws.frames) >= 3)
        first_meta, first_data = ws.frames[0]
        assert first_meta["meta"]["unchanged"] is False
        assert first_meta["meta"]["frame_seq"] == 1
        assert encode_calls["n"] == 1
        assert md5_calls["n"] == 0
        # Subsequent keeps for the same WGC frame_seq reuse last_jpeg, no MD5/JPEG work.
        repeated = [m for m, _ in ws.frames[1:] if m["meta"].get("frame_seq") == 1]
        assert repeated, ws.frames
        assert repeated[-1]["meta"]["unchanged"] is True
        assert all(d == first_data for m, d in ws.frames[1:] if m["meta"].get("frame_seq") == 1)
        assert encode_calls["n"] == 1
        assert md5_calls["n"] == 0
        assert 1 in manager.known_seqs and None in manager.known_seqs

        # New capture sequence encodes once and is marked as a new picture.
        manager.seq = 2
        _wait_for(lambda: any(m["meta"].get("frame_seq") == 2 for m, _ in ws.frames))
        new_frames = [(m, d) for m, d in ws.frames if m["meta"].get("frame_seq") == 2]
        assert new_frames[0][0]["meta"]["unchanged"] is False
        assert new_frames[0][1] != first_data
        assert encode_calls["n"] == 2

        # Subscription resend clears frame_seq state; the same seq is encoded again for the new viewer.
        server._shared_resend = True
        server._shared_wake.set()
        _wait_for(lambda: encode_calls["n"] >= 3)
        assert any(m["meta"].get("unchanged") is False and m["meta"].get("frame_seq") == 2 for m, _ in ws.frames[3:])
        assert md5_calls["n"] == 0
    finally:
        _stop(server, thread, loop)


def test_shared_preview_loop_legacy_no_seq_still_uses_md5_and_reuses_jpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = LegacyVddManager()
    server = PreviewServer(FakeSession(manager), _settings(tmp_path, fps=30.0))
    loop = _start_loop(server)
    ws = FakeWebSocket()
    server._clients["monitor-1"] = ws  # type: ignore[assignment]
    server._viewer_sources["monitor-1"] = {"active": True, "route": ROUTE_VDD, "source": "shared", "share_id": "vdd1"}
    encode_calls = {"n": 0}
    md5_calls = {"n": 0}
    orig_imencode = preview_mod.cv2.imencode

    def counted_imencode(*args, **kwargs):
        encode_calls["n"] += 1
        return orig_imencode(*args, **kwargs)

    class HashProxy:
        def md5(self, *args, **kwargs):
            md5_calls["n"] += 1
            return hashlib.md5(*args, **kwargs)

    monkeypatch.setattr(preview_mod.cv2, "imencode", counted_imencode)
    monkeypatch.setattr(preview_mod, "hashlib", HashProxy())
    thread = threading.Thread(target=server._shared_preview_loop, name="test-shared-preview-legacy", daemon=True)
    thread.start()
    try:
        _wait_for(lambda: len(ws.frames) >= 3)
        assert encode_calls["n"] == 1
        assert md5_calls["n"] >= 3
        assert ws.frames[0][0]["meta"]["unchanged"] is False
        assert ws.frames[1][0]["meta"]["unchanged"] is True
        assert ws.frames[0][1] == ws.frames[1][1]
    finally:
        _stop(server, thread, loop)
