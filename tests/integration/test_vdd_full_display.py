"""Integration test for Route 3 whole-virtual-display sharing with a real Edge window.

Skipped unless a safe virtual monitor (MttVDD), windows-capture and Microsoft Edge are
available.  Uses an isolated temporary Edge profile with a seeded "College" bookmark
folder; never touches the user's browser profile or physical mouse/keyboard.
"""

from __future__ import annotations

import ctypes
import io
import json
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

import pytest
from PIL import Image

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller import virtual_display as vd
from windows_mcp_isolated.controller.virtual_desktop_manager import VirtualDesktopManager
from windows_mcp_isolated.controller.window_mover import move_window_to_display, restore_window, save_window_state
from windows_mcp_isolated.errors import UNSUPPORTED_INTERACTION, WMISError
from windows_mcp_isolated.runtime import desktop_api as api

pytest.importorskip("windows_capture")

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_SCRIPT = REPO_ROOT / "tests" / "fixtures" / "win32_test_app.py"
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetDlgItem.restype = wintypes.HWND
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
_user32.SetWindowPos.restype = wintypes.BOOL


def _edge_path() -> Path | None:
    for candidate in (
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ):
        if candidate.exists():
            return candidate
    return None


def _seed_edge_profile(base: Path) -> None:
    default = base / "Default"
    default.mkdir(parents=True, exist_ok=True)
    bookmarks = {
        "checksum": "",
        "roots": {
            "bookmark_bar": {
                "children": [
                    {
                        "date_added": "13370000000000000",
                        "date_last_used": "0",
                        "guid": "11111111-1111-4111-8111-111111111111",
                        "id": "1",
                        "name": "College",
                        "type": "folder",
                        "children": [
                            {
                                "date_added": "13370000000000000",
                                "date_last_used": "0",
                                "guid": "22222222-2222-4222-8222-222222222222",
                                "id": "2",
                                "name": "上海海事大学",
                                "type": "url",
                                "url": "https://www.shmtu.edu.cn/",
                            }
                        ],
                    },
                    {
                        "date_added": "13370000000000000",
                        "date_last_used": "0",
                        "guid": "33333333-3333-4333-8333-333333333333",
                        "id": "3",
                        "name": "Example",
                        "type": "url",
                        "url": "https://example.com/",
                    },
                ],
                "date_added": "13370000000000000",
                "date_last_used": "0",
                "date_modified": "13370000000000000",
                "guid": "00000000-0000-4000-8000-000000000001",
                "id": "4",
                "name": "Bookmarks bar",
                "type": "folder",
            },
            "other": {"children": [], "date_added": "13370000000000000", "date_last_used": "0", "date_modified": "0", "guid": "00000000-0000-4000-8000-000000000002", "id": "5", "name": "Other bookmarks", "type": "folder"},
            "synced": {"children": [], "date_added": "13370000000000000", "date_last_used": "0", "date_modified": "0", "guid": "00000000-0000-4000-8000-000000000003", "id": "6", "name": "Mobile bookmarks", "type": "folder"},
        },
        "version": 1,
    }
    (default / "Bookmarks").write_text(json.dumps(bookmarks, ensure_ascii=False, indent=2), encoding="utf-8")
    prefs = {
        "bookmark_bar": {"show_on_all_tabs": True},
        "browser": {"has_seen_welcome_page": True},
        "profile": {"exit_type": "Normal", "exited_cleanly": True},
        "sync": {"has_setup_complete": True},
        "edge": {"first_run": False},
    }
    (default / "Preferences").write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")


def _kill_tree(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _wait_edge_hwnd(pid: int, timeout_s: float = 25.0) -> int:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        best = 0
        best_area = 0
        for h in api.enum_windows():
            try:
                if not api.is_window(h) or not api.is_window_visible(h):
                    continue
                if api.get_window_pid(h) != pid or api.get_class_name(h) != "Chrome_WidgetWin_1":
                    continue
                rect = api.get_window_rect(h)
                area = rect.width() * rect.height()
                if area > best_area and rect.width() > 500:
                    best, best_area = int(h), area
            except Exception:
                continue
        if best:
            return best
        time.sleep(0.1)
    return 0


def _window_on_display(hwnd: int, display_rect: dict) -> bool:
    rect = api.get_window_rect(hwnd)
    cx = (rect.left + rect.right) // 2
    cy = (rect.top + rect.bottom) // 2
    return (
        int(display_rect["left"]) <= cx < int(display_rect["right"])
        and int(display_rect["top"]) <= cy < int(display_rect["bottom"])
    )


def _launch_fixture(tmp_path: Path, hwnd_file: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        [
            sys.executable,
            str(FIXTURE_SCRIPT),
            "--title",
            "WMIS VDD Foreign",
            "--x",
            "180",
            "--y",
            "150",
            "--hwnd-file",
            str(hwnd_file),
        ],
        cwd=str(REPO_ROOT),
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if hwnd_file.exists() and hwnd_file.read_text(encoding="utf-8").strip():
            time.sleep(0.35)
            return proc
        time.sleep(0.05)
    _kill_tree(proc)
    raise RuntimeError("fixture window did not appear")


def test_real_edge_full_display_popup_foreign_window_and_restore(tmp_path: Path) -> None:
    edge_exe = _edge_path()
    if edge_exe is None:
        pytest.skip("Microsoft Edge is not installed")
    probe = vd.probe_virtual_display(Settings(vdd_mode="prefer"))
    if not probe.get("available"):
        pytest.skip(f"no safe virtual display: {probe.get('reason')}")
    display = probe["selected"]
    display_rect = display["rect"]

    api.set_dpi_awareness()
    profile = tmp_path / "edge-profile"
    _seed_edge_profile(profile)
    edge_proc = None
    fixture_proc = None
    manager = None
    share_id = None
    fixture_saved = None
    fixture_hwnd = 0
    try:
        edge_proc = subprocess.Popen(
            [
                str(edge_exe),
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
                "--disable-features=msEdgeFirstRunExperience,msEdgeSyncPromo",
                "--new-window",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        hwnd = _wait_edge_hwnd(edge_proc.pid)
        assert hwnd, "Edge main window did not appear"
        time.sleep(0.6)
        original_rect = api.get_window_rect(hwnd).to_dict()
        original_monitor = str((api.monitor_from_window(hwnd) or {}).get("device", ""))
        assert original_monitor and original_monitor != display["device"]

        runtime = tmp_path / "runtime"
        settings = Settings(
            vdd_mode="prefer",
            runtime_dir=runtime,
            shared_consent_countdown_seconds=2.0,
            shared_uia_timeout=6.0,
        )
        manager = VirtualDesktopManager(settings)
        window_id = f"win-{hwnd:x}"
        candidates = manager.list_candidates(include_all=True)
        assert any(c["window_id"] == window_id for c in candidates), candidates
        requested = manager.request_virtual_desktop(scope="interact", reason="integration: full display", window_id=window_id)
        assert requested["status"] == "pending_user_approval"
        assert requested["request"]["kind"] == "virtual_desktop"
        assert requested["request"]["share_mode"] == "virtual-display"
        assert requested["request"]["will_share_full_display"] is True
        ack = manager.approve_request(requested["request"]["id"], source="user_click")
        assert ack["status"] == "approving"
        deadline = time.monotonic() + 10.0
        approved = None
        while time.monotonic() < deadline:
            status = manager.status_snapshot()
            approval = status.get("approval") or {}
            if approval.get("request_id") == requested["request"]["id"] and approval.get("state") in {"approved", "failed"}:
                assert approval["state"] == "approved", approval
                approved = {"status": "approved", "session": approval["session"]}
                break
            time.sleep(0.05)
        assert approved is not None
        session = approved["session"]
        share_id = session["session_id"]
        assert session["route"] == "shared-vdd"
        assert session["route_name"] == "虚拟桌面 (Route 3, VDD 整屏共享)"
        assert session["share_mode"] == "virtual-display"
        assert session["capture_backend"] == "wgc-monitor"
        assert session["display_device"] == display["device"]
        assert session["approved_by"] == "user_click"
        assert str((api.monitor_from_window(hwnd) or {}).get("device", "")) == display["device"]

        shot = manager.screenshot(share_id)
        meta = shot["meta"]
        assert meta["route"] == "shared-vdd"
        assert meta["share_mode"] == "virtual-display"
        assert meta["capture_backend"] == "wgc-monitor"
        assert (meta["width"], meta["height"]) == (display_rect["width"], display_rect["height"])
        assert (meta["origin_x"], meta["origin_y"]) == (display_rect["left"], display_rect["top"])
        assert any(w["hwnd"] == hwnd for w in meta["allowed_windows"])
        assert "Virtual Desktop Screenshot" in shot["text"]

        # Use Snapshot labels to click the seeded "College" bookmark folder.
        initial_snapshot = manager.snapshot(share_id)
        college = next((item for item in initial_snapshot["labels"].values() if item.get("name") == "College"), None)
        assert college is not None, [item.get("name") for item in initial_snapshot["labels"].values()]
        clicked = manager.click(share_id, int(college["x"]), int(college["y"]))
        assert clicked["ok"] is True and not clicked["yielded_after"], clicked

        # The Chromium popup is a separate top-level HWND of the same PID, yet it appears in
        # the full-display frame and in the allowed windows without yielding.
        popup_hwnd = 0
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not popup_hwnd:
            for h in api.enum_windows():
                try:
                    if (
                        h != hwnd
                        and api.is_window(h)
                        and api.is_window_visible(h)
                        and api.get_window_pid(h) == edge_proc.pid
                        and api.get_class_name(h) == "Chrome_WidgetWin_1"
                        and _window_on_display(h, display_rect)
                    ):
                        popup_hwnd = int(h)
                        break
                except Exception:
                    continue
            if not popup_hwnd:
                time.sleep(0.08)
        assert popup_hwnd, "College popup HWND did not appear on the shared virtual display"
        time.sleep(0.45)  # allow the WGC monitor session to deliver the updated frame

        shot_popup = manager.screenshot(share_id)
        meta_popup = shot_popup["meta"]
        allowed_hwnds = [w["hwnd"] for w in meta_popup["allowed_windows"]]
        assert popup_hwnd in allowed_hwnds and hwnd in allowed_hwnds
        popup_info = next(w for w in meta_popup["allowed_windows"] if w["hwnd"] == popup_hwnd)
        # The popup must actually be rendered inside the whole-screen image: compare the
        # popup region between the before/after full-screen frames.
        before = Image.open(io.BytesIO(shot["data"])).convert("RGB")
        after = Image.open(io.BytesIO(shot_popup["data"])).convert("RGB")
        assert before.size == after.size == (display_rect["width"], display_rect["height"])
        prect = popup_info["rect"]
        box = (
            max(0, int(prect["left"]) - int(display_rect["left"])),
            max(0, int(prect["top"]) - int(display_rect["top"])),
            min(before.width, int(prect["right"]) - int(display_rect["left"])),
            min(before.height, int(prect["bottom"]) - int(display_rect["top"])),
        )
        assert box[2] > box[0] and box[3] > box[1]
        diff_sum = 0
        diff_count = 0
        for y in range(box[1], box[3], 4):
            for x in range(box[0], box[2], 4):
                p0 = before.getpixel((x, y))
                p1 = after.getpixel((x, y))
                diff_sum += abs(p0[0] - p1[0]) + abs(p0[1] - p1[1]) + abs(p0[2] - p1[2])
                diff_count += 1
        assert diff_count and diff_sum / diff_count > 8.0, "popup region did not change in the full-screen frame"

        # Click the "上海海事大学" menu item inside the popup HWND.
        item_x = int(prect["left"]) + int(prect["width"]) // 2
        item_y = int(prect["top"]) + 24
        clicked_item = manager.click(share_id, item_x, item_y)
        assert clicked_item["ok"] is True and not clicked_item["yielded_after"], clicked_item
        title = ""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            title = api.get_window_text(hwnd)
            if "上海海事大学" in title:
                break
            time.sleep(0.15)
        assert "上海海事大学" in title, title
        assert not api.is_window(popup_hwnd)

        # A window from another process placed on the shared virtual display must never be
        # clicked; the click fails explicitly and the session yields with a clear reason.
        fixture_hwnd_file = tmp_path / "fixture-hwnd.txt"
        fixture_proc = _launch_fixture(tmp_path, fixture_hwnd_file)
        fixture_hwnd = int(fixture_hwnd_file.read_text(encoding="utf-8").strip())
        fixture_saved = save_window_state(fixture_hwnd)
        assert move_window_to_display(fixture_hwnd, display).get("ok") is True
        _user32.SetWindowPos(wintypes.HWND(fixture_hwnd), wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        time.sleep(0.2)
        assert _window_on_display(fixture_hwnd, display_rect)
        label_hwnd = int(_user32.GetDlgItem(wintypes.HWND(fixture_hwnd), 100))
        button_hwnd = int(_user32.GetDlgItem(wintypes.HWND(fixture_hwnd), 102))
        label_before = api.get_control_text(label_hwnd, timeout_ms=800) or ""
        button_rect = api.get_window_rect(button_hwnd)
        bx = (button_rect.left + button_rect.right) // 2
        by = (button_rect.top + button_rect.bottom) // 2
        reasons = manager._evaluate(session_obj(manager, share_id))
        assert "foreign_window_on_display" in reasons
        # The input router itself refuses to send posted messages to another process's
        # window, even if the yield state check is bypassed.
        with pytest.raises(WMISError) as hit_exc:
            manager._target_at(session_obj(manager, share_id), bx, by)
        assert hit_exc.value.code == UNSUPPORTED_INTERACTION
        assert "another process" in str(hit_exc.value)
        with pytest.raises(WMISError) as excinfo:
            manager.click(share_id, bx, by)
        assert excinfo.value.code in {UNSUPPORTED_INTERACTION, "WINDOW_YIELDED"}
        time.sleep(0.3)
        label_after = api.get_control_text(label_hwnd, timeout_ms=800) or ""
        assert label_after == label_before and "Button clicked" not in label_after
        restore_window(fixture_hwnd, fixture_saved)
        fixture_saved = None
        time.sleep(0.3)
        label_after_restore = api.get_control_text(label_hwnd, timeout_ms=800) or ""
        assert "Button clicked" not in label_after_restore

        released = manager.release_session(share_id)
        share_id = None
        assert released["status"] == "released"
        assert released["restored"] is True, released
        # Original window placement (monitor + rect) is restored after release.
        restored_monitor = str((api.monitor_from_window(hwnd) or {}).get("device", ""))
        restored_rect = api.get_window_rect(hwnd).to_dict()
        assert restored_monitor == original_monitor
        for key in ("left", "top", "width", "height"):
            assert abs(int(restored_rect[key]) - int(original_rect[key])) <= 2, (original_rect, restored_rect)
        assert not (runtime / "vdd-journal.json").exists()
    finally:
        if manager is not None and share_id is not None:
            try:
                manager.release_session(share_id)
            except Exception:
                pass
        if fixture_saved is not None and fixture_hwnd:
            try:
                restore_window(fixture_hwnd, fixture_saved)
            except Exception:
                pass
        _kill_tree(fixture_proc)
        _kill_tree(edge_proc)


def session_obj(manager: VirtualDesktopManager, share_id: str):
    return manager._get_session(share_id)
