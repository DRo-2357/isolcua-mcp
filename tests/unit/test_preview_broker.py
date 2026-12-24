"""Unit tests for PreviewBroker on-demand rendering (no frame reuse)."""

from __future__ import annotations

import time
from pathlib import Path

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.preview_broker import PreviewBroker


class FakePreviewSession:
    def __init__(self) -> None:
        self.calls = 0
        self.mode = "ok"
        self.runtime: dict = {}

    def set_preview_runtime(self, **fields):
        self.runtime.update(fields)

    def preview_start(self):
        return {"ok": True}

    def preview_stop(self):
        return {"ok": True}

    def preview_capture(self, *, timeout: float = 1.2):
        self.calls += 1
        if self.mode == "raise":
            raise RuntimeError("simulated slow/broken capture")
        meta = {
            "fullscreen": True,
            "width": 640,
            "height": 400,
            "capture_width": 2560,
            "capture_height": 1600,
            "windows": [],
            "failed_windows": [],
        }
        return {"meta": meta, "data": b"\xff\xd8\xff\xd9"}


def test_broker_only_renders_with_active_viewer_and_never_reuses_frames(tmp_path: Path) -> None:
    fake = FakePreviewSession()
    settings = Settings(
        preview=True,
        preview_fps=4.0,
        preview_min_fps=1.0,
        preview_grace_ms=100,
        preview_max_width=640,
        runtime_dir=tmp_path / "runtime",
    )
    broker = PreviewBroker(fake, settings)  # type: ignore[arg-type]
    frames: list[tuple[float, dict, bytes]] = []
    broker.add_frame_listener(lambda meta, data: frames.append((time.monotonic(), dict(meta), data)))
    try:
        # No viewer: no capture at all.
        time.sleep(0.4)
        assert fake.calls == 0
        assert broker.status()["rendering"] is False

        broker.viewer_connected("v1", True)
        deadline = time.monotonic() + 2.0
        while not frames and time.monotonic() < deadline:
            time.sleep(0.05)
        assert frames, "active viewer should receive a first frame quickly"
        assert frames[0][1]["fullscreen"] is True
        assert frames[0][1]["seq"] >= 1 and frames[0][1]["stale"] is False

        # Capture becomes unavailable: frames stop entirely (no stale resend).
        fake.mode = "raise"
        time.sleep(0.3)
        failure_start = time.monotonic()
        time.sleep(1.2)
        after = [ts for ts, _meta, _data in frames if ts >= failure_start]
        assert after == [], f"broker kept emitting frames while capture failed: {after}"
        assert broker.status()["rendering"] is True
        assert broker.status()["stale"] is False

        # Recovery: frames resume as soon as capture works again.
        fake.mode = "ok"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not [ts for ts, _m, _d in frames if ts >= failure_start + 1.2]:
            time.sleep(0.05)
        assert [ts for ts, _m, _d in frames if ts >= failure_start + 1.2], "frames did not resume"

        # Viewer hidden/inactive: emission stops after the grace period.
        broker.viewer_update("v1", False)
        time.sleep(0.5)
        assert broker.status()["rendering"] is False
        count_after_stop = len(frames)
        calls_after_stop = fake.calls
        time.sleep(0.8)
        assert len(frames) == count_after_stop, "preview kept emitting frames after viewers became inactive"
        assert fake.calls <= calls_after_stop + 1, "preview kept capturing frames after viewers became inactive"
    finally:
        broker.shutdown()


def test_latest_frame_is_available_for_new_viewers(tmp_path: Path) -> None:
    fake = FakePreviewSession()
    settings = Settings(preview=True, preview_fps=4.0, preview_grace_ms=100, runtime_dir=tmp_path / "runtime")
    broker = PreviewBroker(fake, settings)  # type: ignore[arg-type]
    try:
        assert broker.latest_frame() is None
        broker.viewer_connected("v1", True)
        deadline = time.monotonic() + 2.0
        while broker.latest_frame() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        latest = broker.latest_frame()
        assert latest is not None
        meta, jpeg = latest
        assert meta["stale"] is False and meta["fullscreen"] is True
        assert jpeg == b"\xff\xd8\xff\xd9"
    finally:
        broker.shutdown()


def test_settings_preview_fps_allows_up_to_30(monkeypatch) -> None:
    monkeypatch.setenv("WMIS_PREVIEW_FPS", "10")
    monkeypatch.setenv("WMIS_PREVIEW_MIN_FPS", "2")
    settings = Settings.from_env()
    assert settings.preview_fps == 10.0
    assert settings.preview_min_fps == 2.0
    monkeypatch.setenv("WMIS_PREVIEW_FPS", "30")
    assert Settings.from_env().preview_fps == 30.0
    monkeypatch.setenv("WMIS_PREVIEW_FPS", "99")
    assert Settings.from_env().preview_fps == 30.0


def test_session_preview_fps_caps_and_control_api(tmp_path) -> None:
    import pytest

    from windows_mcp_isolated.controller.session import IsolationSession
    from windows_mcp_isolated.errors import INVALID_ARGUMENT, WMISError

    settings = Settings(preview=False, monitor=False, runtime_dir=tmp_path / "runtime")
    session = IsolationSession(settings)
    configured: list[float] = []
    session._configure_preview = lambda: configured.append(session.preview_fps)  # type: ignore[method-assign]
    assert session.status()["settings"]["preview_fps_caps"] == [30, 10, 5]
    assert session.preview_fps == 10.0
    status = session.set_preview_fps(30)
    assert status["settings"]["preview_fps"] == 30.0
    assert status["preview"]["fps_target"] == 30.0
    assert configured == [30.0]
    assert session.set_preview_fps("5")["preview"]["fps_target"] == 5.0
    assert configured[-1] == 5.0
    for bad in (7, 0, 60, "fast", None):
        with pytest.raises(WMISError) as excinfo:
            session.set_preview_fps(bad)
        assert excinfo.value.code == INVALID_ARGUMENT


def test_reconnect_with_same_viewer_id_keeps_pipeline_running(tmp_path: Path) -> None:
    """A viewer that reconnects must not stop/restart the render pipeline.

    The monitor reuses ``vid=monitor-<port>``; flipping the viewer to inactive on
    reconnect stopped the pipeline (and wiped the worker's layer cache), which
    showed up as a periodic picture jump.
    """
    fake = FakePreviewSession()
    settings = Settings(
        preview=True,
        preview_fps=4.0,
        preview_min_fps=1.0,
        preview_grace_ms=100,
        runtime_dir=tmp_path / "runtime",
    )
    broker = PreviewBroker(fake, settings)  # type: ignore[arg-type]
    try:
        broker.viewer_connected("monitor-1", False)
        broker.viewer_update("monitor-1", True)
        deadline = time.monotonic() + 2.0
        while fake.calls == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert fake.calls > 0
        assert broker.status()["rendering"] is True

        # Reconnect: same viewer id, initial active flag from the handshake is False.
        broker.viewer_connected("monitor-1", False)
        assert broker.status()["viewers_active"] == 1, "reconnect deactivated an active viewer"
        assert broker.status()["rendering"] is True

        calls_before = fake.calls
        time.sleep(0.6)
        assert fake.calls > calls_before, "pipeline stopped capturing after a reconnect"
    finally:
        broker.shutdown()
