"""Regression tests for the shared/VDD preview loop and route-aware viewer subscriptions."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.virtual_desktop_manager import VirtualDesktopSession
from windows_mcp_isolated.preview.server import PreviewServer, ROUTE_ISOLATED, ROUTE_SHARED, ROUTE_VDD


def _settings(tmp_path: Path, *, fps: float = 10.0) -> Settings:
    return Settings(
        preview=True,
        monitor=False,
        preview_fps=fps,
        preview_resolution="720p",
        preview_jpeg_quality=70,
        runtime_dir=tmp_path / "runtime",
    )


class FakeGate:
    def __init__(self, state: str = "idle") -> None:
        self.state = SimpleNamespace(value=state)


class FakeSession:
    def __init__(self, shared: Any, vdd: Any, *, state: str = "idle", fps: float = 10.0) -> None:
        self.shared = shared
        self.virtual_desktop = vdd
        self.gate = FakeGate(state)
        self.preview_fps = float(fps)
        self.preview_resolution = "720p"

    def set_preview_runtime(self, **fields: Any) -> None:
        self.preview_runtime = fields


class FakeSharedManager:
    def __init__(self, sessions: list[Any], *, errors: set[str] | None = None) -> None:
        self.sessions = sessions
        self.errors = errors or set()
        self.calls: list[str] = []

    def active_sessions(self) -> list[Any]:
        return list(self.sessions)

    def preview_raw(self, session_id: str, *, max_width: int | None = None, max_height: int | None = None) -> dict[str, Any]:
        self.calls.append(session_id)
        if session_id in self.errors:
            raise RuntimeError(f"capture failed for {session_id}")
        color = 60 if session_id == "s1" else 180
        bgr = np.full((12, 20, 3), color, dtype=np.uint8)
        bgr[0, 0] = (len(self.calls) + color) % 255
        return {
            "meta": {
                "source": "shared",
                "route": "shared-desktop",
                "share_id": session_id,
                "title": f"窗口 {session_id}",
                "width": 20,
                "height": 12,
                "capture_width": 20,
                "capture_height": 12,
                "pointer": {},
            },
            "bgr": bgr,
        }


class FakeVddManager:
    def __init__(self, sessions: list[VirtualDesktopSession], *, error: bool = False) -> None:
        self.sessions = sessions
        self.error = error
        self.calls: list[str] = []

    def active_sessions(self) -> list[Any]:
        return list(self.sessions)

    def preview_raw(self, session_id: str, *, max_width: int | None = None, max_height: int | None = None) -> dict[str, Any]:
        self.calls.append(session_id)
        if self.error:
            raise RuntimeError("WGC capture failed")
        bgr = np.full((12, 20, 3), 90, dtype=np.uint8)
        bgr[0, 0] = (len(self.calls) * 7) % 255
        return {
            "meta": {
                "source": "shared",
                "route": "shared-vdd",
                "route_name": "虚拟桌面 (Route 3, VDD 整屏共享)",
                "share_mode": "virtual-display",
                "virtual_display": True,
                "share_id": session_id,
                "session_id": session_id,
                "title": "虚拟桌面（整屏共享）",
                "width": 20,
                "height": 12,
                "capture_width": 20,
                "capture_height": 12,
                "pointer": {},
            },
            "bgr": bgr,
        }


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


def _start_preview(server: PreviewServer) -> threading.Thread:
    thread = threading.Thread(target=server._shared_preview_loop, name="test-shared-preview", daemon=True)
    thread.start()
    return thread


def _start_server(server: PreviewServer, loop: asyncio.AbstractEventLoop) -> threading.Thread:
    thread = _start_preview(server)
    return thread


def _wait_for(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "timed out waiting for expected preview frame"


def _stop(server: PreviewServer, thread: threading.Thread, loop: asyncio.AbstractEventLoop) -> None:
    server._stop_event.set()
    server._shared_wake.set()
    thread.join(timeout=2.0)
    loop.call_soon_threadsafe(loop.stop)
    time.sleep(0.02)


def test_vdd_preview_loop_uses_vdd_manager_and_dispatches_frame(tmp_path: Path) -> None:
    vdd_session = VirtualDesktopSession(session_id="vdd1")
    assert vdd_session.share_id == "vdd1"
    shared = FakeSharedManager([])
    vdd = FakeVddManager([vdd_session])
    session = FakeSession(shared, vdd)
    server = PreviewServer(session, _settings(tmp_path))
    loop = _start_loop(server)
    ws = FakeWebSocket()
    server._clients["monitor-1"] = ws  # type: ignore[assignment]
    server._viewer_sources["monitor-1"] = {
        "active": True,
        "route": ROUTE_VDD,
        "source": "shared",
        "share_id": "vdd1",
    }
    thread = _start_preview(server)
    try:
        _wait_for(lambda: bool(ws.frames))
        message, data = ws.frames[0]
        assert message["type"] == "frame_meta"
        assert message["source"] == "shared"
        assert message["share_id"] == "vdd1"
        meta = message["meta"]
        assert meta["source"] == "shared"
        assert meta["route"] == "shared-vdd"
        assert meta["share_id"] == "vdd1"
        assert message["seq"] >= 1
        assert data.startswith(b"\xff\xd8")
        assert vdd.calls and vdd.calls[0] == "vdd1"
        assert shared.calls == []
    finally:
        _stop(server, thread, loop)


def test_shared_and_vdd_viewers_only_receive_their_own_route(tmp_path: Path) -> None:
    shared_session = SimpleNamespace(share_id="s1", route=lambda: "shared-desktop", share_mode="window")
    shared = FakeSharedManager([shared_session])
    vdd = FakeVddManager([VirtualDesktopSession(session_id="vdd1")])
    session = FakeSession(shared, vdd)
    server = PreviewServer(session, _settings(tmp_path))
    loop = _start_loop(server)
    shared_ws = FakeWebSocket()
    vdd_ws = FakeWebSocket()
    server._clients["shared-viewer"] = shared_ws  # type: ignore[assignment]
    server._viewer_sources["shared-viewer"] = {
        "active": True,
        "route": ROUTE_SHARED,
        "source": "shared",
        "share_id": "s1",
    }
    server._clients["vdd-viewer"] = vdd_ws  # type: ignore[assignment]
    server._viewer_sources["vdd-viewer"] = {
        "active": True,
        "route": ROUTE_VDD,
        "source": "shared",
        "share_id": "vdd1",
    }
    thread = _start_preview(server)
    try:
        _wait_for(lambda: bool(shared_ws.frames) and bool(vdd_ws.frames))
        assert all(msg["share_id"] == "s1" and msg["meta"]["route"] == "shared-desktop" for msg, _ in shared_ws.frames)
        assert all(msg["share_id"] == "vdd1" and msg["meta"]["route"] == "shared-vdd" for msg, _ in vdd_ws.frames)
        assert "vdd1" not in shared.calls
        assert "s1" not in vdd.calls
    finally:
        _stop(server, thread, loop)


def test_switching_shared_window_resends_immediately(tmp_path: Path) -> None:
    sessions = [
        SimpleNamespace(share_id="s1", route=lambda: "shared-desktop", share_mode="window"),
        SimpleNamespace(share_id="s2", route=lambda: "shared-desktop", share_mode="window"),
    ]
    shared = FakeSharedManager(sessions)
    vdd = FakeVddManager([])
    # 1 fps cap => a 1.0 s interval between frames; the subscription switch must not wait for it.
    session = FakeSession(shared, vdd, fps=1.0)
    server = PreviewServer(session, _settings(tmp_path, fps=1.0))
    loop = _start_loop(server)
    ws = FakeWebSocket()
    server._clients["monitor-1"] = ws  # type: ignore[assignment]
    server._viewer_sources["monitor-1"] = {
        "active": True,
        "route": ROUTE_SHARED,
        "source": "shared",
        "share_id": "s1",
    }
    server._shared_wake.set()
    thread = _start_preview(server)
    try:
        _wait_for(lambda: any(msg["share_id"] == "s1" for msg, _ in ws.frames))
        assert "s2" not in shared.calls
        server._viewer_sources["monitor-1"]["share_id"] = "s2"
        server._shared_resend = True
        server._shared_wake.set()
        _wait_for(lambda: any(msg["share_id"] == "s2" for msg, _ in ws.frames), timeout=0.5)
    finally:
        _stop(server, thread, loop)


def test_preview_error_is_logged_and_does_not_block_other_sessions(tmp_path: Path, caplog) -> None:
    sessions = [
        SimpleNamespace(share_id="s1", route=lambda: "shared-desktop", share_mode="window"),
        SimpleNamespace(share_id="s2", route=lambda: "shared-desktop", share_mode="window"),
    ]
    shared = FakeSharedManager(sessions, errors={"s1"})
    vdd = FakeVddManager([])
    server = PreviewServer(FakeSession(shared, vdd), _settings(tmp_path))
    loop = _start_loop(server)
    ws = FakeWebSocket()
    server._clients["monitor-1"] = ws  # type: ignore[assignment]
    # Wildcard shared subscription: both active sessions are desired.
    server._viewer_sources["monitor-1"] = {
        "active": True,
        "route": ROUTE_SHARED,
        "source": "shared",
        "share_id": None,
    }
    thread = _start_preview(server)
    try:
        with caplog.at_level(logging.WARNING, logger="wmis.preview"):
            _wait_for(lambda: any(msg["share_id"] == "s2" for msg, _ in ws.frames))
            time.sleep(0.25)
        warnings = [rec for rec in caplog.records if "shared preview failed sid=s1" in rec.getMessage()]
        assert warnings, [rec.getMessage() for rec in caplog.records]
        assert "capture failed for s1" in warnings[0].getMessage()
        # Repeated failures are throttled instead of flooding the log at frame rate.
        assert len(warnings) == 1
        assert all(msg["share_id"] == "s2" for msg, _ in ws.frames)
    finally:
        _stop(server, thread, loop)


def test_vdd_subscription_never_starts_isolated_broker(tmp_path: Path) -> None:
    session = FakeSession(FakeSharedManager([]), FakeVddManager([VirtualDesktopSession(session_id="vdd1")]), state="idle")
    server = PreviewServer(session, _settings(tmp_path))
    updates: list[tuple[str, bool]] = []
    server.broker.viewer_update = lambda viewer_id, active: updates.append((viewer_id, bool(active)))  # type: ignore[method-assign]
    try:
        server._apply_viewer_subscription("monitor-1", True, ROUTE_VDD, "vdd1")
        assert updates[-1] == ("monitor-1", False)
        server._apply_viewer_subscription("monitor-1", True, ROUTE_ISOLATED, None)
        assert updates[-1] == ("monitor-1", False), "idle isolated desktop must not start broker capture"
        session.gate.state.value = "running"
        server._apply_viewer_subscription("monitor-1", True, ROUTE_ISOLATED, None)
        assert updates[-1] == ("monitor-1", True)
        server._apply_viewer_subscription("monitor-1", True, ROUTE_VDD, "vdd1")
        assert updates[-1] == ("monitor-1", False)
    finally:
        server.broker.shutdown()