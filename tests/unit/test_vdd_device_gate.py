"""Unit tests for the VDD PnP device gate and helper backends (no real elevation)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.vdd_device import (
    DeviceGateError,
    NullBackend,
    PnpHelperBackend,
    PowerShellBackend,
    VddDeviceGate,
    redact_device_status,
)


def _response(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ok": True,
        "version": 1,
        "instance_id": r"ROOT\DISPLAY\0000",
        "friendly": "Virtual Display Driver",
        "status": "Error",
        "problem": 22,
        "disabled": True,
        "child_monitor_present": False,
        "devices_found": 1,
        "error": "",
    }
    base.update(overrides)
    return base


class FakePnpBackend:
    """In-memory VDD PnP device: disabled (Problem 22) by default."""

    name = "fake-pnp"

    def __init__(
        self,
        *,
        online: bool = True,
        installed: bool = True,
        device_found: bool = True,
        multiple: bool = False,
        disabled: bool = True,
        status: str | None = None,
        problem: int | None = None,
        child: bool = False,
        child_after_polls: int | None = None,
        enable_ok: bool = True,
        disable_ok: bool = True,
        enable_reaches_ok: bool = True,
        disable_reaches_disabled: bool = True,
        enable_changed: bool = True,
        disable_changed: bool = True,
        raise_on: str | None = None,
    ) -> None:
        self.online = online
        self.installed_flag = installed
        self.device_found = device_found
        self.multiple = multiple
        self.disabled = disabled
        self.status = status
        self.problem = problem
        self.child = child
        self.child_after_polls = child_after_polls
        self.enable_ok = enable_ok
        self.disable_ok = disable_ok
        self.enable_reaches_ok = enable_reaches_ok
        self.disable_reaches_disabled = disable_reaches_disabled
        self.enable_changed = enable_changed
        self.disable_changed = disable_changed
        self.raise_on = raise_on
        self.calls: list[str] = []
        self.status_calls = 0
        self._polls_since_enable = 0

    def installed(self) -> bool:
        return bool(self.installed_flag)

    def _current(self) -> dict[str, Any]:
        self.status_calls += 1
        if self.raise_on == "status" or not self.online:
            raise DeviceGateError("helper_unavailable", "helper pipe is not available")
        if not self.device_found:
            return {"ok": False, "version": 1, "error": "device_not_found", "devices_found": 0}
        if self.multiple:
            return {"ok": False, "version": 1, "error": "multiple_vdd_devices", "devices_found": 2}
        status_text = self.status
        problem = self.problem
        disabled = self.disabled
        if status_text is None:
            if disabled:
                status_text = "Error"
                if problem is None:
                    problem = 22
            else:
                status_text = "OK"
                if problem is None:
                    problem = 0
        if problem is None:
            problem = 22 if disabled else 0
        child_present = self.child
        if self.child_after_polls is not None and not disabled:
            child_present = self._polls_since_enable >= self.child_after_polls
            self._polls_since_enable += 1
        return _response(
            instance_id=r"ROOT\DISPLAY\0000",
            status=status_text,
            problem=problem,
            disabled=disabled,
            child_monitor_present=child_present,
        )

    def request(self, cmd: str, *, timeout: float = 15.0) -> dict[str, Any]:
        self.calls.append(cmd)
        if self.raise_on == cmd:
            raise DeviceGateError("helper_timeout", f"{cmd} timed out")
        if cmd == "status":
            return self._current()
        if cmd == "ping":
            return {"ok": True, "version": 1, "instance_id": r"ROOT\DISPLAY\0000"}
        if cmd == "enable":
            self._polls_since_enable = 0
            if not self.enable_ok:
                return {"ok": False, "version": 1, "error": "Enable-PnpDevice failed", "code": "VDD_DEVICE_ENABLE_FAILED"}
            if self.enable_reaches_ok:
                self.disabled = False
                self.status = "OK"
                self.problem = 0
                if self.child_after_polls is None:
                    self.child = True
            return {"ok": True, "version": 1, "instance_id": r"ROOT\DISPLAY\0000", "status": self.status or "OK", "disabled": self.disabled, "changed": self.enable_changed}
        if cmd == "disable":
            if not self.disable_ok:
                return {"ok": False, "version": 1, "error": "Disable-PnpDevice failed", "code": "VDD_DEVICE_DISABLE_FAILED"}
            if self.disable_reaches_disabled:
                self.disabled = True
                self.status = "Error"
                self.problem = 22
                self.child = False
            return {"ok": True, "version": 1, "instance_id": r"ROOT\DISPLAY\0000", "status": self.status, "disabled": self.disabled, "changed": self.disable_changed}
        raise AssertionError(f"unexpected cmd {cmd}")


class FakeStatusBackend:
    name = "fake-readonly"

    def __init__(self, *, disabled: bool = True) -> None:
        self.disabled = disabled
        self.calls: list[str] = []

    def request(self, cmd: str, *, timeout: float = 8.0) -> dict[str, Any]:
        self.calls.append(cmd)
        if cmd != "status":
            raise DeviceGateError("readonly_backend", "readonly")
        return _response(status="Error" if self.disabled else "OK", problem=22 if self.disabled else 0, disabled=self.disabled)


def _settings(tmp_path: Path, **kwargs: Any) -> Settings:
    params: dict[str, Any] = {"runtime_dir": tmp_path, "vdd_device_gate": "auto"}
    params.update(kwargs)
    return Settings(**params)


# ---------------------------------------------------------------------------
# Config / status parsing
# ---------------------------------------------------------------------------


def test_device_gate_config_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("WMIS_VDD_DEVICE_GATE", "WMIS_VDD_DEVICE_ENABLE_TIMEOUT", "WMIS_VDD_DEVICE_REQUIRE_CHILD"):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings.from_env()
    assert defaults.vdd_device_gate == "auto"
    assert defaults.vdd_device_enable_timeout == 10.0
    assert defaults.vdd_device_require_child is True

    monkeypatch.setenv("WMIS_VDD_DEVICE_GATE", "helper")
    monkeypatch.setenv("WMIS_VDD_DEVICE_ENABLE_TIMEOUT", "25")
    monkeypatch.setenv("WMIS_VDD_DEVICE_REQUIRE_CHILD", "false")
    configured = Settings.from_env()
    assert configured.vdd_device_gate == "helper"
    assert configured.vdd_device_enable_timeout == 25.0
    assert configured.vdd_device_require_child is False

    monkeypatch.setenv("WMIS_VDD_DEVICE_GATE", "bogus")
    assert Settings.from_env().vdd_device_gate == "auto"
    monkeypatch.setenv("WMIS_VDD_DEVICE_GATE", "topology")
    assert Settings.from_env().vdd_device_gate == "topology"
    monkeypatch.setenv("WMIS_VDD_DEVICE_GATE", "off")
    assert Settings.from_env().vdd_device_gate == "off"


def test_status_parses_enabled_disabled_unknown_and_no_device(tmp_path: Path) -> None:
    backend = FakePnpBackend(disabled=True)
    gate = VddDeviceGate(_settings(tmp_path), backend=backend)
    st = gate.status()
    assert st["helper_online"] is True and st["helper_installed"] is True
    assert st["gate_mode"] == "helper" and st["fallback"] is False
    assert st["instance_id"] == r"ROOT\DISPLAY\0000" and st["friendly"] == "Virtual Display Driver"
    assert st["status"] == "Error" and st["problem"] == 22
    assert st["disabled"] is True and st["enabled"] is False and st["device_found"] is True

    backend.disabled = False
    backend.status = "OK"
    backend.problem = 0
    backend.child = True
    st = gate.status(refresh=True)
    assert st["enabled"] is True and st["disabled"] is False and st["status"] == "OK"
    assert st["child_monitor_present"] is True

    backend.status = "Unknown"
    backend.problem = 10
    st = gate.status(refresh=True)
    assert st["enabled"] is False and st["disabled"] is False and st["status"] == "Unknown"

    missing = FakePnpBackend(device_found=False)
    gate_missing = VddDeviceGate(_settings(tmp_path), backend=missing)
    st = gate_missing.status()
    assert st["helper_online"] is True and st["device_found"] is False
    assert st["disabled"] is None and st["enabled"] is None
    assert st["error"] == "device_not_found"

    multiple = FakePnpBackend(multiple=True)
    st = VddDeviceGate(_settings(tmp_path), backend=multiple).status()
    assert st["helper_online"] is True and st["device_found"] is False
    assert "multiple_vdd_devices" in st["error"]


def test_status_cache_ttl_and_refresh(tmp_path: Path) -> None:
    clock = {"now": 100.0}
    backend = FakePnpBackend(disabled=True)
    gate = VddDeviceGate(_settings(tmp_path), backend=backend, cache_ttl=1.0, clock_fn=lambda: clock["now"])
    assert gate.status()["disabled"] is True
    assert backend.status_calls == 1
    assert gate.status()["disabled"] is True
    assert backend.status_calls == 1  # served from cache
    clock["now"] += 1.5
    assert gate.status()["disabled"] is True
    assert backend.status_calls == 2
    assert gate.status(refresh=True)["disabled"] is True
    assert backend.status_calls == 3


# ---------------------------------------------------------------------------
# Helper pipe protocol client
# ---------------------------------------------------------------------------


def test_helper_backend_sends_versioned_json_line_and_parses_response() -> None:
    sent: list[tuple[str, float]] = []

    def transport(line: str, timeout: float) -> str:
        sent.append((line, timeout))
        payload = json.loads(line)
        assert payload["version"] == 1
        return json.dumps(_response(disabled=True)) + "\n"

    backend = PnpHelperBackend(transport=transport, timeout=9.0)
    resp = backend.request("status", timeout=2.0)
    assert resp["ok"] is True and resp["instance_id"] == r"ROOT\DISPLAY\0000"
    assert sent and sent[0][0].endswith("\n") and sent[0][1] == 2.0
    assert json.loads(sent[0][0]) == {"version": 1, "cmd": "status"}
    # timeout is clamped to the backend maximum.
    backend.request("ping", timeout=99.0)
    assert sent[-1][1] == 9.0
    assert json.loads(sent[-1][0]) == {"version": 1, "cmd": "ping"}
    with pytest.raises(DeviceGateError) as exc:
        backend.request("format-disk")
    assert exc.value.code == "invalid_command"


def test_helper_backend_errors_timeout_protocol_and_missing_pipe(tmp_path: Path) -> None:
    def timeout_transport(_line: str, _timeout: float) -> str:
        raise TimeoutError("slow helper")

    with pytest.raises(DeviceGateError) as exc:
        PnpHelperBackend(transport=timeout_transport).request("status")
    assert exc.value.code == "helper_timeout"

    def missing_transport(_line: str, _timeout: float) -> str:
        raise FileNotFoundError("no pipe")

    with pytest.raises(DeviceGateError) as exc:
        PnpHelperBackend(transport=missing_transport).request("status")
    assert exc.value.code == "helper_unavailable"

    with pytest.raises(DeviceGateError) as exc:
        PnpHelperBackend(transport=lambda _l, _t: "not json").request("status")
    assert exc.value.code == "protocol_error"

    with pytest.raises(DeviceGateError) as exc:
        PnpHelperBackend(transport=lambda _l, _t: json.dumps({"version": 1})).request("status")
    assert exc.value.code == "protocol_error"

    with pytest.raises(DeviceGateError) as exc:
        PnpHelperBackend(transport=lambda _l, _t: json.dumps({"ok": True, "version": 2})).request("status")
    assert exc.value.code == "protocol_error"

    with pytest.raises(DeviceGateError) as exc:
        PnpHelperBackend(transport=lambda _l, _t: "").request("status")
    assert exc.value.code == "protocol_error"


def test_null_backend_is_unavailable() -> None:
    with pytest.raises(DeviceGateError) as exc:
        NullBackend().request("status")
    assert exc.value.code == "helper_unavailable"


# ---------------------------------------------------------------------------
# Fallback / mode semantics
# ---------------------------------------------------------------------------


def test_auto_mode_falls_back_to_topology_when_helper_missing(tmp_path: Path) -> None:
    backend = FakePnpBackend(online=False, installed=False)
    gate = VddDeviceGate(_settings(tmp_path, vdd_device_gate="auto"), backend=backend)
    st = gate.status()
    assert st["gate_mode"] == "topology-fallback" and st["fallback"] is True
    assert st["helper_online"] is False and st["helper_installed"] is False
    assert st["hint"] and "install-vdd-device-helper" in st["hint"]
    assert st["disabled"] is None and st["enabled"] is None

    en = gate.ensure_enabled(source="test")
    assert en["ok"] is True and en["skipped"] is True and en["fallback"] is True
    assert en["gate_mode"] == "topology-fallback" and en["changed"] is False
    assert "install-vdd-device-helper" in en["hint"]
    dis = gate.ensure_disabled(source="test")
    assert dis["ok"] is True and dis["skipped"] is True and dis["fallback"] is True
    assert backend.calls and set(backend.calls) == {"status"}  # never enable/disable without helper
    assert backend.calls.count("status") == 3  # status() + ensure_enabled() + ensure_disabled()


def test_auto_mode_readonly_status_backend_reports_device_when_helper_offline(tmp_path: Path) -> None:
    readonly = FakeStatusBackend(disabled=True)
    gate = VddDeviceGate(
        _settings(tmp_path, vdd_device_gate="auto", vdd_device_require_child=False),
        backend=FakePnpBackend(online=False, installed=False),
        status_backend=readonly,
    )
    st = gate.status()
    assert st["gate_mode"] == "topology-fallback" and st["helper_online"] is False
    assert st["readonly_status"] is True and st["disabled"] is True and st["device_found"] is True
    assert readonly.calls == ["status"]


def test_helper_mode_requires_helper_and_reports_install_hint(tmp_path: Path) -> None:
    backend = FakePnpBackend(online=False, installed=False)
    gate = VddDeviceGate(_settings(tmp_path, vdd_device_gate="helper"), backend=backend)
    st = gate.status()
    assert st["gate_mode"] == "helper" and st["helper_online"] is False and st["fallback"] is False
    assert "install-vdd-device-helper" in st["hint"]
    en = gate.ensure_enabled(source="test")
    assert en["ok"] is False and en["code"] == "VDD_DEVICE_HELPER_UNAVAILABLE"
    assert "install-vdd-device-helper" in en["hint"]
    dis = gate.ensure_disabled(source="test")
    assert dis["ok"] is False and dis["code"] == "VDD_DEVICE_HELPER_UNAVAILABLE"


def test_topology_and_off_modes_never_probe_or_touch_device(tmp_path: Path) -> None:
    for mode in ("topology", "off"):
        backend = FakePnpBackend(disabled=False)
        gate = VddDeviceGate(_settings(tmp_path, vdd_device_gate=mode), backend=backend)
        assert gate.operational is False
        st = gate.status()
        assert st["gate_mode"] == mode and st["skipped"] is True
        assert gate.ensure_enabled(source="test")["ok"] is True
        assert gate.ensure_disabled(source="test")["ok"] is True
        assert backend.calls == []
        assert gate.is_enabled() is None


def test_auto_and_helper_modes_fallback_on_device_not_found(tmp_path: Path) -> None:
    missing = FakePnpBackend(device_found=False)
    auto_gate = VddDeviceGate(_settings(tmp_path, vdd_device_gate="auto"), backend=missing)
    en = auto_gate.ensure_enabled(source="test")
    assert en["ok"] is True and en["fallback"] is True and en["skipped"] is True
    assert missing.calls == ["status"]

    missing2 = FakePnpBackend(device_found=False)
    helper_gate = VddDeviceGate(_settings(tmp_path, vdd_device_gate="helper"), backend=missing2)
    en = helper_gate.ensure_enabled(source="test")
    assert en["ok"] is False and en["code"] == "VDD_DEVICE_NOT_FOUND"
    assert missing2.calls == ["status"]


# ---------------------------------------------------------------------------
# Enable / disable state machine
# ---------------------------------------------------------------------------


def test_ensure_enabled_and_disabled_are_idempotent_and_poll_readiness(tmp_path: Path) -> None:
    backend = FakePnpBackend(disabled=True)
    gate = VddDeviceGate(
        _settings(tmp_path, vdd_device_gate="helper", vdd_device_require_child=True),
        backend=backend,
        poll_interval=0.01,
        sleep_fn=lambda _s: None,
    )
    en = gate.ensure_enabled(source="route3")
    assert en["ok"] is True and en["changed"] is True and en["enabled_by_gate"] is True
    assert en["gate_mode"] == "helper"
    assert backend.calls.count("enable") == 1
    assert backend.disabled is False and backend.child is True

    # Already enabled + child present: no second enable command.
    en2 = gate.ensure_enabled(source="route3")
    assert en2["ok"] is True and en2["changed"] is False and en2.get("already_enabled") is True
    assert backend.calls.count("enable") == 1

    dis = gate.ensure_disabled(source="route3")
    assert dis["ok"] is True and dis["changed"] is True
    assert backend.disabled is True
    assert backend.calls.count("disable") == 1

    dis2 = gate.ensure_disabled(source="route3")
    assert dis2["ok"] is True and dis2["changed"] is False and dis2.get("already_disabled") is True
    assert backend.calls.count("disable") == 1
    assert gate.status(refresh=False)["disabled"] is True


def test_ensure_enabled_waits_for_child_monitor_when_required(tmp_path: Path) -> None:
    backend = FakePnpBackend(disabled=True, child_after_polls=2)
    gate = VddDeviceGate(
        _settings(tmp_path, vdd_device_gate="helper", vdd_device_require_child=True),
        backend=backend,
        poll_interval=0.001,
        sleep_fn=lambda _s: None,
    )
    en = gate.ensure_enabled(source="test", timeout=1.0)
    assert en["ok"] is True and en["enabled_by_gate"] is True
    assert en["device"]["child_monitor_present"] is True
    assert backend.calls.count("status") >= 2

    # Child never appears -> explicit timeout failure, and the gate reports it enabled the device.
    stuck = FakePnpBackend(disabled=True, child_after_polls=999)
    gate_stuck = VddDeviceGate(
        _settings(tmp_path, vdd_device_gate="helper", vdd_device_require_child=True),
        backend=stuck,
        poll_interval=0.005,
    )
    res = gate_stuck.ensure_enabled(source="test", timeout=0.05)
    assert res["ok"] is False and res["code"] == "VDD_DEVICE_ENABLE_TIMEOUT"
    assert res["enabled_by_gate"] is True
    assert "child_monitor_present" in res["error"]

    # Requiring the child can be disabled: readiness is device Status=OK alone.
    relaxed = FakePnpBackend(disabled=True, child_after_polls=999)
    gate_relaxed = VddDeviceGate(
        _settings(tmp_path, vdd_device_gate="helper", vdd_device_require_child=False),
        backend=relaxed,
        poll_interval=0.001,
        sleep_fn=lambda _s: None,
    )
    res = gate_relaxed.ensure_enabled(source="test", timeout=0.05)
    assert res["ok"] is True and res["enabled_by_gate"] is True


def test_ensure_enabled_timeout_and_failure_paths(tmp_path: Path) -> None:
    # Helper says enable succeeded but the device status never becomes OK.
    never = FakePnpBackend(disabled=True, enable_reaches_ok=False)
    gate = VddDeviceGate(
        _settings(tmp_path, vdd_device_gate="helper"),
        backend=never,
        poll_interval=0.005,
    )
    res = gate.ensure_enabled(source="test", timeout=0.05)
    assert res["ok"] is False and res["code"] == "VDD_DEVICE_ENABLE_TIMEOUT"
    assert res["changed"] is True and res["enabled_by_gate"] is True

    # Helper returns ok=False for enable.
    denied = FakePnpBackend(disabled=True, enable_ok=False)
    res2 = VddDeviceGate(_settings(tmp_path, vdd_device_gate="helper"), backend=denied).ensure_enabled(source="test")
    assert res2["ok"] is False and res2["code"] == "VDD_DEVICE_ENABLE_FAILED"
    assert res2["changed"] is False and res2["enabled_by_gate"] is False
    assert "failed" in res2["error"]

    # Helper raises during the enable call.
    broken = FakePnpBackend(disabled=True, raise_on="enable")
    res3 = VddDeviceGate(_settings(tmp_path, vdd_device_gate="helper"), backend=broken).ensure_enabled(source="test")
    assert res3["ok"] is False and res3["code"] == "helper_timeout"
    assert res3["enabled_by_gate"] is True

    # Disable failure / timeout paths.
    bad_disable = FakePnpBackend(disabled=False, disable_ok=False)
    res4 = VddDeviceGate(_settings(tmp_path, vdd_device_gate="helper"), backend=bad_disable).ensure_disabled(source="test")
    assert res4["ok"] is False and res4["code"] == "VDD_DEVICE_DISABLE_FAILED"

    stuck_disable = FakePnpBackend(disabled=False, disable_reaches_disabled=False)
    gate_stuck = VddDeviceGate(
        _settings(tmp_path, vdd_device_gate="helper"),
        backend=stuck_disable,
        poll_interval=0.005,
    )
    res5 = gate_stuck.ensure_disabled(source="test", timeout=0.05)
    assert res5["ok"] is False and res5["code"] == "VDD_DEVICE_DISABLE_TIMEOUT"


def test_audit_last_action_and_redacted_status(tmp_path: Path) -> None:
    backend = FakePnpBackend(disabled=True)
    gate = VddDeviceGate(
        _settings(tmp_path, vdd_device_gate="helper"),
        backend=backend,
        poll_interval=0.001,
        sleep_fn=lambda _s: None,
    )
    en = gate.ensure_enabled(source="attach")
    assert en["source"] == "attach" and en["duration_ms"] >= 0
    st = gate.status(refresh=True)
    assert st["last_action"] == "enable:ok" and st["last_error"] == ""
    redacted = redact_device_status(st)
    assert redacted["gate_mode"] == "helper" and redacted["disabled"] is False
    assert "status_error" not in redacted

    bad = VddDeviceGate(_settings(tmp_path, vdd_device_gate="helper"), backend=FakePnpBackend(online=False))
    res = bad.ensure_enabled(source="attach")
    assert res["ok"] is False
    st_bad = bad.status(refresh=True)
    assert st_bad["last_action"] == "enable:failed" and st_bad["last_error"]


# ---------------------------------------------------------------------------
# Read-only PowerShell backend
# ---------------------------------------------------------------------------


def test_powershell_backend_parses_status_and_refuses_mutations() -> None:
    captured: list[tuple[list[str], float]] = []

    def runner(cmd: list[str], timeout: float) -> str:
        captured.append((list(cmd), timeout))
        return json.dumps(_response(disabled=True, readonly=True)) + "\n"

    backend = PowerShellBackend(runner=runner)
    assert backend.installed() is True
    resp = backend.request("status", timeout=3.0)
    assert resp["ok"] is True and resp["disabled"] is True and resp["readonly"] is True
    assert captured and captured[0][0][0] == "powershell.exe"
    assert "-NoProfile" in captured[0][0] and "-NonInteractive" in captured[0][0]
    assert "CM_Get_DevNode_Status" in captured[0][0][-1]
    assert "Enum\\ROOT\\DISPLAY" in captured[0][0][-1]

    with pytest.raises(DeviceGateError) as exc:
        backend.request("disable")
    assert exc.value.code == "readonly_backend"
    with pytest.raises(DeviceGateError) as exc:
        backend.request("enable")
    assert exc.value.code == "readonly_backend"

    broken = PowerShellBackend(runner=lambda _c, _t: "not-json")
    with pytest.raises(DeviceGateError) as exc:
        broken.request("status")
    assert exc.value.code == "protocol_error"

    bad_exit = PowerShellBackend(runner=lambda _c, _t: json.dumps({"ok": False, "error": "device_not_found"}))
    resp_missing = bad_exit.request("status")
    assert resp_missing["ok"] is False and resp_missing["error"] == "device_not_found"
