"""Lifecycle wiring tests: session prepare/cleanup, monitor launch/exit, local fallback."""

from __future__ import annotations

from pathlib import Path

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.errors import VDD_UNAVAILABLE, WMISError
from windows_mcp_isolated.preview.server import PreviewServer


class FakeLifecycle:
    def __init__(self, settings=None, *, attach_ok: bool = True) -> None:
        self.managed = True
        self.lifecycle_mode = "monitor"
        self.attach_ok = attach_ok
        self._last_error = ""
        self.calls: list[tuple] = []

    def ensure_state(self, running, visible=None, *, force=False):
        self.calls.append(("ensure_state", bool(running), visible, bool(force)))
        return {"ok": True, "attached": bool(running), "lifecycle_mode": self.lifecycle_mode, "last_error": ""}

    def attach(self, *, force=False):
        self.calls.append(("attach", bool(force)))
        if not self.attach_ok:
            return {"ok": False, "error": "attach failed: no driver", "last_error": "attach failed: no driver", "attached": False}
        self.calls.append(("attached",))
        return {"ok": True, "attached": True, "lifecycle_mode": self.lifecycle_mode, "last_error": ""}

    def detach(self, *, force=False):
        self.calls.append(("detach", bool(force)))
        return {"ok": True, "attached": False, "lifecycle_mode": self.lifecycle_mode, "last_error": ""}

    def reconcile_startup(self):
        self.calls.append(("reconcile_startup",))
        return {"attached": False}

    def status(self):
        return {"attached": False, "lifecycle_mode": self.lifecycle_mode, "last_error": "", "supported": True}


def test_prepare_virtual_desktop_attaches_and_cleanup_detaches_when_monitor_not_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLifecycle()
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lambda settings: fake)
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor"))
    res = session.prepare_virtual_desktop()
    assert res["ok"] is True and ("attach", False) in fake.calls
    # No monitor is running in this unit session, so rollback detaches the display.
    session.cleanup_prepared_virtual_desktop()
    assert any(c[0] == "ensure_state" and c[1] is False for c in fake.calls)


def test_prepare_virtual_desktop_failure_is_explicit_vdd_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLifecycle(attach_ok=False)
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lambda settings: fake)
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor"))
    with pytest.raises(WMISError) as excinfo:
        session.prepare_virtual_desktop()
    assert excinfo.value.code == VDD_UNAVAILABLE
    assert "attach failed" in str(excinfo.value)
    session.cleanup_prepared_virtual_desktop()  # does not attach/detach again because nothing succeeded? harmless


def test_on_monitor_exited_releases_vdd_sessions_then_detaches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLifecycle()
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lambda settings: fake)
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor"))
    released = {"called": 0}
    monkeypatch.setattr(session.virtual_desktop, "release_all", lambda: released.__setitem__("called", released["called"] + 1))
    session._monitor_running = True
    session.on_monitor_exited()
    assert released["called"] == 1
    assert ("ensure_state", False, True, False) in fake.calls


def test_preview_server_attaches_after_launch_and_detaches_on_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLifecycle()
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lambda settings: fake)
    settings = Settings(preview=True, monitor=True, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor")
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    launched: list[object] = []

    class FakeProc:
        pid = 7777

        def __init__(self) -> None:
            self.terminated = False

        def poll(self):
            return None if not self.terminated else 1

        def terminate(self) -> None:
            self.terminated = True

    def fake_popen(cmd, **kwargs):
        proc = FakeProc()
        launched.append(proc)
        return proc

    monkeypatch.setattr("windows_mcp_isolated.preview.server.subprocess.Popen", fake_popen)
    preview._ensure_monitor({"state": "running", "session_id": "sid1"})
    assert len(launched) == 1
    assert preview._vdd_monitor_running is True
    assert ("ensure_state", True, True, False) in fake.calls
    # Stop event -> detach VDD and terminate monitor.
    preview._ensure_monitor({"state": "stopped", "session_id": "sid1"})
    assert preview._vdd_monitor_running is False
    assert any(c[0] == "ensure_state" and c[1] is False for c in fake.calls)
    assert preview._monitor_proc is None

    # Launch failure must not leave VDD attached.
    fake2 = FakeLifecycle()
    session2 = IsolationSession(settings)
    session2.display_lifecycle = fake2  # type: ignore[assignment]
    preview2 = PreviewServer(session2, settings)

    def fail_popen(cmd, **kwargs):
        raise OSError("pythonw missing")

    monkeypatch.setattr("windows_mcp_isolated.preview.server.subprocess.Popen", fail_popen)
    preview2._ensure_monitor({"state": "running", "session_id": "sid2"})
    assert preview2._vdd_monitor_running is False
    assert not any(c[0] == "ensure_state" and c[1] is True for c in fake2.calls)


def test_monitor_local_fallback_detaches_vdd_on_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from windows_mcp_isolated.monitor import __main__ as monitor_main

    calls: list[tuple] = []

    class FakeController:
        managed = True

        def __init__(self, settings) -> None:
            calls.append(("init", settings.vdd_lifecycle))

        def detach(self):
            calls.append(("detach",))
            return {"ok": True}

    monkeypatch.setattr("windows_mcp_isolated.controller.display_lifecycle.VddTopologyController", FakeController)
    monitor_main._detach_vdd_on_exit(str(tmp_path))
    assert ("detach",) in calls
    assert any(c[0] == "init" for c in calls)

    class UnmanagedController(FakeController):
        managed = False

    calls.clear()
    monkeypatch.setattr("windows_mcp_isolated.controller.display_lifecycle.VddTopologyController", UnmanagedController)
    monitor_main._detach_vdd_on_exit(str(tmp_path))
    assert ("detach",) not in calls
