"""Shared data models and state enums."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class SessionState(str, Enum):
    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass
class WindowInfo:
    window_id: int
    hwnd: int
    title: str
    class_name: str
    pid: int
    process_name: str = ""
    rect: dict[str, int] = field(default_factory=dict)
    minimized: bool = False
    visible: bool = True
    z_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Frame:
    png: bytes
    width: int
    height: int
    origin_x: int = 0
    origin_y: int = 0
    scale: float = 1.0
    windows: list[dict[str, Any]] = field(default_factory=list)
    failed_windows: list[dict[str, Any]] = field(default_factory=list)
    displays: list[dict[str, Any]] = field(default_factory=list)

    def meta(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
            "scale": self.scale,
            "windows": self.windows,
            "failed_windows": self.failed_windows,
            "displays": self.displays,
        }
