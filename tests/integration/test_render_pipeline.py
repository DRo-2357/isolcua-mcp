"""End-to-end render-pipeline regression tests (hidden desktop, full session).

Covers the failure modes the refactor targets:

* an unresponsive window must not freeze the preview stream or the AI tool path;
* window switching / moving / resizing must keep frames flowing without tearing
  the compositor into a hard error.
"""

from __future__ import annotations

import dataclasses
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "win32_test_app.py"


def _fast_settings() -> Settings:
    return dataclasses.replace(
        Settings.from_env(),
        preview=False,
        monitor=False,
        capture_timeout=10.0,
        step_timeout=15.0,
        uia_timeout=12.0,
        launch_timeout=15.0,
        worker_start_timeout=10.0,
        control_consent_countdown_seconds=60.0,
    )


@pytest.fixture
def session():
    session = IsolationSession(_fast_settings())
    session.start()
    session.request_control("render pipeline test")
    session.approve_control()
    try:
        yield session
    finally:
        session.stop()


def _launch(session: IsolationSession, *extra: str) -> dict[str, Any]:
    return session.request(
        "app.launch",
        {
            "mode": "launch_executable",
            "executable": sys.executable,
            "args": [str(FIXTURE), *extra],
            "timeout": 20,
        },
        timeout=25,
    )


def _window_by_title(meta: dict[str, Any], title: str) -> dict[str, Any] | None:
    for window in meta.get("windows") or []:
        if str(window.get("title") or "") == title:
            return window
    return None


def test_hung_window_does_not_block_preview_or_tools(session):
    good = _launch(session, "--title", "Healthy Window")
    hung = _launch(session, "--title", "Hung Window", "--hang")
    assert good["pid"] != hung["pid"]

    session.preview_start()
    frames = 0
    worst = 0.0
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        started = time.monotonic()
        frame = session.preview_capture(timeout=3.0)
        worst = max(worst, time.monotonic() - started)
        frames += 1
        assert frame["data"][:2] == b"\xff\xd8"
        assert _window_by_title(frame["meta"], "Healthy Window") is not None
    assert frames >= 3, f"preview produced only {frames} frames"
    assert worst < 3.0, f"a preview frame blocked for {worst:.1f}s behind the hung window"

    # The AI tool path must stay responsive too.
    started = time.monotonic()
    capture = session.capture_frame(scale=0.5, timeout=10)
    elapsed = time.monotonic() - started
    assert capture["data"][:8] == b"\x89PNG\r\n\x1a\n"
    assert elapsed < 10.0, f"tool capture blocked for {elapsed:.1f}s"

    diagnostics = session.preview_diagnostics()
    quarantined = {item["hwnd"] for item in diagnostics["capture"]["quarantined"]}
    hung_hwnd = int(hung["windows"][0]["hwnd"])
    assert hung_hwnd in quarantined, f"hung window was not quarantined: {diagnostics['capture']}"
    assert diagnostics["counters"].get("capture_timeouts", 0) >= 1
    assert diagnostics["capture"]["helper_alive"] is True


def test_window_switch_and_resize_keep_frames_flowing(session):
    first = _launch(session, "--title", "First Window")
    second = _launch(session, "--title", "Second Window")
    assert first["windows"] and second["windows"]

    session.preview_start()
    frame = session.preview_capture(timeout=3.0)
    assert _window_by_title(frame["meta"], "First Window") is not None
    assert _window_by_title(frame["meta"], "Second Window") is not None

    target = int(second["windows"][0]["window_id"])
    session.request(
        "app.control",
        {"mode": "resize", "window_id": target, "window_loc": [220, 160], "window_size": [700, 520]},
        mutating=True,
        timeout=10,
    )

    moved = None
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        frame = session.preview_capture(timeout=3.0)
        window = _window_by_title(frame["meta"], "Second Window")
        if window and window["rect"]["width"] == 700 and window["rect"]["height"] == 520:
            moved = window
            break
    assert moved is not None, "resized window never appeared with its new rectangle"
    assert moved["rect"]["left"] == 220 and moved["rect"]["top"] == 160

    # Switching the other window to the front must keep the stream alive.
    session.request("app.control", {"mode": "switch", "window_id": int(first["windows"][0]["window_id"])}, mutating=True, timeout=10)
    frames = 0
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        frame = session.preview_capture(timeout=3.0)
        frames += 1
        assert frame["meta"]["failed_windows"] == [] or all(
            "capture failed" in str(item.get("reason")) for item in frame["meta"]["failed_windows"]
        )
    assert frames >= 3, "preview stopped after a window switch"


def test_tool_capture_does_not_disturb_preview_frames(session):
    """A tool capture at another output scale must not poison the preview cache.

    Sharing one scaled-bitmap cache made every Screenshot invalidate the preview
    layers; the budget then pasted a rescaled tool-scale bitmap (``stale_scaled``)
    that alternated with fresh preview captures — a periodic picture jump.
    """
    _launch(session, "--title", "Alpha Window", "--width", "900", "--height", "600")
    _launch(session, "--title", "Beta Window", "--x", "700", "--y", "200", "--width", "900", "--height", "600")

    session.preview_start()
    # Warm the preview cache.
    for _ in range(3):
        session.preview_capture(timeout=3.0)

    for _ in range(4):
        # Tool capture at a different scale (default screenshot scale / max size).
        session.capture_frame(timeout=10)
        frame = session.preview_capture(timeout=3.0)
        degraded = frame["meta"].get("degraded_windows") or []
        reasons = {str(item.get("reason")) for item in degraded}
        assert "stale_scaled" not in reasons, f"tool capture leaked into the preview stream: {degraded}"
        assert "no_bitmap" not in reasons, f"preview frame lost a window: {degraded}"


def test_first_frames_after_preview_start_have_no_holes(session):
    """Cold start must not emit a frame with missing windows."""
    _launch(session, "--title", "Cold One", "--width", "1000", "--height", "700")
    _launch(session, "--title", "Cold Two", "--x", "400", "--y", "300", "--width", "1000", "--height", "700")
    _launch(session, "--title", "Cold Three", "--x", "900", "--y", "600", "--width", "900", "--height", "600")

    session.preview_start()
    for index in range(4):
        frame = session.preview_capture(timeout=3.0)
        degraded = frame["meta"].get("degraded_windows") or []
        holes = [item for item in degraded if str(item.get("reason")) == "no_bitmap"]
        assert not holes, f"frame {index} is missing windows: {holes}"
        stats = frame["meta"].get("capture_stats") or {}
        assert stats.get("missing", 0) == 0, f"frame {index} reported missing windows: {stats}"
