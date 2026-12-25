"""Integration tests for shared real-desktop windows (Route A).

These run on the default desktop with our own classic Win32 test windows. They are made
topmost so tests are deterministic against the user's other windows; actions only ever use
posted window messages / WM_SETTEXT and never activate or move the physical cursor.
"""

from __future__ import annotations

import base64
import ctypes
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from ctypes import wintypes
from pathlib import Path

import pytest
from websockets.sync.client import connect as ws_connect

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller import shared_desktop
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.controller.shared_desktop import SharedDesktopManager
from windows_mcp_isolated.errors import (
    SHARE_READ_ONLY,
    SHARE_REQUEST_NOT_FOUND,
    UNSUPPORTED_INTERACTION,
    WINDOW_NOT_RENDERABLE,
    WINDOW_NOT_SHARED,
    WINDOW_YIELDED,
    WMISError,
)
from windows_mcp_isolated.preview.server import PreviewServer
from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.tools._helpers import parse_shared_target

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_SCRIPT = REPO_ROOT / "tests" / "fixtures" / "win32_test_app.py"
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetDlgItem.restype = wintypes.HWND
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
_user32.SetWindowPos.restype = wintypes.BOOL


def _text(hwnd: int) -> str:
    return api.get_control_text(hwnd, timeout_ms=800) or ""


class _SharedWindow:
    def __init__(self, tmp_path: Path, title: str, extra_args: list[str] | None = None) -> None:
        self.hwnd_file = tmp_path / f"{title.replace(' ', '_')}.txt"
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(FIXTURE_SCRIPT),
                "--title",
                title,
                "--x",
                "180",
                "--y",
                "150",
                "--hwnd-file",
                str(self.hwnd_file),
                *(extra_args or []),
            ],
            cwd=str(REPO_ROOT),
        )
        self.hwnd = 0
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self.hwnd_file.exists() and self.hwnd_file.read_text(encoding="utf-8").strip():
                self.hwnd = int(self.hwnd_file.read_text(encoding="utf-8").strip())
                break
            time.sleep(0.05)
        if not self.hwnd:
            self.close()
            raise RuntimeError("test window did not appear")
        time.sleep(0.35)
        # Topmost so the test window is not covered by the user's foreground window.
        _user32.SetWindowPos(wintypes.HWND(self.hwnd), wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        time.sleep(0.15)
        # Topmost shell overlays (XAML islands) may still sit above us somewhere; pick a
        # position where both the button and the edit control are actually on top.
        for left, top in ((180, 150), (40, 40), (60, 620), (1250, 120), (1250, 620), (700, 620), (40, 300)):
            _user32.SetWindowPos(wintypes.HWND(self.hwnd), wintypes.HWND(-1), int(left), int(top), 0, 0, 0x0001 | 0x0004 | 0x0010)
            time.sleep(0.12)
            ok = True
            for offset_x, offset_y in ((466, 114), (211, 114)):
                point = api.window_from_point(left + offset_x, top + offset_y)
                root = api.get_ancestor(point, api.GA_ROOT) if point else 0
                if root != self.hwnd:
                    ok = False
                    break
            if ok:
                break

    def move_topmost_to(self, left: int, top: int, width: int, height: int) -> None:
        """Move/resize this window to exact bounds as topmost without activating it."""
        _user32.SetWindowPos(
            wintypes.HWND(self.hwnd),
            wintypes.HWND(-1),
            int(left),
            int(top),
            int(width),
            int(height),
            0x0010,  # SWP_NOACTIVATE
        )
        time.sleep(0.15)

    def close(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


@pytest.fixture()
def test_window(tmp_path: Path):
    win = _SharedWindow(tmp_path, "WMIS Shared Test")
    try:
        yield win
    finally:
        win.close()


@pytest.fixture()
def manager() -> SharedDesktopManager:
    return SharedDesktopManager(Settings(shared_yield_idle_ms=300, shared_uia_timeout=8.0, vdd_mode="off"))


def _candidate_for(manager: SharedDesktopManager, hwnd: int) -> dict:
    candidates = manager.list_candidates()
    cand = next((c for c in candidates if c["window_id"] == f"win-{hwnd:x}"), None)
    assert cand is not None, f"test window {hwnd:#x} not listed among {len(candidates)} candidates"
    return cand


def _share(manager: SharedDesktopManager, hwnd: int, scope: str) -> str:
    cand = _candidate_for(manager, hwnd)
    requested = manager.request_share(cand["window_id"], "pytest shared window", scope=scope)
    assert requested["status"] == "pending_user_approval"
    # Approval is a user-only action through the manager's user API; it acknowledges
    # immediately and completes in the background.
    ack = manager.approve_share(requested["request"]["id"])
    assert ack["status"] == "approving"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        status = manager.status_snapshot()
        approval = status.get("approval") or {}
        if approval.get("request_id") == requested["request"]["id"] and approval.get("state") in {"approved", "failed"}:
            assert approval["state"] == "approved", approval
            session = next(s for s in status["sessions"] if s["share_id"] == approval["share_id"])
            return session["share_id"]
        time.sleep(0.02)
    raise AssertionError("approval did not finish")


def _approve_session(manager: SharedDesktopManager, request_id: int) -> dict:
    ack = manager.approve_share(request_id)
    assert ack["status"] == "approving"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        status = manager.status_snapshot()
        approval = status.get("approval") or {}
        if approval.get("request_id") == request_id and approval.get("state") in {"approved", "failed"}:
            assert approval["state"] == "approved", approval
            return next(s for s in status["sessions"] if s["share_id"] == approval["share_id"])
        time.sleep(0.02)
    raise AssertionError("approval did not finish")


def test_parse_shared_target():
    assert parse_shared_target(None) is None
    assert parse_shared_target("") is None
    assert parse_shared_target("shared:s1") == "s1"
    assert parse_shared_target("s12") == "s12"
    with pytest.raises(ValueError):
        parse_shared_target("win-123")


def test_approval_gate_and_observe_scope(manager: SharedDesktopManager, test_window: _SharedWindow):
    cand = _candidate_for(manager, test_window.hwnd)
    requested = manager.request_share(cand["window_id"], "observe first", scope="observe")
    assert requested["status"] == "pending_user_approval"
    # Not approved yet: no session exists, so nothing can be captured.
    with pytest.raises(WMISError) as excinfo:
        manager.screenshot("s1")
    assert excinfo.value.code == WINDOW_NOT_SHARED
    with pytest.raises(WMISError) as excinfo:
        manager.deny_share(requested["request"]["id"] + 99)
    assert excinfo.value.code == SHARE_REQUEST_NOT_FOUND

    approved_session = _approve_session(manager, requested["request"]["id"])
    share_id = approved_session["share_id"]
    shot = manager.screenshot(share_id)
    assert shot["meta"]["source"] == "shared"
    assert shot["meta"]["width"] == 620 and shot["meta"]["height"] == 420
    assert len(shot["data"]) > 1000
    assert "Shared Window Screenshot" in shot["text"]
    for key in ("content_source", "content_stale_risk", "content_hint", "is_chromium", "anti_occlusion"):
        assert key not in shot["meta"]
    assert "is_chromium" not in cand and "anti_occlusion" not in cand
    assert "cloaked" in cand

    # Observation only: mutating input is refused with SHARE_READ_ONLY.
    rect = shot["meta"]["rect"]
    with pytest.raises(WMISError) as excinfo:
        manager.click(share_id, rect["left"] + 60, rect["top"] + 70)
    assert excinfo.value.code == SHARE_READ_ONLY

    manager.revoke_share(share_id)
    with pytest.raises(WMISError) as excinfo:
        manager.screenshot(share_id)
    assert excinfo.value.code == WINDOW_NOT_SHARED


def test_interact_snapshot_posted_input_and_no_focus_steal(
    manager: SharedDesktopManager, test_window: _SharedWindow, monkeypatch: pytest.MonkeyPatch
):
    # Functional test: make "user input idle" deterministic regardless of real activity.
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    share_id = _share(manager, test_window.hwnd, "interact")
    label = int(_user32.GetDlgItem(wintypes.HWND(test_window.hwnd), 100))
    edit = int(_user32.GetDlgItem(wintypes.HWND(test_window.hwnd), 101))

    snap = manager.snapshot(share_id)
    assert "Shared Window Snapshot" in snap["text"]
    assert len(snap["data"]) > 1000
    labels = snap["labels"]
    assert labels
    # The title bar buttons must never be offered as shared elements.
    assert all(item.get("control_type") != "TitleBar" for item in labels.values())
    button_label = next(k for k, v in labels.items() if v.get("control_type") == "Button" and v.get("name") == "Click Me")
    edit_label = next(k for k, v in labels.items() if v.get("control_type") == "Edit")
    assert _text(label) == "Ready"

    fg_before = api.get_foreground_window()
    click = manager.click(share_id, int(labels[button_label]["x"]), int(labels[button_label]["y"]), clicks=1)
    assert click["ok"] and click["verified"] == "unverified"
    assert click["yielded_after"] is False
    time.sleep(0.2)
    assert _text(label) == "Button clicked"

    typed = manager.type_text(share_id, int(labels[edit_label]["x"]), int(labels[edit_label]["y"]), "hello shared", clear=True)
    assert typed["verified"] == "readback"
    assert _text(edit) == "hello shared"
    typed2 = manager.type_text(share_id, int(labels[edit_label]["x"]), int(labels[edit_label]["y"]), "!", clear=False)
    assert typed2["verified"] == "readback"
    assert _text(edit) == "hello shared!"

    scrolled = manager.scroll(share_id, int(labels[edit_label]["x"]), int(labels[edit_label]["y"]), delta=-120)
    assert scrolled["ok"] and scrolled["yielded_after"] is False

    # Posted messages must not pull the shared window (or its process) to the foreground.
    fg_after = api.get_foreground_window()
    assert fg_after == fg_before
    assert api.get_window_pid(fg_after) != api.get_window_pid(test_window.hwnd)

    # Clicking outside the client area (title bar) is refused: window chrome stays with the user.
    rect = snap["meta"]["rect"]
    with pytest.raises(WMISError) as excinfo:
        manager.click(share_id, rect["left"] + 20, rect["top"] + 8)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION


def test_occluded_win32_window_still_accepts_background_input(
    manager: SharedDesktopManager,
    test_window: _SharedWindow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    cover = _SharedWindow(tmp_path, "WMIS Cover Test")
    try:
        target_rect = api.get_window_rect(test_window.hwnd).to_dict()
        cover.move_topmost_to(target_rect["left"], target_rect["top"], target_rect["width"], target_rect["height"])
        share_id = _share(manager, test_window.hwnd, "interact")
        snap = manager.snapshot(share_id)
        labels = snap["labels"]
        button_label = next(k for k, v in labels.items() if v.get("name") == "Click Me")
        edit_labels = [k for k, v in labels.items() if v.get("control_type") == "Edit"]
        edit_label = min(edit_labels, key=lambda k: labels[k]["rect"]["height"])
        bx, by = int(labels[button_label]["x"]), int(labels[button_label]["y"])
        ex, ey = int(labels[edit_label]["x"]), int(labels[edit_label]["y"])

        # The cover really sits on top at both interaction points.
        for px, py in ((bx, by), (ex, ey)):
            hit = api.window_from_point(px, py)
            assert api.get_ancestor(hit, api.GA_ROOT) == cover.hwnd
        assert snap["meta"].get("occluded") is True
        assert "Occlusion note" in snap["text"]

        fg_before = api.get_foreground_window()
        cover_rect_before = api.get_window_rect(cover.hwnd).to_dict()
        label = int(_user32.GetDlgItem(wintypes.HWND(test_window.hwnd), 100))
        edit = int(_user32.GetDlgItem(wintypes.HWND(test_window.hwnd), 101))
        assert _text(label) == "Ready"

        click = manager.click(share_id, bx, by, clicks=1)
        assert click["ok"] and click["yielded_after"] is False
        time.sleep(0.2)
        assert _text(label) == "Button clicked"

        typed = manager.type_text(share_id, ex, ey, "covered but works", clear=True)
        assert typed["verified"] == "readback" and typed["yielded_after"] is False
        assert _text(edit) == "covered but works"

        scrolled = manager.scroll(share_id, ex, ey, delta=-120)
        assert scrolled["ok"] and scrolled["yielded_after"] is False

        # User's foreground, the cover window and z-order are untouched: nothing was raised/activated.
        fg_after = api.get_foreground_window()
        assert fg_after == fg_before
        assert api.get_window_pid(fg_after) != api.get_window_pid(test_window.hwnd)
        assert api.get_window_rect(cover.hwnd).to_dict() == cover_rect_before
        hit_after = api.window_from_point(bx, by)
        assert api.get_ancestor(hit_after, api.GA_ROOT) == cover.hwnd
    finally:
        cover.close()


def test_cloaked_occluded_window_remains_capturable_without_stale_warning(
    manager: SharedDesktopManager, test_window: _SharedWindow, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    monkeypatch.setattr(shared_desktop.api, "get_foreground_window", lambda: 0)
    share_id = _share(manager, test_window.hwnd, "interact")
    # A window moved to another virtual desktop is cloaked but must still be a candidate
    # and remain capturable/active (no cloaked-based yield, no Chromium stale warning).
    monkeypatch.setattr(shared_desktop.api, "is_window_cloaked", lambda hwnd: int(hwnd) == int(test_window.hwnd))
    monkeypatch.setattr(shared_desktop, "_window_occluded", lambda hwnd: True)
    cand = _candidate_for(manager, test_window.hwnd)
    assert cand["cloaked"] is True

    shot = manager.screenshot(share_id)
    assert shot["meta"]["occluded"] is True
    assert "Occlusion note" in shot["text"]
    assert "Stale-content warning" not in shot["text"]
    for key in ("content_source", "content_stale_risk", "content_hint", "is_chromium", "anti_occlusion"):
        assert key not in shot["meta"]

    preview = manager.preview_jpeg(share_id, max_width=320, quality=70)
    for key in ("content_source", "content_stale_risk", "content_hint", "is_chromium", "anti_occlusion"):
        assert key not in preview["meta"]
    assert preview["meta"]["occluded"] is True

    snap = manager.snapshot(share_id)
    assert "Stale-content warning" not in snap["text"]
    status = manager.status_snapshot()
    session_state = next(s for s in status["sessions"] if s["share_id"] == share_id)
    assert session_state["state"] == "active"


def test_transparent_overlay_child_is_skipped_like_chromium(
    manager: SharedDesktopManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Chromium's WS_EX_TRANSPARENT Intermediate D3D Window must not swallow input."""
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    win = _SharedWindow(tmp_path, "WMIS Transparent Overlay", extra_args=["--transparent-overlay"])
    try:
        share_id = _share(manager, win.hwnd, "interact")
        snap = manager.snapshot(share_id)
        labels = snap["labels"]
        button_label = next(k for k, v in labels.items() if v.get("name") == "Click Me")
        edit_labels = [k for k, v in labels.items() if v.get("control_type") == "Edit"]
        edit_label = min(edit_labels, key=lambda k: labels[k]["rect"]["height"])
        bx, by = int(labels[button_label]["x"]), int(labels[button_label]["y"])
        ex, ey = int(labels[edit_label]["x"]), int(labels[edit_label]["y"])

        # The transparent overlay covers the whole client but must be skipped so the
        # click/type reach the real Button/Edit underneath (not the overlay or root).
        overlay = int(_user32.GetDlgItem(wintypes.HWND(win.hwnd), 105))
        assert overlay and api.get_window_style(overlay) & shared_desktop.WS_EX_TRANSPARENT
        target = shared_desktop._child_at_point(win.hwnd, bx, by)
        assert target and target != overlay and target != win.hwnd
        assert api.get_class_name(target) == "Button"

        label = int(_user32.GetDlgItem(wintypes.HWND(win.hwnd), 100))
        edit = int(_user32.GetDlgItem(wintypes.HWND(win.hwnd), 101))
        click = manager.click(share_id, bx, by, clicks=1)
        assert click["ok"] and click["yielded_after"] is False
        time.sleep(0.2)
        assert _text(label) == "Button clicked"
        typed = manager.type_text(share_id, ex, ey, "overlay skipped", clear=True)
        assert typed["verified"] == "readback"
        assert _text(edit) == "overlay skipped"
    finally:
        win.close()


def test_minimized_window_is_not_renderable(
    manager: SharedDesktopManager, test_window: _SharedWindow, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    share_id = _share(manager, test_window.hwnd, "interact")
    snap = manager.snapshot(share_id)
    button_label = next(k for k, v in snap["labels"].items() if v.get("name") == "Click Me")
    x, y = int(snap["labels"][button_label]["x"]), int(snap["labels"][button_label]["y"])

    # Simulate a minimized window without touching the user's real desktop layout.
    monkeypatch.setattr(shared_desktop.api, "is_iconic", lambda hwnd: hwnd == test_window.hwnd)
    with pytest.raises(WMISError) as excinfo:
        manager.click(share_id, x, y)
    assert excinfo.value.code == WINDOW_NOT_RENDERABLE
    with pytest.raises(WMISError) as excinfo:
        manager.screenshot(share_id)
    assert excinfo.value.code == WINDOW_NOT_RENDERABLE
    status = manager.status_snapshot()
    assert status["sessions"][0]["state"] == "yielded"
    assert "window_hidden" in status["sessions"][0]["state_reason"]


def test_app_popup_after_action_yields_until_resnapshot(
    manager: SharedDesktopManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    win = _SharedWindow(tmp_path, "WMIS Popup Test", extra_args=["--popup-on-click"])
    try:
        share_id = _share(manager, win.hwnd, "interact")
        snap = manager.snapshot(share_id)
        button_label = next(k for k, v in snap["labels"].items() if v.get("name") == "Click Me")
        x, y = int(snap["labels"][button_label]["x"]), int(snap["labels"][button_label]["y"])

        click = manager.click(share_id, x, y)
        assert click["ok"] is True
        assert click["yielded_after"] is True
        assert click["state"] == "yielded"
        assert "app_window_opened" in click["state_reason"]

        # Until a fresh Snapshot acknowledges the new app window, AI yields.
        with pytest.raises(WMISError) as excinfo:
            manager.click(share_id, x, y)
        assert excinfo.value.code == WINDOW_YIELDED
        assert "app_window_opened" in excinfo.value.details["reasons"]

        snap2 = manager.snapshot(share_id)
        assert "State: active" in snap2["text"]
        click2 = manager.click(share_id, x, y)
        assert click2["ok"] is True and click2["yielded_after"] is False
    finally:
        win.close()


def _post_control(port: int, token: str, payload: dict) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/control",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Preview-Token": token},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def test_preview_control_api_is_the_user_approval_entry(tmp_path: Path, test_window: _SharedWindow):
    settings = Settings(preview=True, monitor=False, runtime_dir=tmp_path / "runtime", shared_yield_idle_ms=300, shared_uia_timeout=8.0, vdd_mode="off")
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    preview.start()
    try:
        cand = _candidate_for(session.shared, test_window.hwnd)
        requested = session.shared.request_share(cand["window_id"], "api approval", scope="interact")
        rid = requested["request"]["id"]
        denied = _post_control(preview.port, preview.token, {"action": "deny_share", "request_id": rid})
        assert denied["ok"] is True
        assert denied["status"]["shared"]["pending_request"] is None
        assert denied["status"]["shared"]["sessions"] == []

        requested = session.shared.request_share(cand["window_id"], "api approval", scope="interact")
        rid = requested["request"]["id"]
        approved = _post_control(preview.port, preview.token, {"action": "approve_share", "request_id": rid})
        assert approved["ok"] is True
        # Approval is acknowledged immediately ("approving") and finishes in the background.
        assert approved["result"]["status"] == "approving"
        assert approved["result"]["source"] == "user_api"
        sessions: list[dict] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            sessions = session.status()["shared"]["sessions"]
            approval = session.status()["shared"].get("approval") or {}
            if sessions and approval.get("state") == "approved":
                break
            time.sleep(0.05)
        assert len(sessions) == 1
        share_id = sessions[0]["share_id"]
        assert sessions[0]["scope"] == "interact"
        assert sessions[0]["approved_by"] == "user_api"
        approval = session.status()["shared"]["approval"]
        assert approval["state"] == "approved" and approval["source"] == "user_api"
        assert approval["duration_ms"] is not None

        revoked = _post_control(preview.port, preview.token, {"action": "revoke_share"})
        assert revoked["ok"] is True
        assert revoked["status"]["shared"]["sessions"] == []

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_control(preview.port, preview.token, {"action": "approve_share", "request_id": 999})
        assert excinfo.value.code == 409
        bad = json.loads(excinfo.value.read().decode("utf-8"))
        assert bad["ok"] is False
        assert bad["code"] == SHARE_REQUEST_NOT_FOUND
        with pytest.raises(urllib.error.HTTPError):
            _post_control(preview.port, preview.token, {"action": "revoke_share", "share_id": share_id})
    finally:
        preview.stop()


def test_shared_preview_jpeg_and_monitor_stream(tmp_path: Path, test_window: _SharedWindow, monkeypatch: pytest.MonkeyPatch):
    settings = Settings(preview=True, monitor=False, runtime_dir=tmp_path / "runtime", shared_yield_idle_ms=300, shared_uia_timeout=8.0, preview_jpeg_quality=70, vdd_mode="off")
    session = IsolationSession(settings)
    share_id = _share(session.shared, test_window.hwnd, "interact")
    # Deterministic live click for the pointer assertion, independent of the user's real input.
    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    monkeypatch.setattr(shared_desktop.api, "get_foreground_window", lambda: 0)

    frame = session.shared.preview_jpeg(share_id, max_width=320, quality=70)
    assert frame["data"][:2] == b"\xff\xd8"  # JPEG
    assert frame["meta"]["share_id"] == share_id
    assert frame["meta"]["preview_width"] <= 320
    assert frame["meta"]["preview_height"] <= 320
    assert frame["meta"]["state"] in {"active", "yielded"}
    assert frame["meta"]["pointer"]["visible"] is False
    # A shared action updates the logical AI pointer carried by preview metadata.
    snap = session.shared.snapshot(share_id)
    button = next(v for v in snap["labels"].values() if v.get("name") == "Click Me")
    clicked = session.shared.click(share_id, int(button["x"]), int(button["y"]))
    assert clicked["ok"] is True
    moved = session.shared.preview_jpeg(share_id, max_width=1920, max_height=1080, quality=70)
    pointer = moved["meta"]["pointer"]
    assert pointer["visible"] is True and pointer["press_seq"] >= 1
    assert pointer["x"] == int(button["x"]) and pointer["y"] == int(button["y"])
    # Resolution tiers scale the fit box without cropping; the full window is preserved.
    box = moved["meta"]
    assert box["preview_width"] <= 1920 and box["preview_height"] <= 1080
    assert abs(box["preview_width"] / box["preview_height"] - box["width"] / box["height"]) < 0.02
    # The shared preview follows the same runtime resolution tiers as the hidden desktop.
    small = session.shared.preview_jpeg(share_id, max_width=854, max_height=480, quality=70)
    assert small["meta"]["preview_width"] <= 854 and small["meta"]["preview_height"] <= 480
    assert len(small["data"]) < len(moved["data"]) or (small["meta"]["preview_width"] == moved["meta"]["preview_width"])

    preview = PreviewServer(session, settings)
    preview.start()
    try:
        url = f"ws://127.0.0.1:{preview.port}/ws?token={preview.token}&vid=pytest-shared"
        with ws_connect(url, proxy=None, open_timeout=4, max_size=None) as ws:
            ws.send(json.dumps({"type": "viewer", "active": True, "source": "shared", "share_id": share_id}))
            received = None
            pending_meta = None
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                message = ws.recv(timeout=max(0.1, deadline - time.monotonic()))
                if isinstance(message, bytes):
                    if pending_meta is not None:
                        received = (pending_meta, message)
                        break
                    continue
                data = json.loads(message)
                if data.get("type") == "frame_meta" and data.get("source") == "shared":
                    pending_meta = data["meta"]
        assert received is not None, "shared frame_meta + JPEG was not streamed to the monitor websocket"
        meta, jpeg = received
        assert meta["share_id"] == share_id
        assert meta["source"] == "shared"
        assert meta["pointer"]["visible"] is True
        assert meta["fps_target"] == 10.0
        assert jpeg[:2] == b"\xff\xd8"
    finally:
        preview.stop()


def test_share_request_auto_approves_after_countdown(tmp_path: Path, test_window: _SharedWindow):
    settings = Settings(
        preview=False,
        monitor=False,
        runtime_dir=tmp_path / "runtime",
        shared_yield_idle_ms=300,
        shared_uia_timeout=8.0,
        shared_consent_countdown_seconds=0.3,
        vdd_mode="off",
    )
    session = IsolationSession(settings)
    try:
        cand = _candidate_for(session.shared, test_window.hwnd)
        requested = session.shared.request_share(cand["window_id"], "auto approve", scope="interact")
        pending = requested["request"]
        assert requested["status"] == "pending_user_approval"
        assert pending["auto_approve"] is True
        assert pending["remaining_seconds"] <= 0.3
        assert "expires_at" in pending
        deadline = time.monotonic() + 4.0
        sessions: list[dict] = []
        while time.monotonic() < deadline:
            sessions = session.status()["shared"]["sessions"]
            if sessions:
                break
            time.sleep(0.05)
        assert len(sessions) == 1 and sessions[0]["scope"] == "interact"
        assert session.status()["shared"]["pending_request"] is None
        actions = [a["tool"] for a in session.get_actions()]
        assert "Share:auto_approve" in actions
    finally:
        session.stop()

    # Denying before the countdown cancels the auto approval.
    manager = SharedDesktopManager(Settings(shared_consent_countdown_seconds=5.0, vdd_mode="off"))
    cand = _candidate_for(manager, test_window.hwnd)
    requested = manager.request_share(cand["window_id"], "deny me", scope="interact")
    denied = manager.deny_share(requested["request"]["id"])
    assert denied["status"] == "denied"
    assert manager.status_snapshot()["pending_request"] is None
    assert manager.status_snapshot()["sessions"] == []


def test_yield_on_recent_input_and_foreground(manager: SharedDesktopManager, test_window: _SharedWindow, monkeypatch: pytest.MonkeyPatch):
    share_id = _share(manager, test_window.hwnd, "interact")
    snap = manager.snapshot(share_id)
    button_label = next(k for k, v in snap["labels"].items() if v.get("name") == "Click Me")
    x, y = int(snap["labels"][button_label]["x"]), int(snap["labels"][button_label]["y"])

    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 0)
    with pytest.raises(WMISError) as excinfo:
        manager.click(share_id, x, y)
    assert excinfo.value.code == WINDOW_YIELDED
    assert excinfo.value.code == WINDOW_YIELDED
    assert "user_input_recent" in excinfo.value.details["reasons"]
    status = manager.status_snapshot()
    assert status["sessions"][0]["state"] == "yielded"
    assert "user_input_recent" in status["sessions"][0]["state_reason"]

    monkeypatch.setattr(shared_desktop.api, "get_last_input_age_ms", lambda: 10_000_000)
    monkeypatch.setattr(shared_desktop.api, "get_foreground_window", lambda: test_window.hwnd)
    with pytest.raises(WMISError) as excinfo:
        manager.click(share_id, x, y)
    assert excinfo.value.code == WINDOW_YIELDED
    assert "target_foreground" in excinfo.value.details["reasons"]

    monkeypatch.setattr(shared_desktop.api, "get_foreground_window", lambda: 0)
    ok = manager.click(share_id, x, y)
    assert ok["ok"] and ok["yielded_after"] is False
