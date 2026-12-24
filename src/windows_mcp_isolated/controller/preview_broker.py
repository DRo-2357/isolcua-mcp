"""On-demand preview frame broker: viewer tracking and capture-driven emission.

Rendering starts only while at least one active (visible) preview viewer exists.
Frames are emitted **as they are produced** by the hidden desktop: there is no
pacing loop and no frame reuse. When the renderer has not produced a new frame,
viewers simply keep showing the previous picture, so the effective frame rate is
exactly the render rate of the isolated desktop.

Consequences (deliberate):

* no minimum-FPS guarantee and no ``stale`` resend — a stalled renderer produces
  no frames instead of repeating the last one;
* ``WMIS_PREVIEW_MIN_FPS`` is accepted for compatibility but no longer used;
* a newly connected viewer receives the current latest frame immediately.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Callable

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession

logger = logging.getLogger("wmis.preview.broker")

FrameListener = Callable[[dict[str, Any], bytes], None]
StatusListener = Callable[[dict[str, Any]], None]

# How long a single capture attempt may block before the loop retries.
CAPTURE_TIMEOUT_S = 1.2


class PreviewBroker:
    def __init__(self, session: IsolationSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self._lock = threading.RLock()
        self._viewers: dict[str, bool] = {}
        self._running = False
        self._capture_thread: threading.Thread | None = None
        self._latest_frame: dict[str, Any] | None = None
        self._seq = 0
        self._emissions: deque[float] = deque(maxlen=200)
        self._pipeline_started_at: float | None = None
        self._last_error: str | None = None
        self._stop_timer: threading.Timer | None = None
        self._frame_listeners: list[FrameListener] = []
        self._status_listeners: list[StatusListener] = []

    # ------------------------------------------------------------------
    # Listeners / status
    # ------------------------------------------------------------------
    def add_frame_listener(self, listener: FrameListener) -> None:
        with self._lock:
            if listener not in self._frame_listeners:
                self._frame_listeners.append(listener)

    def remove_frame_listener(self, listener: FrameListener) -> None:
        with self._lock:
            if listener in self._frame_listeners:
                self._frame_listeners.remove(listener)

    def add_status_listener(self, listener: StatusListener) -> None:
        with self._lock:
            if listener not in self._status_listeners:
                self._status_listeners.append(listener)

    def _active_count_locked(self) -> int:
        return sum(1 for active in self._viewers.values() if active)

    def _now(self) -> float:
        return time.monotonic()

    def status(self) -> dict[str, Any]:
        with self._lock:
            now_mono = self._now()
            active = self._active_count_locked()
            total = len(self._viewers)
            start = self._pipeline_started_at or now_mono
            window = max(0.25, min(2.0, now_mono - start))
            fps_actual = len([t for t in self._emissions if now_mono - t <= 2.0]) / window if window > 0 else 0.0
            latest = self._latest_frame
            return {
                "rendering": self._running and active > 0,
                "viewers_active": active,
                "viewers_total": total,
                "fps_target": float(getattr(self.session, "preview_fps", self.settings.preview_fps)),
                # Deprecated: frames are never reused, so there is no minimum FPS.
                "fps_min": 0.0,
                "resolution": getattr(self.session, "preview_resolution", self.settings.preview_resolution),
                "fps_actual": round(fps_actual, 2),
                "frame_seq": int(self._seq),
                "has_frame": latest is not None,
                "stale": False,
                "last_frame_at": float(latest["ts"]) if latest else None,
                "last_error": self._last_error,
            }

    def latest_frame(self) -> tuple[dict[str, Any], bytes] | None:
        """Current newest frame (meta, jpeg) for a viewer that just connected."""
        with self._lock:
            latest = self._latest_frame
            if latest is None:
                return None
            meta = dict(latest["meta"])
            meta.update(
                {
                    "seq": int(latest["seq"]),
                    "sent_at": time.time(),
                    "frame_ts": float(latest["ts"]),
                    "stale": False,
                    "fullscreen": True,
                }
            )
            return meta, latest["jpeg"]

    def _sync_session_status(self) -> None:
        status = self.status()
        self.session.set_preview_runtime(**status)

    def _notify_status(self) -> None:
        status = self.status()
        self.session.set_preview_runtime(**status)
        with self._lock:
            listeners = list(self._status_listeners)
        for listener in listeners:
            try:
                listener(status)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Viewer tracking
    # ------------------------------------------------------------------
    def viewer_connected(self, viewer_id: str, active: bool = False) -> None:
        with self._lock:
            previous = self._viewers.get(viewer_id)
            # A reconnect with the same viewer id keeps the previous visibility state:
            # flapping it to inactive would stop (and immediately restart) the render
            # pipeline, which showed up as a periodic picture jump.
            self._viewers[viewer_id] = bool(active) if previous is None else bool(previous)
            self._reconcile_locked()

    def _has_viewer(self, viewer_id: str) -> bool:
        return viewer_id in self._viewers

    def viewer_update(self, viewer_id: str, active: bool) -> None:
        with self._lock:
            if viewer_id not in self._viewers:
                self._viewers[viewer_id] = False
            self._viewers[viewer_id] = bool(active)
            self._reconcile_locked()

    def viewer_disconnected(self, viewer_id: str) -> None:
        with self._lock:
            self._viewers.pop(viewer_id, None)
            self._reconcile_locked()

    def _reconcile_locked(self) -> None:
        active = self._active_count_locked()
        if active > 0:
            if self._stop_timer is not None:
                self._stop_timer.cancel()
                self._stop_timer = None
            if not self._running:
                self._start_pipeline_locked()
        elif self._running:
            if self._stop_timer is None:
                delay = max(0.0, self.settings.preview_grace_ms / 1000.0)
                timer = threading.Timer(delay, self._stop_if_inactive)
                timer.daemon = True
                self._stop_timer = timer
                timer.start()
        self._notify_status()

    def _stop_if_inactive(self) -> None:
        with self._lock:
            self._stop_timer = None
            if self._active_count_locked() > 0 or not self._running:
                return
            self._stop_pipeline_locked()
        self._notify_status()

    # ------------------------------------------------------------------
    # Pipeline lifecycle
    # ------------------------------------------------------------------
    def _start_pipeline_locked(self) -> None:
        self._running = True
        self._pipeline_started_at = self._now()
        self._emissions.clear()
        self._latest_frame = None
        self._last_error = None
        stop_event = threading.Event()
        self._capture_stop = stop_event
        self._capture_thread = threading.Thread(
            target=self._capture_loop,
            args=(stop_event,),
            name="wmis-preview-capture",
            daemon=True,
        )
        self._capture_thread.start()

    def _stop_pipeline_locked(self) -> None:
        if not self._running:
            return
        self._running = False
        stop_event = getattr(self, "_capture_stop", None)
        if stop_event is not None:
            stop_event.set()
        capture_thread = self._capture_thread
        self._capture_thread = None
        self._latest_frame = None

        def _join() -> None:
            if capture_thread is not None and capture_thread.is_alive():
                capture_thread.join(timeout=2.0)

        threading.Thread(target=_join, name="wmis-preview-join", daemon=True).start()

    def shutdown(self) -> None:
        with self._lock:
            if self._stop_timer is not None:
                self._stop_timer.cancel()
                self._stop_timer = None
            self._viewers.clear()
            if self._running:
                self._stop_pipeline_locked()
        self._notify_status()

    # ------------------------------------------------------------------
    # Capture loop: emit every produced frame, never reuse one
    # ------------------------------------------------------------------
    def _capture_timeout(self) -> float:
        return CAPTURE_TIMEOUT_S

    def _capture_loop(self, stop_event: threading.Event) -> None:
        try:
            try:
                self.session.preview_start()
            except Exception as exc:
                with self._lock:
                    self._last_error = f"preview_start failed: {exc}"
            need_preview_start = False
            while not stop_event.is_set():
                with self._lock:
                    active = self._active_count_locked() > 0
                if not active:
                    stop_event.wait(0.1)
                    continue
                if need_preview_start:
                    try:
                        self.session.preview_start()
                        need_preview_start = False
                    except Exception as exc:
                        with self._lock:
                            self._last_error = f"preview_start retry failed: {exc}"[:300]
                try:
                    result = self.session.preview_capture(timeout=self._capture_timeout())
                    meta = result["meta"]
                    data = result["data"]
                    self._emit(meta, data)
                except Exception as exc:
                    with self._lock:
                        self._last_error = str(exc)[:300]
                    if getattr(exc, "code", None) in {"ISOLATION_NOT_STARTED", "ISOLATION_STOPPED", "WORKER_CRASHED"}:
                        need_preview_start = True
        finally:
            try:
                self.session.preview_stop()
            except Exception:
                pass

    def _emit(self, meta: dict[str, Any], data: bytes) -> None:
        now_wall = time.time()
        now_mono = time.monotonic()
        with self._lock:
            self._seq += 1
            seq = self._seq
            frame = {"meta": dict(meta), "jpeg": data, "seq": seq, "ts": now_wall}
            self._latest_frame = frame
            self._last_error = None
            self._emissions.append(now_mono)
            start = self._pipeline_started_at or now_mono
            window = max(0.25, min(2.0, now_mono - start))
            fps_actual = round(len([t for t in self._emissions if now_mono - t <= 2.0]) / window, 2)
            out_meta = dict(meta)
            out_meta.update(
                {
                    "seq": int(seq),
                    "sent_at": now_wall,
                    "frame_ts": now_wall,
                    "stale": False,
                    "fullscreen": True,
                    "resolution": getattr(self.session, "preview_resolution", self.settings.preview_resolution),
                    "fps_target": float(getattr(self.session, "preview_fps", self.settings.preview_fps)),
                    "fps_min": 0.0,
                    "fps_actual": fps_actual,
                }
            )
            listeners = list(self._frame_listeners)
            self.session.set_preview_runtime(
                rendering=True,
                frame_seq=int(seq),
                has_frame=True,
                stale=False,
                last_frame_at=now_wall,
                fps_actual=fps_actual,
                last_error=self._last_error,
            )
        for listener in listeners:
            try:
                listener(out_meta, data)
            except Exception:
                pass
