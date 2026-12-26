"""CLI/doctor/shutdown device-gate integration tests (no helper required)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from windows_mcp_isolated import cli_control
from windows_mcp_isolated.__main__ import main
from windows_mcp_isolated.config import Settings


def _status_with_gate(
    *,
    attached: bool = False,
    mode: str = "monitor",
    gate_mode: str = "helper",
    helper_online: bool = True,
    disabled: bool | None = True,
    enabled: bool | None = None,
    fallback: bool = False,
) -> dict[str, Any]:
    gate = {
        "configured_mode": gate_mode if gate_mode != "topology-fallback" else "auto",
        "gate_mode": gate_mode,
        "operational": gate_mode in {"helper", "auto"},
        "fallback": fallback,
        "helper_online": helper_online,
        "disabled": disabled,
        "enabled": enabled,
        "status": "Error" if disabled else "OK",
        "last_error": "",
    }
    return {
        "state": "stopped",
        "shared": {"sessions": [], "pending_request": None, "approval": {"state": "idle"}},
        "virtual_desktop": {"sessions": [], "pending_request": None, "approval": {"state": "idle"}},
        "vdd": {"attached": attached, "lifecycle_mode": mode, "device_gate": gate},
        "settings": {"vdd_lifecycle": mode},
        "monitor": {"running": False, "pid": None},
    }


def test_status_summary_exposes_device_gate_summary() -> None:
    summary = cli_control.status_summary(_status_with_gate(disabled=True))
    assert summary["vdd_device"]["gate_mode"] == "helper"
    assert summary["vdd_device"]["helper_online"] is True
    assert summary["vdd_device"]["disabled"] is True


def test_terminal_status_requires_device_disabled_when_helper_gate_active() -> None:
    enabled_status = _status_with_gate(disabled=False, enabled=True)
    assert cli_control.is_terminal_status(enabled_status) is False

    disabled_status = _status_with_gate(disabled=True, enabled=False)
    assert cli_control.is_terminal_status(disabled_status) is True

    assert cli_control.is_terminal_status(_status_with_gate(attached=True, disabled=True)) is False
    # Unknown device state must not hang shutdown.
    assert cli_control.is_terminal_status(_status_with_gate(disabled=None, enabled=None)) is True


def test_terminal_status_skips_device_check_for_topology_fallback_and_legacy_modes() -> None:
    fallback = _status_with_gate(gate_mode="topology-fallback", helper_online=False, disabled=None, enabled=None, fallback=True)
    assert cli_control.is_terminal_status(fallback) is True
    # Even if a fallback payload carried stale disabled=False, it is skipped.
    assert cli_control.is_terminal_status(_status_with_gate(gate_mode="topology-fallback", disabled=False, fallback=True)) is True

    for mode in ("topology", "off", "always"):
        status = _status_with_gate(mode=mode, gate_mode=mode, disabled=False, enabled=True)
        assert cli_control.is_terminal_status(status) is True
    # Non-monitor lifecycle (always) skips even the attached check, as before.
    assert cli_control.is_terminal_status(_status_with_gate(mode="always", attached=True, gate_mode="always", disabled=False)) is True


def test_wait_until_stopped_waits_for_device_disable_then_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    states = {
        "n": 0,
    }

    def fake_get(*_a: Any, **_k: Any) -> dict[str, Any]:
        states["n"] += 1
        if states["n"] == 1:
            return _status_with_gate(attached=False, disabled=False, enabled=True)
        return _status_with_gate(attached=False, disabled=True, enabled=False)

    monkeypatch.setattr(cli_control, "http_get_status", fake_get)
    result = cli_control.wait_until_stopped("http://127.0.0.1:4321", "tok", 1.0, poll_interval=0.01)
    assert result["state"] == "stopped"
    assert states["n"] == 2

    monkeypatch.setattr(cli_control, "http_get_status", lambda *_a, **_k: _status_with_gate(disabled=False))
    with pytest.raises(cli_control.ControlError) as exc:
        cli_control.wait_until_stopped("http://127.0.0.1:4321", "tok", 0.05, poll_interval=0.01)
    assert exc.value.code == "SHUTDOWN_TIMEOUT"
    assert exc.value.details["vdd_device"]["disabled"] is False


def test_shutdown_json_payload_contains_device_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status = _status_with_gate(disabled=True)
    monkeypatch.setattr(cli_control, "read_control_target", lambda runtime: ("http://127.0.0.1:4321", "tok"))
    monkeypatch.setattr(cli_control, "http_get_status", lambda *_a, **_k: status)
    monkeypatch.setattr(cli_control, "http_post_control", lambda *_a, **_k: {"ok": True, "status": status})
    monkeypatch.setattr(cli_control, "wait_until_stopped", lambda *_a, **_k: status)
    result = CliRunner().invoke(main, ["shutdown", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["ok"] is True
    assert data["device"]["gate_mode"] == "helper"
    assert data["device"]["disabled"] is True
    assert "vdd_device" in json.dumps(cli_control.status_summary(status))
    text_result = CliRunner().invoke(main, ["shutdown"])
    assert text_result.exit_code == 0, text_result.output
    assert "vdd_device=disabled" in text_result.output


def test_shutdown_text_output_unchanged_when_no_device_gate_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = {
        "state": "stopped",
        "shared": {"sessions": [], "pending_request": None, "approval": {"state": "idle"}},
        "virtual_desktop": {"sessions": [], "pending_request": None, "approval": {"state": "idle"}},
        "vdd": {"attached": False, "lifecycle_mode": "monitor"},
        "settings": {"vdd_lifecycle": "monitor"},
        "monitor": {"running": False, "pid": None},
    }
    monkeypatch.setattr(cli_control, "read_control_target", lambda runtime: ("http://127.0.0.1:4321", "tok"))
    monkeypatch.setattr(cli_control, "http_get_status", lambda *_a, **_k: legacy)
    monkeypatch.setattr(cli_control, "http_post_control", lambda *_a, **_k: {"ok": True, "status": legacy})
    monkeypatch.setattr(cli_control, "wait_until_stopped", lambda *_a, **_k: legacy)
    result = CliRunner().invoke(main, ["shutdown"])
    assert result.exit_code == 0, result.output
    assert "vdd_device=" not in result.output
    assert "vdd_attached=false" in result.output


def test_doctor_reports_device_gate_and_probe_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller import display_lifecycle, vdd_device, virtual_display
    from windows_mcp_isolated.runtime import wgc_capture

    gate_status = {
        "configured_mode": "auto",
        "gate_mode": "topology-fallback",
        "operational": True,
        "fallback": True,
        "device_found": True,
        "instance_id": r"ROOT\DISPLAY\0000",
        "friendly": "Virtual Display Driver",
        "status": "Error",
        "problem": 22,
        "disabled": True,
        "enabled": False,
        "child_monitor_present": False,
        "helper_installed": False,
        "helper_online": False,
        "helper_version": "",
        "readonly_status": True,
        "last_action": "",
        "last_error": "helper unavailable",
        "hint": r"Install scripts\install-vdd-device-helper.ps1",
    }
    lifecycle_payload = {
        "attached": False,
        "supported": True,
        "detached_supported": True,
        "lifecycle_mode": "monitor",
        "managed": True,
        "last_error": "",
        "topology_snapshot": [],
        "device_gate": gate_status,
    }
    created: list[dict[str, Any]] = []

    class FakeController:
        def __init__(self, settings, *, device_gate=None, **kwargs) -> None:
            created.append({"settings": settings, "device_gate": device_gate})

        def status(self) -> dict[str, Any]:
            return dict(lifecycle_payload)

        def attach_probe_restore(self) -> dict[str, Any]:
            return {
                "was_attached": False,
                "attach_ok": True,
                "detach_ok": True,
                "was_device_enabled": False,
                "restored_device_enabled": False,
                "device_restore_ok": True,
                "status": dict(lifecycle_payload),
            }

    class FakePowerShellBackend:
        def request(self, cmd: str, *, timeout: float = 8.0) -> dict[str, Any]:
            return {"ok": True, "version": 1, "status": "Error", "problem": 22, "disabled": True}

    monkeypatch.setattr(virtual_display, "probe_virtual_display", lambda settings: {"available": False, "selected": None, "reason": "no_virtual_display"})
    monkeypatch.setattr(display_lifecycle, "VddTopologyController", FakeController)
    monkeypatch.setattr(vdd_device, "PowerShellBackend", FakePowerShellBackend)
    monkeypatch.setattr(wgc_capture, "probe_wgc", lambda: {"available": False, "error": "test"})

    result = CliRunner().invoke(main, ["doctor", "--vdd-attach-probe"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["settings"]["vdd_device_gate"] == "auto"
    assert data["vdd"]["device_gate"]["gate_mode"] == "topology-fallback"
    assert data["vdd"]["lifecycle"]["device_gate"]["helper_online"] is False
    probe = data["vdd_attach_probe"]
    assert probe["was_attached"] is False and probe["device_restore_ok"] is True
    assert created and created[0]["device_gate"] is not None
