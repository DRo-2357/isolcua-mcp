"""Async share approval: immediate ack, countdown race, source audit and latency."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.shared_desktop import SharedDesktopManager
from windows_mcp_isolated.errors import VDD_UNAVAILABLE, WMISError


@pytest.fixture(autouse=True)
def _fake_window_api(monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller import shared_desktop

    monkeypatch.setattr(shared_desktop.api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(shared_desktop.api, "is_window_visible", lambda hwnd: True)


def _manager(tmp_path: Path, **kwargs) -> SharedDesktopManager:
    params = {"vdd_mode": "off", "runtime_dir": tmp_path, "shared_consent_countdown_seconds": 5.0}
    params.update(kwargs)
    manager = SharedDesktopManager(Settings(**params))
    manager._candidates = {
        "win-1": {
            "window_id": "win-1",
            "hwnd": 555,
            "pid": 4242,
            "exe": "msedge.exe",
            "title": "Shared Test",
            "class_name": "Chrome_WidgetWin_1",
            "rect": {"left": 10, "top": 20, "right": 130, "bottom": 100, "width": 120, "height": 80},
            "minimized": False,
            "cloaked": False,
        }
    }
    return manager


def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition was not reached in time")


def _fake_session(share_id: str, approved_by: str) -> dict:
    return {
        "share_id": share_id,
        "scope": "interact",
        "approved_by": approved_by,
        "route": "shared-desktop",
    }


def test_approve_share_acknowledges_immediately_and_finishes_in_background(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    requested = manager.request_share("win-1", "slow approval", "interact", "keep")
    rid = requested["request"]["id"]
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def slow_grant(pending, *, approval=None):
        calls.append(str((approval or {}).get("source")))
        approval["stages"]["probe_display"] = 1.5
        approval["stages"]["move_window"] = 2.5
        started.set()
        assert release.wait(8.0), "test did not release the blocked grant"
        return {"status": "approved", "session": _fake_session("s1", str(approval["source"]))}

    manager._grant_request = slow_grant  # type: ignore[method-assign]
    t0 = time.perf_counter()
    ack = manager.approve_share(rid, source="user_click")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, elapsed
    assert ack["status"] == "approving"
    assert ack["source"] == "user_click"
    assert ack["approval"]["state"] == "approving"
    assert started.wait(1.0)

    # While the background job blocks, status reports approving and no pending request.
    status = manager.status_snapshot()
    assert status["pending_request"] is None
    assert status["approval"]["state"] == "approving"
    assert status["approval"]["source"] == "user_click"
    assert status["approval"]["request_id"] == rid
    # A second click while approving is idempotent and never starts a second job.
    again = manager.approve_share(rid, source="user_click")
    assert again["status"] == "approving" and again.get("already_in_progress") is True
    assert calls == ["user_click"]

    release.set()
    _wait_for(lambda: (manager.status_snapshot()["approval"] or {}).get("state") == "approved")
    approval = manager.status_snapshot()["approval"]
    assert approval["source"] == "user_click"
    assert approval["share_id"] == "s1"
    assert approval["stages"]["probe_display"] == 1.5
    assert approval["stages"]["move_window"] == 2.5
    assert approval["duration_ms"] is not None and approval["duration_ms"] >= 0
    assert approval["completed_at"] is not None
    assert calls == ["user_click"]


def test_countdown_timer_does_not_duplicate_approval_after_click(tmp_path: Path) -> None:
    manager = _manager(tmp_path, shared_consent_countdown_seconds=0.25)
    requested = manager.request_share("win-1", "race", "interact", "keep")
    rid = requested["request"]["id"]
    calls: list[str] = []

    def slow_grant(pending, *, approval=None):
        calls.append(str((approval or {}).get("source")))
        time.sleep(0.5)
        return {"status": "approved", "session": _fake_session("s1", str(approval["source"]))}

    manager._grant_request = slow_grant  # type: ignore[method-assign]
    ack = manager.approve_share(rid, source="user_click")
    assert ack["source"] == "user_click"
    # Let the original countdown deadline pass while the click approval is still running.
    time.sleep(0.45)
    assert manager.status_snapshot()["pending_request"] is None
    _wait_for(lambda: (manager.status_snapshot()["approval"] or {}).get("state") == "approved")
    assert calls == ["user_click"]


def test_auto_countdown_approval_marks_source_and_is_async(tmp_path: Path) -> None:
    manager = _manager(tmp_path, shared_consent_countdown_seconds=0.1)
    requested = manager.request_share("win-1", "auto", "observe", "keep")
    sources: list[str] = []
    release = threading.Event()

    def slow_grant(pending, *, approval=None):
        sources.append(str((approval or {}).get("source")))
        assert release.wait(5.0)
        return {"status": "approved", "session": _fake_session("s1", str(approval["source"]))}

    manager._grant_request = slow_grant  # type: ignore[method-assign]
    time.sleep(0.16)
    release.set()
    _wait_for(lambda: (manager.status_snapshot()["approval"] or {}).get("state") == "approved")
    approval = manager.status_snapshot()["approval"]
    assert sources == ["auto_countdown"]
    assert approval["source"] == "auto_countdown"
    assert requested["request"]["id"] == approval["request_id"]


def test_failed_approval_records_error_in_approval_state(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    requested = manager.request_share("win-1", "fail", "interact", "keep")

    def failing_grant(pending, *, approval=None):
        approval["stages"]["start_capture"] = 12.0
        raise WMISError(VDD_UNAVAILABLE, "capture backend failed")

    manager._grant_request = failing_grant  # type: ignore[method-assign]
    ack = manager.approve_share(requested["request"]["id"], source="user_click")
    assert ack["status"] == "approving"
    _wait_for(lambda: (manager.status_snapshot()["approval"] or {}).get("state") == "failed")
    approval = manager.status_snapshot()["approval"]
    assert approval["state"] == "failed" and approval["stage"] == "failed"
    assert approval["code"] == VDD_UNAVAILABLE
    assert "capture backend failed" in approval["error"]
    assert approval["stages"]["start_capture"] == 12.0
    assert manager.status_snapshot()["sessions"] == []


def test_preview_http_approve_share_returns_immediately_with_slow_grant(tmp_path: Path) -> None:
    from windows_mcp_isolated.controller.session import IsolationSession
    from windows_mcp_isolated.preview.server import PreviewServer

    settings = Settings(preview=True, monitor=False, runtime_dir=tmp_path / "runtime", vdd_mode="off")
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    preview.start()
    release = threading.Event()
    started = threading.Event()
    try:
        session.shared._candidates = {
            "win-1": {
                "window_id": "win-1",
                "hwnd": 555,
                "pid": 4242,
                "exe": "msedge.exe",
                "title": "Shared Test",
                "class_name": "Chrome_WidgetWin_1",
                "rect": {"left": 10, "top": 20, "right": 130, "bottom": 100, "width": 120, "height": 80},
                "minimized": False,
                "cloaked": False,
            }
        }

        def slow_grant(pending, *, approval=None):
            started.set()
            assert release.wait(9.0), "slow grant was not released"
            return {"status": "approved", "session": _fake_session("s1", str(approval["source"]))}

        session.shared._grant_request = slow_grant  # type: ignore[method-assign]
        requested = session.shared.request_share("win-1", "http latency", "interact", "keep")
        rid = requested["request"]["id"]
        request = urllib.request.Request(
            f"http://127.0.0.1:{preview.port}/api/control",
            data=json.dumps({"action": "approve_share", "request_id": rid, "source": "user_click"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Preview-Token": preview.token},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        t0 = time.perf_counter()
        with opener.open(request, timeout=2.0) as response:
            data = json.loads(response.read().decode("utf-8"))
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.0, elapsed
        assert data["ok"] is True
        assert data["result"]["status"] == "approving"
        assert data["result"]["source"] == "user_click"
        assert data["status"]["shared"]["approval"]["state"] == "approving"
        assert data["status"]["shared"]["pending_request"] is None
        assert started.wait(1.0)
        release.set()
        _wait_for(lambda: (session.status()["shared"]["approval"] or {}).get("state") == "approved")
        approval = session.status()["shared"]["approval"]
        assert approval["source"] == "user_click"
        assert approval["duration_ms"] is not None
        # Controller audit log records the approval source and duration.
        log_text = (tmp_path / "runtime" / "logs" / "controller.log").read_text(encoding="utf-8")
        assert "Share:approve" in log_text and "source=user_click" in log_text
    finally:
        release.set()
        preview.stop()
        session.stop()
