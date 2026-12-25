"""Unit tests for virtual-display detection, topology checks and the VDD journal."""

from __future__ import annotations

from pathlib import Path

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller import virtual_display as vd


def _monitor(device: str, left: int, top: int, right: int, bottom: int, *, primary: bool = False) -> dict:
    return {
        "device": device,
        "rect": {"left": left, "top": top, "right": right, "bottom": bottom, "width": right - left, "height": bottom - top},
        "work_rect": {"left": left, "top": top, "right": right, "bottom": bottom, "width": right - left, "height": bottom - top},
        "primary": primary,
        "dpi": 96,
    }


def _device(name: str, string: str, *, primary: bool = False) -> dict:
    return {
        "device_name": name,
        "device_string": string,
        "device_id": "ROOT\\DISPLAY\\0000",
        "device_key": "",
        "primary": primary,
        "mirroring": False,
        "state_flags": 5 if primary else 1,
    }


def test_settings_default_vdd_mode_is_prefer(monkeypatch) -> None:
    monkeypatch.delenv("WMIS_VDD_MODE", raising=False)
    assert Settings().vdd_mode == "prefer"
    assert Settings.from_env().vdd_mode == "prefer"
    monkeypatch.setenv("WMIS_VDD_MODE", "off")
    assert Settings.from_env().vdd_mode == "off"
    monkeypatch.setenv("WMIS_VDD_MODE", "require")
    assert Settings.from_env().vdd_mode == "require"
    monkeypatch.setenv("WMIS_VDD_MODE", "bogus")
    assert Settings.from_env().vdd_mode == "off"


def test_probe_selects_safe_non_primary_virtual_display(monkeypatch) -> None:
    monitors = [
        _monitor("\\\\.\\DISPLAY1", 0, 0, 1920, 1080, primary=True),
        _monitor("\\\\.\\DISPLAY2", 1920, 0, 3840, 1080),
    ]
    devices = [
        _device("\\\\.\\DISPLAY1", "Intel(R) UHD Graphics", primary=True),
        _device("\\\\.\\DISPLAY2", "Virtual Display Driver"),
    ]
    monkeypatch.setattr(vd.api, "get_display_monitors", lambda: monitors)
    monkeypatch.setattr(vd.api, "get_display_devices", lambda: devices)
    settings = Settings(vdd_mode="prefer", vdd_display_width=1920, vdd_display_height=1080)
    status = vd.probe_virtual_display(settings)
    assert status["available"] is True
    assert status["reason"] == ""
    selected = status["selected"]
    assert selected["device"] == "\\\\.\\DISPLAY2"
    assert selected["safe"] is True
    assert selected["resolution_match"] is True
    assert len(status["candidates"]) == 1


def test_probe_rejects_primary_overlapping_or_missing_virtual_display(monkeypatch) -> None:
    monitors = [_monitor("\\\\.\\DISPLAY1", 0, 0, 1920, 1080, primary=True)]
    devices = [_device("\\\\.\\DISPLAY1", "Virtual Display Driver", primary=True)]
    monkeypatch.setattr(vd.api, "get_display_monitors", lambda: monitors)
    monkeypatch.setattr(vd.api, "get_display_devices", lambda: devices)
    status = vd.probe_virtual_display(Settings(vdd_mode="prefer"))
    assert status["available"] is False
    assert "is_primary" in status["reason"]

    monitors = [
        _monitor("\\\\.\\DISPLAY1", 0, 0, 1920, 1080, primary=True),
        _monitor("\\\\.\\DISPLAY2", 1000, 0, 2920, 1080),
    ]
    devices = [
        _device("\\\\.\\DISPLAY1", "Intel(R) UHD Graphics", primary=True),
        _device("\\\\.\\DISPLAY2", "MttVDD Virtual Display"),
    ]
    monkeypatch.setattr(vd.api, "get_display_monitors", lambda: monitors)
    monkeypatch.setattr(vd.api, "get_display_devices", lambda: devices)
    status = vd.probe_virtual_display(Settings(vdd_mode="prefer"))
    assert status["available"] is False
    assert "overlaps_other_display" in status["reason"]

    monkeypatch.setattr(vd.api, "get_display_monitors", lambda: [_monitor("\\\\.\\DISPLAY1", 0, 0, 1920, 1080, primary=True)])
    monkeypatch.setattr(vd.api, "get_display_devices", lambda: [_device("\\\\.\\DISPLAY1", "Intel(R) UHD Graphics", primary=True)])
    status = vd.probe_virtual_display(Settings(vdd_mode="prefer"))
    assert status["available"] is False
    assert status["reason"] == "no_virtual_display"


def test_vdd_journal_roundtrip_and_clear(tmp_path: Path) -> None:
    journal = vd.VddJournal(tmp_path / "vdd-journal.json")
    assert journal.load() == []
    journal.upsert({"share_id": "s1", "hwnd": 10, "saved": {"pid": 1}})
    journal.upsert({"share_id": "s2", "hwnd": 20, "saved": {"pid": 2}})
    assert [e["share_id"] for e in journal.load()] == ["s1", "s2"]
    journal.upsert({"share_id": "s1", "hwnd": 11, "saved": {"pid": 1}})
    entries = journal.load()
    assert len(entries) == 2
    assert next(e for e in entries if e["share_id"] == "s1")["hwnd"] == 11
    journal.remove("s1")
    assert [e["share_id"] for e in journal.load()] == ["s2"]
    journal.remove("s2")
    assert journal.load() == []
    assert not journal.path.exists()


def test_monitor_index_for_display_maps_by_device_and_validates_rect(monkeypatch) -> None:
    monitors = [
        _monitor("\\\\.\\DISPLAY1", 0, 0, 2560, 1600, primary=True),
        _monitor("\\\\.\\DISPLAY5", 2560, 0, 4480, 1080),
    ]
    monkeypatch.setattr(vd.api, "get_display_monitors", lambda: monitors)
    display = {"device": "\\\\.\\DISPLAY5", "rect": monitors[1]["rect"]}
    # 1-based EnumDisplayMonitors order (confirmed by Phase 0 WGC probe).
    assert vd.monitor_index_for_display(display) == 2
    assert vd.monitor_index_for_display({"device": "\\\\.\\DISPLAY1", "rect": monitors[0]["rect"]}) == 1
    with pytest.raises(ValueError):
        vd.monitor_index_for_display({"device": "\\\\.\\DISPLAY5", "rect": {"left": 0, "top": 0, "right": 1920, "bottom": 1080}})
    with pytest.raises(ValueError):
        vd.monitor_index_for_display({"device": "\\\\.\\DISPLAY9", "rect": {}})
    with pytest.raises(ValueError):
        vd.monitor_index_for_display(None)


def test_vdd_journal_multi_window_records(tmp_path: Path) -> None:
    journal = vd.VddJournal(tmp_path / "vdd-journal.json")
    journal.upsert(
        {
            "share_id": "s1",
            "phase": "placed",
            "windows": [
                {"hwnd": 10, "saved": {"pid": 1}, "phase": "placed"},
                {"hwnd": 20, "saved": {"pid": 2}, "phase": "placed"},
            ],
        }
    )
    entries = journal.load()
    assert len(entries) == 1
    records = vd.VddJournal.window_records(entries[0])
    assert [r["hwnd"] for r in records] == [10, 20]
    # Legacy single-window entries are still read as one record.
    legacy = {"share_id": "s0", "hwnd": 30, "saved": {"pid": 3}, "phase": "placed"}
    assert [r["hwnd"] for r in vd.VddJournal.window_records(legacy)] == [30]
    journal.remove("s1")
    assert journal.load() == []


def test_topology_matches_detects_changes(monkeypatch) -> None:
    current = [{"device": "\\\\.\\DISPLAY1", "rect": {"left": 0, "top": 0, "right": 1920, "bottom": 1080}, "primary": True, "dpi": 96}]
    monkeypatch.setattr(vd, "snapshot_topology", lambda settings=None: list(current))
    snapshot = [{"device": "\\\\.\\DISPLAY1", "rect": {"left": 0, "top": 0, "right": 1920, "bottom": 1080}, "primary": True, "dpi": 96}]
    assert vd.topology_matches(snapshot) is True
    current.append({"device": "\\\\.\\DISPLAY2", "rect": {"left": 1920, "top": 0, "right": 3840, "bottom": 1080}, "primary": False, "dpi": 96})
    assert vd.topology_matches(snapshot) is False
