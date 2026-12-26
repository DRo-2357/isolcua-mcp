"""Virtual-display (MttVDD) lifecycle: mount only while needed, restore physical topology.

``WMIS_VDD_LIFECYCLE``:
* ``monitor`` (default): the virtual display is attached only while the IsolCUA monitor
  process is running and detached when it exits / the service stops / on crash recovery,
  so the mouse cannot wander onto a dormant virtual monitor.
* ``always``: legacy behaviour; the project never changes the display topology.
* ``visible``: optional enhancement; attached only while the monitor window is visible.

Detach/attach use ``QueryDisplayConfig`` + ``SetDisplayConfig`` (non-admin on Windows 11)
and only ever manage the virtual-display target; physical monitor layout/resolution and
the primary monitor are preserved and verified, and any failed apply is rolled back.

VDD PnP device gate (``WMIS_VDD_DEVICE_GATE``, default ``auto``): the MttVDD driver always
enumerates at least one monitor while its PnP device is enabled, so ``Win+P`` could bring
the detached virtual display back.  In managed lifecycle modes the gate disables the
whitelisted ``Virtual Display Driver`` PnP device while Route 3 is idle and enables it
again before attaching the topology (restore windows -> detach topology -> disable device).

Elevation policy: the MCP server and monitor process always run as the normal user and
never self-elevate, never prompt UAC at runtime, and never modify the driver/Test Signing/
Secure Boot.  The only privileged component is the restricted local helper installed once
by the user from an elevated PowerShell (``scripts/install-vdd-device-helper.ps1``); it can
only enable/disable the single whitelisted VDD PnP instance.  The signed MttVDD driver is
never installed/uninstalled.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Protocol

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.vdd_device import VddDeviceGate
from windows_mcp_isolated.controller.virtual_display import VddJournal, journal_path, probe_virtual_display, snapshot_topology
from windows_mcp_isolated.runtime import desktop_api as api

logger = logging.getLogger("wmis.lifecycle")

QDC_ALL_PATHS = 0x1
QDC_ONLY_ACTIVE_PATHS = 0x2
SDC_USE_SUPPLIED_DISPLAY_CONFIG = 0x20
SDC_APPLY = 0x80
SDC_ALLOW_CHANGES = 0x400
DISPLAYCONFIG_PATH_ACTIVE = 0x1
INVALID_IDX = 0xFFFFFFFF
DISPLAYCONFIG_PATH_MODE_IDX_INVALID = INVALID_IDX

VDD_TOPOLOGY_NAME = "vdd-topology.json"
_SUPPORTED_LIFECYCLES = {"monitor", "always", "visible"}
_VDD_KEYWORDS = ("virtual display", "virtual-display", "mttvdd", "mtt vdd", "mtt1337", "vdd", "iddsample", "indirect display")

user32 = ctypes.WinDLL("user32", use_last_error=True)


# ---------------------------------------------------------------------------
# Win32 DISPLAYCONFIG structures (x64-compatible; verified sizes in Phase 0)
# ---------------------------------------------------------------------------
class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class DISPLAYCONFIG_PATH_SOURCE_INFO(ctypes.Structure):
    _fields_ = [
        ("adapterId", LUID),
        ("id", ctypes.c_uint32),
        ("modeInfoIdx", ctypes.c_uint32),
        ("statusFlags", ctypes.c_uint32),
    ]


class DISPLAYCONFIG_RATIONAL(ctypes.Structure):
    _fields_ = [("Numerator", ctypes.c_uint32), ("Denominator", ctypes.c_uint32)]


class DISPLAYCONFIG_PATH_TARGET_INFO(ctypes.Structure):
    _fields_ = [
        ("adapterId", LUID),
        ("id", ctypes.c_uint32),
        ("modeInfoIdx", ctypes.c_uint32),
        ("outputTechnology", ctypes.c_uint32),
        ("rotation", ctypes.c_uint32),
        ("scaling", ctypes.c_uint32),
        ("refreshRate", DISPLAYCONFIG_RATIONAL),
        ("scanLineOrdering", ctypes.c_uint32),
        ("targetAvailable", wintypes.BOOL),
        ("statusFlags", ctypes.c_uint32),
    ]


class DISPLAYCONFIG_PATH_INFO(ctypes.Structure):
    _fields_ = [
        ("sourceInfo", DISPLAYCONFIG_PATH_SOURCE_INFO),
        ("targetInfo", DISPLAYCONFIG_PATH_TARGET_INFO),
        ("flags", ctypes.c_uint32),
    ]


class DISPLAYCONFIG_2DREGION(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_uint32), ("cy", ctypes.c_uint32)]


class DISPLAYCONFIG_VIDEO_SIGNAL_INFO(ctypes.Structure):
    class _Additional(ctypes.Union):
        class _Bits(ctypes.Structure):
            _fields_ = [
                ("videoStandard", ctypes.c_uint32, 16),
                ("vSyncFreqDivider", ctypes.c_uint32, 6),
                ("reserved", ctypes.c_uint32, 10),
            ]

        _fields_ = [("bits", _Bits), ("raw", ctypes.c_uint32)]

    _fields_ = [
        ("pixelRate", ctypes.c_uint64),
        ("hSyncFreq", DISPLAYCONFIG_RATIONAL),
        ("vSyncFreq", DISPLAYCONFIG_RATIONAL),
        ("activeSize", DISPLAYCONFIG_2DREGION),
        ("totalSize", DISPLAYCONFIG_2DREGION),
        ("additional", _Additional),
        ("scanLineOrdering", ctypes.c_uint32),
    ]


class DISPLAYCONFIG_TARGET_MODE(ctypes.Structure):
    _fields_ = [("videoSignalInfo", DISPLAYCONFIG_VIDEO_SIGNAL_INFO)]


class POINTL(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class DISPLAYCONFIG_SOURCE_MODE(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("pixelFormat", ctypes.c_uint32),
        ("position", POINTL),
    ]


class RECTL(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class DISPLAYCONFIG_DESKTOP_IMAGE_INFO(ctypes.Structure):
    _fields_ = [
        ("pathSourceSize", DISPLAYCONFIG_2DREGION),
        ("desktopImageRegion", RECTL),
        ("desktopImageClip", RECTL),
    ]


class DISPLAYCONFIG_MODE_INFO_UNION(ctypes.Union):
    _fields_ = [
        ("targetMode", DISPLAYCONFIG_TARGET_MODE),
        ("sourceMode", DISPLAYCONFIG_SOURCE_MODE),
        ("desktopImageInfo", DISPLAYCONFIG_DESKTOP_IMAGE_INFO),
    ]


class DISPLAYCONFIG_MODE_INFO(ctypes.Structure):
    _fields_ = [
        ("infoType", ctypes.c_uint32),
        ("id", ctypes.c_uint32),
        ("adapterId", LUID),
        ("_u", DISPLAYCONFIG_MODE_INFO_UNION),
    ]


class DISPLAYCONFIG_DEVICE_INFO_HEADER(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("adapterId", LUID),
        ("id", ctypes.c_uint32),
    ]


class DISPLAYCONFIG_SOURCE_DEVICE_NAME(ctypes.Structure):
    _fields_ = [("header", DISPLAYCONFIG_DEVICE_INFO_HEADER), ("viewGdiDeviceName", wintypes.WCHAR * 32)]


class DISPLAYCONFIG_TARGET_DEVICE_NAME(ctypes.Structure):
    _fields_ = [
        ("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
        ("flags", ctypes.c_uint32),
        ("outputTechnology", ctypes.c_uint32),
        ("edidManufactureId", ctypes.c_uint16),
        ("edidProductCodeId", ctypes.c_uint16),
        ("connectorInstance", ctypes.c_uint32),
        ("monitorFriendlyDeviceName", wintypes.WCHAR * 64),
        ("monitorDevicePath", wintypes.WCHAR * 128),
    ]


class DISPLAYCONFIG_TARGET_PREFERRED_MODE(ctypes.Structure):
    _fields_ = [
        ("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("targetMode", DISPLAYCONFIG_TARGET_MODE),
    ]


DCT_GET_SOURCE_NAME = 1
DCT_GET_TARGET_NAME = 2
DCT_GET_TARGET_PREFERRED_MODE = 3


def _luid_pair(luid: LUID) -> list[int]:
    return [int(luid.HighPart), int(luid.LowPart)]


def _luid_from_pair(pair: Any) -> LUID:
    hi, lo = (int(pair[0]), int(pair[1])) if pair else (0, 0)
    return LUID(HighPart=hi, LowPart=lo)


def _path_to_dict(path: DISPLAYCONFIG_PATH_INFO) -> dict[str, Any]:
    s = path.sourceInfo
    t = path.targetInfo
    return {
        "source": {
            "adapter": _luid_pair(s.adapterId),
            "id": int(s.id),
            "mode_info_idx": int(s.modeInfoIdx),
            "status_flags": int(s.statusFlags),
        },
        "target": {
            "adapter": _luid_pair(t.adapterId),
            "id": int(t.id),
            "mode_info_idx": int(t.modeInfoIdx),
            "output_technology": int(t.outputTechnology),
            "rotation": int(t.rotation),
            "scaling": int(t.scaling),
            "refresh_num": int(t.refreshRate.Numerator),
            "refresh_den": int(t.refreshRate.Denominator),
            "scan_line_ordering": int(t.scanLineOrdering),
            "target_available": bool(t.targetAvailable),
            "status_flags": int(t.statusFlags),
        },
        "flags": int(path.flags),
    }


def _path_from_dict(d: dict[str, Any]) -> DISPLAYCONFIG_PATH_INFO:
    s = d.get("source") or {}
    t = d.get("target") or {}
    path = DISPLAYCONFIG_PATH_INFO()
    path.sourceInfo.adapterId = _luid_from_pair(s.get("adapter"))
    path.sourceInfo.id = int(s.get("id", 0))
    path.sourceInfo.modeInfoIdx = int(s.get("mode_info_idx", INVALID_IDX))
    path.sourceInfo.statusFlags = int(s.get("status_flags", 0))
    path.targetInfo.adapterId = _luid_from_pair(t.get("adapter"))
    path.targetInfo.id = int(t.get("id", 0))
    path.targetInfo.modeInfoIdx = int(t.get("mode_info_idx", INVALID_IDX))
    path.targetInfo.outputTechnology = int(t.get("output_technology", 0))
    path.targetInfo.rotation = int(t.get("rotation", 0))
    path.targetInfo.scaling = int(t.get("scaling", 0))
    path.targetInfo.refreshRate.Numerator = int(t.get("refresh_num", 0))
    path.targetInfo.refreshRate.Denominator = int(t.get("refresh_den", 0))
    path.targetInfo.scanLineOrdering = int(t.get("scan_line_ordering", 0))
    path.targetInfo.targetAvailable = bool(t.get("target_available", True))
    path.targetInfo.statusFlags = int(t.get("status_flags", 0))
    path.flags = int(d.get("flags", 0))
    return path


def _mode_to_dict(mode: DISPLAYCONFIG_MODE_INFO) -> dict[str, Any]:
    out: dict[str, Any] = {
        "info_type": int(mode.infoType),
        "id": int(mode.id),
        "adapter": _luid_pair(mode.adapterId),
    }
    if int(mode.infoType) == 1:  # DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE
        sm = mode._u.sourceMode
        out.update(
            {
                "width": int(sm.width),
                "height": int(sm.height),
                "pixel_format": int(sm.pixelFormat),
                "x": int(sm.position.x),
                "y": int(sm.position.y),
            }
        )
    elif int(mode.infoType) == 2:  # DISPLAYCONFIG_MODE_INFO_TYPE_TARGET
        sig = mode._u.targetMode.videoSignalInfo
        out.update(
            {
                "pixel_rate": int(sig.pixelRate),
                "h_sync_num": int(sig.hSyncFreq.Numerator),
                "h_sync_den": int(sig.hSyncFreq.Denominator),
                "v_sync_num": int(sig.vSyncFreq.Numerator),
                "v_sync_den": int(sig.vSyncFreq.Denominator),
                "active_cx": int(sig.activeSize.cx),
                "active_cy": int(sig.activeSize.cy),
                "total_cx": int(sig.totalSize.cx),
                "total_cy": int(sig.totalSize.cy),
                "video_standard": int(sig.additional.bits.videoStandard),
                "v_sync_freq_divider": int(sig.additional.bits.vSyncFreqDivider),
                "reserved": int(sig.additional.bits.reserved),
                "scan_line_ordering": int(sig.scanLineOrdering),
            }
        )
    elif int(mode.infoType) == 0:  # DISPLAYCONFIG_MODE_INFO_TYPE_DESKTOP_IMAGE
        di = mode._u.desktopImageInfo
        out.update(
            {
                "path_source_cx": int(di.pathSourceSize.cx),
                "path_source_cy": int(di.pathSourceSize.cy),
                "desktop_region": [int(di.desktopImageRegion.left), int(di.desktopImageRegion.top), int(di.desktopImageRegion.right), int(di.desktopImageRegion.bottom)],
                "desktop_clip": [int(di.desktopImageClip.left), int(di.desktopImageClip.top), int(di.desktopImageClip.right), int(di.desktopImageClip.bottom)],
            }
        )
    return out


def _mode_from_dict(d: dict[str, Any]) -> DISPLAYCONFIG_MODE_INFO:
    mode = DISPLAYCONFIG_MODE_INFO()
    mode.infoType = int(d.get("info_type", 0))
    mode.id = int(d.get("id", 0))
    mode.adapterId = _luid_from_pair(d.get("adapter"))
    if int(mode.infoType) == 1:
        sm = mode._u.sourceMode
        sm.width = int(d.get("width", 0))
        sm.height = int(d.get("height", 0))
        sm.pixelFormat = int(d.get("pixel_format", 3))
        sm.position.x = int(d.get("x", 0))
        sm.position.y = int(d.get("y", 0))
    elif int(mode.infoType) == 2:
        sig = mode._u.targetMode.videoSignalInfo
        sig.pixelRate = int(d.get("pixel_rate", 0))
        sig.hSyncFreq.Numerator = int(d.get("h_sync_num", 0))
        sig.hSyncFreq.Denominator = int(d.get("h_sync_den", 0))
        sig.vSyncFreq.Numerator = int(d.get("v_sync_num", 0))
        sig.vSyncFreq.Denominator = int(d.get("v_sync_den", 0))
        sig.activeSize.cx = int(d.get("active_cx", 0))
        sig.activeSize.cy = int(d.get("active_cy", 0))
        sig.totalSize.cx = int(d.get("total_cx", 0))
        sig.totalSize.cy = int(d.get("total_cy", 0))
        sig.additional.bits.videoStandard = int(d.get("video_standard", 0)) & 0xFFFF
        sig.additional.bits.vSyncFreqDivider = int(d.get("v_sync_freq_divider", 0)) & 0x3F
        sig.additional.bits.reserved = int(d.get("reserved", 0)) & 0x3FF
        sig.scanLineOrdering = int(d.get("scan_line_ordering", 0))
    else:
        di = mode._u.desktopImageInfo
        di.pathSourceSize.cx = int(d.get("path_source_cx", 0))
        di.pathSourceSize.cy = int(d.get("path_source_cy", 0))
        reg = d.get("desktop_region") or [0, 0, 0, 0]
        clip = d.get("desktop_clip") or [0, 0, 0, 0]
        di.desktopImageRegion.left, di.desktopImageRegion.top, di.desktopImageRegion.right, di.desktopImageRegion.bottom = (int(v) for v in reg)
        di.desktopImageClip.left, di.desktopImageClip.top, di.desktopImageClip.right, di.desktopImageClip.bottom = (int(v) for v in clip)
    return mode


class TopologyBackend(Protocol):
    def query(self, flags: int) -> dict[str, list[dict[str, Any]]]: ...

    def set_config(self, paths: list[dict[str, Any]], modes: list[dict[str, Any]], flags: int) -> int: ...

    def source_name(self, path: dict[str, Any]) -> str: ...

    def target_info(self, path: dict[str, Any]) -> dict[str, Any]: ...

    def preferred_mode(self, path: dict[str, Any]) -> dict[str, Any] | None: ...


class WinDisplayConfigBackend:
    """ctypes wrapper around QueryDisplayConfig / SetDisplayConfig."""

    def query(self, flags: int) -> dict[str, list[dict[str, Any]]]:
        npaths = ctypes.c_uint32(0)
        nmodes = ctypes.c_uint32(0)
        err = user32.GetDisplayConfigBufferSizes(flags, ctypes.byref(npaths), ctypes.byref(nmodes))
        if err != 0:
            raise OSError(f"GetDisplayConfigBufferSizes err={err}")
        count_p = max(1, int(npaths.value))
        count_m = max(1, int(nmodes.value))
        paths = (DISPLAYCONFIG_PATH_INFO * count_p)()
        modes = (DISPLAYCONFIG_MODE_INFO * count_m)()
        np = ctypes.c_uint32(count_p)
        nm = ctypes.c_uint32(count_m)
        err = user32.QueryDisplayConfig(flags, ctypes.byref(np), paths, ctypes.byref(nm), modes, None)
        if err != 0:
            raise OSError(f"QueryDisplayConfig err={err}")
        return {
            "paths": [_path_to_dict(paths[i]) for i in range(int(np.value))],
            "modes": [_mode_to_dict(modes[i]) for i in range(int(nm.value))],
        }

    def set_config(self, paths: list[dict[str, Any]], modes: list[dict[str, Any]], flags: int) -> int:
        pa = (DISPLAYCONFIG_PATH_INFO * len(paths))(*[_path_from_dict(p) for p in paths]) if paths else None
        ma = (DISPLAYCONFIG_MODE_INFO * len(modes))(*[_mode_from_dict(m) for m in modes]) if modes else None
        try:
            return int(user32.SetDisplayConfig(len(paths), pa, len(modes), ma, flags))
        except Exception:  # noqa: BLE001
            return -1

    def source_name(self, path: dict[str, Any]) -> str:
        info = DISPLAYCONFIG_SOURCE_DEVICE_NAME()
        info.header.type = DCT_GET_SOURCE_NAME
        info.header.size = ctypes.sizeof(info)
        info.header.adapterId = _luid_from_pair((path.get("source") or {}).get("adapter"))
        info.header.id = int((path.get("source") or {}).get("id", 0))
        if user32.DisplayConfigGetDeviceInfo(ctypes.byref(info)) != 0:
            return ""
        return str(info.viewGdiDeviceName)

    def target_info(self, path: dict[str, Any]) -> dict[str, Any]:
        info = DISPLAYCONFIG_TARGET_DEVICE_NAME()
        info.header.type = DCT_GET_TARGET_NAME
        info.header.size = ctypes.sizeof(info)
        info.header.adapterId = _luid_from_pair((path.get("target") or {}).get("adapter"))
        info.header.id = int((path.get("target") or {}).get("id", 0))
        if user32.DisplayConfigGetDeviceInfo(ctypes.byref(info)) != 0:
            return {"friendly": "", "path": "", "output_technology": int((path.get("target") or {}).get("output_technology", 0))}
        return {
            "friendly": str(info.monitorFriendlyDeviceName),
            "path": str(info.monitorDevicePath),
            "output_technology": int(info.outputTechnology),
        }

    def preferred_mode(self, path: dict[str, Any]) -> dict[str, Any] | None:
        info = DISPLAYCONFIG_TARGET_PREFERRED_MODE()
        info.header.type = DCT_GET_TARGET_PREFERRED_MODE
        info.header.size = ctypes.sizeof(info)
        info.header.adapterId = _luid_from_pair((path.get("target") or {}).get("adapter"))
        info.header.id = int((path.get("target") or {}).get("id", 0))
        if user32.DisplayConfigGetDeviceInfo(ctypes.byref(info)) != 0:
            return None
        tmp = DISPLAYCONFIG_MODE_INFO()
        tmp.infoType = 2
        tmp.id = int((path.get("target") or {}).get("id", 0))
        tmp.adapterId = _luid_from_pair((path.get("target") or {}).get("adapter"))
        tmp._u.targetMode = info.targetMode
        mode = _mode_to_dict(tmp)
        mode["width"] = int(info.width)
        mode["height"] = int(info.height)
        return mode


def _is_vdd_info(info: dict[str, Any]) -> bool:
    text = f"{info.get('friendly', '')} {info.get('path', '')}".lower()
    return any(keyword in text for keyword in _VDD_KEYWORDS)


def _path_is_active(path: dict[str, Any]) -> bool:
    return bool(int(path.get("flags", 0)) & DISPLAYCONFIG_PATH_ACTIVE)


def _compact_config(
    paths: list[dict[str, Any]],
    modes: list[dict[str, Any]],
    keep_indices: list[int] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Keep selected paths and remap their source/target mode indices into a compact array."""
    if keep_indices is None:
        keep_indices = list(range(len(paths)))
    used: dict[int, int] = {}
    new_modes: list[dict[str, Any]] = []

    def remap(idx: int) -> int:
        idx = int(idx)
        if idx == INVALID_IDX or idx < 0 or idx >= len(modes):
            return INVALID_IDX
        if idx not in used:
            used[idx] = len(new_modes)
            new_modes.append(json.loads(json.dumps(modes[idx])))
        return used[idx]

    new_paths: list[dict[str, Any]] = []
    for i in keep_indices:
        p = json.loads(json.dumps(paths[i]))
        p["source"]["mode_info_idx"] = remap(p["source"].get("mode_info_idx", INVALID_IDX))
        p["target"]["mode_info_idx"] = remap(p["target"].get("mode_info_idx", INVALID_IDX))
        new_paths.append(p)
    return {"paths": new_paths, "modes": new_modes}


def _merge_config(physical: dict[str, list[dict[str, Any]]], extra: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    base_modes = [json.loads(json.dumps(m)) for m in physical.get("modes") or []]
    offset = len(base_modes)
    merged_modes = base_modes + [json.loads(json.dumps(m)) for m in extra.get("modes") or []]
    merged_paths = [json.loads(json.dumps(p)) for p in physical.get("paths") or []]
    for p in extra.get("paths") or []:
        item = json.loads(json.dumps(p))
        s_idx = int(item["source"].get("mode_info_idx", INVALID_IDX))
        t_idx = int(item["target"].get("mode_info_idx", INVALID_IDX))
        item["source"]["mode_info_idx"] = s_idx + offset if s_idx != INVALID_IDX else INVALID_IDX
        item["target"]["mode_info_idx"] = t_idx + offset if t_idx != INVALID_IDX else INVALID_IDX
        item["flags"] = int(item.get("flags", 0)) | DISPLAYCONFIG_PATH_ACTIVE
        merged_paths.append(item)
    return {"paths": merged_paths, "modes": merged_modes}


def _monitor_key(monitor: dict[str, Any]) -> tuple[Any, ...]:
    rect = monitor.get("rect") or {}
    return (
        str(monitor.get("device", "")).lower(),
        int(rect.get("left", 0)),
        int(rect.get("top", 0)),
        int(rect.get("right", 0)),
        int(rect.get("bottom", 0)),
        bool(monitor.get("primary", False)),
    )


def _physical_preserved(before: list[dict[str, Any]], after: list[dict[str, Any]], vdd_devices: set[str] | None = None) -> bool:
    after_map = {_monitor_key(m)[0]: _monitor_key(m) for m in after}
    skip = {d.lower() for d in (vdd_devices or set())}
    for monitor in before:
        key = _monitor_key(monitor)
        if key[0] in skip:
            continue
        if after_map.get(key[0]) != key:
            return False
    return True


class VddTopologyController:
    """Lifecycle state machine for the MttVDD virtual-display target."""

    def __init__(
        self,
        settings: Settings,
        *,
        backend: TopologyBackend | None = None,
        probe_fn: Any = None,
        topology_fn: Any = None,
        device_gate: Any = None,
    ) -> None:
        self.settings = settings
        self.backend: TopologyBackend = backend or WinDisplayConfigBackend()
        self._probe_fn = probe_fn or probe_virtual_display
        self._topology_fn = topology_fn or snapshot_topology
        mode = str(getattr(settings, "vdd_lifecycle", "monitor") or "monitor").strip().lower()
        if mode not in _SUPPORTED_LIFECYCLES:
            logger.warning("Invalid WMIS_VDD_LIFECYCLE=%r, using monitor", mode)
            mode = "monitor"
        self.lifecycle_mode = mode
        self._op_lock = threading.RLock()
        self._state_path = settings.runtime_path / VDD_TOPOLOGY_NAME
        self._last_error = ""
        # VDD PnP device gate (restricted helper); injectable for tests.
        self.device_gate = device_gate if device_gate is not None else VddDeviceGate(settings)

    # ------------------------------------------------------------------ helpers
    @property
    def managed(self) -> bool:
        return (
            str(getattr(self.settings, "vdd_mode", "off") or "off").lower() != "off"
            and bool(getattr(self.settings, "monitor", True))
            and self.lifecycle_mode in {"monitor", "visible"}
        )

    def _load_file(self) -> dict[str, Any]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception:
            return {}

    def _save_file(self, data: dict[str, Any]) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            data = {**data, "updated_at": time.time()}
            tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not write %s: %s", self._state_path, exc)

    def _target_info(self, path: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.backend.target_info(path)
        except Exception:
            return {"friendly": "", "path": "", "output_technology": 0}

    def _vdd_paths(self, paths: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for path in paths:
            if _is_vdd_info(self._target_info(path)):
                out.append(path)
        return out

    def _query_safe(self, flags: int) -> dict[str, list[dict[str, Any]]]:
        try:
            return self.backend.query(flags)
        except Exception:
            return {"paths": [], "modes": []}

    def _live_monitors(self) -> list[dict[str, Any]]:
        try:
            return self._topology_fn(self.settings)
        except TypeError:
            try:
                return self._topology_fn()
            except Exception:
                return []
        except Exception:
            return []

    def _devices_rect(self, configured_vdd: dict[str, Any] | None = None) -> tuple[str, dict[str, int]]:
        configured_vdd = configured_vdd or {}
        device = str(configured_vdd.get("device") or "")
        rect = dict(configured_vdd.get("rect") or {})
        if device:
            for monitor in self._live_monitors():
                if str(monitor.get("device", "")).lower() == device.lower():
                    return device, dict(monitor.get("rect") or rect)
        return device, rect

    def _saved_vdd_config(self, file_data: dict[str, Any], all_paths: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]] | None:
        saved = file_data.get("vdd_config")
        if not isinstance(saved, dict) or not saved.get("paths") or not saved.get("modes"):
            return None
        saved_paths = [p for p in saved.get("paths") or [] if isinstance(p, dict)]
        saved_modes = [m for m in saved.get("modes") or [] if isinstance(m, dict)]
        if not saved_paths or not saved_modes:
            return None
        candidate = saved_paths[0]
        s_adapt = (candidate.get("source") or {}).get("adapter")
        t_adapt = (candidate.get("target") or {}).get("adapter")
        t_id = (candidate.get("target") or {}).get("id")
        for path in all_paths:
            if not _is_vdd_info(self._target_info(path)):
                continue
            if (path.get("source") or {}).get("adapter") == s_adapt and (path.get("target") or {}).get("adapter") == t_adapt and int((path.get("target") or {}).get("id", -1)) == int(t_id if t_id is not None else -2):
                # Saved path/mode config is still valid for this adapter/target.
                return _compact_config(saved_paths, saved_modes, [0])
        return None

    def _dynamic_vdd_config(
        self,
        file_data: dict[str, Any],
        all_paths: list[dict[str, Any]],
        active_paths: list[dict[str, Any]],
    ) -> dict[str, list[dict[str, Any]]] | None:
        candidates = self._vdd_paths(all_paths)
        if not candidates:
            return None
        # Prefer the saved target/device if present; otherwise the first available VDD path.
        saved = file_data.get("target") or {}
        chosen = None
        for path in candidates:
            info = self._target_info(path)
            t = path.get("target") or {}
            if saved and saved.get("adapter") == t.get("adapter") and int(saved.get("id", -1)) == int(t.get("id", -2)):
                chosen = path
                break
            if str(file_data.get("device") or "").lower() == self.backend.source_name(path).lower() and str(file_data.get("device") or ""):
                chosen = path
                break
        if chosen is None:
            chosen = next((p for p in candidates if _path_is_active(p)), None) or candidates[0]
        preferred = self.backend.preferred_mode(chosen)
        if not preferred:
            return None
        width = int(preferred.get("width") or preferred.get("active_cx") or self.settings.vdd_display_width or 1920)
        height = int(preferred.get("height") or preferred.get("active_cy") or self.settings.vdd_display_height or 1080)
        rect = self._devices_rect(file_data)[1]
        if not rect or int(rect.get("width", 0)) != width or int(rect.get("height", 0)) != height:
            monitors = self._live_monitors()
            right = max((int((m.get("rect") or {}).get("right", 0)) for m in monitors), default=0)
            top = min((int((m.get("rect") or {}).get("top", 0)) for m in monitors), default=0)
            rect = {"left": right, "top": top, "right": right + width, "bottom": top + height, "width": width, "height": height}
        pos_x, pos_y = int(rect.get("left", 0)), int(rect.get("top", 0))
        source_mode = {
            "info_type": 1,
            "id": 0,
            "adapter": (chosen.get("source") or {}).get("adapter"),
            "width": width,
            "height": height,
            "pixel_format": 4,  # DISPLAYCONFIG_PIXELFORMAT_32BPP
            "x": pos_x,
            "y": pos_y,
        }
        target_mode = dict(preferred)
        target_mode["info_type"] = 2
        target_mode["id"] = int((chosen.get("target") or {}).get("id", 0))
        target_mode["adapter"] = (chosen.get("target") or {}).get("adapter")
        if not int(target_mode.get("scan_line_ordering") or 0):
            target_mode["scan_line_ordering"] = 1  # PROGRESSIVE
        path = json.loads(json.dumps(chosen))
        path["source"]["mode_info_idx"] = 0
        path["source"]["status_flags"] = int(path["source"].get("status_flags") or 0) | 1  # DISPLAYCONFIG_SOURCE_IN_USE
        path["target"]["mode_info_idx"] = 1
        path["target"]["target_available"] = True
        path["target"]["status_flags"] = int(path["target"].get("status_flags") or 0) | 1  # DISPLAYCONFIG_TARGET_IN_USE
        if not int(path["target"].get("rotation") or 0):
            path["target"]["rotation"] = 1  # DISPLAYCONFIG_ROTATION_IDENTITY
        if int(path["target"].get("scaling") or 0) not in {1, 2, 3, 4, 5}:
            path["target"]["scaling"] = 1  # DISPLAYCONFIG_SCALING_IDENTITY
        v_num = int(preferred.get("v_sync_num") or 60)
        v_den = int(preferred.get("v_sync_den") or 1)
        if not int(path["target"].get("refresh_num") or 0) or not int(path["target"].get("refresh_den") or 0):
            path["target"]["refresh_num"] = v_num
            path["target"]["refresh_den"] = v_den
        if not int(path["target"].get("scan_line_ordering") or 0):
            path["target"]["scan_line_ordering"] = 1
        path["flags"] = int(path.get("flags", 0)) | DISPLAYCONFIG_PATH_ACTIVE
        return {"paths": [path], "modes": [source_mode, target_mode]}

    def _vdd_device_names(self, paths: list[dict[str, Any]]) -> set[str]:
        names: set[str] = set()
        for path in paths:
            try:
                name = self.backend.source_name(path)
                if name:
                    names.add(name)
            except Exception:
                continue
        return names

    def _journal_restore_failures(self) -> list[str]:
        """Sessions in the crash-recovery journal that still have unresolved restore failures."""
        try:
            entries = VddJournal(journal_path(self.settings)).load()
        except Exception:
            return []
        failed: list[str] = []
        for entry in entries:
            session_id = str(entry.get("session_id") or entry.get("share_id") or "?")
            bad = bool(entry.get("reconcile_failure")) or str(entry.get("phase") or "") == "restore_failed"
            if not bad:
                for record in VddJournal.window_records(entry):
                    if (
                        record.get("reconcile_failure")
                        or record.get("restore_failure")
                        or str(record.get("phase") or "") == "restore_failed"
                    ):
                        bad = True
                        break
            if bad:
                failed.append(session_id)
        return failed

    def _device_gate_status(self) -> dict[str, Any]:
        try:
            return self.device_gate.status()
        except Exception as exc:  # noqa: BLE001
            return {
                "configured_mode": str(getattr(self.settings, "vdd_device_gate", "auto") or "auto"),
                "gate_mode": "error",
                "operational": False,
                "fallback": False,
                "last_action": "",
                "last_error": str(exc),
                "error": str(exc),
                "hint": "",
            }

    def _best_effort_disable_after_failed_attach(self, gate_res: dict[str, Any] | None) -> dict[str, Any] | None:
        if not self.managed or not isinstance(gate_res, dict):
            return None
        if not (gate_res.get("enabled_by_gate") or gate_res.get("changed")):
            return None
        try:
            return self.device_gate.ensure_disabled(source="attach_rollback")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "skipped": False, "fallback": False, "changed": False, "error": str(exc), "hint": ""}

    # ------------------------------------------------------------------ public API
    def status(self) -> dict[str, Any]:
        file_data = self._load_file()
        active = self._query_safe(QDC_ONLY_ACTIVE_PATHS)
        all_config = self._query_safe(QDC_ALL_PATHS)
        active_vdd = self._vdd_paths(active.get("paths") or [])
        any_vdd = self._vdd_paths(all_config.get("paths") or [])
        attached = bool(active_vdd)
        supported = bool(any_vdd)
        device, rect = "", {}
        if attached:
            try:
                device = self.backend.source_name(active_vdd[0]) or str(file_data.get("device") or "")
            except Exception:
                device = str(file_data.get("device") or "")
            for monitor in self._live_monitors():
                if str(monitor.get("device", "")).lower() == device.lower():
                    rect = dict(monitor.get("rect") or {})
                    break
            if not rect:
                rect = dict(file_data.get("rect") or {})
        else:
            device, rect = self._devices_rect(file_data)
        device_gate = self._device_gate_status()
        return {
            "attached": attached,
            "supported": supported,
            "detached_supported": bool(supported and self.lifecycle_mode != "always" or (attached and self.lifecycle_mode != "always")),
            "device": device,
            "rect": rect,
            "lifecycle_mode": self.lifecycle_mode,
            "managed": self.managed,
            "last_error": self._last_error or str(file_data.get("last_error") or ""),
            "original_topology": list(file_data.get("original_topology") or []),
            "topology_snapshot": self._live_monitors(),
            "state_file": str(self._state_path),
            "device_gate": device_gate,
        }

    def _wait_attached(self, expect: bool, timeout_s: float = 2.5) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        last = {"paths": [], "modes": []}
        while time.monotonic() < deadline:
            last = self._query_safe(QDC_ONLY_ACTIVE_PATHS)
            has_vdd = bool(self._vdd_paths(last.get("paths") or []))
            if has_vdd == expect:
                return last
            time.sleep(0.12)
        return self._query_safe(QDC_ONLY_ACTIVE_PATHS)

    def _wait_probe(self, available: bool, timeout_s: float = 2.5) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                last = self._probe_fn(self.settings)
            except Exception as exc:  # noqa: BLE001
                last = {"available": False, "reason": f"probe_failed: {exc}"}
            if bool(last.get("available")) == available:
                return last
            time.sleep(0.12)
        return last

    def attach(self, *, force: bool = False) -> dict[str, Any]:
        with self._op_lock:
            if not force and not self.managed:
                return {**self.status(), "ok": True, "noop": True}
            if self.lifecycle_mode == "always" and not force:
                return {**self.status(), "ok": True, "noop": True}
            device_managed = bool(self.managed)
            monitors_pre = self._live_monitors()
            pre_active_cfg = self._query_safe(QDC_ONLY_ACTIVE_PATHS)
            pre_active_vdd = self._vdd_paths(pre_active_cfg.get("paths") or [])
            gate_res: dict[str, Any] = {
                "ok": True,
                "skipped": True,
                "fallback": False,
                "changed": False,
                "enabled_by_gate": False,
                "gate_mode": "",
                "error": "",
                "hint": "",
            }
            if device_managed:
                gate_res = self.device_gate.ensure_enabled(source="attach")
                if not gate_res.get("ok"):
                    self._last_error = f"VDD device enable failed: {gate_res.get('error') or 'device gate unavailable'}"
                    file_data_err = self._load_file()
                    file_data_err["last_error"] = self._last_error
                    self._save_file(file_data_err)
                    return {
                        **self.status(),
                        "ok": False,
                        "error": self._last_error,
                        "device_action": gate_res,
                        "device_gate": gate_res,
                    }

            def _failure(extra: dict[str, Any] | None = None) -> dict[str, Any]:
                out: dict[str, Any] = {
                    **self.status(),
                    "ok": False,
                    "error": self._last_error,
                    "device_action": gate_res,
                }
                rollback_res = self._best_effort_disable_after_failed_attach(gate_res)
                if rollback_res is not None:
                    out["device_rollback"] = rollback_res
                if extra:
                    out.update(extra)
                return out

            active_cfg = self._query_safe(QDC_ONLY_ACTIVE_PATHS)
            all_cfg = self._query_safe(QDC_ALL_PATHS)
            active_paths = active_cfg.get("paths") or []
            active_modes = active_cfg.get("modes") or []
            active_vdd = self._vdd_paths(active_paths)
            now = time.time()
            file_data = self._load_file()
            if active_vdd:
                probe = self._wait_probe(True, 1.0)
                device = self.backend.source_name(active_vdd[0])
                monitors = self._live_monitors()
                vdd_names = self._vdd_device_names(active_vdd)
                physical_ok = _physical_preserved(monitors_pre, monitors, vdd_names)
                rect = next((dict(m.get("rect") or {}) for m in monitors if str(m.get("device", "")).lower() == device.lower()), {})
                # Accept an already-active layout only when the probe is safe and the physical
                # monitor layout is unchanged (e.g. Windows auto-activated the VDD when its PnP
                # device was just re-enabled).
                if probe.get("available") and physical_ok:
                    vdd_cfg = _compact_config(active_paths, active_modes, [i for i, p in enumerate(active_paths) if _is_vdd_info(self._target_info(p))])
                    file_data.update(
                        {
                            "lifecycle_mode": self.lifecycle_mode,
                            "attached": True,
                            "device": device,
                            "rect": rect,
                            "vdd_config": vdd_cfg,
                            "target": {
                                "adapter": (active_vdd[0].get("target") or {}).get("adapter"),
                                "id": (active_vdd[0].get("target") or {}).get("id"),
                            },
                            "attached_at": float(file_data.get("attached_at") or now),
                            "last_error": "",
                        }
                    )
                    if not file_data.get("original_topology"):
                        file_data["original_topology"] = [
                            m for m in monitors if str(m.get("device", "")).lower() not in {n.lower() for n in vdd_names}
                        ]
                    self._save_file(file_data)
                    self._last_error = ""
                    return {**self.status(), "ok": True, "device_action": gate_res}
                reasons: list[str] = []
                if not probe.get("available"):
                    reasons.append(f"not safe: {probe.get('reason') or 'unsafe'}")
                if not physical_ok:
                    reasons.append("physical display layout changed")
                # If the VDD became active merely because this call re-enabled the device,
                # roll the topology back before reporting the failure.
                if not pre_active_vdd:
                    keep = [i for i, p in enumerate(active_paths) if not _is_vdd_info(self._target_info(p))]
                    physical_cfg = _compact_config(active_paths, active_modes, keep)
                    try:
                        err = self.backend.set_config(physical_cfg["paths"], physical_cfg["modes"], SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_APPLY | SDC_ALLOW_CHANGES)
                    except Exception:  # noqa: BLE001
                        err = -1
                    if err == 0:
                        self._wait_attached(False, 2.0)
                self._last_error = f"virtual display is active but {'; '.join(reasons) or 'unsafe'}"
                file_data["last_error"] = self._last_error
                self._save_file(file_data)
                return _failure()

            physical_paths = [p for i, p in enumerate(active_paths) if not _is_vdd_info(self._target_info(p))]
            keep = [i for i, p in enumerate(active_paths) if not _is_vdd_info(self._target_info(p))]
            physical_cfg = _compact_config(active_paths, active_modes, keep)

            def _resolve_vdd_config(cfg: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]] | None:
                saved = self._saved_vdd_config(file_data, cfg.get("paths") or [])
                if saved is not None:
                    return saved
                return self._dynamic_vdd_config(file_data, cfg.get("paths") or [], physical_paths)

            vdd_cfg = _resolve_vdd_config(all_cfg)
            if vdd_cfg is None:
                # After Enable-PnpDevice the adapter/target may take a moment to enumerate.
                deadline = time.monotonic() + 2.5
                while vdd_cfg is None and time.monotonic() < deadline:
                    time.sleep(0.12)
                    all_cfg = self._query_safe(QDC_ALL_PATHS)
                    vdd_cfg = _resolve_vdd_config(all_cfg)
            if vdd_cfg is None:
                self._last_error = "virtual display target path or preferred mode is unavailable"
                if gate_res.get("hint"):
                    self._last_error += f" ({gate_res.get('hint')})"
                file_data["last_error"] = self._last_error
                file_data["attached"] = False
                self._save_file(file_data)
                return _failure()
            merged = _merge_config(physical_cfg, vdd_cfg)
            monitors_before = monitors_pre
            err = self.backend.set_config(merged["paths"], merged["modes"], SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_APPLY | SDC_ALLOW_CHANGES)
            if err != 0:
                self._last_error = f"SetDisplayConfig attach failed err={err}"
                file_data["last_error"] = self._last_error
                file_data["attached"] = False
                self._save_file(file_data)
                return _failure()
            active_after = self._wait_attached(True, 2.5)
            probe = self._wait_probe(True, 2.5)
            monitors_after = self._live_monitors()
            vdd_after = self._vdd_paths(active_after.get("paths") or [])
            attached_ok = bool(vdd_after) and bool(probe.get("available"))
            vdd_names_after = self._vdd_device_names(vdd_after)
            physical_ok = _physical_preserved(monitors_before, monitors_after, vdd_names_after)
            if not attached_ok or not physical_ok:
                # Roll back to the original active configuration.
                self.backend.set_config(active_paths, active_modes, SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_APPLY | SDC_ALLOW_CHANGES)
                self._wait_attached(False, 2.0)
                reason = "virtual display did not become available" if not attached_ok else "physical display layout changed"
                self._last_error = f"attach verification failed: {reason}"
                file_data["last_error"] = self._last_error
                file_data["attached"] = False
                self._save_file(file_data)
                return _failure()
            device = self.backend.source_name(vdd_after[0]) or str(file_data.get("device") or "")
            rect = next((dict(m.get("rect") or {}) for m in monitors_after if str(m.get("device", "")).lower() == device.lower()), {})
            physical_before = [
                m for m in monitors_before if str(m.get("device", "")).lower() not in {n.lower() for n in vdd_names_after}
            ]
            # Save the exact VDD path/modes that produced the working layout.
            working_vdd = _compact_config(active_after.get("paths") or [], active_after.get("modes") or [], [i for i, p in enumerate(active_after.get("paths") or []) if _is_vdd_info(self._target_info(p))])
            file_data.update(
                {
                    "lifecycle_mode": self.lifecycle_mode,
                    "attached": True,
                    "device": device,
                    "rect": rect,
                    "vdd_config": working_vdd,
                    "target": {
                        "adapter": (vdd_after[0].get("target") or {}).get("adapter"),
                        "id": (vdd_after[0].get("target") or {}).get("id"),
                    },
                    "original_topology": physical_before,
                    "attached_at": now,
                    "last_error": "",
                }
            )
            self._save_file(file_data)
            self._last_error = ""
            return {**self.status(), "ok": True, "device_action": gate_res}

    def detach(self, *, force: bool = False) -> dict[str, Any]:
        with self._op_lock:
            if not force and not self.managed:
                return {**self.status(), "ok": True, "noop": True}
            if self.lifecycle_mode == "always" and not force:
                return {**self.status(), "ok": True, "noop": True}
            device_managed = bool(self.managed)
            if device_managed:
                failures = self._journal_restore_failures()
                if failures:
                    # Never detach or disable the device while migrated windows are still
                    # unresolved in the crash-recovery journal; keep the session retryable.
                    self._last_error = (
                        "detach refused: unresolved VDD window restore failures in journal "
                        f"(sessions={', '.join(failures)}); virtual display and device left intact for retry"
                    )
                    file_data_fail = self._load_file()
                    file_data_fail["last_error"] = self._last_error
                    self._save_file(file_data_fail)
                    return {
                        **self.status(),
                        "ok": False,
                        "error": self._last_error,
                        "journal_restore_failed": True,
                        "restore_failed_sessions": failures,
                    }

            def _disable_device() -> dict[str, Any]:
                if not device_managed:
                    return {
                        "ok": True,
                        "skipped": True,
                        "fallback": False,
                        "changed": False,
                        "gate_mode": self.lifecycle_mode,
                        "error": "",
                        "hint": "",
                    }
                return self.device_gate.ensure_disabled(source="detach")

            active_cfg = self._query_safe(QDC_ONLY_ACTIVE_PATHS)
            active_paths = active_cfg.get("paths") or []
            active_modes = active_cfg.get("modes") or []
            active_vdd_flags = [_is_vdd_info(self._target_info(p)) for p in active_paths]
            active_vdd = [p for p, is_v in zip(active_paths, active_vdd_flags) if is_v]
            file_data = self._load_file()
            now = time.time()
            if not active_vdd:
                gate_res = _disable_device()
                if gate_res.get("ok"):
                    file_data.update({"lifecycle_mode": self.lifecycle_mode, "attached": False, "last_error": "", "updated_at": now})
                    self._save_file(file_data)
                    self._last_error = ""
                    return {**self.status(), "ok": True, "already_detached": True, "device_action": gate_res}
                self._last_error = f"virtual display detached but device disable failed: {gate_res.get('error') or 'device gate failed'}"
                file_data.update({"lifecycle_mode": self.lifecycle_mode, "attached": False, "last_error": self._last_error, "updated_at": now})
                self._save_file(file_data)
                return {**self.status(), "ok": False, "already_detached": True, "error": self._last_error, "device_action": gate_res}
            monitors_before = self._live_monitors()
            vdd_devices = self._vdd_device_names(active_vdd)
            vdd_cfg = _compact_config(active_paths, active_modes, [i for i, is_v in enumerate(active_vdd_flags) if is_v])
            keep = [i for i, is_v in enumerate(active_vdd_flags) if not is_v]
            physical_cfg = _compact_config(active_paths, active_modes, keep)
            device = self.backend.source_name(active_vdd[0]) or str(file_data.get("device") or "")
            rect = next((dict(m.get("rect") or {}) for m in monitors_before if str(m.get("device", "")).lower() == device.lower()), dict(file_data.get("rect") or {}))
            # Record the working VDD config before changing anything so a later attach can restore it.
            file_data.update(
                {
                    "lifecycle_mode": self.lifecycle_mode,
                    "device": device,
                    "rect": rect,
                    "vdd_config": vdd_cfg,
                    "target": {
                        "adapter": (active_vdd[0].get("target") or {}).get("adapter"),
                        "id": (active_vdd[0].get("target") or {}).get("id"),
                    },
                    "original_topology": [m for m in monitors_before if str(m.get("device", "")).lower() != device.lower()],
                }
            )
            err = self.backend.set_config(physical_cfg["paths"], physical_cfg["modes"], SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_APPLY | SDC_ALLOW_CHANGES)
            if err != 0:
                # Topology is still attached: never disable the device in this state.
                self._last_error = f"SetDisplayConfig detach failed err={err}"
                file_data.update({"attached": True, "last_error": self._last_error})
                self._save_file(file_data)
                return {**self.status(), "ok": False, "error": self._last_error}
            active_after = self._wait_attached(False, 2.5)
            still_attached = bool(self._vdd_paths(active_after.get("paths") or []))
            monitors_after = self._live_monitors()
            physical_ok = _physical_preserved([m for m in monitors_before if str(m.get("device", "")).lower() not in {d.lower() for d in vdd_devices}], monitors_after, vdd_devices)
            if still_attached or not physical_ok:
                # Roll back to the original active config so the user's desktop is intact;
                # the device stays enabled because the topology is still attached.
                self.backend.set_config(active_paths, active_modes, SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_APPLY | SDC_ALLOW_CHANGES)
                self._wait_attached(True, 2.0)
                reason = "virtual display is still attached" if still_attached else "physical display layout changed"
                self._last_error = f"detach verification failed: {reason}"
                file_data.update({"attached": True, "last_error": self._last_error})
                self._save_file(file_data)
                return {**self.status(), "ok": False, "error": self._last_error}
            # Topology detach is verified: now disable the VDD PnP device so Win+P cannot revive it.
            gate_res = _disable_device()
            if not gate_res.get("ok"):
                self._last_error = f"virtual display detached but device disable failed: {gate_res.get('error') or 'device gate failed'}"
                file_data.update({"lifecycle_mode": self.lifecycle_mode, "attached": False, "last_error": self._last_error, "updated_at": now})
                self._save_file(file_data)
                return {**self.status(), "ok": False, "error": self._last_error, "device_action": gate_res}
            file_data.update({"lifecycle_mode": self.lifecycle_mode, "attached": False, "last_error": "", "updated_at": now})
            self._save_file(file_data)
            self._last_error = ""
            return {**self.status(), "ok": True, "device_action": gate_res}

    def ensure_state(self, monitor_running: bool, monitor_visible: bool | None = None, *, force: bool = False) -> dict[str, Any]:
        with self._op_lock:
            if not force and not self.managed:
                return self.status()
            if self.lifecycle_mode == "monitor":
                want = bool(monitor_running)
            elif self.lifecycle_mode == "visible":
                visible = True if monitor_visible is None else bool(monitor_visible)
                want = bool(monitor_running) and visible
            else:
                return self.status()
            if want:
                return self.attach(force=force)
            return self.detach(force=force)

    def reconcile_startup(self) -> dict[str, Any]:
        """On controller startup no monitor is running yet: remove leftover VDD in monitor/visible mode."""
        with self._op_lock:
            if not self.managed:
                return self.status()
            if self.lifecycle_mode == "always":
                return self.status()
            failures = self._journal_restore_failures()
            if failures:
                # Do not silently detach/disable while windows still need restoring.
                self._last_error = (
                    "VDD startup reconcile skipped: unresolved window restore failures in journal "
                    f"(sessions={', '.join(failures)}); virtual display and device left intact for retry"
                )
                file_data = self._load_file()
                file_data["last_error"] = self._last_error
                self._save_file(file_data)
                return {
                    **self.status(),
                    "ok": False,
                    "error": self._last_error,
                    "journal_restore_failed": True,
                    "restore_failed_sessions": failures,
                }
            st = self.status()
            if st.get("attached"):
                return self.detach(force=True)
            gate_res = self.device_gate.ensure_disabled(source="reconcile_startup")
            if not gate_res.get("ok"):
                self._last_error = f"VDD startup reconcile could not disable device: {gate_res.get('error') or 'device gate failed'}"
                file_data = self._load_file()
                file_data["last_error"] = self._last_error
                self._save_file(file_data)
                return {**self.status(), "ok": False, "error": self._last_error, "device_action": gate_res}
            return {**self.status(), "ok": True, "device_action": gate_res}

    def attach_probe_restore(self) -> dict[str, Any]:
        """Temporarily toggle the VDD target and restore the original attached and device state."""
        with self._op_lock:
            was_attached = bool(self.status().get("attached"))
            was_device_enabled: bool | None = None
            if self.managed:
                try:
                    was_device_enabled = self.device_gate.is_enabled()
                except Exception:  # noqa: BLE001
                    was_device_enabled = None
            if was_attached:
                det = self.detach(force=True)
                att = self.attach(force=True)
                result: dict[str, Any] = {
                    "was_attached": True,
                    "detach_ok": bool(det.get("ok")),
                    "attach_ok": bool(att.get("ok")),
                }
            else:
                att = self.attach(force=True)
                det = self.detach(force=True)
                result = {
                    "was_attached": False,
                    "attach_ok": bool(att.get("ok")),
                    "detach_ok": bool(det.get("ok")),
                }
            result["was_device_enabled"] = was_device_enabled
            device_restore: dict[str, Any] | None = None
            if self.managed and was_device_enabled is not None:
                if was_device_enabled:
                    device_restore = self.device_gate.ensure_enabled(source="probe_restore")
                else:
                    device_restore = self.device_gate.ensure_disabled(source="probe_restore")
                result["device_restore_ok"] = bool(device_restore.get("ok"))
                result["device_restore"] = device_restore
            try:
                result["restored_device_enabled"] = self.device_gate.is_enabled() if self.managed else None
            except Exception:  # noqa: BLE001
                result["restored_device_enabled"] = None
            result["status"] = self.status()
            return result


def topology_path(settings: Settings) -> Path:
    return settings.runtime_path / VDD_TOPOLOGY_NAME
