"""Integration test for the optional WGC capture wrapper (skips if package missing)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("windows_capture")

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.virtual_display import monitor_index_for_display, probe_virtual_display
from windows_mcp_isolated.runtime.wgc_capture import WgcMonitorSession, WgcSession, probe_wgc

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_SCRIPT = REPO_ROOT / "tests" / "fixtures" / "win32_test_app.py"


def test_wgc_monitor_session_captures_virtual_display() -> None:
    assert probe_wgc()["available"] is True
    probe = probe_virtual_display(Settings(vdd_mode="prefer"))
    if not probe.get("available"):
        pytest.skip(f"no safe virtual display: {probe.get('reason')}")
    display = probe["selected"]
    rect = display["rect"]
    session = None
    try:
        index = monitor_index_for_display(display)
        session = WgcMonitorSession(index, minimum_update_interval_ms=100, cursor_capture=False)
        assert session.wait_for_frame(3.0) is True
        frame = session.latest_frame()
        assert frame is not None
        # The delivered frame size must exactly match the virtual display rect.
        assert frame.width == int(rect["width"]) and frame.height == int(rect["height"])
        assert frame.bgr.shape == (frame.height, frame.width, 3)
        assert frame.bgr.dtype.name == "uint8"
        health = session.health()
        assert health["monitor_index"] == index
        assert health["started"] is True and health["has_frame"] is True
        assert health["width"] == frame.width and health["height"] == frame.height
    finally:
        if session is not None:
            session.close()


def test_wgc_session_captures_fixture_window(tmp_path: Path) -> None:
    assert probe_wgc()["available"] is True
    hwnd_file = tmp_path / "wgc-hwnd.txt"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(FIXTURE_SCRIPT),
            "--title",
            "WMIS WGC Test",
            "--x",
            "220",
            "--y",
            "180",
            "--hwnd-file",
            str(hwnd_file),
        ],
        cwd=str(REPO_ROOT),
    )
    session = None
    try:
        hwnd = 0
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if hwnd_file.exists() and hwnd_file.read_text(encoding="utf-8").strip():
                hwnd = int(hwnd_file.read_text(encoding="utf-8").strip())
                break
            time.sleep(0.05)
        assert hwnd
        time.sleep(0.35)
        session = WgcSession(hwnd, minimum_update_interval_ms=50)
        assert session.wait_for_frame(3.0) is True
        frame = session.latest_frame()
        assert frame is not None
        assert frame.width > 200 and frame.height > 100
        assert frame.bgr.shape == (frame.height, frame.width, 3)
        assert frame.bgr.dtype.name == "uint8"
        health = session.health()
        assert health["started"] is True
        assert health["has_frame"] is True
        assert health["width"] == frame.width
    finally:
        if session is not None:
            session.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
