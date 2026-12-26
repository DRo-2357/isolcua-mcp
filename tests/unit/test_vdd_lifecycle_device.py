"""VDD topology lifecycle wired to the PnP device gate (fake backend + fake gate)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.display_lifecycle import (
    QDC_ALL_PATHS,
    QDC_ONLY_ACTIVE_PATHS,
    VddTopologyController,
)
from windows_mcp_isolated.errors import VDD_UNAVAILABLE, WMISError

class FakeBackend:
    """In-memory DISPLAYCONFIG model with physical DISPLAY1 + MttVDD target."""

    def __init__(self, *, attached: bool = False) -> None:
        self.fail_next = 0
        self.ignore_first_set = False
        self.probe_ok = True
        self.set_calls: list[dict] = []
        self.phys_src = {"info_type": 1, "id": 0, "adapter": [0, 100], "width": 1920, "height": 1080, "pixel_format": 3, "x": 0, "y": 0}
        self.phys_tgt = {
            "info_type": 2, "id": 10, "adapter": [0, 100], "pixel_rate": 138500000,
            "h_sync_num": 44, "h_sync_den": 1, "v_sync_num": 60, "v_sync_den": 1,
            "active_cx": 1920, "active_cy": 1080, "total_cx": 2000, "total_cy": 1120,
            "video_standard": 0, "v_sync_freq_divider": 0, "reserved": 0, "scan_line_ordering": 0,
        }
        self.vdd_src = {"info_type": 1, "id": 0, "adapter": [0, 200], "width": 1920, "height": 1080, "pixel_format": 3, "x": 1920, "y": 0}
        self.vdd_tgt = {
            "info_type": 2, "id": 256, "adapter": [0, 200], "pixel_rate": 124416000,
            "h_sync_num": 44, "h_sync_den": 1, "v_sync_num": 60, "v_sync_den": 1,
            "active_cx": 1920, "active_cy": 1080, "total_cx": 2000, "total_cy": 1120,
            "video_standard": 0, "v_sync_freq_divider": 0, "reserved": 0, "scan_line_ordering": 0,
        }
        self.phys_path = {
            "source": {"adapter": [0, 100], "id": 0, "mode_info_idx": 0, "status_flags": 0},
            "target": {
                "adapter": [0, 100], "id": 10, "mode_info_idx": 1, "output_technology": 0x80000000,
                "rotation": 0, "scaling": 0, "refresh_num": 60, "refresh_den": 1,
                "scan_line_ordering": 0, "target_available": True, "status_flags": 0,
            },
            "flags": 1,
        }
        self.vdd_path = {
            "source": {"adapter": [0, 200], "id": 0, "mode_info_idx": 2, "status_flags": 0},
            "target": {
                "adapter": [0, 200], "id": 256, "mode_info_idx": 3, "output_technology": 5,
                "rotation": 0, "scaling": 0, "refresh_num": 60, "refresh_den": 1,
                "scan_line_ordering": 0, "target_available": True, "status_flags": 0,
            },
            "flags": 1 if attached else 0,
        }
        self.all_modes = [copy.deepcopy(self.phys_src), copy.deepcopy(self.phys_tgt), copy.deepcopy(self.vdd_src), copy.deepcopy(self.vdd_tgt)]
        self.active = self._compact_phys() if not attached else {"paths": copy.deepcopy([self.phys_path, self.vdd_path]), "modes": copy.deepcopy(self.all_modes)}

    def _compact_phys(self):
        return {"paths": [copy.deepcopy(self.phys_path)], "modes": [copy.deepcopy(self.phys_src), copy.deepcopy(self.phys_tgt)]}

    @property
    def attached(self) -> bool:
        return any(p["target"]["adapter"] == [0, 200] for p in self.active["paths"])

    def _set_attached(self, attached: bool) -> None:
        self.vdd_path["flags"] = 1 if attached else 0
        if attached:
            self.active = {"paths": copy.deepcopy([self.phys_path, self.vdd_path]), "modes": copy.deepcopy(self.all_modes)}
        else:
            self.active = self._compact_phys()

    def query(self, flags: int):
        if flags == QDC_ALL_PATHS:
            self.vdd_path["flags"] = 1 if self.attached else 0
            return {"paths": copy.deepcopy([self.phys_path, self.vdd_path]), "modes": copy.deepcopy(self.all_modes)}
        return copy.deepcopy(self.active)

    def set_config(self, paths, modes, flags: int) -> int:
        self.set_calls.append({"paths": copy.deepcopy(paths), "modes": copy.deepcopy(modes), "flags": flags})
        if self.fail_next:
            self.fail_next -= 1
            return 87
        if self.ignore_first_set:
            self.ignore_first_set = False
            return 0
        attached = any((p.get("target") or {}).get("adapter") == [0, 200] for p in paths)
        self.active = {"paths": copy.deepcopy(paths), "modes": copy.deepcopy(modes)}
        self.vdd_path["flags"] = 1 if attached else 0
        return 0

    def source_name(self, path):
        adapter = (path.get("source") or {}).get("adapter")
        if adapter == [0, 200]:
            return "\\\\.\\DISPLAY5"
        if adapter == [0, 100]:
            return "\\\\.\\DISPLAY1"
        return ""

    def target_info(self, path):
        adapter = (path.get("target") or {}).get("adapter")
        if adapter == [0, 200]:
            return {"friendly": "VDD by MTT", "path": "\\\\?\\DISPLAY#MTT1337#1&abc&0&UID256#{guid}", "output_technology": 5}
        return {"friendly": "", "path": "\\\\?\\DISPLAY#BOE0CD1#4&abc&0&UID10#{guid}", "output_technology": 0x80000000}

    def preferred_mode(self, path):
        if (path.get("target") or {}).get("adapter") != [0, 200]:
            return None
        mode = copy.deepcopy(self.vdd_tgt)
        mode["width"] = 1920
        mode["height"] = 1080
        return mode

    def monitors(self):
        out = []
        for path in self.active["paths"]:
            src_idx = int(path["source"]["mode_info_idx"])
            if src_idx >= len(self.active["modes"]):
                continue
            sm = self.active["modes"][src_idx]
            if int(sm.get("info_type", 1)) != 1:
                continue
            device = self.source_name(path)
            x, y, w, h = int(sm["x"]), int(sm["y"]), int(sm["width"]), int(sm["height"])
            out.append(
                {
                    "device": device,
                    "rect": {"left": x, "top": y, "right": x + w, "bottom": y + h, "width": w, "height": h},
                    "work_rect": {"left": x, "top": y, "right": x + w, "bottom": y + h, "width": w, "height": h},
                    "primary": device == "\\\\.\\DISPLAY1",
                    "dpi": 96,
                }
            )
        return out


class RecordingBackend(FakeBackend):
    def __init__(self, *, attached: bool = False, events: list[tuple] | None = None) -> None:
        super().__init__(attached=attached)
        self.events = events if events is not None else []
        self.on_attach_activate: Any = None
        self._was_attached = attached

    def set_config(self, paths, modes, flags: int) -> int:
        attached = any((p.get("target") or {}).get("adapter") == [0, 200] for p in paths)
        self.events.append(("set_config", attached))
        return super().set_config(paths, modes, flags)

    def query(self, flags: int):
        result = super().query(flags)
        return result


class FakeDeviceGate:
    def __init__(
        self,
        *,
        enabled: bool = False,
        helper_ok: bool = True,
        enable_ok: bool = True,
        disable_ok: bool = True,
        events: list[tuple] | None = None,
        on_enable: Any = None,
        gate_mode: str = "helper",
    ) -> None:
        self.enabled = bool(enabled)
        self.helper_ok = helper_ok
        self.enable_ok = enable_ok
        self.disable_ok = disable_ok
        self.events = events if events is not None else []
        self.on_enable = on_enable
        self.gate_mode = gate_mode
        self.status_calls = 0

    def status(self, *, refresh: bool = False) -> dict[str, Any]:
        self.status_calls += 1
        return {
            "configured_mode": self.gate_mode,
            "gate_mode": self.gate_mode,
            "operational": True,
            "fallback": self.gate_mode == "topology-fallback",
            "device_found": self.helper_ok,
            "instance_id": r"ROOT\DISPLAY\0000" if self.helper_ok else "",
            "friendly": "Virtual Display Driver" if self.helper_ok else "",
            "status": ("OK" if self.enabled else "Error") if self.helper_ok else "",
            "problem": (0 if self.enabled else 22) if self.helper_ok else None,
            "disabled": (not self.enabled) if self.helper_ok else None,
            "enabled": self.enabled if self.helper_ok else None,
            "child_monitor_present": True if self.helper_ok else None,
            "helper_installed": self.helper_ok,
            "helper_online": self.helper_ok,
            "helper_version": "1" if self.helper_ok else "",
            "last_action": "",
            "last_error": "" if self.helper_ok else "helper unavailable",
            "error": "" if self.helper_ok else "helper unavailable",
            "hint": "" if self.helper_ok else "install-vdd-device-helper",
        }

    def is_enabled(self) -> bool | None:
        return self.enabled if self.helper_ok else None

    def _unavailable(self) -> dict[str, Any]:
        return {
            "ok": False,
            "skipped": False,
            "fallback": False,
            "changed": False,
            "enabled_by_gate": False,
            "gate_mode": "helper",
            "code": "VDD_DEVICE_HELPER_UNAVAILABLE",
            "error": "VDD device helper is unavailable",
            "hint": r"Install the restricted VDD device helper once: scripts\install-vdd-device-helper.ps1",
            "device": self.status(),
        }

    def ensure_enabled(self, timeout: float | None = None, *, source: str = "route3") -> dict[str, Any]:
        self.events.append(("device_enable", source))
        if not self.helper_ok:
            if self.gate_mode == "topology-fallback":
                return {
                    "ok": True,
                    "skipped": True,
                    "fallback": True,
                    "changed": False,
                    "enabled_by_gate": False,
                    "gate_mode": "topology-fallback",
                    "error": "helper unavailable",
                    "hint": r"Install scripts\install-vdd-device-helper.ps1",
                }
            return self._unavailable()
        if not self.enable_ok:
            return {
                "ok": False,
                "skipped": False,
                "fallback": False,
                "changed": False,
                "enabled_by_gate": False,
                "gate_mode": "helper",
                "code": "VDD_DEVICE_ENABLE_FAILED",
                "error": "Enable-PnpDevice failed",
                "hint": "Check Device Manager",
                "device": self.status(),
            }
        was_enabled = self.enabled
        self.enabled = True
        if self.on_enable is not None:
            self.on_enable()
        changed = not was_enabled
        return {
            "ok": True,
            "skipped": False,
            "fallback": False,
            "changed": changed,
            "enabled_by_gate": changed,
            "already_enabled": not changed,
            "gate_mode": "helper",
            "error": "",
            "hint": "",
            "device": self.status(),
        }

    def ensure_disabled(self, timeout: float | None = None, *, source: str = "route3") -> dict[str, Any]:
        self.events.append(("device_disable", source))
        if not self.helper_ok:
            if self.gate_mode == "topology-fallback":
                return {
                    "ok": True,
                    "skipped": True,
                    "fallback": True,
                    "changed": False,
                    "gate_mode": "topology-fallback",
                    "error": "helper unavailable",
                    "hint": r"Install scripts\install-vdd-device-helper.ps1",
                }
            return self._unavailable()
        if not self.disable_ok:
            return {
                "ok": False,
                "skipped": False,
                "fallback": False,
                "changed": False,
                "gate_mode": "helper",
                "code": "VDD_DEVICE_DISABLE_FAILED",
                "error": "Disable-PnpDevice failed",
                "hint": "Check Device Manager",
                "device": self.status(),
            }
        changed = self.enabled
        self.enabled = False
        return {
            "ok": True,
            "skipped": False,
            "fallback": False,
            "changed": changed,
            "already_disabled": not changed,
            "gate_mode": "helper",
            "error": "",
            "hint": "",
            "device": self.status(),
        }


def _controller(
    tmp_path: Path,
    *,
    backend: RecordingBackend | None = None,
    gate: FakeDeviceGate | None = None,
    events: list[tuple] | None = None,
    **settings_kwargs: Any,
) -> tuple[VddTopologyController, RecordingBackend, FakeDeviceGate, list[tuple]]:
    shared_events = events if events is not None else []
    backend = backend or RecordingBackend(attached=False, events=shared_events)
    gate = gate or FakeDeviceGate(events=shared_events)
    backend.events = shared_events
    gate.events = shared_events
    params: dict[str, Any] = {
        "vdd_mode": "prefer",
        "vdd_lifecycle": "monitor",
        "monitor": True,
        "runtime_dir": tmp_path,
        "vdd_display_width": 1920,
        "vdd_display_height": 1080,
        "vdd_device_gate": "helper",
    }
    params.update(settings_kwargs)
    settings = Settings(**params)

    def probe_fn(_settings=None):
        if backend.attached and backend.probe_ok:
            rect = next((m["rect"] for m in backend.monitors() if m["device"] == "\\\\.\\DISPLAY5"), {})
            return {"available": True, "reason": "", "selected": {"device": "\\\\.\\DISPLAY5", "rect": rect, "safe": True, "is_virtual": True}}
        return {"available": False, "reason": "no_virtual_display", "selected": None}

    controller = VddTopologyController(settings, backend=backend, probe_fn=probe_fn, topology_fn=backend.monitors, device_gate=gate)
    return controller, backend, gate, shared_events


# ---------------------------------------------------------------------------
# Attach paths
# ---------------------------------------------------------------------------


def test_attach_enables_device_before_attach_and_disable_failure_blocks_attach(tmp_path: Path) -> None:
    gate = FakeDeviceGate(enabled=False, enable_ok=False)
    controller, backend, gate, events = _controller(tmp_path, gate=gate)
    res = controller.attach()
    assert res["ok"] is False
    assert "Enable-PnpDevice failed" in res["error"]
    assert res["device_action"]["code"] == "VDD_DEVICE_ENABLE_FAILED"
    assert events == [("device_enable", "attach")]
    assert backend.set_calls == []
    assert controller.status()["attached"] is False
    assert controller.status()["device_gate"]["gate_mode"] == "helper"


def test_attach_rolls_back_device_when_topology_attach_fails(tmp_path: Path) -> None:
    events: list[tuple] = []
    controller, backend, gate, _ = _controller(tmp_path, events=events)
    backend.fail_next = 1  # SetDisplayConfig attach fails
    res = controller.attach()
    assert res["ok"] is False and "attach failed" in res["error"]
    assert gate.enabled is False
    assert [e for e in events if e[0].startswith("device_")] == [
        ("device_enable", "attach"),
        ("device_disable", "attach_rollback"),
    ]
    assert res["device_rollback"]["ok"] is True

    # Verification failure also rolls the device back.
    events.clear()
    backend2 = RecordingBackend(attached=False, events=events)
    backend2.probe_ok = False
    gate2 = FakeDeviceGate(events=events)
    controller2, _, _, _ = _controller(tmp_path / "b", backend=backend2, gate=gate2, events=events)
    res2 = controller2.attach()
    assert res2["ok"] is False and "attach verification failed" in res2["error"]
    assert gate2.enabled is False
    assert ("device_disable", "attach_rollback") in events


def test_attach_rebuilds_dynamic_config_when_luid_target_changes_after_enable(tmp_path: Path) -> None:
    # Saved config/target points at the old adapter (LUID [0, 200], target 256).
    old = FakeBackend(attached=True)
    events: list[tuple] = []
    controller, backend, gate, _ = _controller(tmp_path, backend=RecordingBackend(attached=True, events=events), events=events)
    # First attach/detach persists vdd_config + target for the old adapter.
    assert controller.detach()["ok"] is True
    saved = json.loads((tmp_path / "vdd-topology.json").read_text(encoding="utf-8"))
    assert saved["target"] == {"adapter": [0, 200], "id": 256}
    assert saved["vdd_config"]["paths"]

    # Simulate Enable-PnpDevice re-enumerating the target with a new target id (old saved config is stale).
    new_target_id = 512

    def remap(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: remap(v) for k, v in value.items()}
        if isinstance(value, list):
            return [remap(v) for v in value]
        if value == 256:
            return new_target_id
        return value

    backend.vdd_src = remap(backend.vdd_src)
    backend.vdd_tgt = remap(backend.vdd_tgt)
    backend.vdd_path = remap(backend.vdd_path)
    backend.all_modes = [copy.deepcopy(backend.phys_src), copy.deepcopy(backend.phys_tgt), copy.deepcopy(backend.vdd_src), copy.deepcopy(backend.vdd_tgt)]
    backend.active = backend._compact_phys()
    orig_preferred = backend.preferred_mode

    def preferred_mode(path):
        mode = orig_preferred(path)
        if mode is not None:
            mode = dict(mode, id=new_target_id)
        return mode

    backend.preferred_mode = preferred_mode  # type: ignore[method-assign]

    res = controller.attach()
    assert res["ok"] is True and res["attached"] is True
    saved = json.loads((tmp_path / "vdd-topology.json").read_text(encoding="utf-8"))
    assert saved["target"] == {"adapter": [0, 200], "id": new_target_id}
    assert saved["vdd_config"]["paths"][0]["target"]["id"] == new_target_id


# ---------------------------------------------------------------------------
# Detach paths / ordering
# ---------------------------------------------------------------------------


def test_detach_disables_device_only_after_topology_detach_verified(tmp_path: Path) -> None:
    events: list[tuple] = []
    controller, backend, gate, _ = _controller(tmp_path, events=events)
    assert controller.attach()["ok"] is True
    events.clear()
    res = controller.detach()
    assert res["ok"] is True and res["attached"] is False
    assert gate.enabled is False
    assert res["device_action"]["ok"] is True
    # Topology detach apply must happen before the device is disabled.
    assert events[0] == ("set_config", False)
    assert events.index(("set_config", False)) < events.index(("device_disable", "detach"))
    assert backend.attached is False


def test_detach_failure_leaves_device_enabled(tmp_path: Path) -> None:
    events: list[tuple] = []
    controller, backend, gate, _ = _controller(tmp_path, events=events)
    assert controller.attach()["ok"] is True
    events.clear()
    backend.ignore_first_set = True  # SetDisplayConfig reports success but stays attached
    res = controller.detach()
    assert res["ok"] is False and "detach verification failed" in res["error"]
    assert backend.attached is True
    assert gate.enabled is True
    assert not any(e[0] == "device_disable" for e in events)

    # Direct SetDisplayConfig failure: also never disables the device.
    events.clear()
    controller2, backend2, gate2, _ = _controller(tmp_path / "b", events=events)
    assert controller2.attach()["ok"] is True
    events.clear()
    backend2.fail_next = 1
    res2 = controller2.detach()
    assert res2["ok"] is False and "detach failed" in res2["error"]
    assert gate2.enabled is True
    assert not any(e[0] == "device_disable" for e in events)


def test_detach_when_already_detached_still_disables_device(tmp_path: Path) -> None:
    gate = FakeDeviceGate(enabled=True)
    controller, backend, gate, events = _controller(tmp_path, gate=gate)
    assert backend.attached is False
    res = controller.detach()
    assert res["ok"] is True and res["already_detached"] is True
    assert gate.enabled is False
    assert events == [("device_disable", "detach")]


def test_detach_reports_error_when_device_disable_fails(tmp_path: Path) -> None:
    gate = FakeDeviceGate(enabled=False, disable_ok=False)
    controller, backend, gate, _ = _controller(tmp_path, gate=gate)
    assert controller.attach()["ok"] is True  # enables device (gate.enabled True)
    res = controller.detach()
    assert res["ok"] is False
    assert res["attached"] is False
    assert "device disable failed" in res["error"]
    assert res["device_action"]["code"] == "VDD_DEVICE_DISABLE_FAILED"
    assert gate.enabled is True


# ---------------------------------------------------------------------------
# Auto-activated VDD when the device is enabled
# ---------------------------------------------------------------------------


def test_attach_accepts_auto_activated_vdd_when_probe_safe_and_physical_preserved(tmp_path: Path) -> None:
    events: list[tuple] = []
    backend = RecordingBackend(attached=False, events=events)
    events_list = events

    def auto_activate() -> None:
        backend._set_attached(True)

    gate = FakeDeviceGate(enabled=False, events=events_list, on_enable=auto_activate)
    controller, backend, gate, _ = _controller(tmp_path, backend=backend, gate=gate, events=events)
    res = controller.attach()
    assert res["ok"] is True and res["attached"] is True
    assert res["device"] == "\\\\.\\DISPLAY5"
    # Accepted the auto-active layout without calling SetDisplayConfig.
    assert backend.set_calls == []
    saved = json.loads((tmp_path / "vdd-topology.json").read_text(encoding="utf-8"))
    assert saved["attached"] is True and saved["vdd_config"]["paths"]
    assert saved["original_topology"] and saved["original_topology"][0]["device"] == "\\\\.\\DISPLAY1"


def test_attach_rejects_auto_activated_vdd_when_physical_layout_changed(tmp_path: Path) -> None:
    events: list[tuple] = []
    backend = RecordingBackend(attached=False, events=events)

    def auto_activate() -> None:
        backend._set_attached(True)
        # Physical monitor resolution changed while the VDD appeared.
        backend.phys_src["width"] = 1280
        backend.phys_src["height"] = 720
        backend.all_modes[0] = copy.deepcopy(backend.phys_src)
        backend.active["modes"][0] = copy.deepcopy(backend.phys_src)

    gate = FakeDeviceGate(enabled=False, events=events, on_enable=auto_activate)
    controller, backend, gate, _ = _controller(tmp_path, backend=backend, gate=gate, events=events)
    res = controller.attach()
    assert res["ok"] is False
    assert "physical display layout changed" in res["error"]
    assert gate.enabled is False  # rolled back after failed attach
    assert backend.attached is False
    assert ("device_disable", "attach_rollback") in events


# ---------------------------------------------------------------------------
# Reconcile / probe restore / always mode
# ---------------------------------------------------------------------------


def test_reconcile_startup_handles_attached_device_only_and_idle(tmp_path: Path) -> None:
    # Attached residue: detach(force) then disable device; order preserved.
    events: list[tuple] = []
    gate = FakeDeviceGate(enabled=True, events=events)
    controller, backend, gate, _ = _controller(tmp_path / "a", backend=RecordingBackend(attached=True, events=events), gate=gate, events=events)
    res = controller.reconcile_startup()
    assert res["attached"] is False and res["ok"] is True
    assert gate.enabled is False
    assert events.index(("set_config", False)) < events.index(("device_disable", "detach"))

    # Device enabled but topology already detached: disable without touching topology.
    events2: list[tuple] = []
    gate2 = FakeDeviceGate(enabled=True, events=events2)
    controller2, backend2, gate2, _ = _controller(tmp_path / "b", gate=gate2, events=events2)
    res2 = controller2.reconcile_startup()
    assert res2["ok"] is True and res2["attached"] is False
    assert gate2.enabled is False
    assert backend2.set_calls == []
    assert events2 == [("device_disable", "reconcile_startup")]

    # Clean idle state: idempotent disable call, no topology changes.
    events3: list[tuple] = []
    gate3 = FakeDeviceGate(enabled=False, events=events3)
    controller3, backend3, gate3, _ = _controller(tmp_path / "c", gate=gate3, events=events3)
    res3 = controller3.reconcile_startup()
    assert res3["ok"] is True
    assert gate3.enabled is False
    assert backend3.set_calls == []
    assert ("device_disable", "reconcile_startup") in events3


def test_reconcile_and_detach_refuse_when_journal_has_restore_failures(tmp_path: Path) -> None:
    journal = tmp_path / "vdd-journal.json"
    journal.write_text(
        json.dumps(
            [
                {
                    "session_id": "vdd1",
                    "share_id": "vdd1",
                    "phase": "restore_failed",
                    "reconcile_failure": "verify_failed",
                    "windows": [
                        {"hwnd": 555, "pid": 4242, "saved": {}, "phase": "restore_failed", "reconcile_failure": "verify_failed"}
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    events: list[tuple] = []
    gate = FakeDeviceGate(enabled=True, events=events)
    controller, backend, gate, _ = _controller(tmp_path, backend=RecordingBackend(attached=True, events=events), gate=gate, events=events)
    res = controller.reconcile_startup()
    assert res["ok"] is False and res["journal_restore_failed"] is True
    assert res["restore_failed_sessions"] == ["vdd1"]
    assert res["attached"] is True  # display left intact for retry
    assert gate.enabled is True and not any(e[0] == "device_disable" for e in events)
    assert backend.set_calls == []

    # Direct detach also refuses (e.g. monitor local fallback must not bypass restore_failed).
    events.clear()
    det = controller.detach(force=True)
    assert det["ok"] is False and det.get("journal_restore_failed") is True
    assert det["attached"] is True
    assert gate.enabled is True and backend.set_calls == []
    assert "unresolved VDD window restore failures" in det["error"]

    # Once the journal is resolved, reconcile proceeds normally.
    journal.unlink()
    events.clear()
    res_after = controller.reconcile_startup()
    assert res_after["ok"] is True and res_after["attached"] is False
    assert gate.enabled is False


def test_attach_probe_restore_restores_device_enabled_state(tmp_path: Path) -> None:
    # Originally detached + device disabled -> ends detached + device disabled.
    gate = FakeDeviceGate(enabled=False)
    controller, backend, gate, events = _controller(tmp_path / "a", gate=gate)
    out = controller.attach_probe_restore()
    assert out["was_attached"] is False and out["attach_ok"] is True and out["detach_ok"] is True
    assert out["was_device_enabled"] is False and out["restored_device_enabled"] is False
    assert out["device_restore_ok"] is True
    assert backend.attached is False and gate.enabled is False
    assert ("device_disable", "probe_restore") in events

    # Originally detached + device enabled -> probe must re-enable the device afterwards.
    events2: list[tuple] = []
    gate2 = FakeDeviceGate(enabled=True, events=events2)
    controller2, backend2, gate2, _ = _controller(tmp_path / "b", gate=gate2, events=events2)
    out2 = controller2.attach_probe_restore()
    assert out2["was_attached"] is False and out2["was_device_enabled"] is True
    assert out2["restored_device_enabled"] is True and out2["device_restore_ok"] is True
    assert backend2.attached is False and gate2.enabled is True
    assert events2[-1] == ("device_enable", "probe_restore")

    # Originally attached + device enabled -> ends attached + device enabled.
    events3: list[tuple] = []
    gate3 = FakeDeviceGate(enabled=True, events=events3)
    controller3, backend3, gate3, _ = _controller(tmp_path / "c", backend=RecordingBackend(attached=True, events=events3), gate=gate3, events=events3)
    out3 = controller3.attach_probe_restore()
    assert out3["was_attached"] is True and out3["detach_ok"] is True and out3["attach_ok"] is True
    assert out3["was_device_enabled"] is True and out3["restored_device_enabled"] is True
    assert backend3.attached is True and gate3.enabled is True


def test_always_and_unmanaged_lifecycle_never_touch_device(tmp_path: Path) -> None:
    for index, kwargs in enumerate(
        (
            {"vdd_lifecycle": "always"},
            {"monitor": False},
            {"vdd_mode": "off"},
        )
    ):
        gate = FakeDeviceGate(enabled=True)
        controller, backend, gate, events = _controller(tmp_path / f"case{index}", gate=gate, **kwargs)
        controller.attach()
        controller.detach()
        controller.reconcile_startup()
        assert backend.set_calls == []
        controller.attach_probe_restore()
        assert not any(e[0].startswith("device_") for e in events), (kwargs, events)
        assert gate.enabled is True


def test_topology_fallback_attach_and_detach_still_work(tmp_path: Path) -> None:
    gate = FakeDeviceGate(enabled=False, helper_ok=False, gate_mode="topology-fallback")
    controller, backend, gate, events = _controller(tmp_path, gate=gate)
    assert controller.attach()["ok"] is True
    assert controller.status()["attached"] is True
    assert ("device_enable", "attach") in events
    res = controller.detach()
    assert res["ok"] is True and res["attached"] is False
    assert backend.attached is False


# ---------------------------------------------------------------------------
# Session / HTTP integration: restore_failed must not detach/disable
# ---------------------------------------------------------------------------


def _fake_lifecycle_for_session(*, attach_ok: bool = True, attach_result: dict | None = None):
    class FakeLifecycle:
        def __init__(self, settings=None) -> None:
            self.managed = True
            self.lifecycle_mode = "monitor"
            self._last_error = ""
            self.calls: list[tuple] = []

        def ensure_state(self, running, visible=None, *, force=False):
            self.calls.append(("ensure_state", bool(running), visible, bool(force)))
            return {"ok": True, "attached": bool(running), "lifecycle_mode": self.lifecycle_mode, "last_error": ""}

        def attach(self, *, force=False):
            self.calls.append(("attach", bool(force)))
            if not attach_ok:
                return attach_result or {"ok": False, "error": "attach failed", "attached": False}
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

    return FakeLifecycle


def test_session_prepare_failure_details_include_device_gate_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.session import IsolationSession

    lifecycle_cls = _fake_lifecycle_for_session(
        attach_ok=False,
        attach_result={
            "ok": False,
            "error": "VDD device enable failed: helper unavailable",
            "attached": False,
            "device_action": {
                "ok": False,
                "code": "VDD_DEVICE_HELPER_UNAVAILABLE",
                "error": "helper unavailable",
                "hint": r"Install scripts\install-vdd-device-helper.ps1 once.",
            },
        },
    )
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lifecycle_cls)
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor"))
    with pytest.raises(WMISError) as exc:
        session.prepare_virtual_desktop()
    assert exc.value.code == VDD_UNAVAILABLE
    assert exc.value.details["device_gate"]["code"] == "VDD_DEVICE_HELPER_UNAVAILABLE"
    assert "install-vdd-device-helper" in (exc.value.hint or "")


def test_session_on_monitor_exited_release_failure_keeps_display_attached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.session import IsolationSession

    fake = _fake_lifecycle_for_session()()
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lambda settings: fake)
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor"))
    monkeypatch.setattr(
        session.virtual_desktop,
        "release_all",
        lambda: {"ok": False, "failed_sessions": ["vdd1"], "status": "partial", "error": ""},
    )
    session._monitor_running = True
    result = session.on_monitor_exited()
    assert result["restore_failed"] is True
    assert result["last_release"]["failed_sessions"] == ["vdd1"]
    assert not any(c[0] == "ensure_state" and c[1] is False for c in fake.calls)
    assert session._monitor_running is False

    # And normal success still detaches.
    fake.calls.clear()
    monkeypatch.setattr(session.virtual_desktop, "release_all", lambda: {"ok": True, "failed_sessions": []})
    session._monitor_running = True
    result2 = session.on_monitor_exited()
    assert not result2.get("restore_failed")
    assert ("ensure_state", False, True, False) in fake.calls


def test_session_cleanup_detaches_even_when_monitor_running_and_no_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.session import IsolationSession

    fake = _fake_lifecycle_for_session()()
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lambda settings: fake)
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor"))
    session._monitor_running = True
    session.cleanup_prepared_virtual_desktop()
    assert ("ensure_state", False, False, False) in fake.calls

    # With active VDD sessions, cleanup must not detach someone else's session.
    fake.calls.clear()
    with session.virtual_desktop._lock:
        from windows_mcp_isolated.controller.virtual_desktop_manager import VirtualDesktopSession

        session.virtual_desktop._sessions["vdd1"] = VirtualDesktopSession(session_id="vdd1")
    session.cleanup_prepared_virtual_desktop()
    assert not any(c[0] == "ensure_state" and c[1] is False for c in fake.calls)


def test_session_stop_and_sync_keep_display_on_restore_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.session import IsolationSession

    fake = _fake_lifecycle_for_session()()
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lambda settings: fake)
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor"))
    # Simulate a restore_failed session present in the manager.
    from windows_mcp_isolated.controller.virtual_desktop_manager import VirtualDesktopSession

    failed_session = VirtualDesktopSession(session_id="vdd1", state="restore_failed", state_reason="verify_failed")
    with session.virtual_desktop._lock:
        session.virtual_desktop._sessions["vdd1"] = failed_session
    monkeypatch.setattr(
        session.virtual_desktop,
        "release_all",
        lambda: {"ok": False, "failed_sessions": ["vdd1"], "status": "partial"},
    )
    session.stop()
    assert session.status()["virtual_desktop"]["last_release"]["ok"] is False
    assert not any(c[0] == "ensure_state" and c[1] is False for c in fake.calls)
    # sync(False) also vetoes detach while the restore_failed session remains.
    session._monitor_running = True
    session.sync_virtual_desktop_display(False)
    assert not any(c[0] == "ensure_state" and c[1] is False for c in fake.calls)


def test_session_stop_detaches_after_successful_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.controller.session import IsolationSession

    fake = _fake_lifecycle_for_session()()
    monkeypatch.setattr("windows_mcp_isolated.controller.session.VddTopologyController", lambda settings: fake)
    session = IsolationSession(Settings(preview=False, monitor=False, runtime_dir=tmp_path, vdd_mode="prefer", vdd_lifecycle="monitor"))
    monkeypatch.setattr(session.virtual_desktop, "release_all", lambda: {"ok": True, "failed_sessions": []})
    session.stop()
    assert ("ensure_state", False, True, False) in fake.calls
