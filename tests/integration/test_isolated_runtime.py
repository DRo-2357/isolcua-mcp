"""Integration smoke tests for the hidden-desktop runtime and MCP tools."""

from __future__ import annotations

import asyncio
import ctypes
import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
from ctypes import wintypes
from pathlib import Path

import numpy as np
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from PIL import Image
from websockets.sync.client import connect as ws_connect

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession, get_session
from windows_mcp_isolated.errors import (
    ISOLATION_PAUSED,
    WMISError,
)
from windows_mcp_isolated.preview.server import PreviewServer
from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.server import build_server

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_SCRIPT = REPO_ROOT / "tests" / "fixtures" / "win32_test_app.py"
EDGE_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
]


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)


def _last_input_tick() -> int:
    info = _LastInputInfo()
    info.cbSize = ctypes.sizeof(info)
    _user32.GetLastInputInfo(ctypes.byref(info))
    return int(info.dwTime)


def _fast_settings(**overrides: object) -> Settings:
    base = dict(
        preview=False,
        step_timeout=10.0,
        capture_timeout=10.0,
        launch_timeout=12.0,
        worker_start_timeout=8.0,
        uia_timeout=12.0,
        control_consent_countdown_seconds=60.0,
        monitor=False,
    )
    base.update(overrides)
    return Settings(**base)



def _grant_ai_control(session: IsolationSession, reason: str = "integration test automation") -> dict:
    status = session.status()
    control = status.get("control") or {}
    if control.get("owner") == "ai":
        return status
    pending = control.get("pending_request")
    if pending is None:
        pending = session.request_control(reason)["control"]["pending_request"]
    return session.approve_control(pending["id"])


def _title_on_default_desktop(title: str) -> bool:
    for hwnd in api.enum_windows():
        try:
            if api.get_window_text(hwnd) == title:
                return True
        except Exception:
            continue
    return False


def _text_of(result: object) -> str:
    return "\n".join(
        getattr(item, "text", "")
        for item in getattr(result, "content", [])
        if getattr(item, "type", None) == "text"
    )


def _find_label(snapshot_text: str, pattern: str) -> int:
    match = re.search(r"\[(\d+)\][^\n]*" + pattern, snapshot_text)
    assert match, f"Pattern {pattern!r} not found in snapshot text:\n{snapshot_text}"
    return int(match.group(1))


def test_hidden_desktop_lifecycle_capture_and_isolation() -> None:
    title = "WMIS Isolation Fixture"
    baseline_input_tick = _last_input_tick()
    baseline_cursor = api.get_cursor_pos()
    baseline_foreground = api.get_foreground_window()
    baseline_clipboard = api.get_clipboard_sequence_number()
    session = IsolationSession(_fast_settings())
    try:
        status = session.start()
        assert status["state"] == "running"
        assert status["control_owner"] == "user"
        _grant_ai_control(session)
        assert status["desktop_name"].startswith("WmIsolated-")
        assert isinstance(status["worker_pid"], int)
        info = session.request("session.info", {}, timeout=5)
        assert info["desktop_ok"] is True
        assert info["desktop_name"] == status["desktop_name"]
        assert info["virtual_screen"]["width"] > 0 and info["virtual_screen"]["height"] > 0

        launch = session.request(
            "app.launch",
            {
                "mode": "launch_executable",
                "executable": sys.executable,
                "args": [str(FIXTURE_SCRIPT), "--title", title],
                "cwd": str(REPO_ROOT),
            },
            mutating=True,
            timeout=20,
        )
        assert launch["windows"], launch
        assert launch["windows"][0]["title"] == title
        assert not _title_on_default_desktop(title), "hidden-desktop window leaked onto the default desktop"

        capture = session.capture_frame(scale=0.5, timeout=10)
        assert capture["data"][:8] == b"\x89PNG\r\n\x1a\n"
        assert capture["meta"]["width"] > 0 and capture["meta"]["height"] > 0
        assert any(w.get("title") == title for w in capture["meta"]["windows"])
        assert capture["meta"]["failed_windows"] == []

        snap = session.request(
            "uia.snapshot",
            {"include_tree": True, "max_nodes": 400, "timeout_ms": 8000},
            timeout=12,
        )
        assert snap["nodes_visited"] > 0
        assert any(e.get("name") == "Click Me" and e.get("control_type") == "Button" for e in snap["elements"])
        assert any(e.get("control_type") == "Edit" for e in snap["elements"])

        # Only assert user-desktop invariants if the real user was idle during this test;
        # GetLastInputInfo lets active desktop usage (moving the mouse) skip these checks.
        if _last_input_tick() == baseline_input_tick:
            assert api.get_cursor_pos() == baseline_cursor
            assert api.get_foreground_window() == baseline_foreground
            assert api.get_clipboard_sequence_number() == baseline_clipboard
    finally:
        stopped = session.stop()
    assert stopped["state"] == "stopped"
    assert stopped["worker_pid"] is None
    assert not _title_on_default_desktop(title)


def test_mcp_tool_closure_pause_and_resume() -> None:
    title = "WMIS MCP Fixture"
    baseline_input_tick = _last_input_tick()
    baseline_cursor = api.get_cursor_pos()
    baseline_foreground = api.get_foreground_window()
    baseline_clipboard = api.get_clipboard_sequence_number()
    session = get_session(_fast_settings(), replace=True)
    mcp = build_server()

    async def scenario() -> None:
        async with Client(mcp) as client:
            started = await client.call_tool("IsolationControl", {"action": "start"})
            assert '"control_owner":"user"' in _text_of(started).replace(" ", "")
            # Without an approved lease the AI cannot touch the desktop.
            with pytest.raises(ToolError) as info:
                await client.call_tool(
                    "App",
                    {
                        "mode": "launch_executable",
                        "executable": sys.executable,
                        "args": [str(FIXTURE_SCRIPT), "--title", title],
                        "cwd": str(REPO_ROOT),
                    },
                )
            assert "CONTROL_REQUIRED" in str(info.value)
            requested = await client.call_tool(
                "IsolationControl", {"action": "request_control", "reason": "run fixture"}
            )
            assert "pending" in _text_of(requested)
            with pytest.raises(ToolError) as info:
                await client.call_tool("Snapshot", {})
            assert "CONTROL_PENDING" in str(info.value)
            pending = session.status()["control"]["pending_request"]
            assert pending is not None
            session.approve_control(pending["id"])

            launched = await client.call_tool(
                "App",
                {
                    "mode": "launch_executable",
                    "executable": sys.executable,
                    "args": [str(FIXTURE_SCRIPT), "--title", title],
                    "cwd": str(REPO_ROOT),
                },
            )
            assert title in _text_of(launched)

            snap = await client.call_tool("Snapshot", {})
            snap_text = _text_of(snap)
            assert title in snap_text
            assert "Button name='Click Me'" in snap_text
            click_label = _find_label(snap_text, r"Button name='Click Me'")
            edit_label = _find_label(snap_text, r"Edit name='")

            click = await client.call_tool("Click", {"label": click_label})
            assert "clicked at" in _text_of(click)
            waited = await client.call_tool(
                "WaitFor",
                {"condition": "text_exists", "text": "Button clicked", "timeout": 5, "interval": 0.2},
            )
            assert "satisfied" in _text_of(waited) or "satisfied" in _text_of(waited) or "satisfied" in _text_of(click)

            typed = await client.call_tool("Type", {"label": edit_label, "text": "hello isolated", "caret_position": "end"})
            assert "hello isolated" in _text_of(typed)
            snap2 = await client.call_tool("Snapshot", {})
            snap2_text = _text_of(snap2)
            assert "hello isolated" in snap2_text
            edit_label2 = _find_label(snap2_text, r"Edit name='")
            cleared = await client.call_tool("Type", {"label": edit_label2, "text": "replaced", "clear": True})
            assert "replaced" in _text_of(cleared)
            multi = await client.call_tool("MultiEdit", {"labels": [[edit_label2, " multi"]]})
            assert "Multi-edited" in _text_of(multi)

            clip_set = await client.call_tool("Clipboard", {"mode": "set", "text": "private-note"})
            clip_get = await client.call_tool("Clipboard", {"mode": "get"})
            assert "private-note" in _text_of(clip_set)
            assert "private-note" in _text_of(clip_get)
            display = await client.call_tool("DisplayInventory", {})
            assert "resolution" in _text_of(display)
            shot = await client.call_tool("Screenshot", {})
            assert any(getattr(item, "type", None) == "image" for item in shot.content)

            await client.call_tool("IsolationControl", {"action": "pause"})
            with pytest.raises(ToolError) as info:
                await client.call_tool("Click", {"label": click_label})
            assert ISOLATION_PAUSED in str(info.value)
            if hasattr(session, "gate"):
                assert session.gate.state.value == "paused"
            await client.call_tool("IsolationControl", {"action": "resume"})
            snap3 = await client.call_tool("Snapshot", {})
            assert "replaced" in _text_of(snap3)
            status = await client.call_tool("IsolationStatus", {})
            assert '"state":"running"' in _text_of(status).replace(" ", "")
            await client.call_tool("IsolationControl", {"action": "stop"})

    try:
        asyncio.run(scenario())
    finally:
        try:
            session.stop()
        except Exception:
            pass
    if _last_input_tick() == baseline_input_tick:
        assert api.get_cursor_pos() == baseline_cursor
        assert api.get_foreground_window() == baseline_foreground
        assert api.get_clipboard_sequence_number() == baseline_clipboard


def _http_post(url: str, token: str, payload: dict) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Preview-Token": token},
        method="POST",
    )
    with opener.open(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def _ws_recv_until(ws, kinds: set[str], timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            message = ws.recv(timeout=max(0.05, deadline - time.monotonic()))
        except TimeoutError:
            break
        if isinstance(message, str):
            data = json.loads(message)
            if data.get("type") in kinds:
                return data
    raise TimeoutError(f"no websocket message of types {kinds}")


def _ws_send_preview_input(ws, payload: dict, timeout: float = 5.0) -> dict:
    ws.send(json.dumps({"type": "input", **payload}))
    ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=timeout)
    assert ack["type"] == "input_ack", ack
    return ack


def _ws_click_point(ws, point: list[int], vx: int, vy: int, vw: int, vh: int) -> None:
    nx = round((point[0] - vx) / max(1, vw - 1), 5)
    ny = round((point[1] - vy) / max(1, vh - 1), 5)
    # Pointer moves are fire-and-forget in the preview server (no input_ack).
    ws.send(json.dumps({"type": "input", "action": "pointer", "event": "move", "nx": nx, "ny": ny, "button": "left", "buttons": 0, "clicks": 1}))
    for event, buttons in (("down", 1), ("up", 0)):
        _ws_send_preview_input(
            ws,
            {"action": "pointer", "event": event, "nx": nx, "ny": ny, "button": "left", "buttons": buttons, "clicks": 1},
        )


def _ws_wait_browser_popup(ws, browser_hwnd: int, expect_open: bool, timeout: float = 6.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    last: list[dict] = []
    while time.monotonic() < deadline:
        try:
            message = ws.recv(timeout=max(0.05, deadline - time.monotonic()))
        except TimeoutError:
            break
        if isinstance(message, bytes):
            continue
        data = json.loads(message)
        if data.get("type") != "frame_meta":
            continue
        windows = (data.get("meta") or {}).get("windows") or []
        popups = [
            w
            for w in windows
            if w.get("hwnd") != browser_hwnd
            and str(w.get("class_name") or "").startswith("Chrome_WidgetWin")
            and int((w.get("rect") or {}).get("width", 0)) >= 64
            and int((w.get("rect") or {}).get("height", 0)) >= 64
        ]
        last = popups
        if bool(popups) == expect_open:
            return popups
    raise AssertionError(f"expected browser popup open={expect_open}, last={last}")


def _ws_move_point(ws, point: list[int], vx: int, vy: int, vw: int, vh: int) -> None:
    nx = round((point[0] - vx) / max(1, vw - 1), 5)
    ny = round((point[1] - vy) / max(1, vh - 1), 5)
    ws.send(json.dumps({"type": "input", "action": "pointer", "event": "move", "nx": nx, "ny": ny, "button": "left", "buttons": 0, "clicks": 1}))


def _ws_wait_thin_overlay(ws, browser_hwnd: int, timeout: float = 4.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    last: list[dict] = []
    while time.monotonic() < deadline:
        try:
            message = ws.recv(timeout=max(0.05, deadline - time.monotonic()))
        except TimeoutError:
            break
        if isinstance(message, bytes):
            continue
        data = json.loads(message)
        if data.get("type") != "frame_meta":
            continue
        windows = (data.get("meta") or {}).get("windows") or []
        overlays = [
            w
            for w in windows
            if w.get("hwnd") != browser_hwnd
            and str(w.get("class_name") or "").startswith("Chrome_WidgetWin")
            and int((w.get("rect") or {}).get("height", 0)) < 64
        ]
        last = overlays
        if overlays:
            return overlays
    raise AssertionError(f"thin Chromium overlay (link status bubble) did not appear, last={last}")


def _fit_preview(vw: int, vh: int, box_w: int, box_h: int) -> tuple[int, int]:
    scale = min(1.0, box_w / float(vw), box_h / float(vh))
    return max(1, int(round(vw * scale))), max(1, int(round(vh * scale)))


def test_preview_on_demand_fps_fullscreen_and_controls(tmp_path: Path) -> None:
    settings = _fast_settings(
        preview=True,
        preview_port=0,
        preview_fps=4.0,
        preview_min_fps=1.0,
        preview_grace_ms=200,
        preview_max_width=640,
        runtime_dir=tmp_path / "runtime",
    )
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    preview.start()
    url_file = session.settings.runtime_path / "preview-url.txt"
    ws = None
    try:
        assert url_file.exists()
        assert preview.token not in json.dumps(session.status())
        session.start()
        _grant_ai_control(session)
        info = session.request("session.info", {}, timeout=5)
        vw, vh = int(info["virtual_screen"]["width"]), int(info["virtual_screen"]["height"])
        expected_preview = _fit_preview(vw, vh, 640, 1080)
        session.request(
            "app.launch",
            {
                "mode": "launch_executable",
                "executable": sys.executable,
                "args": [str(FIXTURE_SCRIPT), "--title", "WMIS Preview Fixture"],
                "cwd": str(REPO_ROOT),
            },
            mutating=True,
            timeout=20,
        )
        before = preview._status_payload()["preview"]
        assert before["rendering"] is False and before["viewers_active"] == 0 and before["frame_seq"] == 0
        time.sleep(0.8)
        after_idle = preview._status_payload()["preview"]
        assert after_idle["rendering"] is False and after_idle["frame_seq"] == 0, after_idle

        ws = ws_connect(
            f"ws://127.0.0.1:{preview.port}/ws?token={preview.token}",
            proxy=None,
            legacy=True,
            open_timeout=5,
            max_size=None,
        )
        hello = _ws_recv_until(ws, {"hello"})
        assert hello.get("viewerId")
        # Connected but not visible/active yet: still no frames (drain state/action text messages).
        inactive_deadline = time.monotonic() + 0.6
        got_inactive_frame = False
        while time.monotonic() < inactive_deadline:
            try:
                message = ws.recv(timeout=0.1)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                got_inactive_frame = True
        assert not got_inactive_frame, "preview must not render before viewer.active=true"
        status_connected = preview._status_payload()["preview"]
        assert status_connected["rendering"] is False
        assert status_connected["viewers_total"] == 1 and status_connected["viewers_active"] == 0

        ws.send(json.dumps({"type": "viewer", "active": True}))
        frame_times: list[float] = []
        frame_metas: list[dict] = []
        frames: list[bytes] = []
        started = time.monotonic()
        while time.monotonic() - started < 4.0:
            try:
                message = ws.recv(timeout=0.4)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                frame_times.append(time.monotonic())
                frames.append(message)
            else:
                data = json.loads(message)
                if data.get("type") == "frame_meta":
                    frame_metas.append(data)
        # Frames are never reused any more: the stream rate is the real render rate.
        assert len(frames) >= 4, f"expected >= 4 rendered frames over 4s, got {len(frames)}"
        assert all(frame[:2] == b"\xff\xd8" for frame in frames)
        gaps = [frame_times[i] - frame_times[i - 1] for i in range(1, len(frame_times))]
        assert max(gaps) <= 2.0, f"render gap too large: {max(gaps):.2f}s"
        assert frame_metas, "expected frame_meta messages"
        meta = frame_metas[-1]["meta"]
        assert meta["fullscreen"] is True
        assert meta["capture_width"] == vw and meta["capture_height"] == vh
        assert (meta["width"], meta["height"]) == expected_preview
        assert meta["failed_windows"] == []
        assert any(w.get("title") == "WMIS Preview Fixture" for w in meta["windows"])
        status_live = preview._status_payload()["preview"]
        assert status_live["rendering"] is True and status_live["viewers_active"] == 1
        assert status_live["frame_seq"] > 0 and status_live["has_frame"] is True

        ws.send(json.dumps({"type": "viewer", "active": False}))
        time.sleep(0.5)
        status_hidden = preview._status_payload()["preview"]
        assert status_hidden["rendering"] is False, status_hidden
        assert status_hidden["viewers_active"] == 0
        drain_deadline = time.monotonic() + 0.2
        while time.monotonic() < drain_deadline:
            try:
                ws.recv(timeout=0.05)
            except Exception:
                pass
        late_deadline = time.monotonic() + 0.9
        late_frames = 0
        while time.monotonic() < late_deadline:
            try:
                message = ws.recv(timeout=0.1)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                late_frames += 1
        assert late_frames == 0, f"preview kept rendering while viewer hidden: {late_frames} frames"

        ws.send(json.dumps({"type": "viewer", "active": True}))
        _ws_recv_until(ws, {"frame_meta"}, timeout=4.0)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{preview.port}/api/status", timeout=3)  # noqa: S310
            raise AssertionError("preview API must reject requests without token")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403
        paused = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "pause"})
        assert paused["ok"] and paused["status"]["state"] == "paused"
        with pytest.raises(WMISError) as info:
            session.request("capture.compose", {}, timeout=3)
        assert info.value.code == ISOLATION_PAUSED
        resumed = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "resume"})
        assert resumed["status"]["state"] == "running"
        stopped = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "stop"})
        assert stopped["status"]["state"] == "stopped"
    finally:
        if ws is not None:
            ws.close()
        preview.stop()
        try:
            session.stop()
        except Exception:
            pass
    assert not url_file.exists()


def test_preview_default_1080p_resolution_switch_and_ai_pointer(tmp_path: Path) -> None:
    settings = _fast_settings(
        preview=True,
        preview_port=0,
        preview_fps=4.0,
        preview_min_fps=1.0,
        preview_grace_ms=200,
        preview_resolution="1080p",
        preview_max_width=0,
        runtime_dir=tmp_path / "runtime",
    )
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    preview.start()
    ws = None
    try:
        session.start()
        _grant_ai_control(session)
        info = session.request("session.info", {}, timeout=5)
        vw, vh = int(info["virtual_screen"]["width"]), int(info["virtual_screen"]["height"])
        expected_1080 = _fit_preview(vw, vh, 1920, 1080)
        expected_720 = _fit_preview(vw, vh, 1280, 720)
        session.request(
            "app.launch",
            {
                "mode": "launch_executable",
                "executable": sys.executable,
                "args": [str(FIXTURE_SCRIPT), "--title", "WMIS 1080p Fixture"],
                "cwd": str(REPO_ROOT),
            },
            mutating=True,
            timeout=20,
        )
        ws = ws_connect(
            f"ws://127.0.0.1:{preview.port}/ws?token={preview.token}",
            proxy=None,
            legacy=True,
            open_timeout=5,
            max_size=None,
        )
        ws.send(json.dumps({"type": "viewer", "active": True}))
        meta_1080 = _ws_recv_until(ws, {"frame_meta"}, timeout=6.0)["meta"]
        assert (meta_1080["width"], meta_1080["height"]) == expected_1080
        assert meta_1080["resolution"] == "1080p"
        assert meta_1080["capture_width"] == vw and meta_1080["capture_height"] == vh

        # AI click records a logical pointer in the frame metadata (screen coordinates).
        snap = session.request("uia.snapshot", {"include_tree": True, "max_nodes": 400, "timeout_ms": 8000}, timeout=12)
        button = next(e for e in snap["elements"] if e.get("name") == "Click Me")
        session.request(
            "input.click",
            {"x": button["center"][0], "y": button["center"][1], "button": "left", "clicks": 1},
            mutating=True,
            timeout=8,
        )
        pointer = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            message = _ws_recv_until(ws, {"frame_meta"}, timeout=max(0.2, deadline - time.monotonic()))
            candidate = (message.get("meta") or {}).get("pointer")
            if isinstance(candidate, dict) and candidate.get("visible"):
                pointer = candidate
                break
        assert pointer is not None, "AI logical pointer was not reported in frame metadata"
        assert abs(pointer["x"] - button["center"][0]) <= 2
        assert abs(pointer["y"] - button["center"][1]) <= 2
        assert pointer["press_seq"] >= 1 and pointer["action"] == "click"

        # Manual lower resolution takes effect on the stream immediately.
        ws.send(json.dumps({"type": "resolution", "resolution": "720p"}))
        meta_720 = None
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            message = _ws_recv_until(ws, {"frame_meta"}, timeout=max(0.2, deadline - time.monotonic()))
            candidate = message.get("meta") or {}
            if (candidate.get("width"), candidate.get("height")) == expected_720:
                meta_720 = candidate
                break
        assert meta_720 is not None, "720p resolution switch did not reach the frame stream"
        assert meta_720["resolution"] == "720p"
        assert meta_720["capture_width"] == vw and meta_720["capture_height"] == vh
    finally:
        if ws is not None:
            ws.close()
        preview.stop()
        try:
            session.stop()
        except Exception:
            pass


def test_preview_takeover_and_input_classic_window(tmp_path: Path) -> None:
    settings = _fast_settings(
        preview=True,
        preview_port=0,
        preview_fps=2.0,
        preview_min_fps=1.0,
        preview_grace_ms=200,
        preview_max_width=640,
        runtime_dir=tmp_path / "runtime",
    )
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    preview.start()
    ws = None
    try:
        session.start()
        _grant_ai_control(session)
        session.request(
            "app.launch",
            {
                "mode": "launch_executable",
                "executable": sys.executable,
                "args": [str(FIXTURE_SCRIPT), "--title", "WMIS Takeover Fixture"],
                "cwd": str(REPO_ROOT),
            },
            mutating=True,
            timeout=20,
        )
        snap = session.request("uia.snapshot", {"include_tree": True, "max_nodes": 400, "timeout_ms": 8000}, timeout=12)
        button = next(e for e in snap["elements"] if e.get("name") == "Click Me")
        edit = next(e for e in snap["elements"] if e.get("control_type") == "Edit")
        # Use hidden-desktop physical virtual screen metrics from the worker
        # (the pytest process itself is not DPI-aware, so its GetSystemMetrics differ).
        info = session.request("session.info", {}, timeout=5)
        vs = info["virtual_screen"]
        vx, vy, vw, vh = vs["x"], vs["y"], vs["width"], vs["height"]

        def norm(point: list[int]) -> tuple[float, float]:
            return (point[0] - vx) / max(1, vw - 1), (point[1] - vy) / max(1, vh - 1)

        bnx, bny = norm(button["center"])
        enx, eny = norm(edit["center"])
        ws = ws_connect(
            f"ws://127.0.0.1:{preview.port}/ws?token={preview.token}",
            proxy=None,
            legacy=True,
            open_timeout=5,
            max_size=None,
        )
        ws.send(json.dumps({"type": "viewer", "active": True}))
        _ws_recv_until(ws, {"frame_meta"}, timeout=5.0)

        ws.send(json.dumps({"type": "input", "action": "pointer", "event": "down", "nx": bnx, "ny": bny, "button": "left", "buttons": 1, "clicks": 1}))
        err = _ws_recv_until(ws, {"input_error"}, timeout=4.0)
        assert err["code"] == "ISOLATION_TAKEOVER_REQUIRED"

        taken = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "takeover"})
        assert taken["ok"] and taken["status"]["state"] == "running" and taken["status"]["control_owner"] == "user"
        with pytest.raises(WMISError) as info:
            session.request("capture.compose", {}, timeout=3)
        assert info.value.code == "CONTROL_REQUIRED"

        for event, buttons in (("down", 1), ("up", 0)):
            ws.send(json.dumps({"type": "input", "action": "pointer", "event": event, "nx": bnx, "ny": bny, "button": "left", "buttons": buttons, "clicks": 1}))
            ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=5.0)
            assert ack["type"] == "input_ack", ack
        time.sleep(0.15)
        for event, buttons in (("down", 1), ("up", 0)):
            ws.send(json.dumps({"type": "input", "action": "pointer", "event": event, "nx": enx, "ny": eny, "button": "left", "buttons": buttons, "clicks": 1}))
            ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=5.0)
            assert ack["type"] == "input_ack", ack
        ws.send(json.dumps({"type": "input", "action": "text", "text": "上海海事大学"}))
        ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=5.0)
        assert ack["type"] == "input_ack" and ack["result"]["verified"] == "verified", ack

        released = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "release"})
        assert released["ok"] and released["status"]["state"] == "running" and released["status"]["control_owner"] == "user"
        # Releasing user input does not auto-grant AI control: the AI must request again.
        with pytest.raises(WMISError) as info:
            session.request("uia.snapshot", {"include_tree": True, "max_nodes": 400, "timeout_ms": 8000}, timeout=12)
        assert info.value.code == "CONTROL_REQUIRED"
        _grant_ai_control(session)

        snap2 = session.request("uia.snapshot", {"include_tree": True, "max_nodes": 400, "timeout_ms": 8000}, timeout=12)
        assert any("Button clicked" in str(t.get("text")) for t in snap2["texts"])
        assert any(e.get("value") == "上海海事大学" for e in snap2["elements"] if e.get("control_type") == "Edit")
        tools = [a["tool"] for a in session.get_actions()]
        assert "Preview:pointer" in tools and "Preview:text" in tools
    finally:
        if ws is not None:
            ws.close()
        preview.stop()
        try:
            session.stop()
        except Exception:
            pass


def test_browser_cdp_snapshot_capture_input(tmp_path: Path) -> None:
    edge = next((path for path in EDGE_CANDIDATES if path.is_file()), None)
    if edge is None:
        pytest.skip("Microsoft Edge is not installed")
    page = tmp_path / "cdp_fixture.html"
    page.write_text(
        """<!doctype html><html><body style="background:#eef;padding:20px;font-family:sans-serif">
        <h1 id="heading">Hello CDP</h1>
        <button id="btn" onclick="document.getElementById('heading').textContent='Clicked'">Press Me</button>
        <input id="inp" placeholder="type here" style="width:240px;padding:6px">
        </body></html>""",
        encoding="utf-8",
    )
    session = IsolationSession(_fast_settings(launch_timeout=25.0, step_timeout=15.0, runtime_dir=tmp_path / "runtime"))
    session_id = None
    try:
        started = session.start()
        _grant_ai_control(session)
        session_id = started["session_id"]
        launch = session.request(
            "app.launch",
            {
                "mode": "launch_executable",
                "executable": str(edge),
                "args": [page.as_uri()],
                "cwd": None,
                "timeout": 25,
            },
            mutating=True,
            timeout=35,
        )
        assert launch["cdp"]["attached"] is True, launch
        # Wait for the page to finish loading and DOM elements to appear.
        snap = None
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            snap = session.request(
                "uia.snapshot",
                {"use_dom": True, "include_tree": True, "max_nodes": 400, "timeout_ms": 8000},
                timeout=12,
            )
            if any(e.get("name") == "Press Me" for e in snap["elements"]):
                break
            time.sleep(0.2)
        assert snap is not None and snap.get("source") == "cdp"
        button = next(e for e in snap["elements"] if e.get("name") == "Press Me")
        edit = next(e for e in snap["elements"] if e.get("control_type") == "Edit")

        capture = session.capture_frame(scale=0.5, timeout=12)
        assert capture["data"][:8] == b"\x89PNG\r\n\x1a\n"
        assert capture["meta"]["width"] > 0

        clicked = session.request(
            "input.click",
            {
                "x": button["center"][0],
                "y": button["center"][1],
                "element_id": button["node_id"],
                "button": "left",
                "clicks": 1,
            },
            timeout=8,
            mutating=True,
        )
        assert clicked["ok"] is True
        time.sleep(0.3)
        probe = session.request(
            "state.probe",
            {"condition": "text_exists", "text": "Clicked", "use_dom": True},
            timeout=8,
        )
        assert probe["matched"] is True, probe

        typed = session.request(
            "input.type",
            {
                "x": edit["center"][0],
                "y": edit["center"][1],
                "element_id": edit["node_id"],
                "text": "browser text",
                "clear": False,
                "caret_position": "end",
                "press_enter": False,
            },
            timeout=8,
            mutating=True,
        )
        assert typed["verified"] == "verified" and typed["value"] == "browser text"
        probe2 = session.request(
            "state.probe",
            {"condition": "text_exists", "text": "browser text", "use_dom": True},
            timeout=8,
        )
        assert probe2["matched"] is True, probe2
    finally:
        stopped = session.stop()
    assert stopped["state"] == "stopped"
    profiles = session.settings.runtime_path / "profiles"
    assert not list(profiles.glob(f"{session_id}-*"))


def test_browser_cdp_preview_fps_and_takeover_input(tmp_path: Path) -> None:
    edge = next((path for path in EDGE_CANDIDATES if path.is_file()), None)
    if edge is None:
        pytest.skip("Microsoft Edge is not installed")
    page = tmp_path / "cdp_preview_fixture.html"
    page.write_text(
        """<!doctype html><html><body style="background:#eef;padding:20px;font-family:sans-serif">
        <h1 id="heading">Hello CDP Preview</h1>
        <button id="btn" onclick="document.getElementById('heading').textContent='Clicked'">Press Me</button>
        <a id="lnk" href="https://example.com/status-bubble-target" onclick="event.preventDefault();document.getElementById('heading').textContent='Link Clicked'">Hover Link</a>
        <input id="inp" placeholder="type here" style="width:240px;padding:6px">
        <input id="rng" type="range" aria-label="drag-range" min="0" max="100" value="0" style="display:block;width:300px;margin-top:12px">
        </body></html>""",
        encoding="utf-8",
    )
    settings = _fast_settings(
        preview=True,
        preview_port=0,
        preview_fps=2.0,
        preview_min_fps=1.0,
        preview_grace_ms=200,
        preview_max_width=640,
        launch_timeout=25.0,
        step_timeout=15.0,
        runtime_dir=tmp_path / "runtime",
    )
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    preview.start()
    ws = None
    try:
        session.start()
        _grant_ai_control(session)
        info = session.request("session.info", {}, timeout=5)
        vs = info["virtual_screen"]
        vx, vy, vw, vh = vs["x"], vs["y"], vs["width"], vs["height"]
        expected_full = _fit_preview(vw, vh, 640, 1080)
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
                "args": [page.as_uri()],
                "cwd": None,
                "timeout": 25,
            },
            mutating=True,
            timeout=35,
        )
        assert launch["cdp"]["attached"] is True, launch
        # Wait for DOM ready.
        snap = None
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            snap = session.request("uia.snapshot", {"use_dom": True, "include_tree": True, "max_nodes": 400, "timeout_ms": 8000}, timeout=12)
            if any(e.get("name") == "Press Me" for e in snap["elements"]):
                break
            time.sleep(0.2)
        assert snap is not None and any(e.get("name") == "Press Me" for e in snap["elements"]), snap
        button = next(e for e in snap["elements"] if e.get("name") == "Press Me")
        edit = next(e for e in snap["elements"] if e.get("control_type") == "Edit")
        drag_range = next(e for e in snap["elements"] if e.get("name") == "drag-range")

        # Collect frames with the Edge window (single source: its own PrintWindow bitmap);
        # ensure >=1 fps and no long stalls.
        frame_times: list[float] = []
        frame_metas: list[dict] = []
        started = time.monotonic()
        while time.monotonic() - started < 4.5:
            try:
                message = ws.recv(timeout=0.4)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                frame_times.append(time.monotonic())
            else:
                data = json.loads(message)
                if data.get("type") == "frame_meta":
                    frame_metas.append(data)
        # Frames are never reused any more: the stream rate is the real render rate.
        assert len(frame_times) >= 4, f"expected >= 4 rendered frames with Edge, got {len(frame_times)}"
        gaps = [frame_times[i] - frame_times[i - 1] for i in range(1, len(frame_times))]
        assert max(gaps) <= 2.0, f"Edge preview render gap too large: {max(gaps):.2f}s"
        assert frame_metas
        meta = frame_metas[-1]["meta"]
        assert meta["fullscreen"] is True and meta["capture_width"] == vw and meta["capture_height"] == vh

        def norm(point: list[int]) -> tuple[float, float]:
            return round((point[0] - vx) / max(1, vw - 1), 5), round((point[1] - vy) / max(1, vh - 1), 5)

        bnx, bny = norm(button["center"])
        enx, eny = norm(edit["center"])
        taken = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "takeover"})
        assert taken["ok"] and taken["status"]["control_owner"] == "user"
        for event, buttons in (("down", 1), ("up", 0)):
            ws.send(json.dumps({"type": "input", "action": "pointer", "event": event, "nx": bnx, "ny": bny, "button": "left", "buttons": buttons, "clicks": 1}))
            ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=5.0)
            assert ack["type"] == "input_ack", ack
        time.sleep(0.2)
        for event, buttons in (("down", 1), ("up", 0)):
            ws.send(json.dumps({"type": "input", "action": "pointer", "event": event, "nx": enx, "ny": eny, "button": "left", "buttons": buttons, "clicks": 1}))
            ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=5.0)
            assert ack["type"] == "input_ack", ack
        ws.send(json.dumps({"type": "input", "action": "text", "text": "上海海事大学"}))
        ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=5.0)
        assert ack["type"] == "input_ack", ack
        # Special key (Backspace) must reach the focused page input through CDP.
        for event in ("down", "up"):
            ws.send(json.dumps({"type": "input", "action": "key", "event": event, "key": "Backspace", "code": "Backspace"}))
            ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=5.0)
            assert ack["type"] == "input_ack", ack
        # Press-and-drag on a page range slider must deliver press + drag moves + release.
        range_rect = drag_range["rect"]
        sx = int(range_rect["left"]) + 6
        ex = int(range_rect["right"]) - 6
        sy = int((range_rect["top"] + range_rect["bottom"]) // 2)
        rnx0, rny0 = norm([sx, sy])
        rnx1, rny1 = norm([ex, sy])
        for event, buttons, px, py in (
            ("down", 1, rnx0, rny0),
            ("move", 1, round((rnx0 + rnx1) / 2, 5), rny0),
            ("move", 1, rnx1, rny1),
            ("up", 0, rnx1, rny1),
        ):
            ws.send(
                json.dumps(
                    {
                        "type": "input",
                        "action": "pointer",
                        "event": event,
                        "nx": px,
                        "ny": py,
                        "button": "left",
                        "buttons": buttons,
                        "clicks": 1,
                    }
                )
            )
            ack = _ws_recv_until(ws, {"input_ack", "input_error"}, timeout=5.0)
            assert ack["type"] == "input_ack", ack
        released = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "release"})
        assert released["ok"] and released["status"]["state"] == "running"
        assert released["status"]["control_owner"] == "user"
        _grant_ai_control(session)

        probe = session.request("state.probe", {"condition": "text_exists", "text": "Clicked", "use_dom": True}, timeout=8)
        assert probe["matched"] is True, probe
        snap2 = session.request("uia.snapshot", {"use_dom": True, "include_tree": True, "max_nodes": 400, "timeout_ms": 8000}, timeout=12)
        assert any(e.get("value") == "上海海事大" for e in snap2["elements"]), snap2["elements"]
        range_after = next(e for e in snap2["elements"] if e.get("name") == "drag-range")
        assert int(float(range_after.get("value") or 0)) >= 85, range_after

        # Window resize/maximize regression: every pixel comes from the window's own
        # PrintWindow bitmap, so after a resize the next frames must show the browser at
        # its new geometry with no degraded windows (previously a stale CDP overlay was
        # pasted at the old rectangle).
        meta_before = frame_metas[-1]["meta"]
        assert "overlays" not in meta_before
        browser_hwnd = launch["windows"][0]["hwnd"]
        window_id = launch["windows"][0]["window_id"]
        resized = session.request(
            "app.control",
            {"mode": "resize", "window_id": window_id, "window_loc": [-11, -11], "window_size": [2582, 1550]},
            mutating=True,
            timeout=8,
        )
        assert resized["rect"]["width"] >= 2580, resized
        deadline = time.monotonic() + 6.0
        updated_meta = None
        updated_frame: bytes | None = None
        pending_meta: dict | None = None
        while time.monotonic() < deadline and updated_meta is None:
            try:
                message = ws.recv(timeout=0.4)
            except TimeoutError:
                continue
            if isinstance(message, bytes):
                if pending_meta is not None:
                    candidate = pending_meta
                    pending_meta = None
                    window = next(
                        (w for w in (candidate.get("windows") or []) if int(w.get("hwnd") or 0) == int(browser_hwnd)),
                        None,
                    )
                    if (
                        window is not None
                        and int((window.get("rect") or {}).get("width", 0)) >= 2580
                    ):
                        updated_meta = candidate
                        updated_frame = message
                continue
            data = json.loads(message)
            if data.get("type") == "frame_meta":
                pending_meta = data.get("meta") or {}
        assert updated_meta is not None, "browser window geometry did not refresh after resize"
        assert updated_frame is not None
        assert updated_meta["fullscreen"] is True
        assert updated_meta["capture_width"] == vw and updated_meta["capture_height"] == vh
        # The whole-screen preview dimensions must stay unchanged after the window resize.
        assert (updated_meta["width"], updated_meta["height"]) == expected_full
        # The resized browser window is really painted in the frame (chrome + page from one
        # PrintWindow bitmap), not a flat placeholder.
        frame_image = np.asarray(Image.open(io.BytesIO(updated_frame)).convert("RGB"), dtype=np.uint8)
        scale_x = frame_image.shape[1] / float(updated_meta["capture_width"])
        scale_y = frame_image.shape[0] / float(updated_meta["capture_height"])
        window_rect = next(
            w["rect"] for w in updated_meta["windows"] if int(w.get("hwnd") or 0) == int(browser_hwnd)
        )
        left = max(0, int((window_rect["left"] - updated_meta["origin_x"]) * scale_x))
        top = max(0, int((window_rect["top"] - updated_meta["origin_y"]) * scale_y))
        right = min(frame_image.shape[1], int((window_rect["right"] - updated_meta["origin_x"]) * scale_x))
        bottom = min(frame_image.shape[0], int((window_rect["bottom"] - updated_meta["origin_y"]) * scale_y))
        region = frame_image[top:bottom, left:right, :]
        assert region.size > 0 and float(region.std()) > 5.0, "resized browser window is not painted in the frame"

        # Thin Chromium overlays such as the link-target status bubble are owned
        # Chrome_WidgetWin windows too, but must never be treated as a modal popup: hovering
        # a link must not block/ignore subsequent preview input on the page.
        dom_snap = session.request("uia.snapshot", {"use_dom": True, "include_tree": True, "max_nodes": 400, "timeout_ms": 8000}, timeout=12)
        link_el = next(e for e in dom_snap["elements"] if e.get("name") == "Hover Link")
        taken_overlay = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "takeover"})
        assert taken_overlay["ok"] and taken_overlay["status"]["control_owner"] == "user"
        _ws_move_point(ws, link_el["center"], vx, vy, vw, vh)
        _ws_wait_thin_overlay(ws, browser_hwnd)
        _ws_click_point(ws, link_el["center"], vx, vy, vw, vh)
        released_overlay = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "release"})
        assert released_overlay["ok"]
        _grant_ai_control(session)
        overlay_probe = session.request("state.probe", {"condition": "text_exists", "text": "Link Clicked", "use_dom": True}, timeout=8)
        assert overlay_probe["matched"] is True, overlay_probe

        # Native browser popup regression (Edge "..." menu): clicks on the popup must reach
        # the popup window instead of being injected into the page behind it via CDP, and
        # clicks outside / Escape must dismiss the popup.
        ui_snap = session.request("uia.snapshot", {"include_tree": True, "max_nodes": 1500, "timeout_ms": 8000}, timeout=12)
        menu_btn = next(
            e
            for e in ui_snap["elements"]
            if e.get("class_name") == "BrowserAppMenuButton" or e.get("automation_id") == "view_1011"
        )
        taken2 = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "takeover"})
        assert taken2["ok"] and taken2["status"]["control_owner"] == "user"
        _ws_click_point(ws, menu_btn["center"], vx, vy, vw, vh)
        _ws_wait_browser_popup(ws, browser_hwnd, True)
        # Clicking a blank page area dismisses the popup (the dismissing click is swallowed).
        _ws_click_point(ws, [300, 700], vx, vy, vw, vh)
        _ws_wait_browser_popup(ws, browser_hwnd, False)
        # Escape also dismisses the popup even though the page had CDP focus.
        _ws_click_point(ws, menu_btn["center"], vx, vy, vw, vh)
        _ws_wait_browser_popup(ws, browser_hwnd, True)
        _ws_send_preview_input(ws, {"action": "key", "event": "down", "key": "Escape", "code": "Escape"})
        _ws_send_preview_input(ws, {"action": "key", "event": "up", "key": "Escape", "code": "Escape"})
        _ws_wait_browser_popup(ws, browser_hwnd, False)
        # Open the menu again and click the "New tab" item through the popup window.
        _ws_click_point(ws, menu_btn["center"], vx, vy, vw, vh)
        _ws_wait_browser_popup(ws, browser_hwnd, True)
        released2 = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "release"})
        assert released2["ok"]
        _grant_ai_control(session)
        menu_snap = session.request("uia.snapshot", {"include_tree": True, "max_nodes": 1500, "timeout_ms": 8000}, timeout=12)
        new_tab_item = next(
            (
                e
                for e in menu_snap["elements"]
                if e.get("control_type") == "MenuItem"
                and any(k in str(e.get("name") or "") for k in ("新建标签页", "New tab", "New Tab"))
            ),
            None,
        )
        assert new_tab_item is not None, "New tab menu item was not found in the Edge popup"
        taken3 = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "takeover"})
        assert taken3["ok"] and taken3["status"]["control_owner"] == "user"
        _ws_click_point(ws, new_tab_item["center"], vx, vy, vw, vh)
        _ws_wait_browser_popup(ws, browser_hwnd, False)
        released3 = _http_post(f"http://127.0.0.1:{preview.port}/api/control", preview.token, {"action": "release"})
        assert released3["ok"]
        _grant_ai_control(session)
        tabs_snap = session.request("uia.snapshot", {"include_tree": True, "max_nodes": 1500, "timeout_ms": 8000}, timeout=12)
        tab_items = [e for e in tabs_snap["elements"] if e.get("control_type") == "TabItem"]
        assert len(tab_items) >= 2, f"clicking the popup menu item did not open a new tab: {tab_items}"
    finally:
        if ws is not None:
            ws.close()
        preview.stop()
        try:
            session.stop()
        except Exception:
            pass
