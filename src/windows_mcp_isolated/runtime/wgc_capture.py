"""Windows.Graphics.Capture (WGC) session wrapper for shared real-desktop windows.

``windows-capture`` is an optional dependency: if it is unavailable the shared
window manager keeps using the existing PrintWindow path.  A session is
event-driven and stores the latest frame (owned copy) for Screenshot/Snapshot
and preview consumers; it never returns a previously cached frame as if it
were new when the WGC session has closed or never delivered a frame.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any


class WgcUnavailable(RuntimeError):
    pass


class WgcError(RuntimeError):
    pass


@dataclass
class WgcFrame:
    bgr: Any  # numpy uint8 array, shape (h, w, 3), owned copy
    width: int
    height: int
    timestamp: float
    timespan: int = 0


def wgc_available() -> bool:
    try:
        import windows_capture  # noqa: F401
    except Exception:
        return False
    return True


class WgcSession:
    """One WGC capture session bound to a top-level HWND."""

    def __init__(
        self,
        hwnd: int,
        *,
        minimum_update_interval_ms: int = 100,
        cursor_capture: bool = False,
        draw_border: bool = False,
    ) -> None:
        if not hwnd:
            raise WgcError("WGC session requires a valid HWND.")
        try:
            import numpy as np
            from windows_capture import WindowsCapture
        except Exception as exc:  # noqa: BLE001
            raise WgcUnavailable(f"windows-capture is unavailable: {exc}") from exc

        self.hwnd = int(hwnd)
        self._np = np
        self._lock = threading.RLock()
        self._latest: WgcFrame | None = None
        self._closed = threading.Event()
        self._first_frame = threading.Event()
        self._started = False
        self._stopped = False
        self._error: str | None = None
        self._control: Any = None
        self._capture: Any = None

        interval = max(1, int(minimum_update_interval_ms)) if minimum_update_interval_ms else None
        try:
            capture = WindowsCapture(
                window_hwnd=self.hwnd,
                cursor_capture=bool(cursor_capture),
                draw_border=bool(draw_border),
                minimum_update_interval=interval,
            )
        except Exception as exc:  # noqa: BLE001
            raise WgcError(f"WGC setup failed: {exc}") from exc

        @capture.event
        def on_frame_arrived(frame: Any, control: Any) -> None:
            try:
                buf = frame.frame_buffer
                if buf is None:
                    return
                arr = np.asarray(buf)
                if arr.ndim == 2:
                    arr = arr[:, :, None]
                if arr.shape[2] >= 3:
                    bgr = np.ascontiguousarray(arr[:, :, :3]).copy()
                else:
                    bgr = np.repeat(np.ascontiguousarray(arr[:, :, :1]), 3, axis=2).copy()
                h, w = int(bgr.shape[0]), int(bgr.shape[1])
                with self._lock:
                    self._latest = WgcFrame(
                        bgr=bgr,
                        width=w,
                        height=h,
                        timestamp=time.time(),
                        timespan=int(getattr(frame, "timespan", 0) or 0),
                    )
                    self._error = None
                self._first_frame.set()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._error = f"frame callback failed: {exc}"

        @capture.event
        def on_closed() -> None:
            self._closed.set()
            self._first_frame.set()

        self._capture = capture
        try:
            self._control = capture.start_free_threaded()
            self._started = True
        except Exception as exc:  # noqa: BLE001
            self._closed.set()
            raise WgcError(f"WGC start failed: {exc}") from exc

    def wait_for_frame(self, timeout_s: float = 1.0) -> bool:
        """Wait until the first WGC frame arrives (or the session closes)."""
        return bool(self._first_frame.wait(max(0.0, float(timeout_s))))

    def latest_frame(self, *, max_age_s: float | None = None) -> WgcFrame | None:
        """Return the latest owned BGR frame, or None if unavailable/too old."""
        with self._lock:
            frame = self._latest
        if frame is None:
            return None
        if max_age_s is not None and (time.time() - frame.timestamp) > float(max_age_s):
            return None
        return frame

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    @property
    def error(self) -> str | None:
        with self._lock:
            return self._error

    def health(self) -> dict[str, Any]:
        with self._lock:
            frame = self._latest
            error = self._error
        return {
            "hwnd": self.hwnd,
            "started": self._started,
            "closed": self._closed.is_set(),
            "has_frame": frame is not None,
            "width": frame.width if frame else 0,
            "height": frame.height if frame else 0,
            "frame_age_s": round(time.time() - frame.timestamp, 3) if frame else None,
            "error": error,
        }

    def close(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        control = self._control
        self._control = None
        self._closed.set()
        self._first_frame.set()
        if control is not None:
            try:
                control.stop()
            except Exception:
                pass


class WgcMonitorSession:
    """One WGC capture session bound to a whole monitor.

    ``monitor_index`` follows the ``windows-capture`` convention: it is 1-based in
    ``EnumDisplayMonitors`` order (see ``virtual_display.monitor_index_for_display``).
    The caller must validate the delivered frame size against the display rect.
    """

    def __init__(
        self,
        monitor_index: int,
        *,
        minimum_update_interval_ms: int = 100,
        cursor_capture: bool = False,
        draw_border: bool = False,
    ) -> None:
        if int(monitor_index) <= 0:
            raise WgcError("WGC monitor session requires a positive 1-based monitor_index.")
        try:
            import numpy as np
            from windows_capture import WindowsCapture
        except Exception as exc:  # noqa: BLE001
            raise WgcUnavailable(f"windows-capture is unavailable: {exc}") from exc

        self.monitor_index = int(monitor_index)
        self._np = np
        self._lock = threading.RLock()
        self._latest: WgcFrame | None = None
        self._closed = threading.Event()
        self._first_frame = threading.Event()
        self._started = False
        self._stopped = False
        self._error: str | None = None
        self._control: Any = None
        self._capture: Any = None

        interval = max(1, int(minimum_update_interval_ms)) if minimum_update_interval_ms else None
        try:
            capture = WindowsCapture(
                monitor_index=self.monitor_index,
                cursor_capture=bool(cursor_capture),
                draw_border=bool(draw_border),
                minimum_update_interval=interval,
            )
        except Exception as exc:  # noqa: BLE001
            raise WgcError(f"WGC monitor setup failed: {exc}") from exc

        @capture.event
        def on_frame_arrived(frame: Any, control: Any) -> None:
            try:
                buf = frame.frame_buffer
                if buf is None:
                    return
                arr = np.asarray(buf)
                if arr.ndim == 2:
                    arr = arr[:, :, None]
                if arr.shape[2] >= 3:
                    bgr = np.ascontiguousarray(arr[:, :, :3]).copy()
                else:
                    bgr = np.repeat(np.ascontiguousarray(arr[:, :, :1]), 3, axis=2).copy()
                h, w = int(bgr.shape[0]), int(bgr.shape[1])
                with self._lock:
                    self._latest = WgcFrame(
                        bgr=bgr,
                        width=w,
                        height=h,
                        timestamp=time.time(),
                        timespan=int(getattr(frame, "timespan", 0) or 0),
                    )
                    self._error = None
                self._first_frame.set()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._error = f"frame callback failed: {exc}"

        @capture.event
        def on_closed() -> None:
            self._closed.set()
            self._first_frame.set()

        self._capture = capture
        try:
            self._control = capture.start_free_threaded()
            self._started = True
        except Exception as exc:  # noqa: BLE001
            self._closed.set()
            raise WgcError(f"WGC monitor start failed: {exc}") from exc

    def wait_for_frame(self, timeout_s: float = 1.0) -> bool:
        return bool(self._first_frame.wait(max(0.0, float(timeout_s))))

    def latest_frame(self, *, max_age_s: float | None = None) -> WgcFrame | None:
        with self._lock:
            frame = self._latest
        if frame is None:
            return None
        if max_age_s is not None and (time.time() - frame.timestamp) > float(max_age_s):
            return None
        return frame

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    @property
    def error(self) -> str | None:
        with self._lock:
            return self._error

    def health(self) -> dict[str, Any]:
        with self._lock:
            frame = self._latest
            error = self._error
        return {
            "monitor_index": self.monitor_index,
            "started": self._started,
            "closed": self._closed.is_set(),
            "has_frame": frame is not None,
            "width": frame.width if frame else 0,
            "height": frame.height if frame else 0,
            "frame_age_s": round(time.time() - frame.timestamp, 3) if frame else None,
            "error": error,
        }

    def close(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        control = self._control
        self._control = None
        self._closed.set()
        self._first_frame.set()
        if control is not None:
            try:
                control.stop()
            except Exception:
                pass


def probe_wgc() -> dict[str, Any]:
    """Read-only availability probe used by diagnostics."""
    try:
        import windows_capture

        version = getattr(windows_capture, "__version__", "")
        return {"available": True, "package": "windows-capture", "version": str(version), "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "package": "windows-capture", "version": "", "error": str(exc)}
