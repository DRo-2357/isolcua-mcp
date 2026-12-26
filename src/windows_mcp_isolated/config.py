"""Runtime configuration for IsolCUA (WMIS_* env vars)."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

# Resolution tiers are expressed as a maximum box; the full hidden desktop is always
# scaled to fit inside the box without cropping or stretching (2560x1600 -> 1728x1080 at 1080p).
PREVIEW_RESOLUTIONS: dict[str, tuple[int, int]] = {
    "1080p": (1920, 1080),
    "720p": (1280, 720),
    "480p": (854, 480),
}
DEFAULT_PREVIEW_RESOLUTION = "1080p"

# Monitor preview target-FPS upper bounds offered in the UI (highest first).
# They are caps, not guarantees: actual FPS is still bounded by render/capture speed.
PREVIEW_FPS_CAPS: tuple[int, ...] = (30, 10, 5)
DEFAULT_PREVIEW_FPS_CAP = 10


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        logging.getLogger(__name__).warning("Invalid %s=%r, using %s", name, raw, default)
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        logging.getLogger(__name__).warning("Invalid %s=%r, using %s", name, raw, default)
        return default


def _env_size(name: str, default: tuple[int, int]) -> tuple[int, int]:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"none", "off", "0"}:
        return (0, 0)
    try:
        width, height = (int(part) for part in raw.split("x"))
        if width <= 0 or height <= 0:
            raise ValueError(raw)
        return (width, height)
    except ValueError:
        logging.getLogger(__name__).warning("Invalid %s=%r, using %sx%s", name, raw, *default)
        return default


@dataclass(frozen=True)
class Settings:
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000
    preview: bool = True
    preview_port: int = 0
    preview_fps: float = float(DEFAULT_PREVIEW_FPS_CAP)
    preview_min_fps: float = 1.0
    preview_jpeg_quality: int = 70
    preview_grace_ms: int = 400
    preview_resolution: str = DEFAULT_PREVIEW_RESOLUTION
    # Legacy optional width cap (0 = no cap). Default output is controlled by preview_resolution.
    preview_max_width: int = 0
    monitor: bool = True
    monitor_debug: bool = False
    # Countdown shown before AI control is granted by default (Windows-MCP consent model).
    control_consent_countdown_seconds: float = 10.0
    # Countdown before a pending shared-window request is approved by default.
    shared_consent_countdown_seconds: float = 10.0
    capture_timeout: float = 15.0
    uia_timeout: float = 30.0
    step_timeout: float = 30.0
    launch_timeout: float = 15.0
    worker_start_timeout: float = 15.0
    idle_stop_seconds: float = 0.0
    screenshot_scale: float = 1.0
    max_image_size: tuple[int, int] = (1920, 1080)
    browser_cdp: str = "auto"
    # Shared real-desktop windows: any physical input within this window makes AI yield.
    shared_yield_idle_ms: int = 500
    shared_uia_timeout: float = 8.0
    # Virtual-display (IddCx/MttVDD) mode for shared real-desktop windows.
    # off: Route 2 (PrintWindow) only; prefer (default, auto): use Route 3 (VDD + WGC)
    # when a safe virtual display and WGC are available, otherwise silently use Route 2;
    # require: fail loudly unless VDD is usable.
    vdd_mode: str = "prefer"
    # Virtual-display topology lifecycle:
    # monitor (default): attach while the IsolCUA monitor process runs, detach on exit;
    # always: legacy, leave the driver's display attached and never edit topology;
    # visible: optional, attach only while the monitor window is visible (not minimized/hidden).
    vdd_lifecycle: str = "monitor"
    # VDD PnP device gate (only used in monitor/visible lifecycle while managed):
    # auto (default): use the restricted helper when online, else topology-fallback;
    # helper: require the helper (Route 3 fails with an install hint when unavailable);
    # topology/off: legacy topology-only behaviour, never probe/touch the device.
    vdd_device_gate: str = "auto"
    vdd_device_enable_timeout: float = 10.0
    vdd_device_require_child: bool = True
    vdd_display_device: str = ""
    vdd_display_width: int = 1920
    vdd_display_height: int = 1080
    runtime_dir: Path = Path(".runtime")
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        runtime_raw = os.getenv("WMIS_RUNTIME_DIR", ".runtime")
        runtime_dir = Path(runtime_raw).expanduser()
        if not runtime_dir.is_absolute():
            runtime_dir = (Path.cwd() / runtime_dir).resolve()
        fps = _env_float("WMIS_PREVIEW_FPS", float(DEFAULT_PREVIEW_FPS_CAP))
        fps = max(1.0, min(30.0, fps))
        min_fps = _env_float("WMIS_PREVIEW_MIN_FPS", 1.0)
        min_fps = max(1.0, min(fps, min_fps))
        jpeg_quality = max(30, min(95, _env_int("WMIS_PREVIEW_JPEG_QUALITY", 70)))
        grace_ms = max(0, _env_int("WMIS_PREVIEW_GRACE_MS", 400))
        scale = _env_float("WMIS_SCREENSHOT_SCALE", 1.0)
        scale = max(0.1, min(1.0, scale))
        cdp = os.getenv("WMIS_BROWSER_CDP", "auto").strip().lower()
        if cdp not in {"off", "auto", "on"}:
            cdp = "auto"
        resolution = os.getenv("WMIS_PREVIEW_RESOLUTION", DEFAULT_PREVIEW_RESOLUTION).strip().lower()
        if resolution not in PREVIEW_RESOLUTIONS:
            resolution = DEFAULT_PREVIEW_RESOLUTION
        monitor_raw = os.getenv("WMIS_MONITOR", "on").strip().lower()
        monitor = monitor_raw not in {"0", "false", "no", "off", "none", "disabled"}
        consent_seconds = max(0.05, _env_float("WMIS_CONTROL_CONSENT_SECONDS", 10.0))
        shared_consent_seconds = max(0.05, _env_float("WMIS_SHARED_CONSENT_SECONDS", 10.0))
        vdd_mode = os.getenv("WMIS_VDD_MODE", "prefer").strip().lower()
        if vdd_mode not in {"off", "prefer", "require"}:
            logging.getLogger(__name__).warning("Invalid WMIS_VDD_MODE=%r, using off", vdd_mode)
            vdd_mode = "off"
        vdd_lifecycle = os.getenv("WMIS_VDD_LIFECYCLE", "monitor").strip().lower()
        if vdd_lifecycle not in {"monitor", "always", "visible"}:
            logging.getLogger(__name__).warning("Invalid WMIS_VDD_LIFECYCLE=%r, using monitor", vdd_lifecycle)
            vdd_lifecycle = "monitor"
        vdd_device_gate = os.getenv("WMIS_VDD_DEVICE_GATE", "auto").strip().lower()
        if vdd_device_gate not in {"auto", "helper", "topology", "off"}:
            logging.getLogger(__name__).warning("Invalid WMIS_VDD_DEVICE_GATE=%r, using auto", vdd_device_gate)
            vdd_device_gate = "auto"
        vdd_device_enable_timeout = max(1.0, min(60.0, _env_float("WMIS_VDD_DEVICE_ENABLE_TIMEOUT", 10.0)))
        vdd_device_require_child = _env_bool("WMIS_VDD_DEVICE_REQUIRE_CHILD", True)
        vdd_width = max(320, _env_int("WMIS_VDD_WIDTH", 1920))
        vdd_height = max(240, _env_int("WMIS_VDD_HEIGHT", 1080))
        return cls(
            transport=os.getenv("WMIS_TRANSPORT", "stdio").strip().lower(),
            host=os.getenv("WMIS_HOST", "127.0.0.1").strip(),
            port=_env_int("WMIS_PORT", 8000),
            preview=_env_bool("WMIS_PREVIEW", True),
            preview_port=_env_int("WMIS_PREVIEW_PORT", 0),
            preview_fps=fps,
            preview_min_fps=min_fps,
            preview_jpeg_quality=jpeg_quality,
            preview_grace_ms=grace_ms,
            preview_resolution=resolution,
            preview_max_width=max(0, _env_int("WMIS_PREVIEW_MAX_WIDTH", 0)),
            monitor=monitor,
            monitor_debug=_env_bool("WMIS_MONITOR_DEBUG", False),
            control_consent_countdown_seconds=consent_seconds,
            shared_consent_countdown_seconds=shared_consent_seconds,
            capture_timeout=max(1.0, _env_float("WMIS_CAPTURE_TIMEOUT", 15.0)),
            uia_timeout=max(1.0, _env_float("WMIS_UIA_TIMEOUT", 30.0)),
            step_timeout=max(1.0, _env_float("WMIS_STEP_TIMEOUT", 30.0)),
            launch_timeout=max(1.0, _env_float("WMIS_LAUNCH_TIMEOUT", 15.0)),
            worker_start_timeout=max(1.0, _env_float("WMIS_WORKER_START_TIMEOUT", 15.0)),
            idle_stop_seconds=max(0.0, _env_float("WMIS_IDLE_STOP_SECONDS", 0.0)),
            screenshot_scale=scale,
            max_image_size=_env_size("WMIS_MAX_IMAGE_SIZE", (1920, 1080)),
            browser_cdp=cdp,
            shared_yield_idle_ms=max(0, _env_int("WMIS_SHARED_YIELD_IDLE_MS", 500)),
            shared_uia_timeout=max(1.0, _env_float("WMIS_SHARED_UIA_TIMEOUT", 8.0)),
            vdd_mode=vdd_mode,
            vdd_lifecycle=vdd_lifecycle,
            vdd_device_gate=vdd_device_gate,
            vdd_device_enable_timeout=vdd_device_enable_timeout,
            vdd_device_require_child=vdd_device_require_child,
            vdd_display_device=os.getenv("WMIS_VDD_DISPLAY_DEVICE", "").strip(),
            vdd_display_width=vdd_width,
            vdd_display_height=vdd_height,
            runtime_dir=runtime_dir,
            log_level=os.getenv("WMIS_LOG_LEVEL", "INFO").strip().upper(),
        )

    @property
    def runtime_path(self) -> Path:
        path = self.runtime_dir
        path.mkdir(parents=True, exist_ok=True)
        return path
