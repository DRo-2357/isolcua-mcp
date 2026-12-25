"""Virtual-display (IddCx / MttVDD) detection and topology helpers.

This module is strictly read-only toward displays and drivers: it never installs a
driver, changes display topology, or changes the primary monitor.  It only inspects
the displays Windows currently reports and validates whether a safe, non-primary,
non-overlapping virtual monitor is available to host a shared window.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.runtime import desktop_api as api

VIRTUAL_DISPLAY_KEYWORDS = (
    "virtual display",
    "virtual-display",
    "virtualdisplay",
    "mttvdd",
    "mtt vdd",
    "iddsample",
    "indirect display",
    "sudovda",
    "parsec vdd",
    "lumaidd",
    "iddcx",
    "vdd",
)

VDD_JOURNAL_NAME = "vdd-journal.json"


def _rect_intersection_area(a: dict[str, int], b: dict[str, int]) -> int:
    left = max(int(a.get("left", 0)), int(b.get("left", 0)))
    top = max(int(a.get("top", 0)), int(b.get("top", 0)))
    right = min(int(a.get("right", 0)), int(b.get("right", 0)))
    bottom = min(int(a.get("bottom", 0)), int(b.get("bottom", 0)))
    if right <= left or bottom <= top:
        return 0
    return (right - left) * (bottom - top)


def _device_text(device: dict[str, Any]) -> str:
    return " ".join(
        str(device.get(key, ""))
        for key in ("device_string", "device_id", "device_key", "device_name")
    ).lower()


def _looks_virtual(device: dict[str, Any] | None, *, explicit_device: str = "") -> bool:
    device_name = str((device or {}).get("device_name", ""))
    if explicit_device and device_name.lower() == explicit_device.lower():
        return True
    text = _device_text(device or {})
    return any(keyword in text for keyword in VIRTUAL_DISPLAY_KEYWORDS)


def _monitor_view(
    monitor: dict[str, Any],
    *,
    device: dict[str, Any] | None,
    explicit_device: str,
    monitors: list[dict[str, Any]],
) -> dict[str, Any]:
    rect = dict(monitor.get("rect") or {})
    is_virtual = _looks_virtual(device, explicit_device=explicit_device) or (
        explicit_device and str(monitor.get("device", "")).lower() == explicit_device.lower()
    )
    overlapping = [
        other.get("device")
        for other in monitors
        if other.get("device") != monitor.get("device") and _rect_intersection_area(rect, other.get("rect") or {}) > 0
    ]
    reasons: list[str] = []
    if not is_virtual:
        reasons.append("not_virtual_display")
    if monitor.get("primary"):
        reasons.append("is_primary")
    if rect.get("width", 0) < 640 or rect.get("height", 0) < 480:
        reasons.append("too_small")
    if overlapping:
        reasons.append("overlaps_other_display")
    if device and device.get("mirroring"):
        reasons.append("mirroring_driver")
    return {
        "device": str(monitor.get("device", "")),
        "rect": rect,
        "work_rect": dict(monitor.get("work_rect") or {}),
        "primary": bool(monitor.get("primary")),
        "dpi": int(monitor.get("dpi", 96)),
        "is_virtual": bool(is_virtual),
        "device_string": str((device or {}).get("device_string", "")),
        "device_id": str((device or {}).get("device_id", "")),
        "safe": not reasons,
        "reasons": reasons,
        "overlaps": overlapping,
    }


def probe_virtual_display(settings: Settings | None = None) -> dict[str, Any]:
    """Return a read-only inventory of displays and the selected safe virtual display."""
    try:
        api.set_dpi_awareness()
    except Exception:
        pass
    explicit_device = str(getattr(settings, "vdd_display_device", "") or "")
    try:
        monitors = api.get_display_monitors()
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "selected": None,
            "candidates": [],
            "monitors": [],
            "reason": f"display_enumeration_failed: {exc}",
        }
    try:
        devices = api.get_display_devices()
    except Exception:
        devices = []
    device_by_name: dict[str, dict[str, Any]] = {}
    for device in devices:
        name = str(device.get("device_name", "")).lower()
        if name:
            device_by_name.setdefault(name, device)

    views: list[dict[str, Any]] = []
    for monitor in monitors:
        name = str(monitor.get("device", "")).lower()
        views.append(
            _monitor_view(
                monitor,
                device=device_by_name.get(name),
                explicit_device=explicit_device,
                monitors=monitors,
            )
        )

    virtual_views = [v for v in views if v["is_virtual"]]
    safe_views = [v for v in virtual_views if v["safe"]]
    if not virtual_views:
        reason = "no_virtual_display"
    elif not safe_views:
        reason = ",".join(sorted({r for v in virtual_views for r in v["reasons"]}))
    else:
        reason = ""
    selected: dict[str, Any] | None = None
    if safe_views:
        expected_w = int(getattr(settings, "vdd_display_width", 0) or 0)
        expected_h = int(getattr(settings, "vdd_display_height", 0) or 0)

        def _rank(view: dict[str, Any]) -> tuple[int, int, str]:
            rect = view["rect"]
            matches = 0 if (rect.get("width") == expected_w and rect.get("height") == expected_h) else 1
            return (matches, 0 if view["dpi"] == 96 else 1, view["device"])

        selected = sorted(safe_views, key=_rank)[0]
        rect = selected["rect"]
        selected["resolution_match"] = bool(
            expected_w and expected_h and rect.get("width") == expected_w and rect.get("height") == expected_h
        )
    return {
        "mode": str(getattr(settings, "vdd_mode", "off") or "off"),
        "available": selected is not None,
        "selected": selected,
        "candidates": virtual_views,
        "monitors": views,
        "reason": reason,
    }


def select_virtual_display(settings: Settings | None = None) -> dict[str, Any] | None:
    return probe_virtual_display(settings).get("selected")


def monitor_index_for_display(display: dict[str, Any] | None) -> int:
    """Map a probed display to the 1-based ``windows-capture`` monitor index.

    ``WindowsCapture(monitor_index=N)`` uses 1-based indexes in
    ``EnumDisplayMonitors`` order (confirmed in Phase 0: index 1 = first enumerated
    monitor).  Never assume a fixed order: look the device up by name and verify
    the selected rect matches the live monitor rect.
    """
    if not display or not display.get("device"):
        raise ValueError("display is missing a device name")
    device = str(display.get("device", "")).lower()
    monitors = api.get_display_monitors()
    for position, monitor in enumerate(monitors):
        if str(monitor.get("device", "")).lower() != device:
            continue
        live = monitor.get("rect") or {}
        expected = display.get("rect") or {}
        if expected and any(
            int(live.get(key, 0)) != int(expected.get(key, 0))
            for key in ("left", "top", "right", "bottom")
        ):
            raise ValueError(f"display rect changed for {device}: live={live} expected={expected}")
        return position + 1
    raise ValueError(f"display {device} was not found in EnumDisplayMonitors")


def snapshot_topology(settings: Settings | None = None) -> list[dict[str, Any]]:
    """Snapshot the current display topology for rollback verification."""
    try:
        api.set_dpi_awareness()
    except Exception:
        pass
    try:
        monitors = api.get_display_monitors()
    except Exception:
        return []
    return [
        {
            "device": str(m.get("device", "")),
            "rect": dict(m.get("rect") or {}),
            "primary": bool(m.get("primary")),
            "dpi": int(m.get("dpi", 96)),
        }
        for m in monitors
    ]


def topology_matches(snapshot: list[dict[str, Any]], *, settings: Settings | None = None) -> bool:
    current = snapshot_topology(settings)

    def _key(items: list[dict[str, Any]]) -> list[tuple[str, int, int, int, int, bool]]:
        out = []
        for item in items:
            rect = item.get("rect") or {}
            out.append(
                (
                    str(item.get("device", "")),
                    int(rect.get("left", 0)),
                    int(rect.get("top", 0)),
                    int(rect.get("right", 0)),
                    int(rect.get("bottom", 0)),
                    bool(item.get("primary")),
                )
            )
        return sorted(out)

    return _key(snapshot) == _key(current)


class VddJournal:
    """Crash-recovery journal for windows temporarily moved to a virtual display."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def load(self) -> list[dict[str, Any]]:
        with self._lock:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return []
            except Exception:
                return []
            return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def save(self, entries: list[dict[str, Any]]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    def upsert(self, entry: dict[str, Any]) -> None:
        with self._lock:
            entries = [e for e in self.load() if e.get("share_id") != entry.get("share_id")]
            entries.append(dict(entry))
            self.save(entries)

    def remove(self, share_id: str) -> None:
        with self._lock:
            entries = [e for e in self.load() if e.get("share_id") != share_id]
            if entries:
                self.save(entries)
            else:
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass

    @staticmethod
    def window_records(entry: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the per-window move records of one share entry.

        New entries store ``windows: [{hwnd, saved, ...}, ...]`` so a single
        full-display share can track several migrated windows; legacy single-window
        entries stored ``hwnd``/``saved`` directly and are upgraded on read.
        """
        windows = entry.get("windows")
        if isinstance(windows, list) and windows:
            return [dict(item) for item in windows if isinstance(item, dict)]
        if entry.get("hwnd") and entry.get("saved"):
            return [
                {
                    "hwnd": entry.get("hwnd"),
                    "pid": entry.get("pid"),
                    "class_name": entry.get("class_name"),
                    "saved": entry.get("saved"),
                    "phase": entry.get("phase", "placed"),
                    "placed_rect": entry.get("placed_rect"),
                    "restore_failure": entry.get("restore_failure") or entry.get("reconcile_failure"),
                }
            ]
        return []

    def clear(self) -> None:
        with self._lock:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass


def journal_path(settings: Settings) -> Path:
    return settings.runtime_path / VDD_JOURNAL_NAME
