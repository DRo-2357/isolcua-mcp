"""Unit tests for launching applications directly on the virtual display (R6)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from windows_mcp_isolated.controller import vdd_launcher as launcher
from windows_mcp_isolated.errors import (
    APPLICATION_LAUNCH_FAILED,
    INVALID_ARGUMENT,
    TIMEOUT,
    UNSUPPORTED_APPLICATION,
    VDD_UNAVAILABLE,
    WMISError,
)


class _Rect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left, self.top, self.right, self.bottom = left, top, right, bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top

    def to_dict(self) -> dict[str, int]:
        return {"left": self.left, "top": self.top, "right": self.right, "bottom": self.bottom, "width": self.width(), "height": self.height()}


class FakeWin32:
    CREATE_NEW_PROCESS_GROUP = 0x200
    CREATE_UNICODE_ENVIRONMENT = 0x400
    SW_HIDE = 0
    SW_SHOWNOACTIVATE = 4
    WS_EX_TOOLWINDOW = 0x80
    WM_CLOSE = 0x10
    WAIT_OBJECT_0 = 0

    def __init__(self, display: dict, *, windows: list[dict] | None = None, show_visible: bool = False) -> None:
        self.display = display
        self.events: list[tuple] = []
        self.windows: dict[int, dict] = {}
        self.next_hwnd = 7000
        self.pid = 6000
        self.window_specs = list(windows or [])
        self.show_visible = show_visible
        self.set_placement_ok = True
        self.exited = False
        self.exit_code = 0
        self.terminated_jobs: list[int] = []
        self.terminated_procs: list[int] = []
        self.closed_handles: list[int] = []
        self.posts: list[tuple] = []
        self.shows: list[tuple] = []
        self.process_paths: dict[int, str] = {}
        # existing baseline window on the physical desktop
        self.windows[111] = {"pid": 999, "class": "Baseline", "title": "Baseline", "visible": True, "iconic": False, "owner": 0, "exstyle": 0, "rect": _Rect(0, 0, 100, 100), "placement": {"showCmd": 1}}

    def _monitor(self, rect: _Rect) -> dict:
        target = self.display["rect"]
        cx, cy = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        if target["left"] <= cx < target["right"] and target["top"] <= cy < target["bottom"]:
            return {"device": self.display["device"]}
        return {"device": "\\\\.\\DISPLAY1"}

    def create_process(self, command_line, **kwargs):
        self.events.append(("create_process", command_line, kwargs))
        assert kwargs["show_hidden"] is True
        assert not kwargs.get("desktop")
        self.last_command_line = command_line
        for spec in self.window_specs:
            hwnd = self.next_hwnd
            self.next_hwnd += 1
            self.windows[hwnd] = {
                "pid": int(spec.get("pid", self.pid)),
                "class": str(spec.get("class", "Notepad")),
                "title": str(spec.get("title", "Untitled")),
                "visible": bool(spec.get("visible", self.show_visible)),
                "iconic": False,
                "owner": int(spec.get("owner", 0)),
                "exstyle": int(spec.get("exstyle", 0)),
                "rect": _Rect(100, 100, 700, 500),
                "placement": {"flags": 0, "showCmd": 1, "ptMinPosition": {"x": -1, "y": -1}, "ptMaxPosition": {"x": -1, "y": -1}},
            }
        return (101, 102, self.pid, 103)

    def close_handle(self, handle):
        if handle:
            self.closed_handles.append(int(handle))

    def create_job_object(self, *, kill_on_close: bool = True) -> int:
        self.events.append(("create_job_object", kill_on_close))
        self.job_kill_on_close = kill_on_close
        return 900

    def assign_process_to_job(self, job, proc):
        self.events.append(("assign_job", job, proc))
        return True

    def terminate_job(self, job, exit_code=1):
        self.terminated_jobs.append(int(job))
        return True

    def terminate_process(self, proc, exit_code=1):
        self.terminated_procs.append(int(proc))
        return True

    def wait_process(self, proc, timeout_ms=0):
        return 0 if self.exited else 0x102

    def get_process_exit_code(self, proc):
        return self.exit_code

    def get_process_tree_pids(self, pid):
        return {int(pid)}

    def get_process_path(self, pid):
        return self.process_paths.get(int(pid), "")

    def set_window_pos(self, hwnd, insert_after=0, x=0, y=0, cx=0, cy=0, flags=0):
        self.events.append(("set_window_pos", int(hwnd), x, y, cx, cy, flags))
        if int(hwnd) in self.windows:
            self.windows[int(hwnd)]["rect"] = _Rect(int(x), int(y), int(x) + int(cx), int(y) + int(cy))
        return True

    def enum_windows(self):
        return list(self.windows.keys())

    def is_window(self, hwnd):
        return int(hwnd) in self.windows

    def is_window_visible(self, hwnd):
        return bool(self.windows[int(hwnd)]["visible"])

    def is_iconic(self, hwnd):
        return bool(self.windows[int(hwnd)]["iconic"])

    def is_window_cloaked(self, hwnd):
        return False

    def get_window_style(self, hwnd):
        return int(self.windows[int(hwnd)]["exstyle"])

    def get_window_owner(self, hwnd):
        return int(self.windows[int(hwnd)]["owner"])

    def get_window_rect(self, hwnd):
        return self.windows[int(hwnd)]["rect"]

    def get_window_pid(self, hwnd):
        return int(self.windows[int(hwnd)]["pid"])

    def get_class_name(self, hwnd):
        return str(self.windows[int(hwnd)]["class"])

    def get_window_text(self, hwnd):
        return str(self.windows[int(hwnd)]["title"])

    def get_window_placement(self, hwnd):
        return dict(self.windows[int(hwnd)]["placement"])

    def set_window_placement(self, hwnd, placement):
        self.events.append(("set_window_placement", int(hwnd), bool(self.windows[int(hwnd)]["visible"])))
        if not self.set_placement_ok:
            return False
        normal = placement.get("rcNormalPosition") or {}
        if normal:
            self.windows[int(hwnd)]["rect"] = _Rect(
                int(normal.get("left", 0)),
                int(normal.get("top", 0)),
                int(normal.get("right", 0)),
                int(normal.get("bottom", 0)),
            )
        return True

    def monitor_from_window(self, hwnd):
        return self._monitor(self.windows[int(hwnd)]["rect"])

    def show_window(self, hwnd, cmd):
        self.shows.append((int(hwnd), int(cmd)))
        self.events.append(("show_window", int(hwnd), int(cmd)))
        if int(cmd) == self.SW_HIDE:
            self.windows[int(hwnd)]["visible"] = False
        return True

    def show_window_no_activate(self, hwnd):
        self.events.append(("show_window_no_activate", int(hwnd)))
        self.shows.append((int(hwnd), self.SW_SHOWNOACTIVATE))
        self.windows[int(hwnd)]["visible"] = True
        return True

    def post_message(self, hwnd, msg, wparam=0, lparam=0):
        self.posts.append((int(hwnd), int(msg)))
        return True

    # Activation APIs must never be called (not even present on a real safe path).
    def activate_window(self, hwnd):
        raise AssertionError("launch must never activate a window")

    def set_foreground_window(self, hwnd):
        raise AssertionError("launch must never call SetForegroundWindow")


def _display() -> dict:
    return {
        "device": "\\\\.\\DISPLAY5",
        "rect": {"left": 1920, "top": 0, "right": 3840, "bottom": 1080, "width": 1920, "height": 1080},
        "work_rect": {"left": 1920, "top": 0, "right": 3840, "bottom": 1080, "width": 1920, "height": 1080},
        "safe": True,
    }


def _target(tmp_path, name: str = "dummy.exe") -> launcher.LaunchTarget:
    exe = tmp_path / name
    exe.write_bytes(b"MZ")
    return launcher.resolve_launch_target(executable=str(exe))


def test_resolve_launch_target_modes_and_validation(tmp_path) -> None:
    exe = tmp_path / "demo.exe"
    exe.write_bytes(b"MZ")
    t = launcher.resolve_launch_target(executable=str(exe), args=["--flag", "value"], cwd=str(tmp_path))
    assert t.executable == exe.resolve() and t.argv == ["--flag", "value"] and t.cwd == str(tmp_path.resolve())
    assert t.owned_process is True and t.is_folder is False

    by_name = launcher.resolve_launch_target(name=str(exe))
    assert by_name.executable == exe.resolve() and by_name.argv == []

    folder = tmp_path / "folder"
    folder.mkdir()
    f = launcher.resolve_launch_target(folder_path=str(folder))
    assert f.is_folder is True and f.owned_process is False
    assert f.executable.name.lower() == "explorer.exe"
    assert f.argv == [str(folder.resolve())]

    for kwargs in (
        {},
        {"executable": str(exe), "name": "demo"},
        {"folder_path": str(folder), "executable": str(exe)},
        {"folder_path": str(folder), "args": ["x"]},
    ):
        with pytest.raises(WMISError) as excinfo:
            launcher.resolve_launch_target(**kwargs)
        assert excinfo.value.code == INVALID_ARGUMENT, kwargs

    with pytest.raises(WMISError) as excinfo:
        launcher.resolve_launch_target(folder_path=str(tmp_path / "missing"))
    assert excinfo.value.code == APPLICATION_LAUNCH_FAILED

    with pytest.raises(WMISError) as excinfo:
        launcher.resolve_launch_target(name="definitely-not-an-app-xyz")
    assert excinfo.value.code == APPLICATION_LAUNCH_FAILED

    explorer = tmp_path / "explorer.exe"
    explorer.write_bytes(b"MZ")
    with pytest.raises(WMISError) as excinfo:
        launcher.resolve_launch_target(executable=str(explorer))
    assert excinfo.value.code == UNSUPPORTED_APPLICATION

    with pytest.raises(WMISError) as excinfo:
        launcher.resolve_launch_target(executable=str(exe), args=["ok"], cwd=str(tmp_path / "missing"))
    assert excinfo.value.code == INVALID_ARGUMENT


def test_launch_hidden_place_on_vdd_then_show_noactivate(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    display = _display()
    fake = FakeWin32(display, windows=[{"class": "Notepad", "title": "Untitled - Notepad"}])
    monkeypatch.setattr(launcher, "api", fake)
    monkeypatch.setattr(launcher, "POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(launcher, "STABLE_WINDOW_S", 0.01)
    result = launcher.launch_on_virtual_desktop(_target(tmp_path), display, wait_timeout=1.0, api_mod=fake)
    assert result["ok"] is True and result["status"] == "launched"
    assert result["method"] == "post_show_noactivate"
    assert result["flash_observed"] is False
    assert result["owned_process"] is True
    assert len(result["windows"]) == 1
    win = result["windows"][0]
    assert win["hwnd"] == 7000 and win["window_id"] == "win-1b58" and win["on_display"] is True
    assert fake.job_kill_on_close is False
    # Order: create hidden -> place while hidden -> show no-activate.
    kinds = [e[0] for e in fake.events]
    assert kinds.index("create_process") < kinds.index("set_window_placement") < kinds.index("show_window_no_activate")
    place_event = next(e for e in fake.events if e[0] == "set_window_placement")
    assert place_event[2] is False, "window must still be hidden when placed"
    assert fake.windows[7000]["visible"] is True
    assert fake._monitor(fake.windows[7000]["rect"])["device"] == display["device"]
    assert "resolve" not in result["stages"]  # resolve timing is added by the manager
    assert {"spawn", "place", "show", "wait_window", "total"} <= set(result["stages"])
    assert result["limitations"]
    assert 101 in fake.closed_handles and 900 in fake.closed_handles
    assert fake.terminated_jobs == [] and fake.terminated_procs == []


def test_launch_multiple_top_level_windows_all_placed(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    display = _display()
    fake = FakeWin32(
        display,
        windows=[
            {"class": "Notepad", "title": "Main"},
            {"class": "Notepad", "title": "Panel"},
            {"class": "Shell_TrayWnd", "title": "Taskbar"},
            {"class": "GDI+ Hook Window Class", "title": "GDI+ Window (dummy.exe)"},
        ],
    )
    monkeypatch.setattr(launcher, "POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(launcher, "STABLE_WINDOW_S", 0.01)
    result = launcher.launch_on_virtual_desktop(_target(tmp_path), display, wait_timeout=1.0, api_mod=fake)
    assert sorted(w["hwnd"] for w in result["windows"]) == [7000, 7001]
    assert all(fake.windows[h]["visible"] for h in (7000, 7001))
    assert all(fake._monitor(fake.windows[h]["rect"])["device"] == display["device"] for h in (7000, 7001))
    assert all(w["hwnd"] not in {7002, 7003} for w in result["windows"])


def test_launch_adopts_new_same_name_window_after_activation_stub_exits_zero(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    display = _display()
    # Windows 11 inbox notepad.exe may exit 0 after handing off to the packaged app.
    fake = FakeWin32(display, windows=[{"pid": 6100, "class": "Notepad", "title": "Untitled - Notepad"}])
    fake.exited = True
    fake.exit_code = 0
    fake.process_paths[6100] = r"C:\Program Files\WindowsApps\FakeNotepad\Notepad.exe"
    monkeypatch.setattr(launcher, "POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(launcher, "STABLE_WINDOW_S", 0.01)
    exe = tmp_path / "Notepad.exe"
    exe.write_bytes(b"MZ")
    target = launcher.resolve_launch_target(executable=str(exe))
    result = launcher.launch_on_virtual_desktop(target, display, wait_timeout=0.5, api_mod=fake)
    assert result["ok"] is True
    assert [w["pid"] for w in result["windows"]] == [6100]
    assert set(result["launched_pids"]) == {6000, 6100}
    assert fake.windows[7000]["visible"] is True
    assert fake._monitor(fake.windows[7000]["rect"])["device"] == display["device"]


def test_launch_flash_observed_when_app_shows_before_placement(tmp_path) -> None:
    display = _display()
    fake = FakeWin32(display, windows=[{"class": "CabinetWClass", "title": "Folder"}], show_visible=True)
    fake.window_specs[0]["pid"] = 999
    # Build a folder target without a real explorer path resolution in the fake backend.
    target = launcher.LaunchTarget(executable=tmp_path / "explorer.exe", argv=[str(tmp_path)], cwd=str(tmp_path), is_folder=True, owned_process=False)
    result = launcher.launch_on_virtual_desktop(target, display, wait_timeout=0.08, api_mod=fake, sleep=lambda _s: None)
    assert result["flash_observed"] is True
    assert "flash_observed=true" in result["note"]
    assert any(cmd == fake.SW_HIDE for _hwnd, cmd in fake.shows)
    assert fake.terminated_jobs == [] and fake.terminated_procs == []
    assert result["windows"][0]["pid"] == 999
    assert result["owned_process"] is False


def test_launch_timeout_cleans_up_process_tree(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    display = _display()
    fake = FakeWin32(display, windows=[])
    monkeypatch.setattr(launcher, "POLL_INTERVAL_S", 0.005)
    with pytest.raises(WMISError) as excinfo:
        launcher.launch_on_virtual_desktop(_target(tmp_path), display, wait_timeout=0.22, api_mod=fake)
    assert excinfo.value.code == TIMEOUT
    assert fake.terminated_jobs == [900]
    assert 101 in fake.closed_handles and 900 in fake.closed_handles


def test_launch_process_exit_before_window_is_explicit_failure(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    display = _display()
    fake = FakeWin32(display, windows=[])
    fake.exited = True
    fake.exit_code = 42
    monkeypatch.setattr(launcher, "POLL_INTERVAL_S", 0.005)
    with pytest.raises(WMISError) as excinfo:
        launcher.launch_on_virtual_desktop(_target(tmp_path), display, wait_timeout=0.25, api_mod=fake)
    assert excinfo.value.code == APPLICATION_LAUNCH_FAILED
    assert excinfo.value.details["exit_code"] == 42


def test_launch_placement_failure_rolls_back_window_and_process(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    display = _display()
    fake = FakeWin32(display, windows=[{"class": "Notepad", "title": "Main"}])
    fake.set_placement_ok = False
    monkeypatch.setattr(launcher, "POLL_INTERVAL_S", 0.005)
    with pytest.raises(WMISError) as excinfo:
        launcher.launch_on_virtual_desktop(_target(tmp_path), display, wait_timeout=1.0, api_mod=fake)
    assert excinfo.value.code == VDD_UNAVAILABLE
    assert fake.terminated_jobs == [900]
    assert (7000, fake.WM_CLOSE) in fake.posts


def test_launch_explorer_failure_never_kills_explorer(tmp_path) -> None:
    display = _display()
    fake = FakeWin32(display, windows=[])
    target = launcher.LaunchTarget(executable=tmp_path / "explorer.exe", argv=[str(tmp_path)], cwd=str(tmp_path), is_folder=True, owned_process=False)
    with pytest.raises(WMISError) as excinfo:
        launcher.launch_on_virtual_desktop(target, display, wait_timeout=0.22, api_mod=fake)
    assert excinfo.value.code == TIMEOUT
    assert fake.terminated_jobs == [] and fake.terminated_procs == []
    assert not any(e[0] == "create_job_object" for e in fake.events)
