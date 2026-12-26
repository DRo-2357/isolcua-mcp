"""Integration test for the real non-admin VDD display-topology attach/detach lifecycle."""

from __future__ import annotations

from pathlib import Path

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.display_lifecycle import VddTopologyController
from windows_mcp_isolated.controller.virtual_display import monitor_index_for_display, probe_virtual_display
from windows_mcp_isolated.runtime import desktop_api as api


def _physical(monitors: list[dict], settings: Settings) -> list[tuple]:
    virtual_devices: set[str] = set()
    try:
        probe = probe_virtual_display(settings)
        for view in probe.get("monitors") or []:
            if view.get("is_virtual"):
                virtual_devices.add(str(view.get("device", "")).lower())
    except Exception:
        pass
    out = []
    for m in monitors:
        device = str(m.get("device", "")).lower()
        # The VDD display index can change when the PnP device is re-enabled; never hardcode DISPLAY5.
        if device in virtual_devices or "vdd" in str(m.get("device_name", "")).lower():
            continue
        rect = m.get("rect") or {}
        out.append((device, rect.get("width"), rect.get("height"), bool(m.get("primary"))))
    return sorted(out)


def test_real_vdd_detach_and_attach_restores_layout(tmp_path: Path) -> None:
    settings = Settings(vdd_mode="prefer", vdd_lifecycle="monitor", monitor=True, runtime_dir=tmp_path)
    controller = VddTopologyController(settings)
    initial = controller.status()
    if not initial.get("supported"):
        pytest.skip("MttVDD virtual display target is not installed")
    was_attached = bool(initial["attached"])
    original_rect = dict(initial.get("rect") or {})
    api.set_dpi_awareness()
    physical_before = _physical(api.get_display_monitors(), settings)
    try:
        if was_attached:
            det = controller.detach()
            assert det["ok"] is True, det
            assert det["attached"] is False
            assert len(api.get_display_monitors()) == len(physical_before)
            assert _physical(api.get_display_monitors(), settings) == physical_before
            probe = probe_virtual_display(settings)
            assert probe["available"] is False
            att = controller.attach()
            assert att["ok"] is True, att
            assert att["attached"] is True
            assert _physical(api.get_display_monitors(), settings) == physical_before
            probe2 = probe_virtual_display(settings)
            assert probe2["available"] is True
            selected = probe2["selected"]
            rect = selected["rect"]
            if original_rect:
                for key in ("left", "top", "width", "height"):
                    assert int(rect[key]) == int(original_rect[key]), (original_rect, rect)
            # WGC can still capture the re-attached display at the validated size.
            pytest.importorskip("windows_capture")
            from windows_mcp_isolated.runtime.wgc_capture import WgcMonitorSession

            index = monitor_index_for_display(selected)
            session = WgcMonitorSession(index, minimum_update_interval_ms=200, cursor_capture=False, draw_border=False)
            try:
                session.wait_for_frame(1.5)
                frame = session.latest_frame(max_age_s=None)
                assert frame is not None
                assert (frame.width, frame.height) == (rect["width"], rect["height"])
            finally:
                session.close()
        else:
            att = controller.attach()
            assert att["ok"] is True, att
            assert att["attached"] is True
            assert _physical(api.get_display_monitors(), settings) == physical_before
            det = controller.detach()
            assert det["ok"] is True, det
            assert det["attached"] is False
    finally:
        current = controller.status()
        if was_attached and not current.get("attached"):
            controller.attach(force=True)
        elif not was_attached and current.get("attached"):
            controller.detach(force=True)
