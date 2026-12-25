"""Unit tests for the on-demand VDD display-topology lifecycle (fake backend)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.display_lifecycle import (
    QDC_ALL_PATHS,
    QDC_ONLY_ACTIVE_PATHS,
    VddTopologyController,
)


class FakeBackend:
    """In-memory DISPLAYCONFIG model with physical DISPLAY1 + MttVDD target."""

    def __init__(self, *, attached: bool = False) -> None:
        self.fail_next = 0
        self.ignore_first_set = False
        self.probe_ok = True
        self.set_calls: list[dict] = []
        self.phys_src = {"info_type": 1, "id": 0, "adapter": [0, 100], "width": 1920, "height": 1080, "pixel_format": 3, "x": 0, "y": 0}
        self.phys_tgt = {
            "info_type": 2,
            "id": 10,
            "adapter": [0, 100],
            "pixel_rate": 138500000,
            "h_sync_num": 44,
            "h_sync_den": 1,
            "v_sync_num": 60,
            "v_sync_den": 1,
            "active_cx": 1920,
            "active_cy": 1080,
            "total_cx": 2000,
            "total_cy": 1120,
            "video_standard": 0,
            "v_sync_freq_divider": 0,
            "reserved": 0,
            "scan_line_ordering": 0,
        }
        self.vdd_src = {"info_type": 1, "id": 0, "adapter": [0, 200], "width": 1920, "height": 1080, "pixel_format": 3, "x": 1920, "y": 0}
        self.vdd_tgt = {
            "info_type": 2,
            "id": 256,
            "adapter": [0, 200],
            "pixel_rate": 124416000,
            "h_sync_num": 44,
            "h_sync_den": 1,
            "v_sync_num": 60,
            "v_sync_den": 1,
            "active_cx": 1920,
            "active_cy": 1080,
            "total_cx": 2000,
            "total_cy": 1120,
            "video_standard": 0,
            "v_sync_freq_divider": 0,
            "reserved": 0,
            "scan_line_ordering": 0,
        }
        self.phys_path = {
            "source": {"adapter": [0, 100], "id": 0, "mode_info_idx": 0, "status_flags": 0},
            "target": {
                "adapter": [0, 100],
                "id": 10,
                "mode_info_idx": 1,
                "output_technology": 0x80000000,
                "rotation": 0,
                "scaling": 0,
                "refresh_num": 60,
                "refresh_den": 1,
                "scan_line_ordering": 0,
                "target_available": True,
                "status_flags": 0,
            },
            "flags": 1,
        }
        self.vdd_path = {
            "source": {"adapter": [0, 200], "id": 0, "mode_info_idx": 2, "status_flags": 0},
            "target": {
                "adapter": [0, 200],
                "id": 256,
                "mode_info_idx": 3,
                "output_technology": 5,
                "rotation": 0,
                "scaling": 0,
                "refresh_num": 60,
                "refresh_den": 1,
                "scan_line_ordering": 0,
                "target_available": True,
                "status_flags": 0,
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


def _make(tmp_path: Path, backend: FakeBackend | None = None, **settings_kwargs):
    backend = backend or FakeBackend(attached=False)
    params = {"vdd_mode": "prefer", "vdd_lifecycle": "monitor", "monitor": True, "runtime_dir": tmp_path, "vdd_display_width": 1920, "vdd_display_height": 1080}
    params.update(settings_kwargs)
    settings = Settings(**params)

    def probe_fn(_settings=None):
        if backend.attached and backend.probe_ok:
            rect = next((m["rect"] for m in backend.monitors() if m["device"] == "\\\\.\\DISPLAY5"), {})
            return {"available": True, "reason": "", "selected": {"device": "\\\\.\\DISPLAY5", "rect": rect, "safe": True, "is_virtual": True}}
        return {"available": False, "reason": "no_virtual_display", "selected": None}

    controller = VddTopologyController(settings, backend=backend, probe_fn=probe_fn, topology_fn=backend.monitors)
    return controller, backend


def test_config_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WMIS_VDD_LIFECYCLE", raising=False)
    assert Settings().vdd_lifecycle == "monitor"
    assert Settings.from_env().vdd_lifecycle == "monitor"
    monkeypatch.setenv("WMIS_VDD_LIFECYCLE", "always")
    assert Settings.from_env().vdd_lifecycle == "always"
    monkeypatch.setenv("WMIS_VDD_LIFECYCLE", "visible")
    assert Settings.from_env().vdd_lifecycle == "visible"
    monkeypatch.setenv("WMIS_VDD_LIFECYCLE", "bogus")
    assert Settings.from_env().vdd_lifecycle == "monitor"


def test_attach_detach_idempotent_and_physical_preserved(tmp_path: Path) -> None:
    controller, backend = _make(tmp_path)
    st = controller.status()
    assert st["attached"] is False and st["supported"] is True
    assert st["lifecycle_mode"] == "monitor" and st["detached_supported"] is True
    att = controller.attach()
    assert att["ok"] is True and att["attached"] is True
    assert att["device"] == "\\\\.\\DISPLAY5"
    assert att["rect"]["left"] == 1920 and att["rect"]["width"] == 1920 and att["rect"]["height"] == 1080
    devices = [m["device"] for m in backend.monitors()]
    assert devices == ["\\\\.\\DISPLAY1", "\\\\.\\DISPLAY5"]
    phys = next(m for m in backend.monitors() if m["device"] == "\\\\.\\DISPLAY1")
    assert phys["rect"]["width"] == 1920 and phys["primary"] is True
    state_file = tmp_path / "vdd-topology.json"
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["attached"] is True and saved["device"] == "\\\\.\\DISPLAY5"
    assert saved["vdd_config"]["paths"] and saved["vdd_config"]["modes"]
    # Dynamic attach builds a valid DISPLAYCONFIG path/mode (32BPP, in-use flags, identity scaling, 60 Hz).
    first_cfg = backend.set_calls[0]
    vdd_paths = [p for p in first_cfg["paths"] if p["target"]["adapter"] == [0, 200]]
    assert vdd_paths
    vp = vdd_paths[0]
    assert vp["flags"] & 1 and vp["source"]["status_flags"] & 1 and vp["target"]["status_flags"] & 1
    assert vp["target"]["scaling"] == 1 and vp["target"]["rotation"] == 1
    assert vp["target"]["refresh_num"] == 60 and vp["target"]["refresh_den"] == 1
    assert vp["target"]["scan_line_ordering"] == 1
    assert first_cfg["modes"][vp["source"]["mode_info_idx"]]["pixel_format"] == 4
    calls_after_attach = len(backend.set_calls)
    # Second attach is a no-op (already attached and safe).
    again = controller.attach()
    assert again["ok"] is True and again["attached"] is True
    assert len(backend.set_calls) == calls_after_attach

    det = controller.detach()
    assert det["ok"] is True and det["attached"] is False
    assert [m["device"] for m in backend.monitors()] == ["\\\\.\\DISPLAY1"]
    phys = backend.monitors()[0]
    assert phys["rect"]["width"] == 1920 and phys["primary"] is True
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["attached"] is False and saved["vdd_config"]["paths"]
    calls_after_detach = len(backend.set_calls)
    again = controller.detach()
    assert again["ok"] is True and again["already_detached"] is True
    assert len(backend.set_calls) == calls_after_detach

    # Re-attach from the saved VDD path/modes restores the same virtual display.
    reatt = controller.attach()
    assert reatt["ok"] is True and reatt["attached"] is True
    assert reatt["device"] == "\\\\.\\DISPLAY5"
    assert reatt["rect"]["left"] == 1920


def test_attach_restores_saved_position_and_does_not_override_physical(tmp_path: Path) -> None:
    (tmp_path / "vdd-topology.json").write_text(
        json.dumps({"device": "\\\\.\\DISPLAY5", "rect": {"left": 2560, "top": 0, "right": 4480, "bottom": 1080, "width": 1920, "height": 1080}}),
        encoding="utf-8",
    )
    controller, backend = _make(tmp_path)
    att = controller.attach()
    assert att["ok"] is True
    assert att["rect"]["left"] == 2560
    vdd = next(m for m in backend.monitors() if m["device"] == "\\\\.\\DISPLAY5")
    assert vdd["rect"]["left"] == 2560 and vdd["primary"] is False


def test_ensure_state_monitor_and_visible_modes(tmp_path: Path) -> None:
    controller, backend = _make(tmp_path, vdd_lifecycle="monitor")
    assert controller.ensure_state(True)["attached"] is True
    assert controller.ensure_state(True)["attached"] is True
    assert controller.ensure_state(False)["attached"] is False
    assert controller.ensure_state(False)["attached"] is False

    controller_v, backend_v = _make(tmp_path / "v", vdd_lifecycle="visible")
    assert controller_v.ensure_state(True, False)["attached"] is False
    assert controller_v.ensure_state(True, True)["attached"] is True
    assert controller_v.ensure_state(True, False)["attached"] is False
    assert controller_v.ensure_state(True, True)["attached"] is True
    assert controller_v.ensure_state(False, True)["attached"] is False


def test_lifecycle_always_and_unmanaged_are_noops(tmp_path: Path) -> None:
    controller, backend = _make(tmp_path, vdd_lifecycle="always")
    assert controller.managed is False
    assert controller.attach()["ok"] is True
    assert controller.detach()["ok"] is True
    assert controller.ensure_state(True)["attached"] is False
    assert backend.set_calls == []

    # Legacy always mode keeps an already-attached display and never edits topology.
    backend2 = FakeBackend(attached=True)
    controller2, _ = _make(tmp_path / "b", backend2, vdd_lifecycle="always")
    st = controller2.attach()
    assert st["attached"] is True and backend2.set_calls == []
    st = controller2.detach()
    assert st["attached"] is True and backend2.set_calls == []

    # monitor=off or vdd_mode=off: lifecycle does not touch topology.
    for index, kwargs in enumerate(({"monitor": False}, {"vdd_mode": "off"})):
        c, b = _make(tmp_path / f"case{index}", **kwargs)
        assert c.managed is False
        c.ensure_state(True)
        c.ensure_state(False)
        assert b.set_calls == []


def test_failed_apply_reports_error_without_breaking_physical(tmp_path: Path) -> None:
    controller, backend = _make(tmp_path)
    backend.fail_next = 1
    res = controller.attach()
    assert res["ok"] is False and "attach failed" in res["error"]
    assert res["attached"] is False
    assert [m["device"] for m in backend.monitors()] == ["\\\\.\\DISPLAY1"]

    assert controller.attach()["ok"] is True
    backend.fail_next = 1
    res = controller.detach()
    assert res["ok"] is False and "detach failed" in res["error"]
    assert res["attached"] is True
    assert [m["device"] for m in backend.monitors()] == ["\\\\.\\DISPLAY1", "\\\\.\\DISPLAY5"]


def test_verification_failure_rolls_back(tmp_path: Path) -> None:
    # Detach appears to succeed but the display stays attached -> rollback + error.
    controller, backend = _make(tmp_path)
    assert controller.attach()["ok"] is True
    backend.set_calls.clear()
    backend.ignore_first_set = True
    res = controller.detach()
    assert res["ok"] is False and "detach verification failed" in res["error"]
    assert res["attached"] is True
    assert len(backend.set_calls) == 2  # apply + rollback
    assert [m["device"] for m in backend.monitors()] == ["\\\\.\\DISPLAY1", "\\\\.\\DISPLAY5"]

    # Attach applies but the probe never becomes available -> rollback + error.
    c2, b2 = _make(tmp_path / "b")
    b2.probe_ok = False
    res = c2.attach()
    assert res["ok"] is False and "attach verification failed" in res["error"]
    assert res["attached"] is False
    assert len(b2.set_calls) == 2
    assert [m["device"] for m in b2.monitors()] == ["\\\\.\\DISPLAY1"]


def test_startup_reconcile_and_attach_probe_restore(tmp_path: Path) -> None:
    # Crash residue: backend attached, state file says attached -> startup reconcile detaches.
    backend = FakeBackend(attached=True)
    (tmp_path / "vdd-topology.json").write_text(json.dumps({"attached": True}), encoding="utf-8")
    controller, _ = _make(tmp_path, backend)
    res = controller.reconcile_startup()
    assert res["attached"] is False
    assert backend.attached is False

    # Probe helper leaves a detached display detached and an attached display attached.
    c2, b2 = _make(tmp_path / "p", FakeBackend(attached=False))
    out = c2.attach_probe_restore()
    assert out["was_attached"] is False and out["attach_ok"] is True and out["detach_ok"] is True
    assert b2.attached is False
    c3, b3 = _make(tmp_path / "q", FakeBackend(attached=True))
    out = c3.attach_probe_restore()
    assert out["was_attached"] is True and out["detach_ok"] is True and out["attach_ok"] is True
    assert b3.attached is True
