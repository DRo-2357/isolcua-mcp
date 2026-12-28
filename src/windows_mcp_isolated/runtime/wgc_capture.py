"""Windows.Graphics.Capture (WGC) session wrapper for shared real-desktop windows.

``windows-capture`` is an optional dependency: if it is unavailable the shared
window manager keeps using the existing PrintWindow path.  A session is
event-driven and stores the latest frame (owned copy) for Screenshot/Snapshot
and preview consumers; it never returns a previously cached frame as if it
were new when the WGC session has closed or never delivered a frame.
"""

from __future__ import annotations

import math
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
    seq: int = 0


def wgc_available() -> bool:
    try:
        import windows_capture  # noqa: F401
    except Exception:
        return False
    return True


def _frame_buffer_to_bgr(np_mod: Any, buf: Any) -> Any:
    """Convert the callback-scoped frame buffer into one owned contiguous BGR copy.

    The buffer is only valid while the callback runs, so the returned array must
    own its memory.  BGRA input goes through one cv2 conversion instead of the
    former strided-view -> ascontiguousarray -> .copy() double copy.
    """
    import cv2

    arr = np_mod.asarray(buf)
    if arr.ndim == 2:
        arr = arr[:, :, None]
    if arr.ndim != 3:
        raise ValueError(f"unexpected WGC frame buffer shape {arr.shape!r}")
    channels = int(arr.shape[2])
    if channels >= 4:
        if not arr.flags["C_CONTIGUOUS"]:
            arr = np_mod.ascontiguousarray(arr)
        return cv2.cvtColor(arr[:, :, :4], cv2.COLOR_BGRA2BGR)
    if channels == 3:
        return arr.copy()
    if channels == 1:
        if not arr.flags["C_CONTIGUOUS"]:
            arr = np_mod.ascontiguousarray(arr)
        return cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    raise ValueError(f"unsupported WGC frame channel count {channels}")


def _pacing_check(owner: Any, now_mono: float) -> bool:
    """Record a callback and decide whether it should be converted/saved.

    Pacing happens in the callback before any conversion or copy.  The first
    frame is always accepted; later frames use a small tolerance so a 60 Hz
    source is not pushed to the next 50/200 ms boundary by scheduling jitter.
    """
    with owner._lock:
        owner._callback_frames += 1
        owner._last_callback_mono = now_mono
        interval = owner._min_interval
        if interval > 0 and owner._latest is not None:
            tolerance = min(0.006, max(0.002, interval * 0.15))
            if (now_mono - owner._last_accept_mono) < (interval - tolerance):
                return False
        return True


def _pacing_health(owner: Any) -> dict[str, Any]:
    with owner._lock:
        return {
            "seq": int(owner._latest.seq) if owner._latest is not None else 0,
            "callback_frames": int(owner._callback_frames),
            "accepted_frames": int(owner._accepted_frames),
            "max_fps": owner._max_fps,
        }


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
        self._seq = 0
        self._max_fps: float | None = None
        self._min_interval = 0.0
        self._last_accept_mono = 0.0
        self._callback_frames = 0
        self._accepted_frames = 0
        self._last_callback_mono = 0.0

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
            now_mono = time.monotonic()
            if not _pacing_check(self, now_mono):
                return
            try:
                buf = frame.frame_buffer
                if buf is None:
                    return
                bgr = _frame_buffer_to_bgr(np, buf)
                h, w = int(bgr.shape[0]), int(bgr.shape[1])
                with self._lock:
                    self._seq += 1
                    self._accepted_frames += 1
                    self._last_accept_mono = now_mono
                    self._latest = WgcFrame(
                        bgr=bgr,
                        width=w,
                        height=h,
                        timestamp=time.time(),
                        timespan=int(getattr(frame, "timespan", 0) or 0),
                        seq=self._seq,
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

    def set_max_fps(self, fps: float | None) -> None:
        """Set the Python-side capture cap (None = accept every callback)."""
        if fps is None:
            value: float | None = None
        else:
            value = float(fps)
            if not math.isfinite(value) or value <= 0:
                raise ValueError("max fps must be None or a positive finite number")
        with self._lock:
            self._max_fps = value
            self._min_interval = 0.0 if value is None else 1.0 / value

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
            **_pacing_health(self),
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
        self._seq = 0
        self._max_fps: float | None = None
        self._min_interval = 0.0
        self._last_accept_mono = 0.0
        self._callback_frames = 0
        self._accepted_frames = 0
        self._last_callback_mono = 0.0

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
            now_mono = time.monotonic()
            if not _pacing_check(self, now_mono):
                return
            try:
                buf = frame.frame_buffer
                if buf is None:
                    return
                bgr = _frame_buffer_to_bgr(np, buf)
                h, w = int(bgr.shape[0]), int(bgr.shape[1])
                with self._lock:
                    self._seq += 1
                    self._accepted_frames += 1
                    self._last_accept_mono = now_mono
                    self._latest = WgcFrame(
                        bgr=bgr,
                        width=w,
                        height=h,
                        timestamp=time.time(),
                        timespan=int(getattr(frame, "timespan", 0) or 0),
                        seq=self._seq,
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

    def set_max_fps(self, fps: float | None) -> None:
        """Set the Python-side capture cap (None = accept every callback)."""
        if fps is None:
            value: float | None = None
        else:
            value = float(fps)
            if not math.isfinite(value) or value <= 0:
                raise ValueError("max fps must be None or a positive finite number")
        with self._lock:
            self._max_fps = value
            self._min_interval = 0.0 if value is None else 1.0 / value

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
            **_pacing_health(self),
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
