"""Window enumeration scoped to the worker's hidden desktop."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from windows_mcp_isolated.runtime import desktop_api as api

EXCLUDED_CLASSES = {
    "UAC_InputIndicatorOverlayWnd",
    "UAC Input Indicator",
}

# Process image paths are resolved with OpenProcess + QueryFullProcessImageNameW,
# which is far too expensive to repeat for every window on every frame.
PID_PATH_TTL_S = 60.0
HWND_ID_PRUNE_THRESHOLD = 512


@dataclass
class WindowRecord:
    window_id: int
    hwnd: int
    title: str
    class_name: str
    pid: int
    process_name: str
    rect: dict[str, int]
    minimized: bool
    z_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "hwnd": self.hwnd,
            "title": self.title,
            "class_name": self.class_name,
            "pid": self.pid,
            "process_name": self.process_name,
            "rect": self.rect,
            "minimized": self.minimized,
            "z_index": self.z_index,
        }


@dataclass
class WindowRegistry:
    _id_by_hwnd: dict[int, int] = field(default_factory=dict)
    _next_id: int = 1
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _pid_paths: dict[int, tuple[str, float]] = field(default_factory=dict, repr=False)

    def _window_id(self, hwnd: int) -> int:
        existing = self._id_by_hwnd.get(hwnd)
        if existing is not None:
            return existing
        # Reuse ids when an old hwnd disappeared is unnecessary; monotonic ids are safer.
        new_id = self._next_id
        self._next_id += 1
        self._id_by_hwnd[hwnd] = new_id
        if len(self._id_by_hwnd) > HWND_ID_PRUNE_THRESHOLD:
            self._prune_ids_locked()
        return new_id

    def _prune_ids_locked(self) -> None:
        for hwnd in list(self._id_by_hwnd):
            if not api.is_window(hwnd):
                self._id_by_hwnd.pop(hwnd, None)

    def _process_path_locked(self, pid: int) -> str:
        if pid <= 0:
            return ""
        now = time.monotonic()
        cached = self._pid_paths.get(pid)
        if cached is not None and (now - cached[1]) < PID_PATH_TTL_S:
            return cached[0]
        path = api.get_process_path(pid)
        self._pid_paths[pid] = (path, now)
        return path

    def list_windows(self) -> list[WindowRecord]:
        with self._lock:
            return self._list_windows_locked()

    def _list_windows_locked(self) -> list[WindowRecord]:
        records: list[WindowRecord] = []
        z_index = 0
        for hwnd in api.enum_windows():
            if not hwnd or not api.is_window(hwnd):
                continue
            if not api.is_window_visible(hwnd):
                continue
            if api.is_window_cloaked(hwnd):
                continue
            rect = api.get_window_rect(hwnd)
            if rect.width() <= 0 or rect.height() <= 0:
                continue
            title = api.get_window_text(hwnd)
            class_name = api.get_class_name(hwnd)
            if class_name in EXCLUDED_CLASSES:
                continue
            pid = api.get_window_pid(hwnd)
            minimized = api.is_iconic(hwnd)
            records.append(
                WindowRecord(
                    window_id=self._window_id(hwnd),
                    hwnd=hwnd,
                    title=title,
                    class_name=class_name,
                    pid=pid,
                    process_name=self._process_path_locked(pid),
                    rect=rect.to_dict(),
                    minimized=minimized,
                    z_index=z_index,
                )
            )
            z_index += 1
        return records

    def windows_dict(self) -> list[dict[str, Any]]:
        return [record.to_dict() for record in self.list_windows()]

    def resolve(self, window_id: int) -> int | None:
        with self._lock:
            for hwnd, wid in self._id_by_hwnd.items():
                if wid == window_id and api.is_window(hwnd):
                    return hwnd
        return None

    def active_windows(self) -> list[WindowRecord]:
        return [record for record in self.list_windows() if not record.minimized]
