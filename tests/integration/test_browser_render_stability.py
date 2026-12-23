"""Browser render stability: the browser chrome must never come back blank.

Regression test for the capture-helper slot bug (the memory DC kept the last created
DIB selected, so ``PrintWindow`` rendered into another slot while the worker read a
different one and the browser chrome came back as a flat colour) and for the removal
of the CDP page overlay: every pixel of the monitor picture must come from the
window's own ``PrintWindow`` bitmap.
"""

from __future__ import annotations

import dataclasses
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image
from websockets.sync.client import connect as ws_connect

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.preview.server import PreviewServer

EDGE_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
]
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "win32_test_app.py"

ANIMATED_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Stability</title>
<style>
html,body{margin:0;background:#f4f6fb;font-family:Segoe UI,Arial,sans-serif}
.top{height:120px;background:linear-gradient(90deg,#123456,#654321);color:#fff;padding:20px;font-size:28px}
.bar{height:40px;width:60%;background:#ffe08a;animation:slide .5s linear infinite alternate}
@keyframes slide{from{transform:translateX(0)}to{transform:translateX(40%)}}
.grid{display:grid;grid-template-columns:repeat(6,1fr);gap:8px;padding:20px}
.cell{height:80px;background:#cfe3ff;border:2px solid #345;box-sizing:border-box}
</style></head><body>
<div class="top">Render stability</div><div class="bar"></div>
<div class="grid">%CELLS%</div>
<script>let n=0;setInterval(function(){n+=1;document.title='Stability '+n;},300);</script>
</body></html>"""


def _chrome_strip_std(array: np.ndarray, meta: dict[str, Any], browser_hwnd: int) -> float | None:
    window = next(
        (item for item in (meta.get("windows") or []) if int(item.get("hwnd") or 0) == int(browser_hwnd)),
        None,
    )
    if window is None:
        return None
    rect = window["rect"]
    height, width = array.shape[:2]
    scale_x = width / float(meta.get("capture_width") or 1)
    scale_y = height / float(meta.get("capture_height") or 1)
    left = max(0, int((rect["left"] - float(meta.get("origin_x") or 0)) * scale_x))
    right = min(width, int((rect["right"] - float(meta.get("origin_x") or 0)) * scale_x))
    top = max(0, int((rect["top"] - float(meta.get("origin_y") or 0)) * scale_y))
    window_h = int((rect["bottom"] - rect["top"]) * scale_y)
    strip_h = max(6, int(window_h * 0.06))
    strip = array[top : top + strip_h, left:right, :]
    if strip.size == 0:
        return None
    return float(strip.std())


def test_browser_chrome_is_never_blank_and_picture_has_one_source(tmp_path: Path) -> None:
    edge = next((path for path in EDGE_CANDIDATES if path.is_file()), None)
    if edge is None:
        pytest.skip("Microsoft Edge is not installed")
    page = tmp_path / "stability.html"
    page.write_text(ANIMATED_PAGE.replace("%CELLS%", '<div class="cell"></div>' * 24), encoding="utf-8")
    settings = dataclasses.replace(
        Settings.from_env(),
        preview=True,
        preview_port=0,
        monitor=False,
        preview_fps=10.0,
        preview_min_fps=1.0,
        preview_grace_ms=200,
        preview_max_width=960,
        launch_timeout=25.0,
        step_timeout=15.0,
        capture_timeout=15.0,
        runtime_dir=tmp_path / "runtime",
    )
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    preview.start()
    ws = None
    try:
        session.start()
        session.request_control("render stability test")
        session.approve_control()
        ws = ws_connect(
            f"ws://127.0.0.1:{preview.port}/ws?token={preview.token}",
            proxy=None,
            legacy=True,
            open_timeout=5,
            max_size=None,
        )
        ws.send(json.dumps({"type": "viewer", "active": True}))
        launch = session.request(
            "app.launch",
            {
                "mode": "launch_executable",
                "executable": str(edge),
                "args": ["--window-size=1600,1000", "--window-position=0,0", page.as_uri()],
                "cwd": None,
                "timeout": 25,
            },
            mutating=True,
            timeout=35,
        )
        assert launch["cdp"]["attached"] is True, launch
        browser_hwnd = int(launch["windows"][0]["hwnd"])
        browser_window_id = int(launch["windows"][0]["window_id"])
        # A second, differently sized window: the helper then keeps several DIBs alive, which
        # is exactly what the slot bug needed to show a blank browser chrome.
        other = session.request(
            "app.launch",
            {
                "mode": "launch_executable",
                "executable": sys.executable,
                "args": [str(FIXTURE), "--title", "Overlap Window", "--x", "200", "--y", "200"],
                "timeout": 20,
            },
            mutating=True,
            timeout=25,
        )
        other_window_id = int(other["windows"][0]["window_id"])

        frames = 0
        blank_frames: list[dict[str, Any]] = []
        transient_blanks: list[dict[str, Any]] = []
        painted = False
        last_rect: dict[str, int] | None = None
        last_rect_change = 0.0
        pending: dict[str, Any] | None = None
        geometries = ([0, 0, 1600, 1000], [60, 40, 1400, 900], [0, 0, 2560, 1600])
        started = time.monotonic()
        step = 0
        while time.monotonic() - started < 20.0:
            # Scripted activity: resize/move the browser, raise the other window, raise the
            # browser again, and force a tool capture in between.
            if step % 6 == 0:
                left, top, width, height = geometries[(step // 6) % len(geometries)]
                session.request(
                    "app.control",
                    {
                        "mode": "resize",
                        "window_id": browser_window_id,
                        "window_loc": [left, top],
                        "window_size": [width, height],
                    },
                    mutating=True,
                    timeout=10,
                )
            elif step % 6 == 3:
                session.request(
                    "app.control", {"mode": "switch", "window_id": other_window_id}, mutating=True, timeout=10
                )
            elif step % 6 == 5:
                session.request(
                    "app.control", {"mode": "switch", "window_id": browser_window_id}, mutating=True, timeout=10
                )
            if step % 10 == 9:
                session.capture_frame(timeout=15)
            step += 1
            try:
                message = ws.recv(timeout=0.25)
            except TimeoutError:
                continue
            if isinstance(message, str):
                data = json.loads(message)
                if data.get("type") == "frame_meta":
                    pending = dict(data.get("meta") or {})
                continue
            if pending is None:
                continue
            meta, pending = pending, None
            # Single source: the frame meta must not carry overlay information any more.
            assert "overlays" not in meta, meta
            array = np.asarray(Image.open(io.BytesIO(message)).convert("RGB"), dtype=np.uint8)
            std = _chrome_strip_std(array, meta, browser_hwnd)
            if std is None:
                continue
            window = next(
                (item for item in (meta.get("windows") or []) if int(item.get("hwnd") or 0) == int(browser_hwnd)),
                None,
            )
            rect = dict((window or {}).get("rect") or {})
            now = time.monotonic()
            if rect and rect != last_rect:
                last_rect = rect
                last_rect_change = now
            if std >= 2.0:
                painted = True
            if not painted:
                # Creation transient: the browser has not painted its UI yet.
                continue
            frames += 1
            if std < 2.0:
                record = {"seq": meta.get("seq"), "std": round(std, 3)}
                if now - last_rect_change < 0.5:
                    # Resize transient: Chromium may answer with a flat surface before it
                    # repaints at the new geometry (the pipeline retries once, see
                    # capture_uniform_retry).
                    transient_blanks.append(record)
                else:
                    blank_frames.append(record)

        assert frames >= 40, f"only {frames} preview frames were analysed after the first paint"
        assert blank_frames == [], f"browser chrome came back blank: {blank_frames[:10]}"
        print("resize-transient flat frames:", transient_blanks)

        diagnostics = session.preview_diagnostics()
        counters = diagnostics["counters"]
        # Chromium must never fall back to the legacy WM_PRINT path (it answers with a
        # surface that has no browser UI) and PrintWindow must not fail for it.
        assert counters.get("capture_legacy_fallback", 0) == 0, counters
        assert counters.get("capture_printwindow_failed", 0) == 0, counters
        assert counters.get("capture_fullcontent_ok", 0) >= 10, counters
        print("uniform-chromium tripwire:", counters.get("capture_uniform_chromium", 0))

        # The tool path and the preview path must show the same single-source picture.
        tool = session.capture_frame(timeout=15)
        assert "overlays" not in tool["meta"], tool["meta"]
        tool_image = np.asarray(Image.open(io.BytesIO(tool["data"])).convert("RGB"), dtype=np.uint8)
        tool_std = _chrome_strip_std(tool_image, tool["meta"], browser_hwnd)
        assert tool_std is not None and tool_std > 2.0, f"tool screenshot has a blank chrome: {tool_std}"
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        try:
            session.stop()
        except Exception:
            pass
        try:
            preview.stop()
        except Exception:
            pass
