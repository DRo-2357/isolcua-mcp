"""Capture-helper isolation tests: PrintWindow runs in a killable process.

These tests create their own hidden desktop, spawn the Win32 fixture on it and
drive :class:`CaptureService` directly (no MCP session), so a hung window can be
injected without touching the user's desktop.
"""

from __future__ import annotations

import os
import secrets
import sys
import time
from pathlib import Path

import pytest

from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.runtime.capture_service import CaptureService
from windows_mcp_isolated.runtime.diagnostics import Diagnostics

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "win32_test_app.py"
WINDOW_WIDTH = 620
WINDOW_HEIGHT = 420


def _quote(value: str) -> str:
    return '"' + value.replace('"', '\\"') + '"'


def _process_alive(pid: int) -> bool:
    handle = api.kernel32.OpenProcess(api.SYNCHRONIZE, False, int(pid))
    if not handle:
        return False
    try:
        return api.wait_process(handle, 0) != api.WAIT_OBJECT_0
    finally:
        api.close_handle(handle)


@pytest.fixture
def hidden_desktop():
    name = f"WmisCapTest-{os.getpid()}-{secrets.token_hex(4)}"
    handle = api.create_hidden_desktop(name)
    try:
        yield name
    finally:
        api.close_desktop(handle)


class _Fixture:
    def __init__(self, hwnd: int, pid: int, handle: int) -> None:
        self.hwnd = hwnd
        self.pid = pid
        self.handle = handle

    def close(self) -> None:
        if self.handle:
            try:
                api.terminate_process(self.handle, 1)
                api.wait_process(self.handle, 1000)
            except Exception:
                pass
            api.close_handle(self.handle)
            self.handle = 0


def _spawn_fixture(desktop: str, tmp_path: Path, *extra: str) -> _Fixture:
    hwnd_file = tmp_path / f"hwnd-{secrets.token_hex(4)}.txt"
    command_line = " ".join(
        _quote(part)
        for part in (sys.executable, str(FIXTURE), "--hwnd-file", str(hwnd_file), *extra)
    )
    process_handle, thread_handle, pid, _tid = api.create_process(
        command_line,
        desktop=desktop,
        flags=api.CREATE_NO_WINDOW | api.CREATE_UNICODE_ENVIRONMENT,
        show_hidden=False,
    )
    api.close_handle(thread_handle)
    deadline = time.monotonic() + 20.0
    hwnd = 0
    while time.monotonic() < deadline:
        if hwnd_file.is_file():
            raw = hwnd_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                hwnd = int(raw)
                break
        time.sleep(0.05)
    if not hwnd:
        api.terminate_process(process_handle, 1)
        api.close_handle(process_handle)
        raise AssertionError("fixture window did not report its HWND")
    return _Fixture(hwnd, pid, process_handle)


@pytest.fixture
def service(hidden_desktop, tmp_path):
    svc = CaptureService(
        desktop_name=hidden_desktop,
        runtime_dir=tmp_path,
        session_id="captest",
        diag=Diagnostics(),
    )
    try:
        yield svc
    finally:
        svc.shutdown()


def test_helper_captures_window_from_hidden_desktop(service, hidden_desktop, tmp_path):
    window = _spawn_fixture(hidden_desktop, tmp_path)
    try:
        assert service.ensure_started() is True
        outcome = service.capture(window.hwnd, WINDOW_WIDTH, WINDOW_HEIGHT, timeout=5.0)
        assert outcome.ok, f"capture failed: {outcome.reason}"
        assert outcome.view is not None
        assert outcome.view.shape == (WINDOW_HEIGHT, WINDOW_WIDTH, 4)
        # A rendered window is never fully black.
        assert int(outcome.view[..., :3].max()) > 32
        stats = service.stats()
        assert stats["helper_alive"] is True
        assert stats["helper_pid"] > 0
    finally:
        window.close()


def test_hung_window_is_quarantined_and_helper_respawns(service, hidden_desktop, tmp_path):
    good = _spawn_fixture(hidden_desktop, tmp_path)
    hung = _spawn_fixture(hidden_desktop, tmp_path, "--hang", "--title", "Hung Window")
    try:
        assert service.ensure_started() is True
        first_pid = service.stats()["helper_pid"]

        started = time.monotonic()
        outcome = service.capture(hung.hwnd, WINDOW_WIDTH, WINDOW_HEIGHT, timeout=0.6)
        elapsed = time.monotonic() - started
        assert outcome.ok is False
        assert outcome.reason in {"timeout", "unresponsive"}
        # The deadline must actually bound the call.
        assert elapsed < 5.0, f"hung capture blocked for {elapsed:.1f}s"

        assert service.is_quarantined(hung.hwnd) is True
        quarantined = service.quarantine_info()
        assert any(item["hwnd"] == hung.hwnd for item in quarantined)

        # A quarantined window is skipped without touching the helper again.
        again = service.capture(hung.hwnd, WINDOW_WIDTH, WINDOW_HEIGHT, timeout=0.6)
        assert again.ok is False
        assert again.reason == "quarantined"

        # The helper was killed and respawned, and healthy windows still render.
        assert service.ensure_started() is True
        assert service.stats()["helper_pid"] != first_pid
        healthy = service.capture(good.hwnd, WINDOW_WIDTH, WINDOW_HEIGHT, timeout=5.0)
        assert healthy.ok, f"healthy capture failed after hang: {healthy.reason}"
    finally:
        good.close()
        hung.close()


def test_shutdown_reaps_helper_process(service, hidden_desktop, tmp_path):
    window = _spawn_fixture(hidden_desktop, tmp_path)
    try:
        assert service.ensure_started() is True
        helper_pid = service.stats()["helper_pid"]
        assert helper_pid > 0
        service.shutdown()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and _process_alive(helper_pid):
            time.sleep(0.05)
        assert _process_alive(helper_pid) is False, "capture helper process outlived shutdown"
    finally:
        window.close()


def test_geometry_mismatch_and_oversized_requests_are_rejected(service, hidden_desktop, tmp_path):
    window = _spawn_fixture(hidden_desktop, tmp_path)
    try:
        assert service.ensure_started() is True
        # A rectangle that does not match the window must never be pasted.
        mismatch = service.capture(window.hwnd, 800, 600, timeout=2.0)
        assert mismatch.ok is False
        assert mismatch.reason == "geometry_changed"
        # Absurd surfaces are refused without committing a huge shared region.
        oversized = service.capture(window.hwnd, 20000, 20000, timeout=1.0)
        assert oversized.ok is False
        assert oversized.reason == "too_large"
        healthy = service.capture(window.hwnd, WINDOW_WIDTH, WINDOW_HEIGHT, timeout=5.0)
        assert healthy.ok, f"capture after rejected requests failed: {healthy.reason}"
    finally:
        window.close()
