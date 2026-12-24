"""Unit tests for shared Chromium child-surface capture composition."""

from __future__ import annotations

import os
import sys

import numpy as np
import pytest

from windows_mcp_isolated.controller import shared_desktop
from windows_mcp_isolated.controller.shared_desktop import (
    SharedSession,
    _browser_share_flags,
    _command_line_has_anti_occlusion_flags,
    _content_health,
    _is_chromium_exe,
    _overlay_bgr,
    read_process_command_line,
)


def test_overlay_bgr_pastes_child_and_clips_to_window_bounds() -> None:
    base = np.zeros((4, 5, 3), dtype=np.uint8)
    base[:, :] = (10, 20, 30)
    child = np.full((3, 4, 3), 200, dtype=np.uint8)
    out = _overlay_bgr(base, child, dx=2, dy=1)
    # Original base must not be mutated.
    assert int(base.max()) == 30
    # Pixels inside the window are replaced by the child surface.
    assert tuple(out[1, 2]) == (200, 200, 200)
    assert tuple(out[3, 4]) == (200, 200, 200)
    # Outside the child overlay the top-level chrome stays intact.
    assert tuple(out[0, 0]) == (10, 20, 30)
    assert tuple(out[1, 0]) == (10, 20, 30)
    assert tuple(out[0, 4]) == (10, 20, 30)


def test_overlay_bgr_handles_completely_outside_child() -> None:
    base = np.full((3, 3, 3), 5, dtype=np.uint8)
    child = np.full((2, 2, 3), 99, dtype=np.uint8)
    out = _overlay_bgr(base, child, dx=50, dy=-10)
    assert np.array_equal(out, base)


@pytest.mark.parametrize(
    ("cmdline", "expected"),
    [
        ('"msedge.exe" --disable-features=CalculateNativeWinOcclusion --profile-directory=Default', True),
        ('"chrome.exe" --disable-features=SleepingTabs,CalculateNativeWinOcclusion', True),
        ('"msedge.exe" --disable-features=calculatenativewinocclusion', True),
        ('"msedge.exe" --disable-features=CalculateNativeWinOcclusion,TabThrottling --restore-last-session', True),
        ('"msedge.exe" --disable-features=TabThrottling', False),
        ('"msedge.exe" --enable-features=CalculateNativeWinOcclusion', False),
        ('"msedge.exe" --disable-backgrounding-occluded-windows --disable-renderer-backgrounding', False),
        ("", False),
    ],
)
def test_command_line_anti_occlusion_flag_parsing(cmdline: str, expected: bool) -> None:
    assert _command_line_has_anti_occlusion_flags(cmdline) is expected


def test_is_chromium_exe_handles_paths_and_case() -> None:
    assert _is_chromium_exe("msedge.exe")
    assert _is_chromium_exe("MSEDGE.EXE")
    assert _is_chromium_exe(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    assert _is_chromium_exe("chrome.exe")
    assert _is_chromium_exe("brave.exe")
    assert not _is_chromium_exe("Weixin.exe")
    assert not _is_chromium_exe("firefox.exe")
    assert not _is_chromium_exe("")


def test_content_health_marks_only_occluded_non_flagged_chromium_as_stale_risk() -> None:
    risk = _content_health(is_chromium=True, anti_occlusion=False, occluded=True, source="printwindow_top")
    assert risk["content_source"] == "printwindow_top"
    assert risk["content_stale_risk"] is True
    assert "CalculateNativeWinOcclusion" in risk["content_hint"]

    flagged = _content_health(is_chromium=True, anti_occlusion=True, occluded=True, source="printwindow_top")
    assert flagged["content_stale_risk"] is False and flagged["content_hint"] == ""

    visible = _content_health(is_chromium=True, anti_occlusion=False, occluded=False, source="printwindow_top")
    assert visible["content_stale_risk"] is False and visible["content_hint"] == ""

    other_app = _content_health(is_chromium=False, anti_occlusion=False, occluded=True, source="printwindow_top")
    assert other_app["content_stale_risk"] is False

    child = _content_health(is_chromium=True, anti_occlusion=False, occluded=True, source="render_child")
    assert child["content_source"] == "render_child"
    assert child["content_stale_risk"] is False and child["content_hint"] == ""


def test_browser_share_flags_uses_process_command_line_for_chromium(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_cmdline(pid: int) -> str:
        calls.append(pid)
        return '"msedge.exe" --disable-features=CalculateNativeWinOcclusion'

    monkeypatch.setattr(shared_desktop, "read_process_command_line", fake_cmdline)
    assert _browser_share_flags(4321, "msedge.exe") == (True, True)
    assert calls == [4321]
    monkeypatch.setattr(shared_desktop, "read_process_command_line", lambda pid: "msedge.exe --profile-directory=Default")
    assert _browser_share_flags(4321, "msedge.exe") == (True, False)
    # Non-browser processes are never queried and never flagged as Chromium.
    called: list[int] = []
    monkeypatch.setattr(shared_desktop, "read_process_command_line", lambda pid: called.append(pid) or "")
    assert _browser_share_flags(4321, "Weixin.exe") == (False, False)
    assert called == []


def test_browser_share_flags_tolerates_query_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(pid: int) -> str:
        raise OSError("denied")

    monkeypatch.setattr(shared_desktop, "read_process_command_line", boom)
    assert _browser_share_flags(4321, "chrome.exe") == (True, False)


def test_read_process_command_line_reads_own_process() -> None:
    cmdline = read_process_command_line(os.getpid())
    assert os.path.basename(sys.executable).lower() in cmdline.lower()
    assert read_process_command_line(0) == ""


def test_shared_session_public_exposes_content_health_fields() -> None:
    session = SharedSession(
        share_id="s1",
        window_id="win-1",
        hwnd=123,
        pid=4321,
        exe="msedge.exe",
        class_name="Chrome_WidgetWin_1",
        title="Edge",
        scope="interact",
        is_chromium=True,
        anti_occlusion=True,
        content_source="printwindow_top",
        content_stale_risk=False,
    )
    public = session.public()
    assert public["is_chromium"] is True
    assert public["anti_occlusion"] is True
    assert public["content_source"] == "printwindow_top"
    assert public["content_stale_risk"] is False
