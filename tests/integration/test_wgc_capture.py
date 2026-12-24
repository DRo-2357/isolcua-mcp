"""Integration test for the optional WGC capture wrapper (skips if package missing)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("windows_capture")

from windows_mcp_isolated.runtime.wgc_capture import WgcSession, probe_wgc

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_SCRIPT = REPO_ROOT / "tests" / "fixtures" / "win32_test_app.py"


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
